# Architecture: APIs, providers, and reliability

This document details the architectural design, API transport layer, capability-gated provider selection, and runtime guarantees of the `ha-ebay` integration.

---

## 1. High-Level System Architecture

`ha-ebay` uses a **capability-gated hybrid API architecture** combining modern eBay GraphQL and REST APIs with an isolated Trading XML compatibility layer:

```
                                  +---------------------------------------+
                                  |         Home Assistant Core           |
                                  |  (Config Entries, Entity Registry,    |
                                  |   State Machine, Event Bus, Repairs)  |
                                  +-------------------+-------------------+
                                                      |
                                                      v
                                  +---------------------------------------+
                                  |       EbayDataUpdateCoordinator       |
                                  |   (Section-based Polling Scheduler,   |
                                  |    Rate-Limit Backoff, Cutover Safe)  |
                                  +-------------------+-------------------+
                                                      |
                                                      v
                                  +---------------------------------------+
                                  |             EbayApiClient             |
                                  |  (Token Refresh Lock, CapabilityCache)|
                                  +---+---------------+---------------+---+
                                      |               |               |
                 +--------------------+               |               +--------------------+
                 v                                    v                                    v
  +-----------------------------+      +-----------------------------+      +-----------------------------+
  |     GraphQLClientMixin      |      |       RestClientMixin       |      |     TradingClientMixin      |
  | (graphqlapi.ebay.com/graphql|      |      (eBay REST APIs)       |      |  (Legacy Compatibility XML) |
  +--------------+--------------+      +--------------+--------------+      +--------------+--------------+
                 |                                    |                                    |
                 v                                    v                                    v
  +-----------------------------+      +-----------------------------+      +-----------------------------+
  | Modern Read Queries:        |      | Domain REST Endpoints:      |      | Fallback When Modern Unauth:|
  | - userWatchList             |      | - Commerce Identity getUser |      | - GetMyeBayBuying           |
  | - userBiddingActivity       |      | - Buy Browse getItem (opt.) |      | - GetMyeBaySelling          |
  | - sellerListingSearch       |      | - Sell Fulfillment (Orders) |      | - GetSellerList (Views)     |
  | - sellerListings            |      | - Sell Analytics (Traffic)  |      | - GetBestOffers             |
  | - sellerNegotiationHistory  |      | - Sell Finances / Account   |      | - GetUser (No IdentityScope)|
  | - orders / itemCommitments  |      | - Commerce Feedback/Messages|      |                             |
  | - user (CurrentUser)        |      |                             |      |                             |
  +-----------------------------+      +-----------------------------+      +-----------------------------+
```

---

## 2. Provider Routing & Compatibility Layer

`SectionFetchMixin` selects the provider for each seller/identity operation independently using `ApiCapabilityCache`, while `ScopeAwareBuyerDataProvider` (`clients/buyer_provider.py`) isolates buyer watchlist/bidding (`GetMyeBayBuying` vs. optional GraphQL `userWatchList` / `userBiddingActivity`). In v2.0.0, **API modernization is intentionally distinct from complete Trading XML retirement**:

1. **Modern GraphQL + REST (Preferred for authorized & verified seller/identity operations)**:
   - Controlled explicitly by `auth_mode` (`dual` [Recommended], `legacy`, `modern_only`), `modern_api_enabled`, granular `modern_capabilities` (seller-only by default; restricted buyer GraphQL capabilities are optional and off by default), and `ApiCapabilityCache`.
   - Requires the exact read-only OAuth scope for the operation, a supported eBay marketplace (`X-EBAY-C-MARKETPLACE-ID`), and no prior permanent `HTTP 403` / `FORBIDDEN` denial recorded for that account.
   - Buyer GraphQL (`userWatchList`, `userBiddingActivity`) is activated independently **only** when the token response explicitly grants `buy.watchlist.read` / `buy.auction.read` (no eBay Application Growth Check is required for ordinary use).
   - `modern_only` mode enforces **zero Trading XML calls** and requires explicit user confirmation before disabling existing buying functionality or seller XML telemetry; grants missing `CORE_SCOPE` (`COMPLETE_MODERN`, `PARTIAL_MODERN`, `NO_APPLICABLE_AUTH`) also execute zero Trading XML calls.
2. **Trading XML Compatibility Layer (`TradingClientMixin` & `TradingXmlBuyerProvider`)**:
   - Retained for existing v1.3.0 installations in `legacy` mode, for buyer watchlist/bidding (`GetMyeBayBuying`) via `TradingXmlBuyerProvider` for users without restricted buyer GraphQL permissions, for operations where an application receives `HTTP 403` entitlement denial from eBay's GraphQL gateway, and for unresolved seller telemetry (`GetSellerList.HitCount` lifetime view counts, which are not exposed in `eBay_Graph.graphqls`) until explicit retirement decisions are made.
   - Non-permission errors (`HTTP 401`, malformed payloads, transient `5xx` or timeouts) never trigger silent XML fallback.

---

## 3. Modern GraphQL & REST Surfaces

### GraphQL (`https://graphqlapi.ebay.com/graphql`)

All GraphQL queries are fixed, allowlisted, read-only documents verified against `eBay_Graph.graphqls`:

| Domain | Operation Name | Required Read-Only Scope | Capabilities & Notes |
|---|---|---|---|
| **Watchlist** | `UserWatchList` (`userWatchList`) | `buy.watchlist.read` | Paginated default watchlist, `watchListCount` completeness check, optional Browse enrichment. |
| **Bidding** | `UserBiddingActivity` (`userBiddingActivity`) | `buy.auction.read` | Active auctions with `maxBid` and authoritative `BidStatus` (`WINNING` / `OUTBID`). |
| **Selling** | `ActiveListingsTelemetry` (`sellerListingSearch`) | `sell.listing.read` | Inline `ListingV2` projection with bounded/cached `ListingDetails` (`sellerListings`) fallback. |
| **Ended / Sold** | `EndedListingsTelemetry`, `SellerOrders`, `SellerCommitments` | `sell.listing.read`, `sell.order.read`, `sell.commitment.read` | Distinguishes paid orders, unpaid commitments, cancellations, and unsold endings. |
| **Best Offers** | `SellerNegotiationHistory` (`sellerNegotiationHistory`) | `sell.offer.read` | Active buyer-initiated negotiations (`ACTIONABLE`, `PENDING`/`COUNTERED`, deduplicated). |
| **Identity** | `CurrentUser` (`user`) | `commerce.identity.readonly` | Immutable `userId` and current `username`. |

### Dedicated REST APIs (`RestApisClientMixin`)

| Domain | API Family | Endpoint | Capabilities |
|---|---|---|---|
| **Account Identity** | Commerce Identity v1 | `GET /commerce/identity/v1/user/` | Immutable `userId` and current `username` (no PII retained). |
| **Item Enrichment** | Buy Browse v1 | `GET /buy/browse/v1/item/{item_id}` | Optional bounded title/image/URL enrichment for GraphQL buyer items. |
| **Orders & Shipping** | Sell Fulfillment v1 | `GET /sell/fulfillment/v1/order` | Real-time order status, tracking numbers, line items, buyer checkout status. |
| **Traffic & Analytics** | Sell Analytics v1 | `GET /sell/analytics/v1/traffic_report` | 30-day rolling views (`LISTING_VIEWS_TOTAL`), impressions, click-through rates. |
| **Finances & Payouts** | Sell Finances v1 | `GET /sell/finances/v1/transaction` | Available balance, pending payouts, transaction fees. |
| **Seller Standards** | Sell Analytics v1 | `GET /sell/analytics/v1/customer_service_metric` | Defect rates, late shipment rates, seller level standing. |
| **Account Privileges** | Sell Account v1 | `GET /sell/account/v1/privilege` | Selling limits, gross merchandise volume caps. |
| **Feedback** | Commerce Feedback v1 | `GET /commerce/feedback/v1/summary` | Positive, neutral, and negative feedback percentages and counts. |
| **Messages** | Commerce Message v1 | `GET /commerce/message/v1/conversation` | Unread member conversations and buyer question counts. |

---

## 4. Section-Based Polling & Rate-Limit Management

Polling is split into independent **sections**:

- **Core Buying** (`watched`, `bidding`): Evaluated every poll interval (default: 30 minutes).
- **Core Selling** (`active_selling`, `sold`, `unsold`, `active_offers`): Polled periodically; sold/unsold refreshes every 6 hours or when an active item leaves the active set.
- **Seller Operations** (`orders`, `finances`, `analytics`, `standards`, `feedback`, `messages`, `account_privileges`): Polled on staggered intervals when enabled and scoped.

---

## 5. Token Lifecycle & Error Recovery Semantics

1. **HTTP 401 / GraphQL `UNAUTHENTICATED` Recovery**:
   - Invokes `async_refresh_access_token(failed_token=...)` under `_token_refresh_lock` so concurrent callers deduplicate refreshes.
   - Exactly **one** forced refresh sequence and replay is permitted per logical request within a 35-second total deadline.
2. **HTTP 403 / GraphQL `FORBIDDEN` Permanent Behavior**:
   - Indicates missing scope or application entitlement denial.
   - **Never** retries and **never** refreshes tokens; GraphQL denials are recorded in per-client `ApiCapabilityCache` to prevent re-probing.
3. **HTTP 429 / GraphQL `RATE_LIMITED`**:
   - Recorded in `RateLimitTracker` (operation-scoped for GraphQL; family-scoped for REST and Trading) and honors `Retry-After`.
4. **Transient Network Errors (`5xx`, timeouts)**:
   - Retried up to 2 times with bounded exponential backoff.

---

## 6. Strict Read-Only Safety Guarantee

The integration monitors an account. It does not place bids, snipe auctions, purchase items, edit watchlists, revise or end listings, accept or decline offers, send messages, leave feedback, ship orders, or contest payment disputes.

- **GraphQL.** Every polling document is an allowlisted `query` in `ListingQuery`. The client rejects any other operation before it is sent. GraphQL uses HTTP POST as its transport; the document is never a mutation. Account identity uses the same kind of `query CurrentUser` document.
- **REST resources.** Seller, identity, analytics, fulfillment, feedback, message, and Browse calls use HTTP GET. OAuth token exchange and refresh remain POST requests to the token endpoint. No REST resource call uses PUT, PATCH, or DELETE.
- **Trading XML.** `async_call_trading_api` sends only `GetMyeBayBuying`, `GetMyeBaySelling`, `GetSellerList`, `GetBestOffers`, and `GetUser`. Any other call name, including `GetOrders`, `PlaceOffer`, `AddItem`, and `ReviseItem`, is rejected before a request is sent. Authenticated account checks use the same `GetUser` operation.
- **Granted scopes are broader than implemented operations.** `https://api.ebay.com/oauth/api_scope` (`api_scope`) is eBay's base scope. Legacy Trading reads need it, and REST Browse `getItem` needs it when buyer enrichment is enabled. eBay can describe that scope more broadly than the five Trading reads and the Browse GET this integration performs. Optional seller scopes `sell.payment.dispute`, `commerce.feedback`, `commerce.message`, and `sell.finances` are the scopes requested for those features; the integration only GETs those resources. It does not request `commerce.feedback.readonly`. Buyer scopes `buy.watchlist.read` and `buy.auction.read` stay optional and are not requested unless the user turns those capabilities on.
- **Keysets.** Each installation uses that user's eBay Developer Program application. The integration does not share a keyset or broker tokens.
