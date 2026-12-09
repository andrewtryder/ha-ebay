# eBay API modernization

`ha-ebay` prefers modern eBay JSON (GraphQL and REST) APIs wherever documented contracts, OAuth scopes, and application entitlements are satisfied. Explicit `modern_only` mode enforces a strict zero-XML runtime policy (even when `api_scope` is retained solely for REST Browse buyer enrichment), while `dual` mode preserves Trading XML strictly as a capability-gated compatibility fallback until live production retirement gates pass.

## Verified operation mapping

| Legacy XML call | Modern replacement | Protocol | Verified read-only scope(s) |
| --- | --- | --- | --- |
| `GetUser` | Commerce Identity `getUser` / GraphQL `user` | REST / GraphQL | `commerce.identity.readonly` |
| `GetMyeBayBuying` (`WatchList`) | Watchlist `userWatchList` (+ optional Browse `getItem`) | GraphQL (+ REST) | `buy.watchlist.read` (+ `api_scope` for Browse) |
| `GetMyeBayBuying` (`BidList`) | Auction `userBiddingActivity` (+ optional Browse `getItem`) | GraphQL (+ REST) | `buy.auction.read` (+ `api_scope` for Browse) |
| `GetMyeBaySelling` (`ActiveList`) | Listing `sellerListingSearch.activeListings` + `sellerListings` | GraphQL | `sell.listing.read` |
| `GetMyeBaySelling` (`SoldList` / `UnsoldList`) | `sellerListingSearch.endedListings` + `orders.sellerOrders` / Fulfillment + `itemCommitments` | GraphQL / REST | `sell.listing.read`, `sell.order.read` / `sell.fulfillment.readonly`, `sell.commitment.read` |
| `GetBestOffers` | Offer `sellerNegotiationHistory` | GraphQL | `sell.offer.read` |
| `GetSellerList` (lifetime views) | No lifetime GraphQL equivalent; 30-day rolling views via `traffic_report` (`analytics_views_30d`) | REST Analytics | `sell.analytics.readonly` |

See [`docs/modern-api-migration.md`](modern-api-migration.md) for the full retirement ledger, schema gap analysis, and live parity validation instructions, and eBay's [official migration guide](https://developer.ebay.com/develop/guides/sell/modern-apis-migration-guide).

## Read-only contract & auction automation

The integration is strictly read-only. Ending-soon events and [automation blueprints](blueprints.md) can notify users, show price and time remaining, and open an eBay listing URL for manual review, without ever placing bids or submitting financial commitments. GraphQL mutations (`addToWatchList`, `acceptOffer`, `counterOffer`, `declineOffer`, etc.) and write scopes are prohibited.

## Logging and diagnostics

Log operation names, HTTP status codes, safe symbolic error codes, exception classes, counts, and bounded timing data. Never emit raw remote error descriptions, exception text, OAuth credentials, PII, listing IDs, or response bodies.
