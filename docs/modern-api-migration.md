# Modern API migration

Target: migrate `ha-ebay` from the legacy eBay Trading XML API to officially supported modern GraphQL and REST APIs without sacrificing read-only guarantees, reliability, account isolation, or Home Assistant entity continuity.

All GraphQL operations, input/output types, unions, and OAuth `@authorize` scopes in this codebase are verified against eBay's official federated GraphQL schema ([`eBay_Graph.graphqls`](https://github.com/eBay/listing-management-dotnet-sdk/blob/534ff7cff13c303cf8b13e66073b9e97b55771f5/specs/eBay_Graph.graphqls), commit `534ff7cff13c303cf8b13e66073b9e97b55771f5`, SDK `0.7.0`, upstream `api-sdk-definitions` `4a9f9fa0b94882736b6cfd94ab282779b7754114`) and eBay's official [public-api-migration-skills](https://github.com/eBay/public-api-migration-skills/tree/9fefe4143764b36f0abebbf99e0b42ad316b465d) (commit `9fefe4143764b36f0abebbf99e0b42ad316b465d`) / [Modern APIs Migration Guide](https://developer.ebay.com/develop/guides/sell/modern-apis-migration-guide).

## Architecture summary

- **Explicit Authorization Modes & Capability-Gated Routing (`scopes.py` + `SectionFetchMixin`)**:
  - **Legacy-only (`auth_mode = "legacy"`)**: Requests `https://api.ebay.com/oauth/api_scope` + selected optional REST scopes; routes all core buying/selling operations through Trading XML with zero GraphQL calls.
  - **Transitional Dual (`auth_mode = "dual"`)**: Requests `api_scope` plus modern GraphQL/Identity scopes for enabled capabilities (`modern_capabilities`). Runs modern GraphQL/REST when `modern_api_enabled` is enabled and no `HTTP 403` denial is cached; when `modern_api_enabled = False`, uses Trading XML without calling GraphQL; if GraphQL returns `HTTP 403` / `FORBIDDEN`, falls back to Trading XML (if `api_scope` is present).
  - **Modern-only (`auth_mode = "modern_only"`)**: Requests `commerce.identity.readonly` and granular per-capability modern read scopes **without** `https://api.ebay.com/oauth/api_scope`, automatically sets `modern_api_enabled = True`, suppresses missing-legacy-scope repair warnings, and guarantees **zero Trading XML calls** across buying, selling, sold/unsold, views, active best offers, feedback username lookup, and account identity.
  - **Fail-closed scope gating**: Grants missing `CORE_SCOPE` (`COMPLETE_MODERN`, `PARTIAL_MODERN`, `NO_APPLICABLE_AUTH`) never fall back to Trading XML. Non-entitlement errors (`HTTP 401`, parse errors, transient `5xx`/network errors) never hide behind XML fallback.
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

## Known schema gaps & feature deprecation proposal

1. **Lifetime views (`GetSellerList.HitCount`) vs. 30-day Analytics (`LISTING_VIEWS_TOTAL`)**:
   - `ListingV2` in `eBay_Graph.graphqls` (`534ff7cf`) does not expose a lifetime view count.
   - `ha-ebay` keeps `views` (lifetime) and `analytics_views_30d` (30-day Sell Analytics) as separate sensor fields. In modern-only mode without `api_scope`, item `views` and summary `selling_total_views` / `highest_view_count_item` report `None` (Home Assistant `unknown`) rather than `0` or a 30-day substitution.
   - **Maintainer Proposal**: Formally deprecate lifetime `views` (`selling_total_views`, `highest_view_count_item`) once `analytics_views_30d` covers seller traffic needs, keeping `views` marked unsupported/unavailable until approved removal.
2. **Watcher counts (`WatchCount`)**:
   - `ListingV2` does not expose `watchCount` (`SellerListingSortFieldEnum.WATCH_COUNT` is sort-only). In GraphQL mode, `watchers`, `selling_total_watchers`, and `highest_watcher_count_item` report `None` (`unknown`) rather than returning `0`.
   - **Maintainer Proposal**: Formally deprecate seller `watchers` (`selling_total_watchers`, `highest_watcher_count_item`) prior to deleting `GetMyeBaySelling` XML compatibility unless eBay adds watcher count to `ListingV2`.
3. **Buyer item display metadata (`title`, `image`, `url`)**:
   - `UserWatchList` and `UserBiddingActivity` return `Item` nodes without `title` or gallery image URLs. When `CORE_SCOPE` (`https://api.ebay.com/oauth/api_scope`) is granted, `ha-ebay` optionally enriches items via bounded, cached REST Browse `getItem` calls (`GET /buy/browse/v1/item/{item_id}`, capped at 20 lookups/refresh), and permanently suppresses Browse calls if HTTP 403 is returned.
4. **Question counts (`question_count`)**:
   - Remains unavailable (`None`) on GraphQL listing payloads; unread buyer conversations continue to be served via Commerce Message REST when enabled.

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

## Rollback strategy

- Existing installations keep `modern_api_enabled = False` by default and continue using Trading XML with zero forced reauthorization.
- If a user opts into modern APIs (`Prefer modern eBay APIs` in Options -> General) and eBay denies a GraphQL operation (`HTTP 403`), `ApiCapabilityCache` records the permanent denial for that account/environment/marketplace and automatically routes back to Trading XML when `api_scope` is present, with transition-tick event suppression preventing spurious notifications.
