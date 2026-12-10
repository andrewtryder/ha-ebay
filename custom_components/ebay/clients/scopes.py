"""OAuth scope constants and helpers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..const import (
    AUTH_MODE_DUAL,
    AUTH_MODE_LEGACY,
    AUTH_MODE_MODERN_ONLY,
    AUTH_MODES,
    ALL_MODERN_CAPABILITIES,
    BUYER_MODERN_CAPABILITIES,
    CONF_ANALYTICS_ENABLED,
    CONF_AUTH_MODE,
    CONF_BROWSE_ENRICHMENT_ENABLED,
    CONF_BUYING_ENABLED,
    CONF_MODERN_API_ENABLED,
    CONF_MODERN_CAPABILITIES,
    CONF_OAUTH_SCOPES,
    CONF_PENDING_OPTIONS,
    CONF_SELLING_ENABLED,
    DEFAULT_MODERN_CAPABILITIES,
    MODERN_CAPABILITY_BIDDING,
    MODERN_CAPABILITY_COMMITMENTS,
    MODERN_CAPABILITY_LISTINGS,
    MODERN_CAPABILITY_OFFERS,
    MODERN_CAPABILITY_ORDERS,
    MODERN_CAPABILITY_WATCHLIST,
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

BUYER_MODERN_READ_SCOPES = (
    SCOPE_BUY_WATCHLIST_READ,
    SCOPE_BUY_AUCTION_READ,
)

SELLER_MODERN_READ_SCOPES = (
    SCOPE_SELL_LISTING_READ,
    SCOPE_SELL_OFFER_READ,
    SCOPE_SELL_ORDER_READ,
    SCOPE_SELL_COMMITMENT_READ,
)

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

MODERN_CAPABILITY_SCOPES: dict[str, str] = {
    MODERN_CAPABILITY_WATCHLIST: SCOPE_BUY_WATCHLIST_READ,
    MODERN_CAPABILITY_BIDDING: SCOPE_BUY_AUCTION_READ,
    MODERN_CAPABILITY_LISTINGS: SCOPE_SELL_LISTING_READ,
    MODERN_CAPABILITY_OFFERS: SCOPE_SELL_OFFER_READ,
    MODERN_CAPABILITY_ORDERS: SCOPE_SELL_ORDER_READ,
    MODERN_CAPABILITY_COMMITMENTS: SCOPE_SELL_COMMITMENT_READ,
}


class AuthorizationState(StrEnum):
    """Classification of an OAuth grant's core API eligibility."""

    UNKNOWN_LEGACY_METADATA = "unknown_legacy_metadata"
    EXPLICIT_LEGACY = "explicit_legacy"
    DUAL_AUTHORIZED = "dual_authorized"
    COMPLETE_MODERN = "complete_modern"
    PARTIAL_MODERN = "partial_modern"
    NO_APPLICABLE_AUTH = "no_applicable_auth"


class RuntimeApiPolicy(StrEnum):
    """Runtime provider policy decoupled from raw OAuth scope possession."""

    LEGACY_XML = "legacy_xml"
    TRANSITIONAL_DUAL = "transitional_dual"
    ZERO_XML_MODERN = "zero_xml_modern"


@dataclass(frozen=True)
class ProviderPolicy:
    """Resolved runtime provider policy separating OAuth scopes from XML eligibility."""

    auth_mode: str
    runtime_policy: RuntimeApiPolicy
    auth_state: AuthorizationState
    allow_modern: bool
    allow_trading_xml: bool
    allow_rest_browse: bool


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


def normalize_modern_capabilities(raw: Any) -> list[str] | None:
    """Normalize optional modern capability selection; None means all enabled capabilities."""
    if raw is None:
        return None
    if isinstance(raw, (list, tuple, set, frozenset)):
        selected = {str(item).strip() for item in raw if isinstance(item, str)}
        return [cap for cap in ALL_MODERN_CAPABILITIES if cap in selected]
    return None


def required_modern_capabilities_for_enabled_features(
    options: Mapping[str, Any],
    *,
    include_buyer: bool = False,
) -> list[str]:
    """Return modern capabilities required for enabled core Buying/Selling features."""
    required: list[str] = []
    if include_buyer and bool(options.get(CONF_BUYING_ENABLED, True)):
        required.extend((MODERN_CAPABILITY_WATCHLIST, MODERN_CAPABILITY_BIDDING))
    if bool(options.get(CONF_SELLING_ENABLED, True)):
        required.append(MODERN_CAPABILITY_LISTINGS)
    return required


def missing_required_modern_capabilities(
    options: Mapping[str, Any],
    capabilities: Iterable[str] | None,
) -> list[str]:
    """Return required modern capabilities missing from ``capabilities``.

    Buyer capabilities (``watchlist`` and ``bidding``) are optional and off by
    default because they require an eBay Application Growth Check per keyset.
    When neither buyer capability is selected, seller-only ``modern_only``
    configurations are valid (and turn off buying entities); if only one buyer
    capability is selected while Buying is enabled, the missing pair is flagged.
    """
    if capabilities is None:
        return []
    selected = set(capabilities)
    buying_enabled = bool(options.get(CONF_BUYING_ENABLED, True))
    partial_buyer = buying_enabled and bool(selected & set(BUYER_MODERN_CAPABILITIES))
    return [
        cap
        for cap in required_modern_capabilities_for_enabled_features(
            options, include_buyer=partial_buyer
        )
        if cap not in selected
    ]


def modern_only_disables_buying(
    capabilities_or_scopes: Iterable[str] | str | None,
) -> bool:
    """Return True when modern-only mode lacks both buyer capabilities/scopes."""
    if capabilities_or_scopes is None:
        return True
    if isinstance(capabilities_or_scopes, str):
        items = parse_scope_set(capabilities_or_scopes)
        return not (
            SCOPE_BUY_WATCHLIST_READ in items and SCOPE_BUY_AUCTION_READ in items
        )
    items = {str(item).strip() for item in capabilities_or_scopes}
    if any(scope in items for scope in BUYER_MODERN_READ_SCOPES):
        return not (
            SCOPE_BUY_WATCHLIST_READ in items and SCOPE_BUY_AUCTION_READ in items
        )
    return not (
        MODERN_CAPABILITY_WATCHLIST in items and MODERN_CAPABILITY_BIDDING in items
    )


def default_modern_capabilities_for_grant(
    granted: str | set[str] | None,
) -> list[str]:
    """Return default modern capabilities for a grant without forcing buyer scopes.

    Ordinary setups default to seller-only capabilities so restricted buyer
    GraphQL scopes (requiring an Application Growth Check) are never requested
    unless explicitly opted in. If the grant already includes buyer scopes,
    preserve them in the default selection.
    """
    selected = set(DEFAULT_MODERN_CAPABILITIES)
    granted_set = granted if isinstance(granted, set) else parse_scope_set(granted)
    if SCOPE_BUY_WATCHLIST_READ in granted_set:
        selected.add(MODERN_CAPABILITY_WATCHLIST)
    if SCOPE_BUY_AUCTION_READ in granted_set:
        selected.add(MODERN_CAPABILITY_BIDDING)
    return [cap for cap in ALL_MODERN_CAPABILITIES if cap in selected]


def modern_only_lost_functionality(
    options: Mapping[str, Any],
    capabilities: Iterable[str] | None = None,
    *,
    granted_scopes: str | set[str] | None = None,
    previous_auth_mode: str | None = None,
) -> list[str]:
    """Return ordered functionality keys lost when entering ``modern_only`` mode."""
    losses: list[str] = []
    if bool(options.get(CONF_BUYING_ENABLED, True)):
        buying_lost = (
            modern_only_disables_buying(capabilities)
            if capabilities is not None
            else not has_buyer_modern_scopes(granted_scopes)
        )
        if buying_lost:
            losses.append("buying")
    if (
        bool(options.get(CONF_SELLING_ENABLED, True))
        and previous_auth_mode != AUTH_MODE_MODERN_ONLY
    ):
        losses.append("seller_xml_telemetry")
    return losses


def format_modern_only_loss_summary(losses: Iterable[str]) -> str:
    """Format a user-facing summary of features lost when entering modern-only mode."""
    messages: list[str] = []
    for loss in losses:
        if loss == "buying":
            messages.append(
                "- **Watchlist and bidding (`buying_enabled`) will be turned off** "
                "(eBay restricts `buy.watchlist.read` and `buy.auction.read` unless "
                "your developer keyset has an approved eBay Application Growth Check)."
            )
        elif loss == "seller_xml_telemetry":
            messages.append(
                "- **Legacy seller Trading XML telemetry will be disabled**, including "
                "lifetime listing `views` (`GetSellerList.HitCount`) and automatic "
                "Trading XML fallback (30-day rolling views remain available via "
                "Sell Analytics if enabled)."
            )
    return "\n".join(messages)


def has_buyer_modern_scopes(scopes: str | set[str] | None) -> bool:
    """Return True when both restricted buyer GraphQL scopes are granted."""
    granted = scopes if isinstance(scopes, set) else parse_scope_set(scopes)
    return SCOPE_BUY_WATCHLIST_READ in granted and SCOPE_BUY_AUCTION_READ in granted


def resolve_effective_granted_scopes(
    stored_scopes: str | None,
    token: Mapping[str, Any] | None = None,
) -> str | None:
    """Resolve effective granted scopes, preferring scopes from the token response."""
    if isinstance(token, Mapping):
        returned = token.get("scope")
        if isinstance(returned, str) and returned.strip():
            return join_scopes(parse_scope_set(returned))
    return stored_scopes


def lost_enabled_rest_module_scopes(
    existing_options: Mapping[str, Any],
    existing_granted: str | set[str] | None,
    new_granted: str | set[str],
) -> dict[str, list[str]]:
    """Return enabled optional REST modules that would lose previously granted scopes."""
    new_set = (
        new_granted if isinstance(new_granted, set) else parse_scope_set(new_granted)
    )
    old_set: set[str] | None = (
        None
        if existing_granted is None
        else (
            existing_granted
            if isinstance(existing_granted, set)
            else parse_scope_set(existing_granted)
        )
    )
    lost_by_module: dict[str, list[str]] = {}
    for option_key, req_scopes in module_scopes().items():
        if not existing_options.get(option_key):
            continue
        if option_key == CONF_ANALYTICS_ENABLED and not existing_options.get(
            CONF_SELLING_ENABLED, True
        ):
            continue
        required_to_preserve = (
            list(req_scopes)
            if old_set is None
            else [scope for scope in req_scopes if scope in old_set]
        )
        lost = [scope for scope in required_to_preserve if scope not in new_set]
        if lost:
            lost_by_module[option_key] = lost
    return lost_by_module


def modern_scopes_for_options(options: Mapping[str, Any]) -> list[str]:
    """Return read-only modern GraphQL/Identity scopes for enabled options and capabilities.

    Restricted buyer scopes (``buy.watchlist.read``, ``buy.auction.read``) are
    optional and off by default; they are requested only when explicitly enabled
    in ``CONF_MODERN_CAPABILITIES``.
    """
    scopes: list[str] = [SCOPE_IDENTITY_READONLY]
    caps = normalize_modern_capabilities(options.get(CONF_MODERN_CAPABILITIES))
    buying_enabled = bool(options.get(CONF_BUYING_ENABLED, True))
    selling_enabled = bool(options.get(CONF_SELLING_ENABLED, True))

    if buying_enabled and caps is not None:
        if MODERN_CAPABILITY_WATCHLIST in caps:
            scopes.append(SCOPE_BUY_WATCHLIST_READ)
        if MODERN_CAPABILITY_BIDDING in caps:
            scopes.append(SCOPE_BUY_AUCTION_READ)
    if selling_enabled:
        if caps is None or MODERN_CAPABILITY_LISTINGS in caps:
            scopes.append(SCOPE_SELL_LISTING_READ)
        if caps is None or MODERN_CAPABILITY_OFFERS in caps:
            scopes.append(SCOPE_SELL_OFFER_READ)
        if caps is None or MODERN_CAPABILITY_ORDERS in caps:
            scopes.append(SCOPE_SELL_ORDER_READ)
        if caps is None or MODERN_CAPABILITY_COMMITMENTS in caps:
            scopes.append(SCOPE_SELL_COMMITMENT_READ)
    return list(dict.fromkeys(scopes))


def resolve_auth_mode(
    options: Mapping[str, Any],
    *,
    auth_mode: str | None = None,
    include_modern: bool = False,
) -> str:
    """Resolve and validate the target OAuth authorization mode."""
    raw = auth_mode if auth_mode is not None else options.get(CONF_AUTH_MODE)
    if raw is not None:
        mode = str(raw).strip()
        if mode not in AUTH_MODES:
            raise ValueError(f"Unsupported auth mode: {mode}")
        return mode
    if include_modern or options.get(CONF_MODERN_API_ENABLED):
        return AUTH_MODE_DUAL
    return AUTH_MODE_LEGACY


def infer_auth_mode(
    granted: str | set[str] | None,
    options: Mapping[str, Any] | None = None,
) -> str:
    """Infer the effective authorization mode from stored grants and options."""
    if options and options.get(CONF_AUTH_MODE) in AUTH_MODES:
        return str(options[CONF_AUTH_MODE])
    if granted is None:
        return (
            AUTH_MODE_DUAL
            if options and options.get(CONF_MODERN_API_ENABLED)
            else AUTH_MODE_LEGACY
        )
    granted_set = granted if isinstance(granted, set) else parse_scope_set(granted)
    has_legacy = CORE_SCOPE in granted_set
    has_modern = bool(granted_set & set(MODERN_READ_SCOPES))
    if not has_legacy and has_modern:
        return AUTH_MODE_MODERN_ONLY
    if has_legacy and (
        has_modern or (options and bool(options.get(CONF_MODERN_API_ENABLED)))
    ):
        return AUTH_MODE_DUAL
    return AUTH_MODE_LEGACY


def classify_grant_authorization(
    granted: str | set[str] | None,
    *,
    options: Mapping[str, Any] | None = None,
) -> AuthorizationState:
    """Classify a stored/runtime OAuth scope grant into an explicit authorization state."""
    if granted is None:
        return AuthorizationState.UNKNOWN_LEGACY_METADATA
    granted_set = granted if isinstance(granted, set) else parse_scope_set(granted)
    has_legacy = CORE_SCOPE in granted_set
    has_any_modern = bool(granted_set & set(MODERN_READ_SCOPES))
    if has_legacy:
        return (
            AuthorizationState.DUAL_AUTHORIZED
            if has_any_modern
            else AuthorizationState.EXPLICIT_LEGACY
        )
    if not has_any_modern:
        return AuthorizationState.NO_APPLICABLE_AUTH
    required = set(modern_scopes_for_options(options or {}))
    if (
        options
        and options.get(CONF_MODERN_CAPABILITIES) is None
        and not bool(options.get(CONF_SELLING_ENABLED, True))
        and bool(options.get(CONF_BUYING_ENABLED, True))
    ):
        required.update(BUYER_MODERN_READ_SCOPES)
    if SCOPE_IDENTITY_READONLY in granted_set and required.issubset(granted_set):
        return AuthorizationState.COMPLETE_MODERN
    return AuthorizationState.PARTIAL_MODERN


def has_legacy_xml_authorization(granted: str | set[str] | None) -> bool:
    """Return True only when legacy XML is authorized (or unknown legacy metadata)."""
    state = classify_grant_authorization(granted)
    return state in (
        AuthorizationState.UNKNOWN_LEGACY_METADATA,
        AuthorizationState.EXPLICIT_LEGACY,
        AuthorizationState.DUAL_AUTHORIZED,
    )


def resolve_provider_policy(
    granted: str | set[str] | None,
    *,
    options: Mapping[str, Any] | None = None,
    auth_mode: str | None = None,
    modern_api_enabled: bool | None = None,
    allow_trading_xml: bool | None = None,
    browse_enrichment_enabled: bool | None = None,
) -> ProviderPolicy:
    """Resolve runtime provider routing independently of raw CORE_SCOPE possession.

    Possession of ``CORE_SCOPE`` is required for both Trading XML and REST Browse
    ``getItem``. Explicit ``modern_only`` mode (or ``allow_trading_xml=False``)
    enforces a zero-XML policy while preserving ``CORE_SCOPE`` for REST Browse
    enrichment when granted and enabled.
    """
    auth_state = classify_grant_authorization(granted, options=options)
    granted_set = (
        set()
        if granted is None
        else (granted if isinstance(granted, set) else parse_scope_set(granted))
    )
    raw_mode = (
        auth_mode
        if auth_mode is not None
        else (options.get(CONF_AUTH_MODE) if options else None)
    )
    explicit_mode: str | None = None
    if raw_mode is not None:
        candidate = str(raw_mode).strip()
        if candidate not in AUTH_MODES:
            raise ValueError(f"Unsupported auth mode: {candidate}")
        explicit_mode = candidate

    effective_modern_enabled = (
        bool(modern_api_enabled)
        if modern_api_enabled is not None
        else bool((options or {}).get(CONF_MODERN_API_ENABLED, False))
    )
    if browse_enrichment_enabled is not None:
        browse_opt: bool | None = bool(browse_enrichment_enabled)
    elif options and CONF_BROWSE_ENRICHMENT_ENABLED in options:
        browse_opt = bool(options.get(CONF_BROWSE_ENRICHMENT_ENABLED))
    else:
        browse_opt = None

    has_core = CORE_SCOPE in granted_set
    legacy_grant_ok = auth_state in (
        AuthorizationState.UNKNOWN_LEGACY_METADATA,
        AuthorizationState.EXPLICIT_LEGACY,
        AuthorizationState.DUAL_AUTHORIZED,
    )

    if explicit_mode == AUTH_MODE_MODERN_ONLY or allow_trading_xml is False:
        return ProviderPolicy(
            auth_mode=AUTH_MODE_MODERN_ONLY,
            runtime_policy=RuntimeApiPolicy.ZERO_XML_MODERN,
            auth_state=auth_state,
            allow_modern=True,
            allow_trading_xml=False,
            allow_rest_browse=has_core and (browse_opt is not False),
        )

    if explicit_mode == AUTH_MODE_LEGACY:
        return ProviderPolicy(
            auth_mode=AUTH_MODE_LEGACY,
            runtime_policy=RuntimeApiPolicy.LEGACY_XML,
            auth_state=auth_state,
            allow_modern=False,
            allow_trading_xml=legacy_grant_ok,
            allow_rest_browse=False,
        )

    if explicit_mode == AUTH_MODE_DUAL:
        effective_allow_modern = effective_modern_enabled or auth_state in (
            AuthorizationState.COMPLETE_MODERN,
            AuthorizationState.PARTIAL_MODERN,
        )
        return ProviderPolicy(
            auth_mode=AUTH_MODE_DUAL,
            runtime_policy=(
                RuntimeApiPolicy.TRANSITIONAL_DUAL
                if legacy_grant_ok
                else RuntimeApiPolicy.ZERO_XML_MODERN
            ),
            auth_state=auth_state,
            allow_modern=effective_allow_modern,
            allow_trading_xml=legacy_grant_ok,
            allow_rest_browse=has_core and (browse_opt is not False),
        )

    # No explicit mode: preserve backward compatibility for existing callers/tests.
    if auth_state in (
        AuthorizationState.COMPLETE_MODERN,
        AuthorizationState.PARTIAL_MODERN,
    ):
        return ProviderPolicy(
            auth_mode=AUTH_MODE_MODERN_ONLY,
            runtime_policy=RuntimeApiPolicy.ZERO_XML_MODERN,
            auth_state=auth_state,
            allow_modern=True,
            allow_trading_xml=False,
            allow_rest_browse=False,
        )

    if auth_state == AuthorizationState.NO_APPLICABLE_AUTH:
        return ProviderPolicy(
            auth_mode=(
                AUTH_MODE_MODERN_ONLY if effective_modern_enabled else AUTH_MODE_LEGACY
            ),
            runtime_policy=RuntimeApiPolicy.ZERO_XML_MODERN,
            auth_state=auth_state,
            allow_modern=False,
            allow_trading_xml=False,
            allow_rest_browse=False,
        )

    if auth_state == AuthorizationState.DUAL_AUTHORIZED:
        effective_allow_modern = effective_modern_enabled
        return ProviderPolicy(
            auth_mode=AUTH_MODE_DUAL if effective_allow_modern else AUTH_MODE_LEGACY,
            runtime_policy=(
                RuntimeApiPolicy.TRANSITIONAL_DUAL
                if effective_allow_modern
                else RuntimeApiPolicy.LEGACY_XML
            ),
            auth_state=auth_state,
            allow_modern=effective_allow_modern,
            allow_trading_xml=True,
            allow_rest_browse=has_core and (browse_opt is not False),
        )

    return ProviderPolicy(
        auth_mode=AUTH_MODE_LEGACY,
        runtime_policy=RuntimeApiPolicy.LEGACY_XML,
        auth_state=auth_state,
        allow_modern=False,
        allow_trading_xml=True,
        allow_rest_browse=False,
    )


def scopes_for_options(
    options: Mapping[str, Any],
    *,
    auth_mode: str | None = None,
    include_modern: bool = False,
) -> str:
    """Return the OAuth scope string required by auth mode and enabled feature options."""
    effective_mode = resolve_auth_mode(
        options, auth_mode=auth_mode, include_modern=include_modern
    )
    if effective_mode == AUTH_MODE_LEGACY:
        scopes: list[str] = [CORE_SCOPE]
    elif effective_mode == AUTH_MODE_DUAL:
        scopes = [CORE_SCOPE, *modern_scopes_for_options(options)]
    else:
        scopes = list(modern_scopes_for_options(options))
        if bool(options.get(CONF_BROWSE_ENRICHMENT_ENABLED)) and bool(
            options.get(CONF_BUYING_ENABLED, True)
        ):
            scopes.append(CORE_SCOPE)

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
    granted: str | set[str] | None,
    options: Mapping[str, Any],
    *,
    auth_mode: str | None = None,
    include_optional_buyer: bool = True,
) -> dict[str, list[str]]:
    """Return enabled modules whose required scopes are not all granted."""
    granted_set = granted if isinstance(granted, set) else parse_scope_set(granted)
    missing: dict[str, list[str]] = {}
    explicit_mode = auth_mode if auth_mode is not None else options.get(CONF_AUTH_MODE)
    if (
        explicit_mode in (AUTH_MODE_LEGACY, AUTH_MODE_DUAL)
        and granted is not None
        and CORE_SCOPE not in granted_set
    ):
        missing[CONF_AUTH_MODE] = [CORE_SCOPE]

    want_modern = bool(options.get(CONF_MODERN_API_ENABLED)) or explicit_mode in (
        AUTH_MODE_DUAL,
        AUTH_MODE_MODERN_ONLY,
    )
    if want_modern:
        absent_modern = [
            scope
            for scope in modern_scopes_for_options(options)
            if scope not in granted_set
            and (include_optional_buyer or scope not in BUYER_MODERN_READ_SCOPES)
        ]
        if absent_modern:
            missing[CONF_MODERN_API_ENABLED] = absent_modern
    if (
        explicit_mode == AUTH_MODE_MODERN_ONLY
        and bool(options.get(CONF_BROWSE_ENRICHMENT_ENABLED))
        and bool(options.get(CONF_BUYING_ENABLED, True))
        and granted is not None
        and CORE_SCOPE not in granted_set
    ):
        missing[CONF_BROWSE_ENRICHMENT_ENABLED] = [CORE_SCOPE]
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


def scopes_for_config_authorization(
    *,
    is_reauth: bool,
    flow_data: Mapping[str, Any],
    default_options: Mapping[str, Any],
    reauth_entry: Any | None = None,
) -> str:
    """Build OAuth scopes for a config-flow authorize or reauth attempt."""
    requested_mode = flow_data.get(CONF_AUTH_MODE)
    options_patch: dict[str, Any] = {}
    if CONF_BROWSE_ENRICHMENT_ENABLED in flow_data:
        options_patch[CONF_BROWSE_ENRICHMENT_ENABLED] = bool(
            flow_data[CONF_BROWSE_ENRICHMENT_ENABLED]
        )
    if CONF_MODERN_CAPABILITIES in flow_data:
        options_patch[CONF_MODERN_CAPABILITIES] = flow_data[CONF_MODERN_CAPABILITIES]
    if not is_reauth:
        mode = requested_mode or AUTH_MODE_LEGACY
        options = {**default_options, CONF_AUTH_MODE: mode, **options_patch}
        return scopes_for_options(options, auth_mode=mode)
    entry = reauth_entry
    pending = (entry.data or {}).get(CONF_PENDING_OPTIONS) if entry else None
    if isinstance(pending, Mapping):
        options = {**default_options, **pending, **options_patch}
    else:
        options = {
            **default_options,
            **dict(getattr(entry, "options", {}) or {}),
            **options_patch,
        }
    scopes_stored = entry.data.get(CONF_OAUTH_SCOPES) if entry else None
    mode = requested_mode or infer_auth_mode(scopes_stored, options)
    return scopes_for_options(options, auth_mode=mode)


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
