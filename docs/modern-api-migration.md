# Modern API migration

Target: retire Trading XML only after modern reads have equivalent coverage and production access. The new GraphQL listing adapter uses the fixed query types published by [eBay's official listing management SDK](https://github.com/eBay/listing-management-dotnet-sdk/tree/534ff7cff13c303cf8b13e66073b9e97b55771f5/EBay.ListingManagement/graphql/operations) and the [GraphQL transport guide](https://developer.ebay.com/develop/guides/sell/using-ebay-graphql-apis).

## Implemented in this branch

- GraphQL active and ended seller-listing ID discovery, with bounded pagination, truncation reporting, and separate operation cooldowns.
- Narrow seller listing detail query with explicit ID validation. These reads are callable by integration tests/developers but are not yet enabled in the coordinator. Listing creation fields are not proof of selling telemetry parity.
- REST Identity API lookup of the authenticated username for feedback, only when the account already has `commerce.identity.readonly`. The existing XML lookup remains for grants without that scope. Do not retain other Identity fields or treat the username as a durable identity. Existing account-binding verification is unchanged.
- No additional OAuth grants are requested, no write operations are introduced, and no new live requests are made for existing grants without the identity scope.

## Retirement gates

| Trading call | Target | Required before switching |
|---|---|---|
| GetMyeBayBuying | `userWatchList`, `userBiddingActivity` | Exact schema, required scopes, stable listing IDs, price/currency, bid status, end times, pagination and marketplace coverage |
| GetBestOffers | `sellerNegotiationHistory` | Exact schema, offer status semantics, pagination and per-listing count parity |
| GetMyeBaySelling | `sellerListingSearch`, `sellerListings`, Order API | Active and ended listing classification, quantity sold, price, watchers, bids, end time and sale-event parity |
| GetSellerList | Listing API / REST Analytics | Confirm lifetime views vs 30-day views are equivalent or explicitly migrate metric semantics |
| GetUser | REST Identity / GraphQL User | Establish durable ID continuity with the existing EIASToken for the same authenticated account |

Use eBay's authenticated GraphQL Explorer or official MCP schema discovery for the exact Watch List, Auction and Offer operation contracts. Do not guess fields or infer sold/unsold from absence in active listings. Compare read-only snapshots privately in an authorized sandbox or test account, with all tokens and raw account data excluded from logs and CI artifacts. Preserve stable entity IDs and prevent spurious sale/outbid/ending events during cutover. Mocked CI verifies client behavior, not production access or schema/semantic parity. See [migration guide](https://developer.ebay.com/develop/guides/sell/modern-apis-migration-guide).
