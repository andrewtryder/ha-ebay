# eBay for Home Assistant

<img src="custom_components/ebay/brand/logo.png" alt="eBay integration logo" width="180">

Keep an eye on your eBay buying and selling activity from Home Assistant. This community integration reads your account data; it does not place bids, buy items, edit listings, send messages, or perform shipping actions.

[![Latest release](https://img.shields.io/github/v/release/andrewtryder/ha-ebay?style=flat-square)](https://github.com/andrewtryder/ha-ebay/releases/latest)
[![Tests on main](https://img.shields.io/github/actions/workflow/status/andrewtryder/ha-ebay/test.yml?branch=main&style=flat-square&label=tests)](https://github.com/andrewtryder/ha-ebay/actions/workflows/test.yml)
[![HA compatibility on main](https://github.com/andrewtryder/ha-ebay/actions/workflows/ha-smoketest.yml/badge.svg?branch=main&event=push)](https://github.com/andrewtryder/ha-ebay/actions/workflows/ha-smoketest.yml)
[![License](https://img.shields.io/github/license/andrewtryder/ha-ebay?style=flat-square)](LICENSE)
[![HACS custom integration](https://img.shields.io/badge/HACS-Custom-orange?style=flat-square)](https://my.home-assistant.io/redirect/hacs_repository/?owner=andrewtryder&repository=ha-ebay&category=integration)

> [!IMPORTANT]
> This is an unofficial community integration. It is not affiliated with, endorsed by, or sponsored by eBay Inc.

## What can I do with it?

- Track watched items, bids, ending times, and changes in price.
- Monitor active listings and recent sales. Optional seller features include orders, feedback, messages, and account health, where supported.
- Create notifications for events such as being outbid or an item ending soon. Start with the [automation blueprints](docs/blueprints.md).
- Add summary sensors, calendars, and recent activity to a dashboard.

## Requirements and compatibility

- Home Assistant **2026.11.0 or newer**, with HACS or the built-in Home Assistant Marketplace.
- An eBay account and an **eBay Developer Program application**. You need the application's App ID, Cert ID, and eBay Redirect URL name (RuName).
- Production credentials for Production or Sandbox credentials for Sandbox. Available seller and analytics features vary by marketplace and the permissions granted.

See the [setup guide](docs/setup.md) for the callback URL, developer application, and RuName steps.

## Install or upgrade with HACS or Home Assistant Marketplace

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=andrewtryder&repository=ha-ebay&category=integration)

1. Click the **Open your Home Assistant instance** button above (opens **HACS** or the built-in **Home Assistant Marketplace**), or manually add `https://github.com/andrewtryder/ha-ebay` as a custom repository with category **Integration**.
2. Find and install (or update) **eBay**.
3. Restart Home Assistant completely. A full restart is also required after updates.

### Upgrading from v1.3.0 to v2.0.0

- **Zero forced reauthorization**: Existing v1.3.0 installations continue working immediately after updating, preserving config entry IDs, entity IDs, dashboards, automations, history, pinned listings, and optional REST permissions.
- **Recommended migration path — Modern API upgrade (`dual`)**: Open **Settings → Devices & Services → eBay → Configure → API authorization & modern upgrade** and select **Modern API upgrade (Recommended)** to adopt modern GraphQL/REST APIs for identity and verified seller operations while retaining Trading XML compatibility for watchlist, bidding, and unresolved seller telemetry (`GetSellerList` lifetime views) — reusing your existing App ID, Cert ID, and RuName.
- **Hybrid GraphQL/REST/XML architecture (distinct from XML retirement)**: `ha-ebay` v2.0.0 modernizes verified seller and account identity operations onto modern eBay GraphQL and REST APIs without prematurely retiring Trading XML where eBay restricts scopes or omits schema fields.
- **Individual developer accounts & no Growth Check required**: Every Home Assistant installation keeps its own eBay Developer Program keyset, RuName, credentials, and API quotas (`ha-ebay` never uses shared credentials or token brokers). Ordinary integration use does **not** require an eBay Application Growth Check.
- **Optional buyer GraphQL & explicit confirmation for `modern_only`**: Restricted buyer GraphQL scopes (`buy.watchlist.read`, `buy.auction.read`) are optional and off by default. Existing buying functionality is never disabled automatically; switching to **Modern APIs only** requires explicit confirmation if buying or legacy XML seller telemetry would be lost. If eBay rejects a scope during consent, `ha-ebay` lets you uncheck that capability and retry safely without losing your working setup.
- **Rollback**: Take a Home Assistant backup before updating. Restoring that backup is the supported way back to v1.3.0. Do not downgrade the custom component in place after a config entry has been reauthorized for the modern API upgrade. v2.0.0 can store authorization mode, capability, and identity fields that v1.3.0 does not understand. An entry that has not been reauthorized keeps working on v2.0.0 in compatibility mode.

## First-time setup

1. Go to **Settings → Devices & services → Add integration**, then select **eBay**. You can also use [Add eBay to Home Assistant](https://my.home-assistant.io/redirect/config_flow_start/?domain=ebay).
2. Choose guided setup or enter existing developer credentials. Guided setup shows the callback URL to register with eBay to obtain your RuName.
3. Enter the matching environment, App ID, Cert ID, RuName, and marketplace, choose your API authorization mode, and authorize the eBay account you want to monitor.
4. Enable optional seller features in the integration options when needed. Home Assistant may ask you to authorize additional permissions in a single consent step.

If a browser callback cannot reach your instance, the setup flow offers a manual authorization fallback. Multiple distinct accounts can share one user-owned developer application; the same account cannot be added twice in the same environment.

## What you'll see in Home Assistant

The integration provides summary sensors, activity events, calendars, and refresh buttons. Per-item sensors are disabled by default; you can enable individual sensors or pin items in the options. Activity events appear after a change is detected, and their recent history resets after a restart or reload.

Buying, selling, and active orders normally refresh on the configured interval; other sections update less often. See [usage](docs/usage.md) for entity examples, refresh behavior, options, and limits, and [modern API migration](docs/modern-api-migration.md) for telemetry differences between legacy XML and modern GraphQL/REST.

## Common problems and troubleshooting

- **Setup or callback fails:** check the [setup guide](docs/setup.md) and try the manual authorization fallback if needed.
- **Credentials are rejected:** check that the selected Production or Sandbox environment matches the keyset.
- **Modern scope rejected during consent (`invalid_scope`):** your eBay keyset may not have all GraphQL scopes enabled yet. Uncheck the unsupported capability (such as buyer watchlist/bidding) in the guided retry form, or see [how to check and request eBay OAuth permissions](docs/setup.md#checking-and-requesting-ebay-oauth-permissions).
- **Interrupted or cancelled upgrade:** cancelling or failing reauthorization preserves your existing valid tokens, credentials, and options.
- **Optional data is missing:** enable the relevant feature and complete any requested reauthorization. Some marketplaces do not support every feature.
- **Lifetime views or watcher counts show `unknown`:** eBay's modern GraphQL schema does not expose lifetime listing hit counts or seller watcher counts (`ha-ebay` never fakes `0` or substitutes 30-day analytics for lifetime views). See [telemetry limitations](docs/modern-api-migration.md#known-schema-gaps--telemetry-deprecation-decision-table).
- **Refresh button reports an error:** wait for the cooldown or an in-progress refresh to finish.
- **New features do not appear after updating:** restart Home Assistant. Check **Settings → Repairs** for additional guidance.

When reporting a problem, do not include client secrets, authorization codes, access tokens, or refresh tokens.

## Limitations, safety, and privacy

The integration is read-only, but account and listing information can appear in Home Assistant states, history, backups, logs, or diagnostics. Credentials and OAuth tokens are intended to be redacted from diagnostics and logs. Read the [privacy statement](PRIVACY.md) before sharing diagnostic information.

Some optional features need additional permissions. Disabling a feature stops its API calls but does not revoke previously granted permissions. Recent event history is memory-only. Removing the integration deletes the local entry and tokens; revoke authorization in your eBay account separately if desired.

## More documentation

- [Usage and limitations](docs/usage.md)
- [OAuth and account setup](docs/setup.md)
- [Automation blueprints](docs/blueprints.md)
- [Architecture](docs/architecture.md), [modern API migration](docs/modern-api-migration.md), and [rate limits](docs/reliability-and-rate-limits.md)
- [Development](docs/development.md) and [contributing](CONTRIBUTING.md)

## Support and license

Open a [GitHub issue](https://github.com/andrewtryder/ha-ebay/issues) for reproducible problems. This project is distributed under the [license](LICENSE).

If this integration is useful to you, you can support its development on [GitHub Sponsors](https://github.com/sponsors/andrewtryder) or [Ko-fi](https://ko-fi.com/andrewtryder).

eBay is a trademark of eBay Inc. The eBay name and logo identify the connected service; this project is not an official eBay product.
