# Modern API migration

Target: adopt eBay's officially supported modern GraphQL and REST APIs in `ha-ebay` v2.0.0 via a **hybrid GraphQL/REST/XML architecture** without sacrificing read-only guarantees, reliability, individual developer account isolation, buying functionality, or Home Assistant entity continuity. **API modernization in v2.0.0 is explicitly distinct from complete Trading XML retirement**, which remains deferred until unresolved seller telemetry decisions and non-restricted buyer APIs are settled.

All GraphQL operations, input/output types, unions, and OAuth `@authorize` scopes in this codebase are verified against eBay's official federated GraphQL schema ([`eBay_Graph.graphqls`](https://github.com/eBay/listing-management-dotnet-sdk/blob/534ff7cff13c303cf8b13e66073b9e97b55771f5/specs/eBay_Graph.graphqls), commit `534ff7cff13c303cf8b13e66073b9e97b55771f5`, SDK `0.7.0`, upstream `api-sdk-definitions` `4a9f9fa0b94882736b6cfd94ab282779b7754114`) and eBay's official [public-api-migration-skills](https://github.com/eBay/public-api-migration-skills/tree/9fefe4143764b36f0abebbf99e0b42ad316b465d) (commit `9fefe4143764b36f0abebbf99e0b42ad316b465d`) / [Modern APIs Migration Guide](https://developer.ebay.com/develop/guides/sell/modern-apis-migration-guide).

## Architecture summary

- **Explicit Authorization Modes & Zero-XML Runtime Policy (`scopes.py` + `SectionFetchMixin` + `BuyerDataProvider`)**:
  - **Compatibility mode (`auth_mode = "legacy"`)**: Requests `https://api.ebay.com/oauth/api_scope` + selected optional REST scopes; routes all core buying/selling operations through Trading XML with zero GraphQL calls. Existing v1.3.0 installations retain this mode with zero forced reauthorization.
  - **Modern API upgrade — Recommended (`auth_mode = "dual"`)**: Requests `api_scope` plus the 7 non-restricted modern GraphQL/Identity scopes (`commerce.identity.readonly`, `sell.listing.read`, `sell.offer.read`, `sell.order.read`, `sell.commitment.read`) and any enabled optional REST scopes (`sell.analytics.readonly`, `sell.fulfillment.readonly`, etc.). Prefers modern GraphQL/REST for identity and verified seller operations while retaining Trading XML compatibility for unresolved seller telemetry (`GetSellerList` lifetime `views`, `HTTP 403` fallback) and keeping watchlist/bidding on `TradingXmlBuyerProvider` (`BuyerDataProvider`) with zero errors or repair issues unless the user's granted token response actually includes optional buyer scopes. **Ordinary integration use does not require an eBay Application Growth Check.**
  - **Modern-only / Zero-XML (`auth_mode = "modern_only"`, `RuntimeApiPolicy.ZERO_XML_MODERN`)**: Decouples OAuth scope possession from Trading XML eligibility and guarantees **zero Trading XML calls** across polling, fallback, feedback username lookup, account identity, onboarding, reauthorization, repairs, and manual refresh — **even if `CORE_SCOPE` (`https://api.ebay.com/oauth/api_scope`) is present** (for example, retained solely for REST Browse `getItem` enrichment via `browse_enrichment_enabled` or carried over from a dual-verified account). `ha-ebay` **never automatically disables existing buying functionality** when transitioning authorization modes: switching to `modern_only` requires **explicit user confirmation** (`confirm_modern_only`) whenever buying (without Growth-Check buyer scopes) or legacy seller XML telemetry would be lost, offering a one-click return to **Modern API upgrade (Recommended)** (`dual`). If a user's keyset *has* Growth-Check approval and the token response grants both buyer scopes, `modern_only` preserves `buying_enabled = True` and serves watchlist/bidding over GraphQL with zero Trading XML calls.
  - **Swappable Buyer Provider (`clients/buyer_provider.py`)**: `GetMyeBayBuying` (`WatchList` / `BidList`) is isolated behind `BuyerDataProvider` (`TradingXmlBuyerProvider`, `GraphQLBuyerProvider`, `ScopeAwareBuyerDataProvider`). `ScopeAwareBuyerDataProvider` resolves granted scopes from the OAuth token response and activates GraphQL `userWatchList` / `userBiddingActivity` **independently and only** when `buy.watchlist.read` / `buy.auction.read` are present in the token's granted scopes; otherwise it falls back cleanly to `TradingXmlBuyerProvider` with no errors, partial failures, or repair issues.
  - **Fail-closed scope gating**: Grants missing `CORE_SCOPE` (`COMPLETE_MODERN`, `PARTIAL_MODERN`, `NO_APPLICABLE_AUTH`) and entries under `modern_only` policy never fall back to Trading XML (enforced at both `SectionFetchMixin` policy resolution and `TradingClientMixin` transport entrypoints). Non-entitlement errors (`HTTP 401`, parse errors, transient `5xx`/network errors) never hide behind XML fallback.
- **Cutover & rollback safety (`EbayEventMixin`)**:
  - Coordinator payloads track active per-section providers (`section_providers`). Any provider transition (`trading_xml` <-> `graphql`) suppresses disappearance, sale, outbid, offer, and price-drop diff events for that single transition tick while preserving baselines and ending-soon timer deduplication.

## Legacy operation retirement ledger

| Legacy Trading XML operation | Call site(s) | Modern replacement(s) | Required read-only scope(s) | Status | Remaining blocker / gate |
|---|---|---|---|---|---|
| `GetMyeBayBuying` (`WatchList`) | `clients/buyer_provider.py` (`TradingXmlBuyerProvider`) | Isolated on Trading XML while supported; optional GraphQL `userWatchList` + Browse `getItem` when token grants `buy.watchlist.read` | `api_scope` (default Trading XML); optional `buy.watchlist.read` (+ `api_scope` for Browse) | Isolated behind `BuyerDataProvider` (`TradingXmlBuyerProvider` default; `GraphQLBuyerProvider` opt-in) | `buy.watchlist.read` is restricted and requires a per-keyset eBay Application Growth Check (ticket `261209-000016`, closed); `ha-ebay` will not depend on it |
| `GetMyeBayBuying` (`BidList`) | `clients/buyer_provider.py` (`TradingXmlBuyerProvider`) | Isolated on Trading XML while supported; optional GraphQL `userBiddingActivity` + Browse `getItem` when token grants `buy.auction.read` | `api_scope` (default Trading XML); optional `buy.auction.read` (+ `api_scope` for Browse) | Isolated behind `BuyerDataProvider` (`TradingXmlBuyerProvider` default; `GraphQLBuyerProvider` opt-in) | `buy.auction.read` is restricted and requires a per-keyset eBay Application Growth Check (ticket `261209-000016`, closed); `ha-ebay` will not depend on it |
| `GetMyeBaySelling` (`ActiveList`) | `section_fetch.py` | GraphQL `sellerListingSearch.activeListings` (inline `ListingV2` projection + bounded `sellerListings` fallback) | `sell.listing.read` | Live-verified (8-scope parity + probe `PASS`, 3/3 active listings) | `ListingV2` schema has no `watchCount` (`watchers` stays `None`) and `unansweredQuestions.count` differs from total `questions` |
| `GetMyeBaySelling` (`SoldList` / `UnsoldList`) | `section_fetch.py` | GraphQL `sellerListingSearch.endedListings` + GraphQL `orders.sellerOrders` / REST Fulfillment + GraphQL `itemCommitments.sellerItemCommitments` | `sell.listing.read` + (`sell.order.read` or `sell.fulfillment.readonly` or `sell.commitment.read`) | Live-verified (`sold_unsold`: `PASS` 10/10; `graphql_seller_orders`: `PASS`; `rest_fulfillment`: `PASS`; `graphql_seller_commitments`: entitled) | None |
| `GetBestOffers` | `section_fetch.py` | GraphQL `sellerNegotiationHistory` (`statusFilter: ACTIONABLE`, `negotiationCreatorRole: BUYER`) | `sell.offer.read` | API access & entitlement live-verified (`INCONCLUSIVE` on 0 active offers) | Representative live account with >= 1 active offer |
| `GetSellerList` (lifetime views) | `section_fetch.py` | None for lifetime `HitCount`; 30-day rolling views served via REST Analytics `traffic_report` (`analytics_views_30d`) | `sell.analytics.readonly` (for 30d views only) | Live-verified (`rest_analytics`: `PASS`, 3/3 listings; `views=None` in modern-only mode) | eBay GraphQL `ListingV2` has no lifetime hit-count field; never silently substitute 30-day analytics for lifetime views |
| `GetUser` (feedback handle & account identity) | `clients/rest_apis.py`, `account_identity.py` | REST Identity `GET /commerce/identity/v1/user/` (`getUser`) + GraphQL `user` (`CurrentUser`) with dual-verified `EIASToken` continuity | `commerce.identity.readonly` | Live-verified (`identity`: `PASS`, `rest_identity`: `PASS`, `xml_retirement_ready: true`) | None |

> [!NOTE]
> Mocked CI tests verify transport hardening, schema parsing, error classification, provider routing, event suppression, and identity continuity, **not** live eBay production entitlements. Trading XML fallback cannot be deleted from the codebase until live production access and parity gates pass on authorized developer accounts.

## Known schema gaps & telemetry deprecation decision table

1. **Lifetime views (`GetSellerList.HitCount`) vs. 30-day Analytics (`LISTING_VIEWS_TOTAL`)**:
   - `ListingV2` in `eBay_Graph.graphqls` (`534ff7cf`) does not expose a lifetime view count.
   - `ha-ebay` keeps `views` (lifetime) and `analytics_views_30d` (30-day Sell Analytics) as separate sensor fields. Under zero-XML / modern-only operation, item `views` and summary `selling_total_views` / `highest_view_count_item` report `None` (Home Assistant `unknown`) rather than `0` or a 30-day substitution.
2. **Watcher counts (`WatchCount`)**:
   - `ListingV2` does not expose `watchCount` (`SellerListingSortFieldEnum.WATCH_COUNT` is sort-only). In GraphQL mode, `watchers`, `selling_total_watchers`, and `highest_watcher_count_item` report `None` (`unknown`) rather than returning `0`, and `watcher_count_increased` never fires on `None`.
3. **Buyer item display metadata (`title`, `image`, `price`, `url`)**:
   - `UserWatchList` and `UserBiddingActivity` return `Item` nodes without `title` or gallery image URLs. When `CORE_SCOPE` (`https://api.ebay.com/oauth/api_scope`) is granted and Browse enrichment is enabled, `ha-ebay` enriches buyer items via bounded, cached REST Browse `getItem` calls (`GET /buy/browse/v1/item/{item_id}` without `fieldgroups=COMPACT`, capped at 20 lookups/refresh), preserving buyer `title`, `image`, `current_price`, and `itemWebUrl` with zero Trading XML calls. If HTTP 403 is returned, Browse calls are suppressed for that account/site.
4. **Question counts (`unansweredQuestions.count` vs. `QuestionCount`)**:
   - `ListingV2.unansweredQuestions { count }` (under `sell.listing.read`) reports only **unanswered** questions (and is omitted/`null` when zero unanswered questions exist), which is semantically distinct from Trading XML `QuestionCount` (total active/historical questions).
   - `ha-ebay` preserves `questions` as `None` (`unknown`) in GraphQL mode — **never** silently substituting `unansweredQuestions.count` for total `questions` — and exposes `unanswered_questions` separately. Unread buyer question conversations (`buyer_question_conversations` + `new_buyer_question` events) continue to be served via Commerce Message REST (`commerce.message`).

### Telemetry Deprecation Decision Table

| Existing entity | Existing metric semantics | Available replacement | Remaining limitations | Required maintainer decision |
|---|---|---|---|---|
| `sensor.*_views`, `sensor.ebay_selling_total_views`, `highest_view_count_item` | Cumulative lifetime listing hit count (`GetSellerList.HitCount` / `GetMyeBaySelling.HitCount`) | REST Sell Analytics `traffic_report` (`analytics_views_30d`, requires `sell.analytics.readonly`) | Rolling 30-day Pacific-time window only; no modern API exposes lifetime hit count | Approve permanent retirement of lifetime `views` sensors/attributes in favor of `analytics_views_30d` (or keep `unknown` until removal) |
| `sensor.*_watchers`, `sensor.ebay_selling_total_watchers`, `highest_watcher_count_item` | Active seller listing watcher count (`GetMyeBaySelling.WatchCount`) | None in `eBay_Graph.graphqls` (`WATCH_COUNT` is sort-only on `SellerListingSortFieldEnum`) | No documented GraphQL/REST read field exposes seller listing watch count | Approve permanent deprecation of seller `watchers` sensors/attributes and `watcher_count_increased` event before deleting `GetMyeBaySelling` XML |
| Buyer `watched` / `bidding` `title`, `image`, `current_price`, `url` | Full listing title, gallery image, price, and URL from `GetMyeBayBuying` | GraphQL `userWatchList` / `userBiddingActivity` (`current_price`, `url`, auction data) + REST Browse `getItem` (`title`, `image`, `itemWebUrl`, fallback `price`) | Browse `getItem` requires `CORE_SCOPE` (`api_scope`) and is subject to Browse rate/budget caps (`20`/refresh); without `CORE_SCOPE`, buyer items have `url` and prices but `title=None`, `image=None` | Confirm retaining `CORE_SCOPE` solely for Browse enrichment in `modern_only` mode (via `browse_enrichment_enabled`), or approve titleless/imageless UX when `CORE_SCOPE` is omitted |
| `sensor.*_questions`, `items_with_questions`, `question_received` | Total/active buyer questions on selling listing (`GetMyeBaySelling.QuestionCount`) | `unanswered_questions` from `ListingV2.unansweredQuestions { count }` (`sell.listing.read`) + Commerce Message REST (`buyer_question_conversations`, `new_buyer_question`) | `unansweredQuestions.count` counts only unanswered questions (omitted when 0) and is never silently substituted for `questions` | Approve deprecating total `questions` (`--approve-waiver seller_questions`) in favor of `unanswered_questions` + Commerce Message REST before retiring `GetMyeBaySelling` XML |

## Authorized live parity validation

Use [`scripts/validate_modern_parity.py`](../scripts/validate_modern_parity.py) and follow the [Authorized Live Verification Runbook](./modern-api-live-verification.md) for opt-in, read-only comparison of XML and modern API responses on an authorized test account. The tool enforces identical authenticated account verification first, compares normalized payloads in memory, handles `PASS` / `FAIL` / `INCONCLUSIVE` / `UNSUPPORTED` / `NOT_TESTED` / `EXTERNALLY_BLOCKED` statuses cleanly, returns nonzero exit codes on incomplete or failed runs, and emits only sanitized aggregate metrics.

```bash
# Check environment readiness without network calls
uv run --locked python scripts/validate_modern_parity.py --dry-run

# Run explicit production live parity comparison for the 8 granted scopes
uv run --locked python scripts/validate_modern_parity.py \
  --env-file .env.modern-test \
  --allow-production \
  --operations identity,selling,sold_unsold,active_offers,views \
  --probe-apis
```

## Rollback & Legacy Decommissioning Behavior

- **Zero forced reauthorization on upgrade**: Existing v1.3.0 installations keep `modern_api_enabled = False` by default and continue using Trading XML with zero forced reauthorization, preserving all config entry IDs, entity unique IDs, dashboards, automations, pinned items, calendars, event entities, and recorder history.
- **Guided upgrade & partial-grant reconciliation**: Users can upgrade from **Configure -> API authorization & modern upgrade** without re-entering credentials. If eBay denies or omits specific capabilities (such as buyer GraphQL scopes), `ha-ebay` lets users retry without those capabilities and reconciles granted scopes so no reauth loop occurs.
- **Automatic dual-mode fallback**: If a user opts into **Modern API upgrade** (`dual`) and eBay denies a GraphQL operation (`HTTP 403` / `FORBIDDEN`), `ApiCapabilityCache` records the permanent denial for that account/environment/marketplace and automatically routes back to Trading XML when `api_scope` is present, with transition-tick event suppression preventing spurious notifications.
- **Graceful handling of decommissioned Trading operations**: If eBay permanently decommissions a Trading XML operation (`HTTP 410` or XML failure with an explicit retirement message, excluding `ErrorCode` `5` XML parse errors and ambiguous `ErrorCode` `2` unsupported-call errors) before modern buyer access is enabled, `TradingClientMixin` caches the denial and `SectionFetchMixin` marks only that section `unavailable`, preserves prior items (no false zeros or disappearance events), and keeps all other sections (selling, seller ops, analytics) running normally. Ambiguous `ErrorCode` `2` errors degrade the single refresh safely without permanently caching a denial, and `ErrorCode` `5` XML parse errors raise a `malformed_request` error without disabling capabilities.

---

## Buyer Scopes, Growth Check Policy, and Trading XML Fallback

- **eBay Developer Support Ticket `261209-000016` (closed December 9, 2026)**: eBay support confirmed that `https://api.ebay.com/oauth/api_scope/buy.watchlist.read` and `https://api.ebay.com/oauth/api_scope/buy.auction.read` are restricted scopes that require an **eBay Application Growth Check per developer keyset**.
- **Bring-Your-Own-Keyset Architectural Decision**: Because `ha-ebay` uses bring-your-own-keyset OAuth credentials, `ha-ebay` will **not** depend on `buy.watchlist.read` or `buy.auction.read`, and users do **not** need to file an Application Growth Check:
  - Buyer scopes are **optional and off by default** (`DEFAULT_MODERN_CAPABILITIES` selects only seller capabilities: `listings`, `offers`, `orders`, `commitments`).
  - Watchlist and bidding (`GetMyeBayBuying` `WatchList` and `BidList`) remain on Trading XML for as long as eBay supports them, isolated behind `BuyerDataProvider` (`custom_components/ebay/clients/buyer_provider.py`).
  - At runtime, `ScopeAwareBuyerDataProvider` checks the scopes resolved from the OAuth token response (`token["scope"]`) and only routes `watched` / `bidding` to GraphQL `userWatchList` / `userBiddingActivity` if `buy.watchlist.read` / `buy.auction.read` are actually granted; otherwise it falls back to `TradingXmlBuyerProvider` with **zero errors, partial failures, or repair issues**.
  - In **Modern APIs only** (`auth_mode = "modern_only"`, `RuntimeApiPolicy.ZERO_XML_MODERN`), `ha-ebay` preserves its zero-XML guarantee while **never automatically disabling existing buying functionality**: transitioning to `modern_only` requires **explicit user confirmation** whenever buying (without Growth-Check buyer scopes) or legacy seller XML telemetry would be lost. Users who want watchlist and bidding without a Growth Check should use **Modern API upgrade (Recommended)** (`dual`) mode.

### Optional: Requesting Buyer Scopes via eBay Application Growth Check

If you run your own keyset and optionally want to enable `buy.watchlist.read` / `buy.auction.read` for GraphQL buyer polling (for example, to run `modern_only` with watchlist and bidding active), eBay support provided the following steps:

1. Open eBay Developer Support **AI-Assisted Support** in the eBay Developer Portal.
2. Pick the relevant API (Watchlist / Auction API).
3. Enter: `"I would like to request a rate limit increase"`.
4. Complete the **Application Growth Check** form for your keyset.

Once eBay approves the Growth Check and `buy.watchlist.read` / `buy.auction.read` appear under **User Tokens** for your production keyset:

1. Prepare an isolated consent URL including the optional buyer scopes without modifying `.env`:
   ```bash
   uv run --locked python scripts/authorize_modern_oauth.py prepare --include-buyer-scopes
   ```
2. Complete browser OAuth consent and exchange the callback URL into `.env.modern-test`:
   ```bash
   uv run --locked python scripts/authorize_modern_oauth.py exchange
   ```
3. In Home Assistant **Configure -> API authorization & modern upgrade**, check the optional **Buyer: Watchlist** and **Buyer: Bidding activity** capabilities and save to reauthorize.

---

## Trading XML Retirement & Deprecation Tracking

Official reference: [eBay API Deprecation Status](https://developer.ebay.com/develop/apis/api-deprecation-status) (checked December 9, 2026). eBay deprecates and decommissions Trading API operations incrementally rather than on a single shutdown date; **do not assume or guess unpublished dates**.

### Operations Used by `ha-ebay`

| Trading XML Call | Used For in `ha-ebay` | Modern Replacement Status | Published Retirement / Decommission Date (`api-deprecation-status`) |
|---|---|---|---|
| `GetMyeBayBuying` (`WatchList`, `BidList`) | Watchlist & active auction bids (`TradingXmlBuyerProvider`) | Retained on Trading XML by default; optional GraphQL `userWatchList` / `userBiddingActivity` requires Growth Check | **None published** as of 2026-12-09 *(note: `FavoriteSearches`, `FavoriteSellers`, `UserDefinedList`, `LostList`, `SecondChanceOffer` have separate migration notices and are not used by `ha-ebay`)* |
| `GetMyeBaySelling` (`ActiveList`, `SoldList`, `UnsoldList`) | Legacy XML fallback for selling / sold / unsold | Migrated to GraphQL `sellerListingSearch` + `orders` / `itemCommitments` + REST Fulfillment | **None published for `ActiveList` / `SoldList` / `UnsoldList`** as of 2026-12-09 *(note: previously retired `DeletedFromSoldList` / `DeletedFromUnsoldList` containers and deprecated `Summary` bid/lead fields are not used by `ha-ebay`)* |
| `GetBestOffers` | Legacy XML fallback for active best offers | Migrated to GraphQL `sellerNegotiationHistory` (`sell.offer.read`) | **None published** as of 2026-12-09 |
| `GetSellerList` (`HitCount`) | Legacy XML lifetime listing hit counts | No modern lifetime equivalent; 30-day rolling views use REST Analytics `traffic_report` (`sell.analytics.readonly`) | **None published** as of 2026-12-09 |
| `GetUser` | Legacy XML account identity & feedback username | Migrated to REST Identity `getUser` + GraphQL `user` (`commerce.identity.readonly`) | **None published** as of 2026-12-09 |

### Related Published Trading API Decommission Dates (Context Only)

These Trading API operations appear on eBay's [API Deprecation Status](https://developer.ebay.com/develop/apis/api-deprecation-status) page (checked December 9, 2026) and are **not** called by `ha-ebay`, which already uses modern REST/GraphQL APIs for orders and seller operations:

| Trading API Call | Deprecation Date | Scheduled Decommission Date | `ha-ebay` Impact |
|---|---|---|---|
| `GetOrders` | 2026-11-06 | 2027-06-30 | **None** — `ha-ebay` uses REST Sell Fulfillment (`sell.fulfillment.readonly`) and GraphQL `orders.sellerOrders` / `itemCommitments` |
| `AddOrder`, `GetItemTransactions`, `SendInvoice` | 2026-11-13 | 2027-06-30 | **None** — not called by `ha-ebay` |

---

## Unified v2.0.0 Hybrid Modernization Release Checklist

### v2.0.0 Release Gates (Hybrid GraphQL/REST/XML Architecture)

- [x] Official schema baseline (`eBay_Graph.graphqls` `534ff7cf`) & read-only GraphQL/REST clients implemented
- [x] Individual BYO developer accounts, credentials, and API quotas preserved; zero Application Growth Check required for ordinary use
- [x] **Modern API upgrade (`dual`)** set as recommended migration path; Zero-XML policy decoupling (`modern_only` retains `api_scope` for REST Browse without Trading XML)
- [x] Guided existing-user upgrade (`Options -> API authorization & modern upgrade`), credential reuse, safe scope retry, loop-free partial-grant reconciliation, and **explicit confirmation gate** before entering `modern_only` when features would be lost
- [x] Account identity continuity (`EIASToken` -> `DUAL_VERIFIED` -> `modern_user_id` + atomic reauth guards) and full entity ID / automation compatibility
- [x] Graceful degradation for confirmed decommissioned Trading XML operations (`HTTP 410` / explicit retirement XML messages; never `ErrorCode` `5` XML parse errors)
- [x] Per-operation & multi-account quota audit documented in [Reliability & Rate Limits](reliability-and-rate-limits.md)
- [x] Full automated regression + HA `2026.11.0` & `2026.12.1` validation contract
- [x] Live production seller & identity API access and field-level parity verified across all 8 granted scopes (`identity`: `PASS` with dual `EIASToken` + REST/GraphQL `userId` continuity; `sold_unsold`: `PASS` across 10 records; `selling`: API access and all 9 required fields + optional `image` matched across 3 active listings, with `watchers` and `questions` remaining unsupported and unwaived; `active_offers` and `views` API access/entitlement verified, `INCONCLUSIVE` on representative data due to 0 active offers / 0 XML `HitCount`; all 9 individual API probes `connectivity_ok: true, entitled: true, error_class: null`)
- [x] Buyer WatchList/BidList isolated behind `BuyerDataProvider` (`TradingXmlBuyerProvider` default; optional `buy.watchlist.read` / `buy.auction.read` independently activated when granted, off by default after ticket `261209-000016` confirmed Growth Check requirement per keyset)

### Deferred Post-v2.0.0 Trading XML Retirement Gates (Explicitly Separate from v2.0.0 Modernization)

- [ ] Representative live parity for `active_offers` (listing with active offers) and explicit maintainer retirement decisions for unresolved seller telemetry (`watchers`, `views`, `questions`, Browse `api_scope`) — experimental `--approve-waiver` parity runs do **not** constitute permanent maintainer approval
- [ ] Final seller/identity Trading XML removal (deferred until representative `active_offers` parity and telemetry deprecation decisions are approved; `GetMyeBayBuying` remains isolated behind `BuyerDataProvider` until eBay provides non-restricted buyer APIs or retires Trading `GetMyeBayBuying`)
- [ ] Merge PR #140 and publish unified `v2.0.0` release (awaiting maintainer approval)
