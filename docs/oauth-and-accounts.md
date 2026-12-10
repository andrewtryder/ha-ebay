# eBay OAuth Setup, Account Identity & Multi-Account Architecture

This guide covers authenticating Home Assistant with eBay, configuring the Bring-Your-Own (BYO) developer keyset, managing multiple eBay accounts, and the underlying account identity model.

---

## 1. Quick Start: Bring-Your-Own (BYO) OAuth Setup

eBay does not allow public, unauthenticated API access. Every Home Assistant installation connects via eBay's official OAuth 2.0 Authorization Code grant using an eBay Developer Application keyset owned by the user.

### Prerequisites

1. A regular eBay account (buyer and/or seller).
2. An [eBay Developers Program](https://developer.ebay.com/) account (free, linked to or separate from your regular eBay account).
3. Home Assistant 2026.11.0 or newer.

---

### Step-by-Step Walkthrough

#### Step 1: Start Setup in Home Assistant
1. In Home Assistant, navigate to **Settings** -> **Devices & Services** -> **Add Integration**.
2. Search for **eBay** and click to start the wizard.
3. You will see two initial options:
   - **Recommended: Guided setup**: Walks you through configuring your redirect URL and obtaining your RuName, displaying your exact callback URL.
   - **I already have developer credentials**: Lets you jump straight to credential entry if you already have your keyset and RuName.
4. If you choose **Guided setup**, copy the displayed **Home Assistant OAuth callback URL** (`https://my.home-assistant.io/redirect/oauth` or your custom callback URL) and proceed to the eBay Developer Portal.

#### Step 2: Sign In to eBay Developer Portal & Obtain Keyset
1. Go to [developer.ebay.com/my/keys](https://developer.ebay.com/my/keys) and sign in.
2. Find your **Production** keyset (or click **Create a keyset** if you do not have one yet). eBay provides one keyset per environment; getting another requires an eBay Developer support ticket.
3. If you need to generate or reset your secret, under **Cert ID**, click **Rotate (Reset) Cert ID** and confirm in the Rotate CertID dialog. The old secret continues working for a 30-day grace period.
4. Click the eye icon to reveal your new **Cert ID (Client Secret)** and copy it, along with the **App ID (Client ID)**. Home Assistant does not need the Dev ID.

#### Step 3: Configure Redirect URL (RuName)
1. On your Production keyset card, under **App ID**, click **User Tokens**.
2. Under "Get a Token from eBay via Your Application", click **Add eBay Redirect URL** (or expand an existing one).
3. Set **Display Title** to `HA` or `Home Assistant` (note: Display Title is only a friendly label in eBay's console, **NOT** your RuName).
4. For the **Privacy policy URL**, enter `https://github.com/andrewtryder/ha-ebay/blob/main/PRIVACY.md`.
5. Enter your Home Assistant callback URL into both fields:
   - **Your auth accepted URL**
   - **Your auth declined URL**
   *(Note: The input fields in the eBay Developer portal already include the `https://` prefix, so do not type or paste it twice!)*
6. Click **Save**.
7. **CRITICAL STEP**: On the newly saved row, select **OAuth Enabled** and confirm the dialog. Only one RuName per application can have OAuth turned on.
8. Copy the generated **RuName (eBay Redirect URL name)** string from that row (looks like `YourName-YourApp-PRD-...-xxxx`).

#### Step 4: Enter Keyset in Home Assistant
1. Back in Home Assistant (or click **Continue to credentials** from Guided setup), enter:
   - **Environment**: Production (default) or Sandbox.
   - **App ID (Client ID)**
   - **Cert ID (Client Secret)** (masked password entry)
   - **RuName (eBay Redirect URL name)**
   - **Marketplace**: Select your primary eBay marketplace.
   - **Manual authorization**: Leave unchecked unless your network prevents browser redirects.
2. Click **Submit**.

#### Step 5: Authorize Your eBay Account
1. Home Assistant presents a link to eBay's authorization page.
2. Click the link and sign in with the regular eBay account you want to monitor in Home Assistant.
3. Review and grant the requested permissions.
4. If using `my.home-assistant.io`, the browser redirects back to Home Assistant automatically.
5. If using manual fallback, copy the redirected URL or authorization code from the browser address bar and paste it into Home Assistant.

---

## 2. Canonical Account Identity & Uniqueness

To reliably support multiple eBay accounts on a single Home Assistant instance, `ha-ebay` implements a strict Canonical Account Identity model.

### Why Canonical Identity is Required
- eBay usernames are user-mutable (changeable once every 30 days). Using a username as the sole unique identifier leads to broken entity IDs or duplicate entries upon username changes.
- eBay accounts are uniquely and immutably identified by their durable encrypted account token (`EIASToken` from Trading `GetUser`) and/or their immutable modern `userId` (from Commerce Identity `getUser` / GraphQL `user`).
- Multiple environments (Production vs. Sandbox) must never collide even if identical identifiers exist.

### Identity Model & Transitional Dual Verification
Each config entry computes a canonical identity structure:
1. **Environment**: `production` or `sandbox`.
2. **Canonical Account ID**:
   - Existing and dual-verified entries preserve their immutable `EIASToken` (`AccountIdentifierType.EIASTOKEN`) and unique ID `{environment}:{eias_token}` so Home Assistant config entry IDs and entity unique IDs never change.
   - When `commerce.identity.readonly` and `api_scope` are both granted, onboarding/reauth performs **dual verification** using the same authenticated token, linking both `eias_token` and `modern_user_id` (`AccountIdentityProvenance.DUAL_VERIFIED`).
   - Modern-only installations (holding `commerce.identity.readonly` without `api_scope`) verify solely via Commerce Identity `getUser` (with GraphQL `user` fallback), using `AccountIdentifierType.MODERN_USER_ID` and unique ID `{environment}:modern:{user_id}` with zero Trading XML calls.
3. **Username**: The current display username (used for friendly titles, feedback lookup, and pseudonymized diagnostics; never used alone for account matching).

### Duplicate Detection & Fail-Closed Rules
When a new account is added or reauthorized:
- **Same environment + matching durable ID (`eias_token` or linked `modern_user_id`)**: Rejected as a duplicate during setup; updates credentials atomically during reauth (even across username changes).
- **Heterogeneous unlinked types (`EIASToken` vs. bare `modern_user_id` without dual-verified link)**: Fails closed as `AccountEquivalence.UNKNOWN`—never assumes `EIASToken` and `userId` are interchangeable or compares mutable usernames.
- **Different environment**: Permitted (completely isolated configs and entity registries).

### Authorization Modes & Modern Capabilities
`ha-ebay` supports three explicit OAuth authorization modes selectable during setup and **Configure -> API authorization & modern upgrade** (or **General**):
1. **Modern API upgrade — Recommended (`dual`)**: Requests `api_scope` alongside `commerce.identity.readonly` and selected modern GraphQL scopes (seller capabilities by default), preferring modern GraphQL/REST for identity and verified seller operations while keeping watchlist and bidding on Trading XML via `BuyerDataProvider` (unless optional buyer scopes are granted in the token) and preserving Trading XML fallback for unresolved seller telemetry (`GetSellerList` lifetime views) and `HTTP 403` / `FORBIDDEN` denials. **Ordinary use does not require an eBay Application Growth Check.**
2. **Compatibility mode (`legacy`)**: Requests `https://api.ebay.com/oauth/api_scope` plus optional REST scopes; runs all core polling on Trading XML.
3. **Modern APIs only (`modern_only`)**: Requests `commerce.identity.readonly` plus granular `modern_capabilities` (defaulting to seller capabilities `listings`, `offers`, `orders`, `commitments`) — optionally retaining `api_scope` solely for REST Browse `getItem` enrichment when `browse_enrichment_enabled` is enabled — locks `modern_api_enabled = True`, and enforces **zero Trading XML calls**. `ha-ebay` **never automatically disables existing buying functionality**: entering `modern_only` requires **explicit user confirmation** whenever buying (without Growth-Check buyer scopes `buy.watchlist.read`, `buy.auction.read`) or legacy seller XML telemetry would be lost.

Existing v1.3.0 installations retain compatibility mode with zero forced reauthorization and can upgrade to **Modern API upgrade (Recommended)** (`dual`) or transition to `modern_only` while preserving their existing Home Assistant config entry IDs, entity unique IDs, dashboards, automations, and recorder history.

### Guided Existing-User Upgrade & Partial-Grant Recovery
1. Open **Settings -> Devices & Services -> eBay -> Configure -> API authorization & modern upgrade**.
2. Review your current mode, granted scopes, and any denied capabilities.
3. Choose **Modern API upgrade** or **Modern APIs only** and check the modern capabilities you want to enable (for example, seller-only capabilities if your keyset does not yet have buyer GraphQL scopes).
4. Click **Save**. Home Assistant stages your draft in `pending_options` without changing live polling, then opens one unified OAuth reauthorization prompt.
5. Choose **Authorize using existing credentials** to reuse your stored App ID, Cert ID, and RuName without re-entering secrets (or choose **Adjust authorization mode or capabilities** to narrow capabilities before consenting).
6. If eBay rejects a scope (`invalid_scope` / `unauthorized_scope`), `ha-ebay` routes back to the capability picker so you can uncheck the unsupported capability and retry safely.
7. If eBay grants only a subset of requested modern scopes, `ha-ebay` reconciles `modern_capabilities` to the actually granted capabilities on completion so you do not enter a reauthorization loop.
8. If you cancel, close the browser, authenticate the wrong eBay account, or eBay denies all core scopes, `ha-ebay` discards `pending_options` and preserves your existing valid tokens, credentials, and configuration intact.

### Checking and Requesting eBay OAuth Permissions
1. Sign in to [developer.ebay.com/my/keys](https://developer.ebay.com/my/keys) and open your **Production** (or **Sandbox**) keyset.
2. Click **User Tokens** -> **Get a Token from eBay via Your Application** and inspect the available user scopes.
3. Confirm whether these modern scopes appear for your keyset:
   - Identity & Seller: `commerce.identity.readonly`, `sell.listing.read`, `sell.offer.read`, `sell.order.read`, `sell.commitment.read`, `sell.fulfillment.readonly`, `sell.analytics.readonly`
   - Buyer GraphQL (optional, off by default; requires an eBay Application Growth Check per keyset): `buy.watchlist.read`, `buy.auction.read`
4. If required scopes are missing or return `HTTP 403` / `invalid_scope`, open an eBay Developer Technical Support ticket from your Developer Portal referencing your App ID (never share your Cert ID or tokens) and request enablement of the specific read-only scopes needed.

---

## 3. Multiple eBay Accounts

`ha-ebay` fully supports running multiple distinct eBay accounts concurrently:

- **Shared Developer Keyset**: Multiple family or business accounts can all share the same user-owned App ID, Cert ID, and RuName. Each account completes its own OAuth consent flow using its respective eBay user login.
- **Isolated State & Coordinators**: Each account runs an isolated `EbayDataUpdateCoordinator`, separate token storage, distinct poll timers, and separate repair issues.
- **Entity Unique IDs**: All entities include the unique config entry ID / canonical account ID in their unique IDs (e.g., `sensor.ebay_buyer_orders_<unique_id>`), guaranteeing zero naming conflicts.
- **Rate Limit Budget**: Different user accounts sharing an App ID share the application-level daily call limits (for example, 5,000 calls/day for default Trading/Browse/per-operation GraphQL baselines and 100/day for Sell Analytics `traffic_report`, expandable via an eBay Application Growth Check). A shared rate-limit tracker (`RateLimitTracker`) in Home Assistant coordinates cooldowns per keyset to prevent cascading 429 rate-limit responses across accounts. See [Reliability & Rate Limits](reliability-and-rate-limits.md).

---

## 4. Reauthorization, Atomic Updates & Recovery from Interrupted Upgrades

If OAuth tokens expire or additional scopes are enabled via Options:
1. Home Assistant flags the config entry for reauthorization (spawning a repair issue if needed).
2. The user initiates reauth via **Settings** -> **Devices & Services** -> **eBay** -> **Reconfigure / Reauthorize**.
3. The reauth flow ensures that the user logs in with the *same* eBay account (`AccountEquivalence.SAME` via `EIASToken` or dual-verified `modern_user_id`). If a different account is authenticated by mistake (`account_mismatch`), the flow aborts and preserves existing credentials.
4. Pending option changes are staged separately from live options and committed atomically only after both token exchange and account identity verification succeed. Cancelling or failing mid-upgrade automatically clears staged options and leaves the working installation intact.

---

## 5. Architectural Rationale: Why Bring-Your-Own Keyset?

During development, three alternative authentication patterns were evaluated:
1. **Central Hosted Cloud Proxy**: A public multi-tenant OAuth broker hosted by integration maintainers.
   - *Rejected*: Poses immense operational liability, security risks (storing thousands of user refresh tokens), single point of failure, and severe compliance overhead with eBay data policies.
2. **Home Assistant Cloud / `application_credentials`**:
   - *Rejected*: eBay OAuth requires custom redirect URLs and RuName registration tied to the specific developer keyset. RuNames cannot be dynamically shared across arbitrary user domains without a centralized proxy.
3. **Guided BYO Keyset (Chosen)**:
   - *Approved*: Zero ongoing hosting cost, user retains 100% data ownership and privacy, direct communication between Home Assistant and eBay APIs, and independent quota allocation.
