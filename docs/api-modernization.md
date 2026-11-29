# eBay API modernization

Prefer modern eBay JSON APIs for new functionality. Modern replacements include both REST and GraphQL; do not assume every Trading call has a REST equivalent or that production access is generally available.

## Migration candidates

| Existing call | Candidate replacement |
| --- | --- |
| GetUser | Commerce Identity getUser (REST) or User API (GraphQL) |
| GetMyeBayBuying WatchList | Watchlist userWatchList (GraphQL) |
| GetMyeBayBuying BidList | Auction userBiddingActivity (GraphQL) |
| GetMyeBaySelling / GetSellerList | Listing sellerListingSearch (GraphQL) |
| GetItem | Browse getItem (REST) for buyer-side item information |

See the [official migration guide](https://developer.ebay.com/develop/guides/sell/modern-apis-migration-guide). Before removing an XML call, verify scopes, production approval, marketplace coverage, pagination, data parity, and durable account identity. In particular, never rebind an existing account using a mutable display username or assume REST and Trading identifiers are equivalent. Keep read-only behavior and compatibility until parity tests pass.

## Auction automation

The current integration is read-only. A future auction-assistant blueprint can use existing ending-soon events to notify users, show price and time remaining, and open an eBay listing for manual bidding. It should not make purchase or bid requests.

The [REST Offer API](https://developer.ebay.com/api-docs/buy/offer/static/overview.html) is limited release and requires production approval. The [Trading PlaceOffer policies](https://developer.ebay.com/devzone/xml/docs/Reference/ebay/PlaceOffer.html) explicitly prohibit scheduled/automatic bidding via that call. Do not implement a scheduled bidding service, scrape the website, or add bid-write OAuth scopes without explicit eBay authorization for the proposed use and separate review of the read-only contract. Sandbox experiments and any future write-capable feature must be isolated from the default integration and require explicit user confirmation for each financial commitment unless the applicable API terms expressly allow another model.

## Logging and diagnostics

Log operation names, status codes, exception classes, counts and bounded timing data. Do not emit raw remote error descriptions, exception text, OAuth credentials, listing IDs or response bodies. Prefer structured metadata for diagnostics and include synthetic secret/PII regression fixtures in CI.
