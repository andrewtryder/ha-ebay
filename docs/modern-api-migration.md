# Modern API migration

Target: migrate `ha-ebay` from the legacy eBay Trading XML API to officially supported modern GraphQL and REST APIs without sacrificing read-only guarantees, reliability, account isolation, or Home Assistant entity continuity.

All GraphQL operations, input/output types, unions, and OAuth `@authorize` scopes in this codebase are verified against eBay's official federated GraphQL schema ([`eBay_Graph.graphqls`](https://github.com/eBay/listing-management-dotnet-sdk/blob/main/specs/eBay_Graph.graphqls)) and eBay's official [public-api-migration-skills](https://github.com/eBay/public-api-migration-skills) / [Modern APIs Migration Guide](https://developer.ebay.com/develop/guides/sell/modern-apis-migration-guide).

## Architecture summary

- **Capability-gated hybrid routing (`SectionFetchMixin` + `ApiCapabilityCache`)**:
  - When a config entry holds the required modern OAuth scopes and the operation has not returned a permanent entitlement denial (`HTTP 403` / GraphQL `FORBIDDEN`), `SectionFetchMixin` prefers modern GraphQL and REST operations.
  - When a modern-only grant (`commerce.identity.readonly` + modern read scopes, without the legacy `api_scope`) is present, ordinary polling for buying, selling, sold/unsold classification, active best offers, feedback username lookup, and account identity executes **zero Trading XML calls**.
  - When the legacy core scope (`https://api.ebay.com/oauth/api_scope`) is also present, Trading XML remains isolated as an explicit compatibility fallback for unupgraded installations, `HTTP 403` entitlement denials, and lifetime view counts (`GetSellerList`, which has no GraphQL replacement).
  - Non-entitlement errors (`HTTP 401`, parse errors, transient `5xx`/network errors) never hide behind XML fallback.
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

## Known schema gaps & semantic boundaries

1. **Lifetime views (`GetSellerList.HitCount`) vs. 30-day Analytics (`LISTING_VIEWS_TOTAL`)**:
   - `ListingV2` in `eBay_Graph.graphqls` does not expose a lifetime view count.
   - `ha-ebay` keeps `views` (lifetime) and `analytics_views_30d` (30-day Sell Analytics) as separate sensor fields. In modern-only mode without `api_scope`, `views` is `None` rather than `0` or a 30-day substitution.
2. **Watcher counts (`WatchCount`)**:
   - `ListingV2` does not expose `watchCount` (only `SellerListingSortFieldEnum.WATCH_COUNT` exists for sorting). `watchers` is reported as `None` when using GraphQL rather than returning `0`.
3. **Buyer item display metadata (`title`, `image`, `url`)**:
   - `UserWatchList` and `UserBiddingActivity` return `Item` nodes without `title` or gallery image URLs. When `CORE_SCOPE` (`https://api.ebay.com/oauth/api_scope`) is granted, `ha-ebay` optionally enriches items via bounded, cached REST Browse `getItem` calls (`GET /buy/browse/v1/item/{item_id}`), and permanently suppresses Browse calls if HTTP 403 is returned.

## Authorized live parity validation

Use [`scripts/validate_modern_parity.py`](../scripts/validate_modern_parity.py) for opt-in, read-only comparison of XML and modern API responses on an authorized test account. The tool compares normalized payloads in memory and emits only sanitized aggregate counts, overlap, field match ratios, truncation flags, and timings—never tokens, account IDs, usernames, listing IDs, or raw payloads.

```bash
# Check environment readiness without network calls
uv run --locked python scripts/validate_modern_parity.py --dry-run

# Run read-only parity comparison against an authorized account
EBAY_ENVIRONMENT=production \
EBAY_SITE_ID=0 \
EBAY_ACCESS_TOKEN=... \
EBAY_SCOPES="https://api.ebay.com/oauth/api_scope https://api.ebay.com/oauth/api_scope/commerce.identity.readonly https://api.ebay.com/oauth/api_scope/buy.watchlist.read https://api.ebay.com/oauth/api_scope/buy.auction.read https://api.ebay.com/oauth/api_scope/sell.listing.read https://api.ebay.com/oauth/api_scope/sell.offer.read https://api.ebay.com/oauth/api_scope/sell.order.read https://api.ebay.com/oauth/api_scope/sell.commitment.read" \
uv run --locked python scripts/validate_modern_parity.py
```

## Rollback strategy

- Existing installations keep `modern_api_enabled = False` by default and continue using Trading XML with zero forced reauthorization.
- If a user opts into modern APIs (`Prefer modern eBay APIs` in Options -> General) and eBay denies a GraphQL operation (`HTTP 403`), `ApiCapabilityCache` records the permanent denial for that account/environment/marketplace and automatically routes back to Trading XML when `api_scope` is present, with transition-tick event suppression preventing spurious notifications.
