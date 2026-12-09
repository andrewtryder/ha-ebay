"""OAuth scope constants and helpers."""

from __future__ import annotations

from typing import Any

from ..const import (
    CONF_ANALYTICS_ENABLED,
    CONF_BUYING_ENABLED,
    CONF_MODERN_API_ENABLED,
    CONF_SELLING_ENABLED,
)

CORE_SCOPE = "https://api.ebay.com/oauth/api_scope"
SCOPE_IDENTITY_READONLY = (
    "https://api.ebay.com/oauth/api_scope/commerce.identity.readonly"
)
SCOPE_BUY_WATCHLIST_READ = "https://api.ebay.com/oauth/api_scope/buy.watchlist.read"
SCOPE_BUY_AUCTION_READ = "https://api.ebay.com/oauth/api_scope/buy.auction.read"
SCOPE_SELL_LISTING_READ = "https://api.ebay.com/oauth/api_scope/sell.listing.read"
SCOPE_LISTING_READ = SCOPE_SELL_LISTING_READ
SCOPE_SELL_OFFER_READ = "https://api.ebay.com/oauth/api_scope/sell.offer.read"
SCOPE_SELL_ORDER_READ = "https://api.ebay.com/oauth/api_scope/sell.order.read"
SCOPE_SELL_COMMITMENT_READ = "https://api.ebay.com/oauth/api_scope/sell.commitment.read"
SCOPE_ANALYTICS_READONLY = (
    "https://api.ebay.com/oauth/api_scope/sell.analytics.readonly"
)
SCOPE_FULFILLMENT_READONLY = (
    "https://api.ebay.com/oauth/api_scope/sell.fulfillment.readonly"
)
SCOPE_PAYMENT_DISPUTE = "https://api.ebay.com/oauth/api_scope/sell.payment.dispute"
SCOPE_FEEDBACK = "https://api.ebay.com/oauth/api_scope/commerce.feedback"
SCOPE_MESSAGE = "https://api.ebay.com/oauth/api_scope/commerce.message"
SCOPE_ACCOUNT_READONLY = "https://api.ebay.com/oauth/api_scope/sell.account.readonly"
SCOPE_FINANCES = "https://api.ebay.com/oauth/api_scope/sell.finances"

MODERN_READ_SCOPES = (
    SCOPE_IDENTITY_READONLY,
    SCOPE_BUY_WATCHLIST_READ,
    SCOPE_BUY_AUCTION_READ,
    SCOPE_SELL_LISTING_READ,
    SCOPE_SELL_OFFER_READ,
    SCOPE_SELL_ORDER_READ,
    SCOPE_SELL_COMMITMENT_READ,
)

ALL_OPTIONAL_SCOPES = (
    SCOPE_ANALYTICS_READONLY,
    SCOPE_FULFILLMENT_READONLY,
    SCOPE_PAYMENT_DISPUTE,
    SCOPE_FEEDBACK,
    SCOPE_MESSAGE,
    SCOPE_ACCOUNT_READONLY,
    SCOPE_FINANCES,
)


def module_scopes() -> dict[str, tuple[str, ...]]:
    """Return option_key → scopes derived from the SectionSpec registry."""
    from ..sections import module_scopes as _from_specs

    return _from_specs()


def __getattr__(name: str) -> Any:
    """Lazy MODULE_SCOPES derived from SectionSpec (avoids import cycles)."""
    if name == "MODULE_SCOPES":
        return module_scopes()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def parse_scope_set(scopes: str | None) -> set[str]:
    """Parse a space-delimited OAuth scope string into a set."""
    if not scopes:
        return set()
    return {scope for scope in scopes.split() if scope}


def join_scopes(scopes: list[str] | tuple[str, ...] | set[str]) -> str:
    """Join scopes into a stable space-delimited string."""
    if isinstance(scopes, set):
        ordered = sorted(scopes)
    else:
        ordered = list(dict.fromkeys(scopes))
    return " ".join(ordered)


def modern_scopes_for_options(options: dict[str, Any]) -> list[str]:
    """Return read-only modern GraphQL/Identity scopes for enabled options."""
    scopes: list[str] = [SCOPE_IDENTITY_READONLY]
    if options.get(CONF_BUYING_ENABLED, True):
        scopes.extend((SCOPE_BUY_WATCHLIST_READ, SCOPE_BUY_AUCTION_READ))
    if options.get(CONF_SELLING_ENABLED, True):
        scopes.extend(
            (
                SCOPE_SELL_LISTING_READ,
                SCOPE_SELL_OFFER_READ,
                SCOPE_SELL_ORDER_READ,
                SCOPE_SELL_COMMITMENT_READ,
            )
        )
    return list(dict.fromkeys(scopes))


def scopes_for_options(options: dict[str, Any], *, include_modern: bool = False) -> str:
    """Return the OAuth scope string required by enabled feature options."""
    scopes: list[str] = [CORE_SCOPE]
    if include_modern or options.get(CONF_MODERN_API_ENABLED):
        scopes.extend(modern_scopes_for_options(options))
    for option_key, option_scopes in module_scopes().items():
        if not options.get(option_key):
            continue
        # Analytics is only useful/scheduled when Selling is also enabled.
        if option_key == CONF_ANALYTICS_ENABLED and not options.get(
            CONF_SELLING_ENABLED
        ):
            continue
        scopes.extend(option_scopes)
    return join_scopes(scopes)


def missing_scopes_for_options(
    granted: str | set[str] | None, options: dict[str, Any]
) -> dict[str, list[str]]:
    """Return enabled modules whose required scopes are not all granted."""
    granted_set = granted if isinstance(granted, set) else parse_scope_set(granted)
    missing: dict[str, list[str]] = {}
    if options.get(CONF_MODERN_API_ENABLED):
        absent_modern = [
            scope
            for scope in modern_scopes_for_options(options)
            if scope not in granted_set
        ]
        if absent_modern:
            missing[CONF_MODERN_API_ENABLED] = absent_modern
    for option_key, option_scopes in module_scopes().items():
        if not options.get(option_key):
            continue
        if option_key == CONF_ANALYTICS_ENABLED and not options.get(
            CONF_SELLING_ENABLED
        ):
            continue
        absent = [scope for scope in option_scopes if scope not in granted_set]
        if absent:
            missing[option_key] = absent
    return missing


def resolve_granted_scopes(requested: str, token: dict[str, Any] | None = None) -> str:
    """Prefer scopes returned by eBay; otherwise store the requested set."""
    if token:
        returned = token.get("scope")
        if isinstance(returned, str) and returned.strip():
            return join_scopes(parse_scope_set(returned))
    return join_scopes(parse_scope_set(requested))


def has_core_scope(scopes: str | None) -> bool:
    """Return True when the stored grant includes the core Trading/Browse API scope."""
    return CORE_SCOPE in parse_scope_set(scopes)


def has_modern_core_scopes(scopes: str | set[str] | None) -> bool:
    """Return True when the grant supports modern-only identity and read operation(s)."""
    granted = scopes if isinstance(scopes, set) else parse_scope_set(scopes)
    if SCOPE_IDENTITY_READONLY not in granted:
        return False
    return bool(
        granted
        & {
            SCOPE_BUY_WATCHLIST_READ,
            SCOPE_BUY_AUCTION_READ,
            SCOPE_SELL_LISTING_READ,
            SCOPE_SELL_OFFER_READ,
            SCOPE_SELL_ORDER_READ,
            SCOPE_SELL_COMMITMENT_READ,
        }
    )


def has_any_supported_core_scope(scopes: str | None) -> bool:
    """Return True when either legacy core scope or modern-only core scopes are granted."""
    return has_core_scope(scopes) or has_modern_core_scopes(scopes)


# Full union retained for docs/tests; routine authorize uses CORE_SCOPE or
# scopes_for_options().
DEFAULT_SCOPE = join_scopes((CORE_SCOPE, *ALL_OPTIONAL_SCOPES))
