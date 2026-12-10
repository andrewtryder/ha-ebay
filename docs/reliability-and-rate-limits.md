# eBay Production Reliability, Rate Limits & Quota Handling

This document specifies the reliability architecture, rate-limiting semantics, retry policies, data-preservation rules, event suppression behavior, and Home Assistant lifecycle contracts implemented in [`andrewtryder/ha-ebay`](https://github.com/andrewtryder/ha-ebay) as part of **Milestone 11**.

---

## 1. Architectural Scope & Read-Only Invariant

`ha-ebay` is **strictly read-only**. The integration monitors eBay activity and exposes telemetry, sensors, buttons, calendars, and event entities into Home Assistant. It never executes write operations, places bids, creates/edits listings, sends messages, issues refunds, or mutates remote accounts.

In accordance with reliability and migration safety invariants:
- **Capability-gated modern routing**: Modern GraphQL (`https://graphqlapi.ebay.com/graphql`) and REST Identity (`https://apiz.ebay.com/commerce/identity/v1/user/`) are used when scopes, marketplace support, and entitlements are satisfied, with explicit fallback to Trading XML only on permanent `HTTP 403` / `FORBIDDEN` denials when `api_scope` is present.
- **No managed token brokers**: Users configure and own their developer application keysets.
- **Fail-closed & last-good-data preservation**: Failures never masquerade as empty collections or zero counts.

---

## 2. Endpoint Families & Quota Models

eBay does not operate a single global 5,000-call quota pool. Limits vary significantly by endpoint family and keyset tier:

| Endpoint Family | Underlying Protocol | Official Baseline Quota | Observed Error Behavior | Throttling & Retry Behavior |
|---|---|---|---|---|
| **Trading API** | SOAP / XML (`/ws/api.dll`) | Keyset-level daily call limit (historically 5,000/day for default keysets, expandable upon application review). | HTTP 429, or HTTP 200 with XML `Ack=Failure` and `ErrorCode` 518 ("Call usage limit reached") or 17 ("Daily limit exceeded"). | **Uses shared tracker:** Recorded in `RateLimitTracker` under `EndpointFamily.TRADING`. Shared keyset cooldown applied; fast-fail if cooldown > 2.0s. Unified 3-attempt ceiling across 5xx retries and 401 token refresh. Permanent 403, 400, and 404 fail immediately with zero retries and zero refreshes. |
| **REST APIs** | JSON over HTTPS (`/sell/fulfillment`, `/sell/finances`, `/sell/analytics`, `/commerce/feedback`, etc.) | Resource-specific rate limits (often expressed per minute / hour per developer application or user token). Although individual eBay REST resources have varying quota semantics, a conservative REST-family cooldown is applied to protect against cascading 429s. | HTTP 429 with standard `Retry-After` header (delta-seconds or HTTP-date). | **Uses shared tracker:** Recorded in `RateLimitTracker` under `EndpointFamily.REST`. Respects server `Retry-After` (stored up to 24 hours); fast-fail if cooldown > 2.0s. Unified 3-attempt ceiling across 5xx retries and 401 token refresh. Permanent 403, 400, and 404 fail immediately with zero retries. |
| **GraphQL API** | JSON over HTTPS (`https://graphqlapi.ebay.com/graphql`) | Operation-level rate limits and query complexity ceilings enforced per GraphQL operation. | HTTP 429 with `Retry-After`, HTTP 403, or HTTP 200 JSON `errors` (`RATE_LIMITED`, `FORBIDDEN`, `UNAUTHENTICATED`, `QUERY_COMPLEXITY_EXCEEDED`, `SERVICE_UNAVAILABLE`). | **Operation-scoped shared tracker & capability cache:** Throttles recorded per `graphql:{env}:{operation}` in `RateLimitTracker`. Single forced token refresh on `401`/`UNAUTHENTICATED`; permanent `403`/`FORBIDDEN` cached in per-client `ApiCapabilityCache` (zero retries, zero re-probing); bounded retries (max 2) with 35s timeout budget for transient `5xx`/network errors; bounded concurrency (`<=4`), per-poll `sellerListings` cap (`<=25`), Browse enrichment cap (`<=20`), `UserBiddingActivity` page size `20`, and an aggregate modern request budget (`<=60` requests/refresh). |
| **OAuth Services** | Form POST (`/identity/v1/oauth2/token`) | Per-application token exchange and refresh rate limits. Independent token handling with 30s timeout. | HTTP 429 or `invalid_grant` / `invalid_request`. | **Does NOT use `BoundedRetryPolicy`:** Enforces explicit 30s socket timeout and double-checked locking under `_token_refresh_lock` to coordinate concurrent callers. Transient transport failures raise bounded exceptions; permanent invalid grant triggers native Home Assistant reauthorization. |

---

## 3. Polling Cadence & Request Volume

### Scheduled Polling

Coordinator polling cadence is user-configurable via `CONF_POLL_INTERVAL` (default: **30 minutes**). Per-section intervals allow finer scheduling where supported:
- **Full Refresh**: Traverses enabled sections (Buying, Selling, Analytics, Fulfillment, Seller Standards, Feedback, Messages, Account Privileges, Finances).
- **Page Traversal**: Trading XML sections traverse up to `MAX_PAGES` (default 20 pages, 100-200 entries/page). GraphQL sections enforce bounded page sizes (`UserBiddingActivity` max page size `20`, watchlist/seller listings bounded pagination), a cached per-poll detail cap (`_MAX_DETAIL_CALLS_PER_POLL = 25`), a per-refresh Browse enrichment cap (`_BROWSE_BUDGET_PER_REFRESH = 20`), and an aggregate modern request budget (`_MAX_MODERN_REQUESTS_PER_REFRESH = 60` GraphQL/Browse requests per refresh).
- **Normal vs. Expedited Auction Polling**: A standard 30-minute Trading XML Buying + Selling poll executes ~2-4 Trading calls; an equivalent GraphQL refresh stays bounded under 60 total modern requests (typically 4-8 GraphQL requests plus cached metadata). Expedited auction polling near ending-soon thresholds refreshes only the targeted section under the same per-refresh aggregate ceiling.
- **Manual Refresh Cooldown**: `MANUAL_REFRESH_COOLDOWN_SECONDS` prevents rapid manual triggers from amplifying API usage.

---

## 4. Canonical Bounded Retry & Rate-Limit Tracking

### Bounded Retry Policy (`BoundedRetryPolicy`)

Located in [`custom_components/ebay/clients/resilience.py`](../custom_components/ebay/clients/resilience.py) and enforced by the outer logical request methods `RestClientMixin._async_rest_get` and `TradingClientMixin.async_call_trading_api`:
- **Unified Attempt Ceiling**: Default max 2 retries (up to 3 total endpoint attempts), encompassing both transient 5xx/network retries and at most one 401 token-refresh replay. A 401 replay never restarts a fresh 3-attempt allowance.
- **Deterministic Backoff**: Exponential progression ($0.5 \times 2^{\text{attempt}}$: 0.5s, 1.0s, 2.0s, capped at 10.0s).
- **Transient Retry Eligibility**: Only transient HTTP 500, 502, 503, 504 and transient transport errors (`TimeoutError`, `ClientConnectorError`, `ServerDisconnectedError`, `ClientPayloadError`, `ClientOSError`) are retried.
- **No Immediate Retry on 429**: HTTP 429 rate limits are never retried in an immediate loop; they are recorded in `RateLimitTracker` and fail fast as partial failures to prevent quota exhaustion and request amplification.
- **Strict 401 vs 403 Separation**:
  - HTTP 401 raises `EbayAuthError` and permits at most one authorized token-refresh and replay sequence, provided total endpoint attempts remain within the 3-attempt ceiling and time budget.
  - HTTP 403 indicates permission or entitlement denial and **fails immediately** (as `EbayApiError(status=403)` on Trading or `EbayPartialFailure` on REST) with zero retries and zero token refreshes.
  - HTTP 400 and 404 fail immediately without retries or refreshes.
- **Bounded Request Timeout Budget**: All requests enforce an overall total timeout budget (`total_timeout = 35.0s`), capping per-attempt timeouts to remaining budget time.
- **Accurate Retry Counting**: The diagnostic counter `_last_retry_count` increments strictly when an additional network attempt is actually dispatched. If the timeout budget expires before a proposed backoff delay completes, or if the wait is cancelled, no phantom retry is counted.
- **Non-blocking Waits**: All delays use cancellation-aware asynchronous sleeping (`await policy.async_wait(delay)`).

### Shared-Keyset Rate-Limit Tracker Registry (`RateLimitTracker`)

Tracks observed provider throttling without assuming theoretical usage:
- **Thread/Async-Safe & In-Memory Lifecycle**: Cooldowns and cumulative sliding-window quota counters are stored strictly in memory using monotonic timestamps (`RateLimitTracker`). **They reset on Home Assistant restart** (or when the final config entry using a developer keyset unloads). To prevent restart-related overages, local budgets retain 20% headroom below published default caps, while eBay's server-side HTTP `429` / `RATE_LIMITED` responses remain the authoritative quota backstop.
- **Shared Keyset & Canonical GraphQL Cooldowns**: Managed in `hass.data[DOMAIN]["rate_limit_trackers"]`, keyed by safe hash `f"{environment}:{sha256(client_id)[:12]}"`. Multiple Home Assistant config entries sharing the same developer application keyset share cooldown state, preventing cascading 429s across accounts. GraphQL cooldown keys are normalized by canonical root operation (`graphql_cooldown_family`), so server-imposed HTTP `429` or `RATE_LIMITED` cooldowns on one query variant (for example `ActiveListingsTelemetry`) immediately place sibling variants sharing the same root operation (`ActiveListings`, `EndedListings`, `EndedListingsTelemetry` under `sellerListingSearch`) in cooldown on that environment and keyset.
- **Strict Keyset & Environment Isolation**: Production and Sandbox environments never share cooldowns. Different developer application keysets maintain distinct trackers. No OAuth tokens, credentials, or response data are ever shared across accounts.
- **Failure-Safe Reference Lifecycle**: Trackers track holding `entry_id` references. If setup fails after tracker acquisition (during coordinator first-refresh or platform forwarding), a `finally` block safely releases the acquired reference. Clean unload and entry removal safely remove entries and purge the tracker when the final entry using that keyset unloads.
- **Fast-Fail on Active Cooldown**: If an endpoint family has an active cooldown > 2.0s, outgoing requests fast-fail immediately with `EbayPartialFailure` (REST) or `EbayApiError` (Trading) without hitting the network, preventing request amplification. If cooldown $\le 2.0$s, the client waits the remaining time before proceeding.

### `Retry-After` Header Parsing & Dual-Horizon Semantics

The function `parse_retry_after()` supports both:
1. **Delta-seconds**: Integer or float values (e.g., `"30"` $\rightarrow$ 30.0s).
2. **RFC 7231 / RFC 9110 HTTP-dates**: Full date strings (e.g., `"Sun, 06 Nov 1994 08:49:37 GMT"` $\rightarrow$ computed offset against `time.time()`).
3. **Dual-Horizon Semantics**: Server cooldown storage is bounded up to 24 hours (`DEFAULT_MAX_COOLDOWN = 86400.0s`) to ensure long server-mandated cooldowns are remembered truthfully. The active polling wait budget is strictly separated: any cooldown > 2.0s fails fast as a partial failure without stalling Home Assistant polling. Negative values clamp to 0.0s; missing or unparseable headers fall back to a safe 60.0s default.

---

## 5. Preservation of Last-Good Data & Pagination Integrity

A critical requirement in Home Assistant is that temporary API outages, rate limits, or truncated pagination must **never** cause entities to drop to 0, disappear, or be erroneously pruned.

In `custom_components/ebay/section_fetch.py`:
1. **Truncated Pagination Merging**: If pagination truncates before reading all items (e.g. `watched_truncated` or `selling_truncated` is True), previously confirmed items missing from the partial pages are preserved (`retained = dict(base[collection]); retained.update(fetched)`). Collections are never replaced by a truncated subset, preventing false drops in counts.
2. **Success Stamping Separation**: When a section experiences truncated pagination or partial failure, only `section_last_attempt` is updated; `section_last_success` is **not** stamped until a complete, untruncated fetch succeeds.
3. **Genuine Empty Collections**: When a fetch completes with 0 items and is not truncated (`total_pages == 1`, `truncated == False`), counts cleanly update to 0, genuine empty states are reported, and entity lifecycles proceed normally.
4. **Sold / Unsold Classification**: If `async_fetch_sold_unsold_classification()` fails due to transient API errors, the prior `selling_classification` dictionary, `sold_items_count`, and `unsold_items_count` are retained from `previous`. `truncated_collections["sold_unsold"]` is flagged.
5. **Listing Views**: If `_fetch_seller_list_views()` fails, each item in `selling` retains its prior `views` count from `previous_selling`.
6. **Best Offers**: If `GetBestOffers` fails, each item in `selling` retains its prior `offers` count from `previous_selling`.
7. **Traffic Analytics**: If `async_fetch_analytics_views()` fails or partially returns, items in `selling` retain their prior `analytics_views_30d` metrics.
8. **Seller-Ops Collections**: Orders, payment disputes, seller standards, feedback, and messages retain prior payload dictionaries upon partial failure.

---

## 6. Event Suppression & Churn Prevention

The domain event detection layer in [`custom_components/ebay/events.py`](../custom_components/ebay/events.py) evaluates payload diffs between consecutive polls:

- **Incomplete / Partial Refresh Detection**: If a section experienced truncation (`_collection_truncated`) or reported partial failures (e.g., `selling`, `selling_truncated`, `buying`, `buying_truncated`, `sold_unsold_classification`), the suppression flag `suppress_incomplete` is set to `True`.
- **Suppressed Transitions**:
  - `selling`: Suppresses `item_disappeared_unknown`, `item_sold`, and `item_ended_unsold` when selling listings or classification are incomplete.
  - `watching`: Suppresses `watched_item_disappeared_unknown`, `watched_item_added`, and false price-drop alerts when buying or watchlists are incomplete.
  - `bidding`: Suppresses false outbid, lost, or won events when bidding lists are incomplete.
- **Genuine Transitions**: Legitimate completed refreshes continue to detect price changes, bid increments, new offers, messages, and order updates.

---

## 7. OAuth2 Concurrency & Lifecycle Protection

- **Request Timeout**: All OAuth token requests via `EbayOAuth2Implementation._token_request()` specify an explicit 30s `aiohttp.ClientTimeout(total=30)` to prevent indefinite socket hangs.
- **Concurrency Locking**: `RestClientMixin.async_refresh_access_token()` uses double-checked locking under `_token_refresh_lock` to ensure multiple concurrent callers share a single refresh request.
- **Safe Persistence**: Routine token refreshes update `entry.data["token"]` via `hass.config_entries.async_update_entry()`. `_loaded_config_snapshot()` excludes the entire OAuth token dictionary, preventing integration reloads during automatic token renewal.
- **Clean Unload (`async_shutdown`)**: On integration unload, `coordinator.async_shutdown()`:
  1. Cancels active ending-soon event timers.
  2. Clears registered timer listeners and event callbacks.
  3. Cancels any in-flight background save tasks (`_ending_soon_fired_save_task`).
  4. Calls `super().async_shutdown()` to cancel Home Assistant coordinator refresh intervals.

---

## 8. Diagnostics Privacy & Observability

Diagnostic data exported via `async_get_config_entry_diagnostics()` includes non-sensitive operational telemetry:
- `rate_limiting`:
  - `throttled`: Boolean indicating if REST or Trading cooldowns are active.
  - `rest_cooldown_remaining_seconds`: Remaining REST cooldown in seconds.
  - `trading_cooldown_remaining_seconds`: Remaining Trading API cooldown in seconds.
  - `last_retry_count`: Number of additional endpoint attempts dispatched during the most recent tracked logical request or polling cycle.
- **Strict Privacy**:
  - No access tokens, refresh tokens, client secrets, authorization codes, or user passwords are ever included.
  - Sensitive identifiers (`account_id`, `client_id`, `runame`) are redacted.
  - upstream URLs with sensitive parameters are scrubbed.

---

## 9. Individual Application Request-Budget & Quota Analysis

Because `ha-ebay` preserves a strict **bring-your-own-credentials** architecture, each user's eBay Developer application keyset has its own isolated quotas. Multiple Home Assistant accounts configured under the same user-owned App ID share that keyset's `RateLimitTracker` cooldown state (`f"{environment}:{sha256(client_id)[:12]}"`), never a maintainer-operated or cross-user quota pool.

### Official eBay Default Baseline Limits

Per eBay Developers Program documentation (check live usage per keyset via eBay's Developer Analytics `getRateLimits` / `getUserRateLimits` or App Insights `applicationApiRateLimits`):

| API / Endpoint Family | Official Default Baseline Limit | Notes |
|---|---|---|
| **GraphQL Operations** (`sellerListingSearch` [covering `ActiveListings`, `ActiveListingsTelemetry`, `EndedListings`, `EndedListingsTelemetry`], `sellerListings` [`ListingDetails`], `userWatchList`, `userBiddingActivity`, `sellerNegotiationHistory`, `sellerOrders`, `sellerItemCommitments`, `user` [`CurrentUser`]) | Typically **5,000 calls/day per canonical GraphQL root operation** (~10%/hour distribution cap on many operations) | GraphQL does **not** eliminate rate limiting; limits are enforced per underlying root operation (not per client-chosen query alias) and may arrive as HTTP `429` or HTTP `200` with `RATE_LIMITED` / `QUERY_COMPLEXITY_EXCEEDED`. |
| **REST Browse (`getItem`)** | **5,000 calls/day** (default keyset) | Requires `api_scope`. Bounded in `ha-ebay` by `_BROWSE_BUDGET_PER_REFRESH = 20` and a 300s metadata cache. |
| **REST Sell Analytics (`traffic_report`)** | **100 calls/day** (tightest default limit) | Scheduled every 6 hours (`SECTION_ANALYTICS_INTERVAL_MINUTES = 360`, 4 polls/day), batched at `ANALYTICS_BATCH_SIZE = 100` listings/call. |
| **REST Sell Analytics (`seller_standards_profile` / `customer_service_metric`)** | **100/day** (`seller_standards_profile`), **400/day** (`customer_service_metric`) | Scheduled daily (`1440` min = 1 poll/day). |
| **REST Sell Fulfillment (`order` / `payment_dispute_summary`)** | **100,000 calls/day** | High headroom for polling and pagination. |
| **REST Sell Account (`privilege`)** | **25,000 calls/day** | Scheduled every 6 hours (4 polls/day). |
| **REST Sell Finances** | **15,000 calls/day** | Scheduled hourly (24 polls/day). |
| **REST Commerce (`identity`, `feedback`, `message`)** | **5,000 calls/day** | `identity` is cached per client; `feedback` runs hourly; `message` runs at `2 * poll_interval`. |
| **Legacy Trading XML (`/ws/api.dll`)** | **5,000 calls/day** (keyset-level) | Used only in `legacy` / `dual` compatibility mode; zero calls in `modern_only` mode. |

### Worst-Case Daily & Hourly Request Consumption (Per Account & Multi-Account)

Let $P$ be scheduled polls/day (`48` at default `30 min`, `288` at minimum `5 min`). Auction ending-soon notifications are driven by local Home Assistant UTC timers (`async_track_point_in_utc_time`), **not** an expedited sub-minute polling loop; manual refreshes are throttled by `MANUAL_REFRESH_COOLDOWN_SECONDS = 60` (at most `1` burst/min). Transient `5xx` retries are capped at `3` attempts (`max_retries = 2`), while `429` and `403` perform **0** retries. GraphQL + Browse calls share an aggregate per-refresh ceiling of `_MAX_MODERN_REQUESTS_PER_REFRESH = 60`, AND `RateLimitTracker` enforces **cumulative sliding-window hourly and daily canonical-operation budgets** (`DEFAULT_OPERATION_BUDGETS`, mapped via `GRAPHQL_OPERATION_BUDGET_BUCKETS`) shared across all Home Assistant accounts configured under the same user-owned `client_id` keyset (including retries and manual refreshes):

| Operation / Section | Cadence | Enforced Local Ceiling (Shared Keyset) | Worst-Case Uncapped Theoretical (5m) | Enforced Max / Day (All Intervals, Incl. Retries & Multi-Account) | Official Baseline Reference |
|---|---|---|---|---|---|
| `sellerListingSearch` (`ActiveListingsTelemetry`, `ActiveListings`, `EndedListingsTelemetry`, `EndedListings` combined) | Active every poll; Ended every 6h or listing end | `400/hr`, `4,000/day` **shared** | 5,840+ (20 pages x 288 + ended) | **<=4,000/day** (`<=400/hr`) combined | 5,000/day (~10%/hr) |
| `sellerListings` (`ListingDetails`) | Only on missing inline projection | `400/hr`, `4,000/day` (+ 25/poll, 300s cache) | 7,200 (25 x 288) | **<=4,000/day** (`<=400/hr`) | 5,000/day (~10%/hr) |
| `sellerOrders` (`SellerOrders`), `sellerItemCommitments` (`SellerCommitments`) | Every 6h (`4/day`) or listing end | `400/hr`, `4,000/day` each | ~80 each (+ triggers) | **<=4,000/day** (`<=400/hr`) each | 5,000/day (~10%/hr) |
| `sellerNegotiationHistory` (`SellerNegotiationHistory`) | Every poll | `400/hr`, `4,000/day` | 5,760 (20 pages x 288) | **<=4,000/day** (`<=400/hr`) | 5,000/day (~10%/hr) |
| `userWatchList` (`UserWatchList`) | Every poll | `400/hr`, `4,000/day` | 5,760 (20 pages x 288) | **<=4,000/day** (`<=400/hr`) | 5,000/day (~10%/hr) |
| `userBiddingActivity` (`UserBiddingActivity`) | Every poll | `400/hr`, `4,000/day` | 5,760 (20 pages x 288) | **<=4,000/day** (`<=400/hr`) | 5,000/day (~10%/hr) |
| `user` (`CurrentUser` GraphQL) | Onboarding / reauth only | `400/hr`, `4,000/day` | 0 steady-state | **<=4,000/day** (`<=400/hr`) | 5,000/day |
| REST Browse `getItem` | Every poll (buyer items, uncached) | `400/hr`, `4,000/day` (+ 20/refresh, 300s cache) | 5,760 (20 x 288) | **<=4,000/day** (`<=400/hr`) | 5,000/day |
| REST Identity `getUser` | First feedback lookup + auth | `400/hr`, `4,000/day` (cached) | ~1 | **<=4,000/day** (`<=400/hr`) | 5,000/day |
| REST Analytics `traffic_report` | Every 6h (`4/day`) | `20/hr`, `80/day` | 4–20 (+ manual bursts) | **<=80/day** (`<=20/hr`) | 100/day |
| REST Seller Standards (`profile` / `metric`) | Daily (`1/day`) | `profile`: `20/hr`, `80/day`; `metric`: `60/hr`, `320/day` | 3 | **<=80/day** (`profile`), **<=320/day** (`metric`) | 100/day (`profile`), 400/day (`metric`) |
| REST Fulfillment (`order` + `disputes`) | Every poll | `8,000/hr`, `80,000/day` | 7,200 | **<=80,000/day** (`<=8,000/hr`) | 100,000/day |
| REST Feedback | Hourly (`24/day`) | `400/hr`, `4,000/day` | 144 | **<=4,000/day** (`<=400/hr`) | 5,000/day |
| REST Messages | `2 * poll_interval` | `400/hr`, `4,000/day` | 720 | **<=4,000/day** (`<=400/hr`) | 5,000/day |
| REST Account `privilege` | Every 6h (`4/day`) | `2,000/hr`, `20,000/day` | 4 | **<=20,000/day** (`<=2,000/hr`) | 25,000/day |
| REST Finances | Hourly (`24/day`) | `1,200/hr`, `12,000/day` | 240 | **<=12,000/day** (`<=1,200/hr`) | 15,000/day |
| Legacy Trading XML (`/ws/api.dll`) | `legacy` / `dual` only | `400/hr`, `4,000/day` (keyset-wide) | 5,760+ (20 pages x 288) | **<=4,000/day** (`<=400/hr`) | 5,000/day |

### Key Takeaways & Multi-Account Recommendations

1. **Multi-Account Scaling**: Because `RateLimitTracker` is keyed per `(environment, sha256(client_id)[:12])` in `hass.data[DOMAIN]["rate_limit_trackers"]`, multiple Home Assistant accounts sharing one user-owned developer keyset share cumulative hourly and daily budgets automatically while preserving strict bring-your-own-developer-key isolation across distinct keysets. At the default `30 min` poll interval, a typical account uses ~48 calls/day per core operation — leaving comfortable headroom for `5+` accounts on a single keyset.
2. **Tightest Quota — Sell Analytics (`traffic_report`, 100/day)**: Because `traffic_report` runs every 6 hours (`4/day`) at 100 items/batch and is locally capped at `80/day` (`20/hr`), `1` account with `<=2,000` active listings or multiple accounts sharing one keyset will fail fast locally as a partial failure rather than burning through eBay's 100/day quota.
3. **Aggressive `5 min` Polling (`288/day`)**: Even at `5 min` polling with 20-page pagination, uncached Browse enrichment, or `ListingDetails` fallbacks, the per-operation sliding-window ceilings (`400/hr`, `4,000/day`) prevent exhausting default 5,000/day quotas (including retries and manual refreshes). Use `>=15–30 min` when monitoring multiple accounts or large lists on a default keyset so pagination does not hit local hourly/daily caps.
4. **Transitional Dual Fallback Cost**: In `dual` mode, a permanent `HTTP 403` / `FORBIDDEN` entitlement denial is cached in `ApiCapabilityCache` per `(environment, site_id, operation)` — so an unentitled GraphQL operation is probed **at most once** per client lifecycle/restart rather than every poll.

---

## 10. Operational Limitations & Live Provider Verification

1. **Dynamic / Tiered Rate Limits**: eBay does not publish static rate-limit thresholds for every REST or GraphQL resource across all developer tiers. The integration relies on observed HTTP `429` headers, GraphQL `RATE_LIMITED` errors, Trading XML error codes, and bounded local request ceilings (`_MAX_MODERN_REQUESTS_PER_REFRESH = 60`, `_BROWSE_BUDGET_PER_REFRESH = 20`, `_MAX_DETAIL_CALLS_PER_POLL = 25`).
2. **In-Memory Counter Reset on Restart**: `RateLimitTracker` sliding-window budgets and cooldown timestamps are stored in memory only and reset when Home Assistant restarts (or when all config entries for a keyset unload). The 20% headroom in `DEFAULT_OPERATION_BUDGETS` plus server-side `429` / `RATE_LIMITED` enforcement protects keysets across restarts.
3. **GraphQL Alias Audit**: All 11 allowlisted `ListingQuery` operations in `custom_components/ebay/clients/graphql.py` were audited against their root GraphQL fields: `ActiveListings`, `ActiveListingsTelemetry`, `EndedListings`, and `EndedListingsTelemetry` all query `sellerListingSearch` and therefore share both the single canonical `graphql:sellerListingSearch` cumulative budget and canonical `graphql:<env>:sellerListingSearch` server cooldowns; the remaining 7 queries (`ListingDetails` -> `sellerListings`, `UserWatchList` -> `userWatchList`, `UserBiddingActivity` -> `userBiddingActivity`, `SellerNegotiationHistory` -> `sellerNegotiationHistory`, `SellerOrders` -> `sellerOrders`, `SellerCommitments` -> `sellerItemCommitments`, `CurrentUser` -> `user`) map 1:1 to distinct root operations.
4. **Mocked Offline Validation**: All CI and regression tests run in 100% mocked offline environments without live eBay credentials or network calls (live production parity/probes are run separately via `scripts/validate_modern_parity.py`).
