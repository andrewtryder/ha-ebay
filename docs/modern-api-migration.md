# Modern API migration

Target: migrate `ha-ebay` from the legacy eBay Trading XML API to officially supported modern GraphQL and REST APIs without sacrificing read-only guarantees, reliability, account isolation, or Home Assistant entity continuity.

All GraphQL operations, input/output types, unions, and OAuth `@authorize` scopes in this codebase are verified against eBay's official federated GraphQL schema ([`eBay_Graph.graphqls`](https://github.com/eBay/listing-management-dotnet-sdk/blob/534ff7cff13c303cf8b13e66073b9e97b55771f5/specs/eBay_Graph.graphqls), commit `534ff7cff13c303cf8b13e66073b9e97b55771f5`, SDK `0.7.0`, upstream `api-sdk-definitions` `4a9f9fa0b94882736b6cfd94ab282779b7754114`) and eBay's official [public-api-migration-skills](https://github.com/eBay/public-api-migration-skills/tree/9fefe4143764b36f0abebbf99e0b42ad316b465d) (commit `9fefe4143764b36f0abebbf99e0b42ad316b465d`) / [Modern APIs Migration Guide](https://developer.ebay.com/develop/guides/sell/modern-apis-migration-guide).

## Architecture summary

- **Explicit Authorization Modes & Zero-XML Runtime Policy (`scopes.py` + `SectionFetchMixin`)**:
  - **Legacy-only (`auth_mode = "legacy"`)**: Requests `https://api.ebay.com/oauth/api_scope` + selected optional REST scopes; routes all core buying/selling operations through Trading XML with zero GraphQL calls.
  - **Transitional Dual (`auth_mode = "dual"`)**: Requests `api_scope` plus modern GraphQL/Identity scopes for enabled capabilities (`modern_capabilities`). Runs modern GraphQL/REST when `modern_api_enabled` is enabled and no `HTTP 403` denial is cached; when `modern_api_enabled = False`, uses Trading XML without calling GraphQL; if GraphQL returns `HTTP 403` / `FORBIDDEN`, falls back to Trading XML (if `api_scope` is present).
  - **Modern-only / Zero-XML (`auth_mode = "modern_only"`, `RuntimeApiPolicy.ZERO_XML_MODERN`)**: Decouples OAuth scope possession from Trading XML eligibility. Guarantees **zero Trading XML calls** across polling, fallback, feedback username lookup, account identity, onboarding, reauthorization, repairs, and manual refresh — **even if `CORE_SCOPE` (`https://api.ebay.com/oauth/api_scope`) is present** (for example, retained solely for REST Browse `getItem` buyer enrichment via `browse_enrichment_enabled` or carried over from a dual-verified account).
  - **Fail-closed scope gating**: Grants missing `CORE_SCOPE` (`COMPLETE_MODERN`, `PARTIAL_MODERN`, `NO_APPLICABLE_AUTH`) and entries under `modern_only` policy never fall back to Trading XML (enforced at both `SectionFetchMixin` policy resolution and `TradingClientMixin` transport entrypoints). Non-entitlement errors (`HTTP 401`, parse errors, transient `5xx`/network errors) never hide behind XML fallback.
- **Cutover & rollback safety (`EbayEventMixin`)**:
  - Coordinator payloads track active per-section providers (`section_providers`). Any provider transition (`trading_xml` <-> `graphql`) suppresses disappearance, sale, outbid, offer, and price-drop diff events for that single transition tick while preserving baselines and ending-soon timer deduplication.

## Legacy operation retirement ledger

| Legacy Trading XML operation | Call site(s) | Modern replacement(s) | Required read-only scope(s) | Status | Remaining blocker / gate |
|---|---|---|---|---|---|
| `GetMyeBayBuying` (`WatchList`) | `section_fetch.py` | GraphQL `userWatchList` + optional bounded Browse `getItem` enrichment | `buy.watchlist.read` (+ `api_scope` for Browse enrichment) | Implemented, Schema-verified, Mock-tested | Live production entitlement & field parity verification; `Item` lacks title/image/url without Browse enrichment |
| `GetMyeBayBuying` (`BidList`) | `section_fetch.py` | GraphQL `userBiddingActivity` + optional bounded Browse `getItem` enrichment | `buy.auction.read` (+ `api_scope` for Browse enrichment) | Implemented, Schema-verified, Mock-tested | Live production entitlement & field parity verification |
| `GetMyeBaySelling` (`ActiveList`) | `section_fetch.py` | GraphQL `sellerListingSearch.activeListings` (inline `ListingV2` projection + bounded `sellerListings` fallback) | `sell.listing.read` | Implemented, Schema-verified, Mock-tested | Live production verification; `ListingV2` schema has no `watchCount` (`watchers` stays `None`) |
| `GetMyeBaySelling` (`SoldList` / `UnsoldList`) | `section_fetch.py` | GraphQL `sellerListingSearch.endedListings` + GraphQL `orders.sellerOrders` / REST Fulfillment + GraphQL `itemCommitments.sellerItemCommitments` | `sell.listing.read` + (`sell.order.read` or `sell.fulfillment.readonly` or `sell.commitment.read`) | Implemented, Schema-verified, Mock-tested | Live production entitlement & lookback classification parity verification |
| `GetBestOffers` | `section_fetch.py` | GraphQL `sellerNegotiationHistory` (`statusFilter: ACTIONABLE`, `negotiationCreatorRole: BUYER`) | `sell.offer.read` | Implemented, Schema-verified, Mock-tested | Live production entitlement & offer-count parity verification |
| `GetSellerList` (lifetime views) | `section_fetch.py` | None for lifetime `HitCount`; 30-day rolling views remain on REST Analytics `traffic_report` (`analytics_views_30d`) | `sell.analytics.readonly` (for 30d views only) | Compatibility retained (`views=None` in modern-only mode) | eBay GraphQL `ListingV2` has no lifetime hit-count field; never silently substitute 30-day analytics for lifetime views |
| `GetUser` (feedback handle & account identity) | `clients/rest_apis.py`, `account_identity.py` | REST Identity `GET /commerce/identity/v1/user/` (`getUser`) + GraphQL `user` (`CurrentUser`) with dual-verified `EIASToken` continuity | `commerce.identity.readonly` | Implemented, Schema-verified, Mock-tested | Live verification of `EIASToken` -> `userId` dual-binding across existing installs before retiring `GetUser` |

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

# Run explicit production live parity comparison
EBAY_ENVIRONMENT=production \
EBAY_SITE_ID=0 \
EBAY_ACCESS_TOKEN=... \
EBAY_SCOPES="https://api.ebay.com/oauth/api_scope https://api.ebay.com/oauth/api_scope/commerce.identity.readonly https://api.ebay.com/oauth/api_scope/buy.watchlist.read https://api.ebay.com/oauth/api_scope/buy.auction.read https://api.ebay.com/oauth/api_scope/sell.listing.read https://api.ebay.com/oauth/api_scope/sell.offer.read https://api.ebay.com/oauth/api_scope/sell.order.read https://api.ebay.com/oauth/api_scope/sell.commitment.read" \
uv run --locked python scripts/validate_modern_parity.py --allow-production --operations all
```

## Rollback & Legacy Decommissioning Behavior

- **Zero forced reauthorization on upgrade**: Existing v1.3.0 installations keep `modern_api_enabled = False` by default and continue using Trading XML with zero forced reauthorization, preserving all config entry IDs, entity unique IDs, dashboards, automations, pinned items, calendars, event entities, and recorder history.
- **Guided upgrade & partial-grant reconciliation**: Users can upgrade from **Configure -> API authorization & modern upgrade** without re-entering credentials. If eBay denies or omits specific capabilities (such as buyer GraphQL scopes), `ha-ebay` lets users retry without those capabilities and reconciles granted scopes so no reauth loop occurs.
- **Automatic dual-mode fallback**: If a user opts into **Modern API upgrade** (`dual`) and eBay denies a GraphQL operation (`HTTP 403` / `FORBIDDEN`), `ApiCapabilityCache` records the permanent denial for that account/environment/marketplace and automatically routes back to Trading XML when `api_scope` is present, with transition-tick event suppression preventing spurious notifications.
- **Graceful handling of decommissioned Trading operations**: If eBay permanently decommissions a Trading XML operation (`HTTP 410` or XML failure with an explicit retirement message, excluding `ErrorCode` `5` XML parse errors and ambiguous `ErrorCode` `2` unsupported-call errors) before modern buyer access is enabled, `TradingClientMixin` caches the denial and `SectionFetchMixin` marks only that section `unavailable`, preserves prior items (no false zeros or disappearance events), and keeps all other sections (selling, seller ops, analytics) running normally. Ambiguous `ErrorCode` `2` errors degrade the single refresh safely without permanently caching a denial, and `ErrorCode` `5` XML parse errors raise a `malformed_request` error without disabling capabilities.

---

## External Blocker & Buyer API Activation Procedure

- **Active eBay Developer Support Ticket**: `261209-000016` (submitted December 9, 2026) requesting enablement of:
  - `https://api.ebay.com/oauth/api_scope/buy.watchlist.read`
  - `https://api.ebay.com/oauth/api_scope/buy.auction.read`
- Buyer GraphQL (`userWatchList`, `userBiddingActivity`) and Browse enrichment code are implemented, schema-verified, and unit-tested, **but must not be probed repeatedly or claimed live-verified** until eBay enables those scopes on ticket `261209-000016`.

### Exact Activation Procedure After eBay Approves Ticket `261209-000016`
1. Confirm `buy.watchlist.read` and `buy.auction.read` appear under **User Tokens** in the eBay Developer Portal for the production keyset.
2. Generate an isolated 10-scope consent URL including buyer scopes without modifying `.env` or production Home Assistant:
   ```bash
   uv run --locked python scripts/authorize_modern_oauth.py prepare --include-buyer-scopes
   ```
3. Complete browser OAuth consent and exchange the redirected callback URL into `.env.modern-test` via hidden prompt or stdin (never pass callback URLs in CLI arguments):
   ```bash
   uv run --locked python scripts/authorize_modern_oauth.py exchange
   ```
4. Execute read-only live production parity validation for buyer operations (with and without `--no-browse`) and the full parity suite:
   ```bash
   uv run --locked python scripts/validate_modern_parity.py --env-file .env.modern-test --allow-production --operations watchlist,bidding --probe-apis
   uv run --locked python scripts/validate_modern_parity.py --env-file .env.modern-test --allow-production --operations watchlist,bidding --no-browse
   uv run --locked python scripts/validate_modern_parity.py --env-file .env.modern-test --allow-production --operations all --probe-apis
   ```
5. Record the sanitized parity outcome and resolve maintainer telemetry decisions before deleting any Trading XML code.

---

## Unified v2.0.0 Modernization Release Checklist

- [x] Official schema baseline (`eBay_Graph.graphqls` `534ff7cf`) & read-only GraphQL/REST clients implemented
- [x] Zero-XML policy decoupling (`modern_only` retains `api_scope` for REST Browse without Trading XML)
- [x] Guided existing-user upgrade (`Options -> API authorization & modern upgrade`, credential reuse, safe scope retry, loop-free partial-grant reconciliation)
- [x] Account identity continuity (`EIASToken` -> `DUAL_VERIFIED` -> `modern_user_id` + atomic reauth guards)
- [x] Graceful degradation for confirmed decommissioned Trading XML operations (`HTTP 410` / explicit retirement XML messages; never `ErrorCode` `5` XML parse errors)
- [x] Per-operation & multi-account quota audit documented in [Reliability & Rate Limits](reliability-and-rate-limits.md)
- [x] Full automated regression + HA `2026.11.0` & `2026.12.1` staging upgrade suite (`tests/test_v2_upgrade_experience.py`)
- [x] Live production seller & identity API access and field-level parity verified (`identity`: `PASS` with dual `EIASToken` + REST/GraphQL `userId` continuity; `sold_unsold`: `PASS` across 10 records; `selling`: API access and all 9 required fields + optional `image` matched across 3 active listings, with `watchers` and `questions` remaining unsupported and unwaived; `active_offers` and `views` API access/entitlement verified, `INCONCLUSIVE` on representative data due to 0 active offers / 0 XML `HitCount`)
- [ ] Representative live parity for `active_offers` (listing with active offers) and maintainer decision on `views` / telemetry deprecation table (`watchers`, `views`, `questions`, Browse `api_scope`) — experimental `--approve-waiver` parity runs do **not** constitute permanent maintainer approval
- [ ] Live production buyer parity verification (`watchlist`, `bidding` — blocked on eBay support ticket `261209-000016`)
- [ ] Final Trading XML retirement (only after all live parity gates and telemetry decisions are approved)
- [ ] Merge PR #140 and publish unified `v2.0.0` release
