# Modern API Authorized Live Verification Runbook

This runbook documents how maintainers safely obtain read-only eBay OAuth grants, run [`scripts/validate_modern_parity.py`](../scripts/validate_modern_parity.py) against Sandbox or Production accounts, interpret sanitized parity outputs, and evaluate the retirement gate for each legacy Trading XML operation.

> [!CAUTION]
> Never paste OAuth access tokens, refresh tokens, client IDs, client secrets, RuNames, account IDs, usernames, listing IDs, or raw API payloads into chat, issues, committed files, or pull request descriptions.

---

## 1. Schema & Migration Reference Baseline

All GraphQL query documents, field selections, union branches, enums, pagination limits, and OAuth scope expectations in PR #140 were independently verified against authoritative upstream sources:

- **eBay GraphQL SDL Schema**: `eBay/listing-management-dotnet-sdk` `specs/eBay_Graph.graphqls` at commit [`534ff7cff13c303cf8b13e66073b9e97b55771f5`](https://github.com/eBay/listing-management-dotnet-sdk/blob/534ff7cff13c303cf8b13e66073b9e97b55771f5/specs/eBay_Graph.graphqls) (SDK `0.7.0`, upstream `api-sdk-definitions` `4a9f9fa0b94882736b6cfd94ab282779b7754114`).
- **Official Migration Guide & Skills**: `eBay/public-api-migration-skills` at commit [`9fefe4143764b36f0abebbf99e0b42ad316b465d`](https://github.com/eBay/public-api-migration-skills/tree/9fefe4143764b36f0abebbf99e0b42ad316b465d).

---

## 2. Confirming eBay Developer Permissions & OAuth Scopes

Before testing live parity on an eBay keyset:

1. Sign in to the [eBay Developer Portal](https://developer.ebay.com/my/keys) and open the target **Sandbox** or **Production** keyset.
2. Click **User Tokens** -> **Get OAuth Application Token / User Scopes** and inspect which scopes are enabled for your keyset:
   - **Legacy Trading XML baseline**: `https://api.ebay.com/oauth/api_scope`
   - **Account identity (REST & GraphQL)**: `https://api.ebay.com/oauth/api_scope/commerce.identity.readonly`
   - **Buyer GraphQL**:
     - `https://api.ebay.com/oauth/api_scope/buy.watchlist.read`
     - `https://api.ebay.com/oauth/api_scope/buy.auction.read`
   - **Seller GraphQL**:
     - `https://api.ebay.com/oauth/api_scope/sell.listing.read`
     - `https://api.ebay.com/oauth/api_scope/sell.offer.read`
     - `https://api.ebay.com/oauth/api_scope/sell.order.read`
     - `https://api.ebay.com/oauth/api_scope/sell.commitment.read`
   - **Supporting REST read scopes**:
     - `https://api.ebay.com/oauth/api_scope/sell.fulfillment.readonly`
     - `https://api.ebay.com/oauth/api_scope/sell.analytics.readonly`
3. Note: GraphQL Buying (`userWatchList`, `userBiddingActivity`) and Selling (`sellerListingSearch`, `sellerListings`, `orders`, `itemCommitments`, `sellerNegotiationHistory`) scopes may require eBay developer program entitlement / beta enablement on specific keysets. If eBay grants the scope on OAuth consent or rejects the runtime call with HTTP 403 / `FORBIDDEN`, the parity script records `EXTERNALLY_BLOCKED` without treating empty data as a pass.

---

## 3. Obtaining User Grants Securely

Use an eBay OAuth Authorization Code consent flow in your own browser or eBay Developer Portal's User Token tool with an OAuth-enabled RuName (never commit credentials to `.env` files inside the repository):

1. Export credentials in your current interactive shell only (or load from your password manager via subshell):
   ```bash
   set +o history  # Optional in zsh/bash to avoid writing tokens to shell history
   export EBAY_ENVIRONMENT=sandbox   # or production
   export EBAY_SITE_ID=0             # EBAY_US=0, EBAY_UK=3, EBAY_DE=77, etc.
   export EBAY_CLIENT_ID="your-app-id"
   export EBAY_CLIENT_SECRET="your-cert-id"   # Required when using EBAY_REFRESH_TOKEN
   export EBAY_RUNAME="your-runame"
   export EBAY_SCOPES="https://api.ebay.com/oauth/api_scope https://api.ebay.com/oauth/api_scope/commerce.identity.readonly https://api.ebay.com/oauth/api_scope/buy.watchlist.read https://api.ebay.com/oauth/api_scope/buy.auction.read https://api.ebay.com/oauth/api_scope/sell.listing.read https://api.ebay.com/oauth/api_scope/sell.offer.read https://api.ebay.com/oauth/api_scope/sell.order.read https://api.ebay.com/oauth/api_scope/sell.commitment.read https://api.ebay.com/oauth/api_scope/sell.fulfillment.readonly https://api.ebay.com/oauth/api_scope/sell.analytics.readonly"
   ```
2. Provide either:
   - `EBAY_ACCESS_TOKEN="..."` (and optionally `EBAY_ACCESS_TOKEN_EXPIRES_AT="2026-12-31T00:00:00Z"` — omitting expiry no longer triggers an invalid refresh attempt), **or**
   - `EBAY_REFRESH_TOKEN="..."` together with non-placeholder `EBAY_CLIENT_ID` and `EBAY_CLIENT_SECRET`.

---

## 4. Sandbox vs. Production Differences

- **Sandbox**: Safe default for configuration and protocol sanity checks (`--environment sandbox`). However, Sandbox accounts often lack realistic buyer auction competition, active best offers, aged orders, or Sell Analytics traffic rows, and eBay GraphQL gateway entitlements may differ between Sandbox and Production keysets.
- **Production**: Required before retiring any XML operation. Live production execution is **strictly opt-in** and requires `--allow-production` (or `EBAY_ALLOW_PRODUCTION=1`). All requests made by `validate_modern_parity.py` remain strictly HTTP GET / read-only GraphQL queries / read-only Trading XML reads.

---

## 5. Exact Parity Validation Commands

```bash
# 1. Non-network configuration readiness check (always exits 0 on valid args, 2 on bad config)
uv run --locked python scripts/validate_modern_parity.py --dry-run

# 2. Sandbox single-operation smoke check (e.g., watchlist + identity)
uv run --locked python scripts/validate_modern_parity.py \
  --environment sandbox \
  --operations identity,watchlist

# 3. Production full read-only verification suite (explicit opt-in required)
uv run --locked python scripts/validate_modern_parity.py \
  --environment production \
  --allow-production \
  --operations all

# 4. Individual retirement-gate checks (one gate at a time)
uv run --locked python scripts/validate_modern_parity.py --environment production --allow-production --operations identity
uv run --locked python scripts/validate_modern_parity.py --environment production --allow-production --operations watchlist
uv run --locked python scripts/validate_modern_parity.py --environment production --allow-production --operations bidding
uv run --locked python scripts/validate_modern_parity.py --environment production --allow-production --operations selling
uv run --locked python scripts/validate_modern_parity.py --environment production --allow-production --operations sold_unsold
uv run --locked python scripts/validate_modern_parity.py --environment production --allow-production --operations active_offers
uv run --locked python scripts/validate_modern_parity.py --environment production --allow-production --operations views
```

---

## 6. Interpreting Output & Exit Codes

The CLI prints a single JSON object containing only aggregate counts, overlap counts, field mismatch counters, truncation booleans, duration timings (`ms`), and symbolic error class names (zero secrets, listing IDs, usernames, titles, or payloads):

```json
{
  "tool": "validate_modern_parity",
  "mode": "live",
  "environment": "production",
  "site_id": "0",
  "overall_status": "UNSUPPORTED",
  "operation_statuses": {
    "identity": "PASS",
    "watchlist": "PASS",
    "bidding": "PASS",
    "selling": "PASS",
    "sold_unsold": "PASS",
    "active_offers": "PASS",
    "views": "UNSUPPORTED"
  },
  "sections": { "...": "..." },
  "timings_ms": { "...": 0.0 },
  "errors": {}
}
```

| Status | Meaning |
|---|---|
| `PASS` | Required XML + modern scopes verified on the same authenticated account, zero truncation, exact set/count/field parity. |
| `FAIL` | Item set, counts, sold/unsold totals, offer counts, identity continuity, or API transport failed (failed XML calls are never coerced to empty sets). |
| `INCONCLUSIVE` | One or both API responses truncated (`truncated=True`), preventing complete parity verification. |
| `UNSUPPORTED` | Known schema gap: `GetSellerList` lifetime `views` has no equivalent in `eBay_Graph.graphqls` (compare vs 30d Analytics confirms non-equivalence). |
| `NOT_TESTED` | Operation was not executed in the current run (`--dry-run` or excluded via `--operations`). |
| `EXTERNALLY_BLOCKED` | Missing OAuth scopes (`CORE_SCOPE` or modern read scope) or eBay gateway HTTP 403 entitlement denial / HTTP 401 auth failure. |

| Exit Code | Meaning |
|---|---|
| `0` (`EXIT_PASS`) | `--dry-run` validated cleanly, or all selected operations achieved `PASS` (for `--operations all`, `views` returning `UNSUPPORTED` does not fail overall exit status when all 6 supported gates pass). |
| `1` (`EXIT_PARITY_OR_API_FAIL`) | Any selected operation returned `FAIL`, `INCONCLUSIVE`, `NOT_TESTED`, or explicit `--operations views` returned `UNSUPPORTED`. |
| `2` (`EXIT_CONFIG_ERROR`) | Invalid environment/site/operations, missing tokens, placeholder client credentials in refresh-only mode, or missing `--allow-production` for live production runs. |
| `3` (`EXIT_EXTERNALLY_BLOCKED`) | Missing OAuth grant scope(s), HTTP 401/403 token/entitlement block, or identity check blocked before comparison. |

---

## 7. Per-Operation XML Retirement Gates

No Trading XML operation may be deleted from `custom_components/ebay/` until its explicit production gate passes on authorized maintainer accounts:

| Trading XML Operation | Script `--operations` Target | Required Live Evidence Before Deletion |
|---|---|---|
| `GetMyeBayBuying` (`WatchList` & `BidList`) | `watchlist`, `bidding` | `PASS` on production account with active watched items and active auctions (`winning`/`outbid` & `maxBid` parity, `truncated=False`), plus documented Browse or titleless UX decision. |
| `GetMyeBaySelling` (`ActiveList`) | `selling` | `PASS` across active FixedPrice, Chinese auction, and multi-variation listings (`price`, `currency`, `end_time`, `quantity_available`, `quantity_sold`), plus maintainer approval on `watchers=None` deprecation. |
| `GetMyeBaySelling` (`SoldList` / `UnsoldList`) | `sold_unsold` | `PASS` with exact `sold_count`, `unsold_count`, and per-listing `sold`/`unsold`/`unpaid`/`cancelled` parity across a realistic 60-day seller history. |
| `GetBestOffers` | `active_offers` | `PASS` against actual `GetBestOffers` pagination (pending + counteroffers matched per listing, expired/declined excluded, zero truncation). |
| `GetSellerList` (lifetime `HitCount`) | `views` | Maintainer approval of lifetime `views` deprecation (since GraphQL `ListingV2` provides no lifetime view metric and 30d Sell Analytics `traffic_report` is semantically distinct). |
| `GetUser` (identity + feedback handle) | `identity` | `PASS` on existing dual-scope (`EIASToken` + `modern_user_id`) production reauth continuity and confirmation of modern-only installs without `CORE_SCOPE`. |
