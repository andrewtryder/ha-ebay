# Modern API Authorized Live Verification Runbook

This runbook guides maintainers through verifying eBay developer keyset permissions, obtaining read-only OAuth user grants securely, running [`scripts/validate_modern_parity.py`](../scripts/validate_modern_parity.py) against Sandbox and Production accounts, evaluating representative datasets, and determining per-operation Trading XML retirement readiness.

> [!CAUTION]
> Never paste OAuth access tokens, refresh tokens, client IDs, client secrets, RuNames, account IDs, usernames, listing IDs, or raw API payloads into chat, issues, committed files, or pull request descriptions.

---

## 1. Schema & Migration Reference Baseline

All GraphQL query documents, field selections, union branches, enums, pagination limits, and OAuth scope expectations in PR #140 were independently verified against authoritative upstream sources:

- **eBay GraphQL SDL Schema**: `eBay/listing-management-dotnet-sdk` `specs/eBay_Graph.graphqls` at commit [`534ff7cff13c303cf8b13e66073b9e97b55771f5`](https://github.com/eBay/listing-management-dotnet-sdk/blob/534ff7cff13c303cf8b13e66073b9e97b55771f5/specs/eBay_Graph.graphqls) (SDK `0.7.0`, upstream `api-sdk-definitions` `4a9f9fa0b94882736b6cfd94ab282779b7754114`).
- **Official Migration Guide & Skills**: `eBay/public-api-migration-skills` at commit [`9fefe4143764b36f0abebbf99e0b42ad316b465d`](https://github.com/eBay/public-api-migration-skills/tree/9fefe4143764b36f0abebbf99e0b42ad316b465d).

---

## 2. Step 1: Verify Enabled GraphQL Scopes on Your Developer Keyset

Before running live parity tests on an eBay keyset:

1. Sign in to the [eBay Developer Portal](https://developer.ebay.com/my/keys) and open the target **Sandbox** or **Production** keyset.
2. Click **User Tokens** -> **Get OAuth Application Token / User Scopes** and inspect which scopes are listed and enabled for that keyset:
   - **Base scope (Trading XML & REST Browse `getItem`)**: `https://api.ebay.com/oauth/api_scope`
     *(Note: Runtime `ha-ebay` decouples OAuth scope possession from provider selection — `modern_only` mode can retain `api_scope` solely for REST Browse enrichment while blocking 100% of Trading XML calls. Live **parity** comparison requires `api_scope` to fetch the XML baseline alongside modern APIs.)*
   - **Account identity (REST & GraphQL)**: `https://api.ebay.com/oauth/api_scope/commerce.identity.readonly`
   - **Buyer GraphQL (optional, off by default)**:
     - `https://api.ebay.com/oauth/api_scope/buy.watchlist.read` *(requires eBay Application Growth Check per keyset)*
     - `https://api.ebay.com/oauth/api_scope/buy.auction.read` *(requires eBay Application Growth Check per keyset)*
   - **Seller GraphQL**:
     - `https://api.ebay.com/oauth/api_scope/sell.listing.read`
     - `https://api.ebay.com/oauth/api_scope/sell.offer.read`
     - `https://api.ebay.com/oauth/api_scope/sell.order.read`
     - `https://api.ebay.com/oauth/api_scope/sell.commitment.read`
   - **Supporting REST read scopes**:
     - `https://api.ebay.com/oauth/api_scope/sell.fulfillment.readonly`
     - `https://api.ebay.com/oauth/api_scope/sell.analytics.readonly`
3. GraphQL Buying (`userWatchList`, `userBiddingActivity`) and Selling (`sellerListingSearch`, `sellerListings`, `orders`, `itemCommitments`, `sellerNegotiationHistory`) scopes may require eBay developer program entitlement / beta enablement. If eBay refuses a scope on consent or returns HTTP 403 / `FORBIDDEN` at runtime, `validate_modern_parity.py` classifies that operation as `EXTERNALLY_BLOCKED` (`externally_blocked: true`) instead of treating empty data as a pass.

---

## 3. Step 2: Obtain Authorized User Grants Securely

For isolated local live verification (keeping test credentials strictly separate from `.env` and from any running Home Assistant instance), use [`scripts/authorize_modern_oauth.py`](../scripts/authorize_modern_oauth.py):

```bash
# Standard (8 available seller/identity/REST scopes; excludes restricted buyer scopes):
# requires EBAY_CALLBACK_URL in .env or --expected-callback-url for origin verification
uv run --locked python scripts/authorize_modern_oauth.py prepare

# Open the generated consent URL from .parity_reports/consent_url.local.txt in your browser,
# sign in, grant consent, copy the redirected callback URL, and exchange it securely without
# placing callback URLs or codes in shell history / process arguments (hidden prompt or stdin):
uv run --locked python scripts/authorize_modern_oauth.py exchange
# Or pipe via clipboard/stdin: pbpaste | uv run --locked python scripts/authorize_modern_oauth.py exchange

# After consent, verify that your existing running Home Assistant instance continues operating normally.

# Optional (only for keysets with an approved eBay Application Growth Check for buyer scopes):
uv run --locked python scripts/authorize_modern_oauth.py prepare --include-buyer-scopes
```

Alternatively, provide tokens via `--env-file` (`.env.modern-test`, chmod `0600`, gitignored) or environment variables (`set +o history` in zsh/bash; never commit credentials):

- `EBAY_ACCESS_TOKEN="..."` (and optionally `EBAY_ACCESS_TOKEN_EXPIRES_AT="..."`), **or**
- `EBAY_REFRESH_TOKEN="..."` together with non-placeholder `EBAY_CLIENT_ID` and `EBAY_CLIENT_SECRET`.

---

## 4. Step 3: Run Dry-Run Check & Sandbox Connectivity Tests

Always verify local CLI configuration first. **A `--dry-run` check validates configuration only — it emits `live_verification_performed: false` and `xml_retirement_ready: false` and must never be cited as live verification.**

```bash
# 1. Non-network configuration readiness check (exits 0 on valid args, 2 on invalid config)
uv run --locked python scripts/validate_modern_parity.py --dry-run --env-file .env.modern-test

# 2. Sandbox connectivity and identity smoke check
uv run --locked python scripts/validate_modern_parity.py \
  --env-file .env.modern-test \
  --environment sandbox \
  --operations identity,watchlist,selling \
  --probe-apis
```

Sandbox accounts are safe for protocol/schema validation, but typically lack realistic buyer auction competition, active best offers, aged orders, or Sell Analytics traffic rows. Empty datasets return `INCONCLUSIVE` (`representative_data_available: false`), never `PASS`.

---

## 5. Step 4: Run Production Read-Only Parity Checks (Explicit Consent Required)

Live production execution is **strictly opt-in** and fails with exit code `2` unless `--allow-production` (or `EBAY_ALLOW_PRODUCTION=1`) is explicitly passed. All requests issued by `validate_modern_parity.py` are strictly read-only (`GET` REST calls, read-only GraphQL queries, read-only Trading XML reads).

```bash
# Seller + identity parity + individual API probes (8 granted-scope features)
uv run --locked python scripts/validate_modern_parity.py \
  --env-file .env.modern-test \
  --environment production \
  --allow-production \
  --operations identity,selling,sold_unsold,active_offers,views \
  --probe-apis

# Full production parity suite (only if keyset has Growth Check approval for buyer scopes)
uv run --locked python scripts/validate_modern_parity.py \
  --env-file .env.modern-test \
  --environment production \
  --allow-production \
  --operations all \
  --probe-apis

# Full production parity suite WITH explicit maintainer waivers for known unsupported fields
uv run --locked python scripts/validate_modern_parity.py \
  --env-file .env.modern-test \
  --environment production \
  --allow-production \
  --operations all \
  --probe-apis \
  --approve-waiver seller_watchers \
  --approve-waiver seller_questions \
  --approve-waiver lifetime_views

# Individual per-gate checks (one XML operation at a time)
uv run --locked python scripts/validate_modern_parity.py --environment production --allow-production --operations identity
uv run --locked python scripts/validate_modern_parity.py --environment production --allow-production --operations watchlist
uv run --locked python scripts/validate_modern_parity.py --environment production --allow-production --operations bidding
uv run --locked python scripts/validate_modern_parity.py --environment production --allow-production --operations selling --approve-waiver seller_watchers --approve-waiver seller_questions
uv run --locked python scripts/validate_modern_parity.py --environment production --allow-production --operations sold_unsold
uv run --locked python scripts/validate_modern_parity.py --environment production --allow-production --operations active_offers
uv run --locked python scripts/validate_modern_parity.py --environment production --allow-production --operations views --approve-waiver lifetime_views

# Optional: test buyer watchlist/bidding with Browse enrichment disabled (--no-browse)
uv run --locked python scripts/validate_modern_parity.py \
  --environment production \
  --allow-production \
  --operations watchlist,bidding \
  --no-browse
```

---

## 6. Step 5: Evaluate Representative Account Datasets

Before trusting any `PASS` result for retirement:

1. **Non-empty overlapping records**: Every operation requires `representative_data_available: true` (`compared_records > 0` for collections/classification, at least one listing with offers for `active_offers`, and at least one listing with lifetime views for `views`). Empty `[]` / `{}` responses report `api_access_verified: true` and `schema_compatibility_verified: true`, but `status: "INCONCLUSIVE"` and `xml_retirement_ready: false`.
2. **Non-null required field coverage**: Fields absent from both XML and modern (`both_absent`) are tracked separately and **never** counted in `matched`. Required fields (`title`, `listing_type`, `current_price`, `currency`, `end_time`, `url`, `max_bid`, `winning`, `quantity`, `quantity_available`, `quantity_sold`) must have `matched > 0` and zero `mismatched`, `modern_missing`, or `xml_missing`.
3. **Optional vs. unsupported fields**: Optional fields (`bid_count`, `image`) are reported separately under `field_coverage.optional` (value mismatches fail parity, while absent optional values are tracked transparently). Known unsupported or semantically distinct fields (`selling.watchers`, `selling.questions`, `views.lifetime_views`) are listed under `unsupported_fields` and block `xml_retirement_ready` unless explicitly approved via `--approve-waiver`. No telemetry waivers are applied automatically without explicit maintainer approval.
4. **Zero truncation**: Truncated XML or GraphQL pagination (`xml_truncated` or `modern_truncated`) forces `INCONCLUSIVE` and `xml_retirement_ready: false`.
5. **Failed requests never coerce to empty**: Transport, HTTP, auth, or GraphQL errors fail closed with `FAIL` or `EXTERNALLY_BLOCKED` and populate `errors` without creating synthetic empty datasets.

---

## 7. Step 6: Interpreting Output & Determining XML Retirement Readiness

The CLI prints a single sanitized JSON object containing zero tokens, client secrets, usernames, account IDs, listing IDs, titles, or raw payloads:

```json
{
  "generated_at": "2026-12-09T00:00:00+00:00",
  "mode": "live",
  "live_verification_performed": true,
  "environment": "production",
  "site_id": "0",
  "approved_waivers": ["lifetime_views", "seller_watchers"],
  "overall_status": "PASS",
  "operation_statuses": {
    "identity": "PASS",
    "watchlist": "PASS",
    "bidding": "PASS",
    "selling": "PASS",
    "sold_unsold": "PASS",
    "active_offers": "PASS",
    "views": "PASS"
  },
  "operation_assessments": {
    "selling": {
      "status": "PASS",
      "api_access_verified": true,
      "schema_compatibility_verified": true,
      "representative_data_available": true,
      "required_field_parity_verified": true,
      "compared_records": 12,
      "field_coverage": { "...": "..." },
      "unsupported_fields": ["watchers"],
      "approved_waivers": ["lifetime_views", "seller_watchers"],
      "approved_feature_limitations": ["selling.watchers"],
      "unmet_retirement_requirements": [],
      "xml_retirement_ready": true,
      "externally_blocked": false
    }
  },
  "retirement_readiness": {
    "api_access_verified": true,
    "schema_compatibility_verified": true,
    "representative_data_available": true,
    "required_field_parity_verified": true,
    "approved_feature_limitations": ["selling.watchers", "views.lifetime_views"],
    "xml_retirement_ready": true,
    "externally_blocked": false,
    "ready_operations": ["active_offers", "bidding", "identity", "selling", "sold_unsold", "views", "watchlist"],
    "blocked_operations": []
  },
  "sections": { "...": "..." },
  "timings_ms": { "...": 0.0 },
  "errors": {}
}
```

### Status & Exit Codes

| Status | Meaning |
|---|---|
| `PASS` | Required XML + modern scopes verified on the same authenticated account, representative non-empty data compared, zero truncation, required fields verified, and any unsupported fields explicitly waived. |
| `FAIL` | Item set mismatch, required field missing/mismatched, optional field value mismatch, sold/unsold or offer count mismatch, identity continuity mismatch, or API/schema failure. |
| `INCONCLUSIVE` | Empty dataset (`representative_data_available: false`), required field absent in both providers (`both_absent`), or truncated pagination (`truncated=True`). |
| `UNSUPPORTED` | Known schema gap (`selling.watchers`, `selling.questions`, or `views.lifetime_views`) lacking an explicit maintainer `--approve-waiver`. |
| `NOT_TESTED` | Operation not executed (`--dry-run` or omitted from `--operations`). |
| `EXTERNALLY_BLOCKED` | Missing OAuth grant scope(s) (`CORE_SCOPE` or modern read scope) or eBay gateway HTTP 401/403 entitlement denial. |

| Exit Code | Meaning |
|---|---|
| `0` (`EXIT_PASS`) | `--dry-run` configuration validated cleanly (`live_verification_performed: false`), or every selected live operation achieved `PASS` and `xml_retirement_ready: true`. |
| `1` (`EXIT_PARITY_OR_API_FAIL`) | Any selected operation returned `FAIL`, `INCONCLUSIVE`, `NOT_TESTED`, or unwaived `UNSUPPORTED`. |
| `2` (`EXIT_CONFIG_ERROR`) | Invalid environment/site/operations/waiver, missing tokens, placeholder client credentials in refresh-only mode, or missing `--allow-production` for live production runs. |
| `3` (`EXIT_EXTERNALLY_BLOCKED`) | Missing OAuth grant scope(s), HTTP 401/403 token/entitlement block, or identity check externally blocked. |

### Available Maintainer Waivers (`--approve-waiver` / `EBAY_APPROVED_WAIVERS`)

> [!NOTE]
> Running `validate_modern_parity.py` with `--approve-waiver` evaluates how parity gates behave once known gaps are waived; an experimental waived run does **not** constitute permanent maintainer approval to deprecate or remove any telemetry field.

| Waiver ID | Limitation Covered |
|---|---|
| `seller_watchers` | Waives unsupported `selling.watchers` (`ListingV2` has no `watchCount`). |
| `seller_questions` | Waives unsupported `selling.questions` (`ListingV2.unansweredQuestions.count` is semantically distinct from Trading `QuestionCount`). |
| `lifetime_views` | Waives unsupported `views.lifetime_views` (`GetSellerList.HitCount` has no modern lifetime equivalent; 30-day Sell Analytics is semantically distinct). |
| `buyer_metadata_without_browse` | Waives buyer `watched`/`bidding` `title` requirement only if maintainer explicitly approves titleless buyer listings without Browse `getItem`. |

### Per-Operation XML Retirement Gates (Post-v2.0.0 Deferral)

`ha-ebay` v2.0.0 accepts the hybrid GraphQL/REST/XML architecture (**Modern API upgrade / `dual`** recommended; API modernization is distinct from complete Trading XML retirement). No remaining Trading XML operation may be deleted from `custom_components/ebay/` until its individual production gate reaches `xml_retirement_ready: true` and explicit maintainer telemetry/retirement decisions are approved:

| Trading XML Operation | `--operations` Target | Required Live Evidence & Waiver Before Deletion |
|---|---|---|
| `GetMyeBayBuying` (`WatchList` & `BidList`) | `watchlist`, `bidding` | `PASS` on production account with active watched items and active auctions (`winning`/`outbid`, `max_bid`, `title`, `image`, `url`, `current_price`, `currency`, `end_time`, `truncated=False`). |
| `GetMyeBaySelling` (`ActiveList`) | `selling` | `PASS` across active FixedPrice, auction, and multi-variation listings + `--approve-waiver seller_watchers --approve-waiver seller_questions` (explicit maintainer decision on `watchers` and total `questions`). |
| `GetMyeBaySelling` (`SoldList` / `UnsoldList`) | `sold_unsold` | `PASS` with non-empty 60-day history, exact `sold_count`, `unsold_count`, and per-listing `sold`/`unsold`/`unpaid`/`cancelled` parity (`modern_unknown_count == 0`). |
| `GetBestOffers` | `active_offers` | `PASS` against actual `GetBestOffers` pagination with >= 1 active offer (`mismatched_offer_counts == 0`, zero truncation). |
| `GetSellerList` (lifetime `HitCount`) | `views` | Non-empty active listings + `--approve-waiver lifetime_views` confirming maintainer approval of lifetime `views` deprecation in favor of `analytics_views_30d`. |
| `GetUser` (identity + feedback handle) | `identity` | `PASS` on existing dual-scope (`EIASToken` + `modern_user_id`) production continuity and confirmation of zero-XML reauth/onboarding. |
