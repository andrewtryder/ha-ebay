"""Regression tests for optional buyer scopes, token-scope detection, BuyerDataProvider, and modern_only mode."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, UTC
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ebay.account_identity import (
    AccountBindingState,
    AccountIdentifierType,
    AccountIdentity,
    AccountIdentityProvenance,
)
from custom_components.ebay.api import EbayApiClient
from custom_components.ebay.clients.buyer_provider import (
    BuyerDataResult,
    TradingXmlBuyerProvider,
)
from custom_components.ebay.clients.errors import (
    EbayGraphQLPermissionError,
    EbayTradingOperationUnavailableError,
)
from custom_components.ebay.clients.resilience import BoundedRetryPolicy
from custom_components.ebay.clients.scopes import (
    CORE_SCOPE,
    SCOPE_ANALYTICS_READONLY,
    SCOPE_BUY_AUCTION_READ,
    SCOPE_BUY_WATCHLIST_READ,
    SCOPE_FULFILLMENT_READONLY,
    SCOPE_IDENTITY_READONLY,
    SCOPE_SELL_COMMITMENT_READ,
    SCOPE_SELL_LISTING_READ,
    SCOPE_SELL_OFFER_READ,
    SCOPE_SELL_ORDER_READ,
    default_modern_capabilities_for_grant,
    format_modern_only_loss_summary,
    has_buyer_modern_scopes,
    join_scopes,
    missing_scopes_for_options,
    modern_only_disables_buying,
    modern_only_lost_functionality,
    modern_scopes_for_options,
    resolve_effective_granted_scopes,
    scopes_for_options,
)
from custom_components.ebay.config_flow import EbayConfigFlow
from custom_components.ebay.const import (
    AUTH_MODE_DUAL,
    AUTH_MODE_MODERN_ONLY,
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_IDENTITY,
    CONF_AUTH_MODE,
    CONF_BROWSE_ENRICHMENT_ENABLED,
    CONF_BUYING_ENABLED,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_ENVIRONMENT,
    CONF_MODERN_API_ENABLED,
    CONF_MODERN_CAPABILITIES,
    CONF_OAUTH_SCOPES,
    CONF_PENDING_OPTIONS,
    CONF_POLL_INTERVAL,
    CONF_RUNAME,
    CONF_SELLING_ENABLED,
    CONF_SITE_ID,
    DEFAULT_MODERN_CAPABILITIES,
    DEFAULT_OPTIONS,
    DOMAIN,
    ENV_PRODUCTION,
    MODERN_CAPABILITY_BIDDING,
    MODERN_CAPABILITY_COMMITMENTS,
    MODERN_CAPABILITY_LISTINGS,
    MODERN_CAPABILITY_OFFERS,
    MODERN_CAPABILITY_ORDERS,
    MODERN_CAPABILITY_WATCHLIST,
    SECTION_BUYING,
    SECTION_SELLING,
)
from custom_components.ebay.coordinator import EbayDataUpdateCoordinator
from custom_components.ebay.event import EVENTS, EbayActivityEvent
from custom_components.ebay.options_flow import (
    EbayOptionsFlow,
    _AUTH_MODE_LABELS,
    _auth_mode_select_options,
)
from custom_components.ebay.repairs import async_sync_repair_issues
from custom_components.ebay.sections import enabled_sections_for_options

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

EIGHT_GRANTED_SCOPES = join_scopes(
    (
        CORE_SCOPE,
        SCOPE_IDENTITY_READONLY,
        SCOPE_SELL_LISTING_READ,
        SCOPE_SELL_OFFER_READ,
        SCOPE_SELL_ORDER_READ,
        SCOPE_SELL_COMMITMENT_READ,
        SCOPE_FULFILLMENT_READONLY,
        SCOPE_ANALYTICS_READONLY,
    )
)


def _client(*, buyer_provider: Any = None) -> EbayApiClient:
    client = EbayApiClient(
        MagicMock(),
        environment=ENV_PRODUCTION,
        client_id="client-id",
        client_secret="client-secret",
        runame="runame",
        refresh_token="refresh-token",
        site_id="0",
        retry_policy=BoundedRetryPolicy(base_delay=0),
        buyer_provider=buyer_provider,
    )
    client.async_get_access_token = AsyncMock(return_value="access-token")
    client.async_refresh_access_token = AsyncMock(return_value="fresh-token")
    return client


def _sample_item(kind: str, item_id: str, **overrides: Any) -> dict[str, Any]:
    end_time = datetime.now(UTC) + timedelta(hours=3)
    base: dict[str, Any] = {
        "kind": kind,
        "item_id": item_id,
        "title": f"Item {item_id}",
        "listing_type": "FixedPriceItem",
        "end_time": end_time,
        "seconds_left": 10800,
        "time_left": "3h 0m",
        "current_price": 30.0,
        "currency": "USD",
        "bid_count": 0,
        "watchers": None,
        "views": None,
        "analytics_views_30d": None,
        "offers": None,
        "questions": None,
        "quantity": 1,
        "quantity_available": 1,
        "quantity_sold": 0,
        "max_bid": None,
        "winning": None,
        "url": f"https://www.ebay.com/itm/{item_id}",
        "image": None,
    }
    base.update(overrides)
    return base


def test_buyer_scopes_optional_and_off_by_default() -> None:
    """Buyer GraphQL scopes are omitted by default in both dual and modern_only modes."""
    for mode in (AUTH_MODE_DUAL, AUTH_MODE_MODERN_ONLY):
        requested = scopes_for_options(
            {CONF_BUYING_ENABLED: True, CONF_SELLING_ENABLED: True},
            auth_mode=mode,
        ).split()
        assert SCOPE_BUY_WATCHLIST_READ not in requested
        assert SCOPE_BUY_AUCTION_READ not in requested
        assert SCOPE_IDENTITY_READONLY in requested
        assert SCOPE_SELL_LISTING_READ in requested
        assert SCOPE_SELL_OFFER_READ in requested
        assert SCOPE_SELL_ORDER_READ in requested
        assert SCOPE_SELL_COMMITMENT_READ in requested

    assert DEFAULT_MODERN_CAPABILITIES == (
        MODERN_CAPABILITY_LISTINGS,
        MODERN_CAPABILITY_OFFERS,
        MODERN_CAPABILITY_ORDERS,
        MODERN_CAPABILITY_COMMITMENTS,
    )
    assert modern_scopes_for_options(
        {
            CONF_BUYING_ENABLED: True,
            CONF_SELLING_ENABLED: True,
            CONF_MODERN_CAPABILITIES: [
                MODERN_CAPABILITY_WATCHLIST,
                MODERN_CAPABILITY_BIDDING,
                MODERN_CAPABILITY_LISTINGS,
            ],
        }
    ) == [
        SCOPE_IDENTITY_READONLY,
        SCOPE_BUY_WATCHLIST_READ,
        SCOPE_BUY_AUCTION_READ,
        SCOPE_SELL_LISTING_READ,
    ]
    assert has_buyer_modern_scopes(EIGHT_GRANTED_SCOPES) is False
    assert (
        has_buyer_modern_scopes(
            f"{EIGHT_GRANTED_SCOPES} {SCOPE_BUY_WATCHLIST_READ} {SCOPE_BUY_AUCTION_READ}"
        )
        is True
    )
    assert modern_only_disables_buying(None) is True
    assert modern_only_disables_buying([MODERN_CAPABILITY_LISTINGS]) is True
    assert (
        modern_only_disables_buying(
            [MODERN_CAPABILITY_WATCHLIST, MODERN_CAPABILITY_BIDDING]
        )
        is False
    )
    assert (
        modern_only_disables_buying(
            f"{SCOPE_BUY_WATCHLIST_READ} {SCOPE_BUY_AUCTION_READ}"
        )
        is False
    )


def test_resolve_effective_granted_scopes_prefers_token_response() -> None:
    """Token-response scopes override stale stored CONF_OAUTH_SCOPES."""
    assert resolve_effective_granted_scopes(
        EIGHT_GRANTED_SCOPES,
        {
            "access_token": "tok",
            "scope": f"{EIGHT_GRANTED_SCOPES} {SCOPE_BUY_WATCHLIST_READ}",
        },
    ) == join_scopes(set(EIGHT_GRANTED_SCOPES.split()) | {SCOPE_BUY_WATCHLIST_READ})
    assert (
        resolve_effective_granted_scopes(EIGHT_GRANTED_SCOPES, {})
        == EIGHT_GRANTED_SCOPES
    )
    assert (
        resolve_effective_granted_scopes(EIGHT_GRANTED_SCOPES, {"scope": "   "})
        == EIGHT_GRANTED_SCOPES
    )
    assert resolve_effective_granted_scopes(None, None) is None


async def test_eight_scope_dual_mode_routes_seller_modern_and_buyer_xml_with_zero_repairs(
    hass: HomeAssistant,
) -> None:
    """With the 8 granted scopes, seller uses modern APIs, buyer uses Trading XML, and 0 repairs are raised."""
    client = _client()
    client._fetch_buying_pages = AsyncMock(
        return_value=(
            {"w1": _sample_item("watched", "w1")},
            {"b1": _sample_item("bidding", "b1", max_bid=45.0, winning=True)},
            False,
            False,
        )
    )
    client.async_fetch_modern_watchlist = AsyncMock(
        side_effect=AssertionError("userWatchList must not run without buyer scope")
    )
    client.async_fetch_modern_bidding = AsyncMock(
        side_effect=AssertionError(
            "userBiddingActivity must not run without buyer scope"
        )
    )
    client.async_fetch_modern_selling_listings = AsyncMock(
        return_value=({"s1": _sample_item("selling", "s1")}, False)
    )
    client.async_fetch_modern_sold_unsold_classification = AsyncMock(
        return_value=({"s2": "sold"}, 1, 0, False)
    )
    client.async_fetch_modern_active_offers = AsyncMock(return_value=({"s1": 1}, False))
    client._fetch_seller_list_views = AsyncMock(return_value=({"s1": 9}, False))

    payload = await client.async_fetch_data(
        buying_enabled=True,
        selling_enabled=True,
        analytics_enabled=False,
        auth_mode=AUTH_MODE_DUAL,
        modern_api_enabled=True,
        ending_soon_threshold_seconds=3600,
        granted_scopes=EIGHT_GRANTED_SCOPES,
        sections={SECTION_BUYING, SECTION_SELLING},
    )

    assert payload["section_providers"] == {
        "watched": "trading_xml",
        "bidding": "trading_xml",
        "selling": "graphql",
        "sold_unsold": "graphql",
        "views": "trading_xml",
        "active_offers": "graphql",
    }
    assert payload["partial_failures"] == []
    assert payload["missing_scopes"] == {}
    assert payload["missing_scope_features"] == []
    assert set(payload["watched"]) == {"w1"}
    assert set(payload["bidding"]) == {"b1"}
    assert set(payload["selling"]) == {"s1"}

    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="eight_scope_entry",
        data={
            CONF_ENVIRONMENT: ENV_PRODUCTION,
            CONF_SITE_ID: "0",
            CONF_OAUTH_SCOPES: EIGHT_GRANTED_SCOPES,
        },
        options={
            **DEFAULT_OPTIONS,
            CONF_AUTH_MODE: AUTH_MODE_DUAL,
            CONF_MODERN_API_ENABLED: True,
        },
    )
    entry.add_to_hass(hass)
    coordinator = MagicMock()
    coordinator._repair_streaks = {}
    coordinator._repair_streaks_dirty = False
    coordinator.options = dict(entry.options)
    await async_sync_repair_issues(
        hass,
        entry,
        coordinator,
        payload,
        refreshed_sections={SECTION_BUYING, SECTION_SELLING},
    )
    from homeassistant.helpers import issue_registry as ir

    reg = ir.async_get(hass)
    assert [
        issue
        for issue in reg.issues.values()
        if issue.domain == DOMAIN and issue.issue_id.startswith(entry.entry_id)
    ] == []


def test_runtime_token_response_scope_detection_controls_buyer_graphql_vs_xml() -> None:
    """Buyer GraphQL runs iff resolved token-response scopes include buyer scopes; otherwise Trading XML runs."""
    # Case 1: oauth_session.token["scope"] has buyer scopes even if passed granted_scopes omitted them
    client = _client()
    client._oauth_session = MagicMock()
    client._oauth_session.token = {
        "access_token": "tok",
        "scope": f"{EIGHT_GRANTED_SCOPES} {SCOPE_BUY_WATCHLIST_READ} {SCOPE_BUY_AUCTION_READ}",
    }
    client.async_fetch_modern_watchlist = AsyncMock(
        return_value=({"w1": _sample_item("watched", "w1")}, False)
    )
    client.async_fetch_modern_bidding = AsyncMock(
        return_value=({"b1": _sample_item("bidding", "b1", winning=True)}, False)
    )
    client._fetch_buying_pages = AsyncMock(
        side_effect=AssertionError(
            "Trading XML must not run when token has buyer scopes"
        )
    )

    payload = asyncio.run(
        client.async_fetch_data(
            buying_enabled=True,
            selling_enabled=False,
            analytics_enabled=False,
            auth_mode=AUTH_MODE_DUAL,
            modern_api_enabled=True,
            ending_soon_threshold_seconds=3600,
            granted_scopes=EIGHT_GRANTED_SCOPES,
            sections={SECTION_BUYING},
        )
    )
    assert payload["section_providers"]["watched"] == "graphql"
    assert payload["section_providers"]["bidding"] == "graphql"
    client.async_fetch_modern_watchlist.assert_awaited_once()
    client.async_fetch_modern_bidding.assert_awaited_once()

    # Case 2: _store_access_token records _token_response_scopes without buyer scopes -> Trading XML
    client2 = _client()
    client2._store_access_token(
        {
            "access_token": "tok2",
            "expires_in": 7200,
            "scope": EIGHT_GRANTED_SCOPES,
        }
    )
    client2._fetch_buying_pages = AsyncMock(
        return_value=(
            {"w2": _sample_item("watched", "w2")},
            {"b2": _sample_item("bidding", "b2")},
            False,
            False,
        )
    )
    client2.async_fetch_modern_watchlist = AsyncMock(
        side_effect=AssertionError(
            "Must not call GraphQL watchlist without buyer scope"
        )
    )
    payload2 = asyncio.run(
        client2.async_fetch_data(
            buying_enabled=True,
            selling_enabled=False,
            analytics_enabled=False,
            auth_mode=AUTH_MODE_DUAL,
            modern_api_enabled=True,
            ending_soon_threshold_seconds=3600,
            granted_scopes=None,
            sections={SECTION_BUYING},
        )
    )
    assert payload2["section_providers"]["watched"] == "trading_xml"
    assert payload2["section_providers"]["bidding"] == "trading_xml"
    assert payload2["partial_failures"] == []


def test_trading_xml_buyer_provider_denial_and_swappable_custom_provider() -> None:
    """TradingXmlBuyerProvider handles decommission denials and EbayApiClient accepts a custom BuyerDataProvider."""
    client = _client()
    client._fetch_buying_pages = AsyncMock(
        side_effect=EbayTradingOperationUnavailableError(
            "retired", status=410, call_name="GetMyeBayBuying", permanent=True
        )
    )
    provider = TradingXmlBuyerProvider(client)
    res = asyncio.run(provider.async_fetch_buying())
    assert res.watched_provider == "unavailable"
    assert res.bidding_provider == "unavailable"
    assert res.watched_truncated is True
    assert res.bidding_truncated is True
    assert res.partial_failures == ("buying_trading_unavailable",)
    assert (
        client.capability_cache.fallback_reasons["watched"]
        == "operation_decommissioned"
    )

    # Cached denial short-circuits without calling _fetch_buying_pages again
    client.capability_cache.mark_denied(
        "trading:GetMyeBayBuying",
        "operation_decommissioned",
        environment=ENV_PRODUCTION,
        site_id="0",
    )
    client._fetch_buying_pages.reset_mock()
    res_cached = asyncio.run(provider.async_fetch_buying())
    client._fetch_buying_pages.assert_not_awaited()
    assert res_cached.partial_failures == ("buying_trading_unavailable",)

    # Swappable custom BuyerDataProvider replaces Trading XML cleanly
    custom = MagicMock()
    custom.async_fetch_buying = AsyncMock(
        return_value=BuyerDataResult(
            watched={"w9": _sample_item("watched", "w9")},
            bidding={},
            watched_truncated=False,
            bidding_truncated=False,
            watched_provider="custom_rest",
            bidding_provider="custom_rest",
        )
    )
    swapped_client = _client(buyer_provider=custom)
    swapped_client._fetch_buying_pages = AsyncMock(
        side_effect=AssertionError(
            "Trading XML must not run when custom provider is injected"
        )
    )
    payload = asyncio.run(
        swapped_client.async_fetch_data(
            buying_enabled=True,
            selling_enabled=False,
            analytics_enabled=False,
            ending_soon_threshold_seconds=3600,
            granted_scopes=CORE_SCOPE,
            sections={SECTION_BUYING},
        )
    )
    assert payload["section_providers"] == {
        "watched": "custom_rest",
        "bidding": "custom_rest",
    }
    assert set(payload["watched"]) == {"w9"}


def test_graphql_403_buyer_fallback_respects_dual_vs_modern_only() -> None:
    """GraphQL 403 on buyer calls falls back to Trading XML in dual mode and raises in modern_only."""
    dual_client = _client()
    dual_client.async_fetch_modern_watchlist = AsyncMock(
        side_effect=EbayGraphQLPermissionError("forbidden")
    )
    dual_client.async_fetch_modern_bidding = AsyncMock(
        side_effect=EbayGraphQLPermissionError("forbidden")
    )
    dual_client._fetch_buying_pages = AsyncMock(
        return_value=({"w1": _sample_item("watched", "w1")}, {}, False, False)
    )
    scopes_with_buyer = (
        f"{EIGHT_GRANTED_SCOPES} {SCOPE_BUY_WATCHLIST_READ} {SCOPE_BUY_AUCTION_READ}"
    )
    payload = asyncio.run(
        dual_client.async_fetch_data(
            buying_enabled=True,
            selling_enabled=False,
            analytics_enabled=False,
            auth_mode=AUTH_MODE_DUAL,
            modern_api_enabled=True,
            ending_soon_threshold_seconds=3600,
            granted_scopes=scopes_with_buyer,
            sections={SECTION_BUYING},
        )
    )
    assert payload["section_providers"] == {
        "watched": "trading_xml",
        "bidding": "trading_xml",
    }

    mod_client = _client()
    mod_client.async_fetch_modern_watchlist = AsyncMock(
        side_effect=EbayGraphQLPermissionError("forbidden")
    )
    with pytest.raises(EbayGraphQLPermissionError):
        asyncio.run(
            mod_client.async_fetch_data(
                buying_enabled=True,
                selling_enabled=False,
                analytics_enabled=False,
                auth_mode=AUTH_MODE_MODERN_ONLY,
                modern_api_enabled=True,
                ending_soon_threshold_seconds=3600,
                granted_scopes=scopes_with_buyer,
                sections={SECTION_BUYING},
            )
        )


def test_missing_scopes_for_options_suppresses_optional_buyer_when_xml_available() -> (
    None
):
    """Optional buyer scopes never raise runtime missing_scopes when Trading XML fallback is active."""
    opts = {
        CONF_BUYING_ENABLED: True,
        CONF_SELLING_ENABLED: True,
        CONF_AUTH_MODE: AUTH_MODE_DUAL,
        CONF_MODERN_API_ENABLED: True,
        CONF_MODERN_CAPABILITIES: [
            MODERN_CAPABILITY_WATCHLIST,
            MODERN_CAPABILITY_BIDDING,
            MODERN_CAPABILITY_LISTINGS,
        ],
    }
    assert (
        missing_scopes_for_options(
            EIGHT_GRANTED_SCOPES,
            opts,
            auth_mode=AUTH_MODE_DUAL,
            include_optional_buyer=False,
        )
        == {}
    )
    # Options flow still prompts reauth if the user explicitly selected watchlist/bidding
    assert CONF_MODERN_API_ENABLED in missing_scopes_for_options(
        EIGHT_GRANTED_SCOPES,
        opts,
        auth_mode=AUTH_MODE_DUAL,
        include_optional_buyer=True,
    )


async def test_modern_only_mode_turns_off_buying_entities_without_growth_check_scopes(
    hass: HomeAssistant,
) -> None:
    """In modern_only mode without Growth Check buyer scopes, buying requires explicit confirmation to disable and is never silently flipped."""
    # 1. Config flow onboarding in modern_only prompts confirmation before disabling buying
    flow = EbayConfigFlow()
    flow.hass = hass
    flow.context = {"source": "user"}
    confirm_step = await flow.async_step_credentials(
        {
            CONF_ENVIRONMENT: ENV_PRODUCTION,
            CONF_CLIENT_ID: "app-mod-1",
            CONF_CLIENT_SECRET: "sec-mod-1",
            CONF_RUNAME: "App-Mod-Runame-PRD-1",
            CONF_SITE_ID: "0",
            CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
        }
    )
    assert confirm_step["type"] == "menu"
    assert confirm_step["step_id"] == "confirm_modern_only"
    assert (
        "Watchlist and bidding"
        in confirm_step["description_placeholders"]["lost_functionality_summary"]
    )
    await flow.async_step_confirm_modern_only_continue()
    assert SCOPE_BUY_WATCHLIST_READ not in flow._requested_scopes
    assert SCOPE_BUY_AUCTION_READ not in flow._requested_scopes

    modern_identity = AccountIdentity(
        environment=ENV_PRODUCTION,
        client_id="app-mod-1",
        account_id="MOD-USER-8",
        identifier_type=AccountIdentifierType.MODERN_USER_ID,
        username="modern_seller_8",
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.AUTHENTICATED_REST_IDENTITY,
        verified_at=datetime.now(UTC),
        modern_user_id="MOD-USER-8",
    )
    eight_without_core = join_scopes(
        (
            SCOPE_IDENTITY_READONLY,
            SCOPE_SELL_LISTING_READ,
            SCOPE_SELL_OFFER_READ,
            SCOPE_SELL_ORDER_READ,
            SCOPE_SELL_COMMITMENT_READ,
            SCOPE_FULFILLMENT_READONLY,
            SCOPE_ANALYTICS_READONLY,
        )
    )
    with patch(
        "custom_components.ebay.config_flow.async_verify_authenticated_account",
        AsyncMock(return_value=modern_identity),
    ):
        created = await flow.async_oauth_create_entry(
            {
                "auth_implementation": f"{DOMAIN}:{ENV_PRODUCTION}:app-mod-1",
                "token": {
                    "access_token": "acc",
                    "refresh_token": "ref",
                    "expires_in": 7200,
                    "scope": eight_without_core,
                },
            }
        )
    assert created["type"] == "create_entry"
    assert created["options"][CONF_AUTH_MODE] == AUTH_MODE_MODERN_ONLY
    assert created["options"][CONF_BUYING_ENABLED] is False

    # 2. Options flow: Buying & alerts rejects enabling buying in modern_only without Growth Check scopes
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="mod_only_no_buyer",
        unique_id=f"{ENV_PRODUCTION}:MOD-USER-8",
        title="eBay (modern_seller_8)",
        version=5,
        data=dict(created["data"]),
        options=dict(created["options"]),
    )
    entry.add_to_hass(hass)
    opt_flow = EbayOptionsFlow(entry)
    opt_flow.hass = hass
    buying_err = await opt_flow.async_step_buying_alerts(
        {
            CONF_BUYING_ENABLED: True,
            "ending_soon_threshold": 60,
        }
    )
    assert buying_err["errors"] == {
        CONF_BUYING_ENABLED: "modern_only_buying_requires_growth_check"
    }

    # 3. async_setup_entry respects confirmed buying_enabled=False and turns off watchlist/bid entities
    hass.config.components.add("frontend")
    hass.config.components.add("my")
    assert await async_setup_component(hass, "calendar", {})
    assert await async_setup_component(hass, "event", {})

    now = datetime.now(UTC)
    seller_payload = {
        "watched": {},
        "bidding": {},
        "selling": {"s1": _sample_item("selling", "s1")},
        "seller_ops": {},
        "selling_classification": {},
        "sold_item_ids": [],
        "unsold_item_ids": [],
        "summary": {
            "active_selling_items": 1,
            "watched_items": 0,
            "bidding_items": 0,
            "watched_ending_soon": 0,
            "selling_ending_soon": 0,
            "selling_total_bids": 0,
            "selling_total_offers": 0,
            "active_listings_quantity_sold": 0,
            "sold_items_count": 0,
            "unsold_items_count": 0,
            "selling_total_watchers": None,
            "selling_total_views": None,
            "items_ending_soon": [],
            "items_with_offers": [],
            "items_with_bids": [],
            "items_with_questions": [],
            "highest_watcher_count_item": None,
            "highest_view_count_item": None,
            "section_providers": {"selling": "graphql"},
        },
        "last_update": now,
        "last_successful_update": now,
        "partial_failures": [],
        "truncated_collections": {},
        "api_warnings": [],
        "partial_failure_details": [],
        "last_api_failure": None,
        "missing_scopes": {},
        "missing_scope_features": [],
        "section_last_fetched": {"selling": now},
        "section_last_attempt": {"selling": now},
        "section_last_success": {"selling": now},
        "sold_unsold_last_fetched": None,
        "section_providers": {"selling": "graphql"},
        "refreshed_sections": ["selling"],
    }
    with patch(
        "custom_components.ebay.api.EbayApiClient.async_fetch_data",
        AsyncMock(return_value=seller_payload),
    ) as mock_fetch:
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()

    assert mock_fetch.await_args.kwargs["buying_enabled"] is False
    assert enabled_sections_for_options(entry.runtime_data.options) == {SECTION_SELLING}

    ent_reg = er.async_get(hass)
    entry_entities = er.async_entries_for_config_entry(ent_reg, entry.entry_id)
    sensor_unique_ids = {
        entity.unique_id for entity in entry_entities if entity.domain == "sensor"
    }
    assert f"{entry.entry_id}_watched_items" not in sensor_unique_ids
    assert f"{entry.entry_id}_bidding_items" not in sensor_unique_ids
    assert f"{entry.entry_id}_watched_ending_soon" not in sensor_unique_ids
    assert f"{entry.entry_id}_active_selling_items" in sensor_unique_ids

    # Calendar and Event entities for watching/bidding are marked unavailable
    watched_cal = hass.states.get(
        ent_reg.async_get_entity_id(
            "calendar", DOMAIN, f"{entry.entry_id}_watched_items"
        )
    )
    bidding_cal = hass.states.get(
        ent_reg.async_get_entity_id(
            "calendar", DOMAIN, f"{entry.entry_id}_bidding_items"
        )
    )
    watching_evt = hass.states.get(
        ent_reg.async_get_entity_id(
            "event", DOMAIN, f"{entry.entry_id}_watching_activity"
        )
    )
    bidding_evt = hass.states.get(
        ent_reg.async_get_entity_id(
            "event", DOMAIN, f"{entry.entry_id}_bidding_activity"
        )
    )
    selling_evt = hass.states.get(
        ent_reg.async_get_entity_id(
            "event", DOMAIN, f"{entry.entry_id}_selling_activity"
        )
    )
    assert watched_cal is not None and watched_cal.state == "unavailable"
    assert bidding_cal is not None and bidding_cal.state == "unavailable"
    assert watching_evt is not None and watching_evt.state == "unavailable"
    assert bidding_evt is not None and bidding_evt.state == "unavailable"
    assert selling_evt is not None and selling_evt.state != "unavailable"

    # 4. If buying_enabled=True in modern_only without buyer scopes, async_setup_entry does NOT silently disable buying
    entry_unconfirmed = MockConfigEntry(
        domain=DOMAIN,
        entry_id="mod_only_unconfirmed_buy",
        unique_id=f"{ENV_PRODUCTION}:MOD-USER-UNCONF",
        title="eBay (modern_seller_8)",
        version=5,
        data=dict(created["data"]),
        options={**created["options"], CONF_BUYING_ENABLED: True},
    )
    entry_unconfirmed.add_to_hass(hass)
    with patch(
        "custom_components.ebay.api.EbayApiClient.async_fetch_data",
        AsyncMock(return_value=seller_payload),
    ) as mock_fetch_unconf:
        assert await hass.config_entries.async_setup(entry_unconfirmed.entry_id) is True
        await hass.async_block_till_done()

    assert mock_fetch_unconf.await_args.kwargs["buying_enabled"] is True
    assert entry_unconfirmed.runtime_data.options[CONF_BUYING_ENABLED] is True
    assert SECTION_BUYING in enabled_sections_for_options(
        entry_unconfirmed.runtime_data.options
    )


def test_event_entity_available_respects_buying_enabled() -> None:
    """EbayActivityEvent marks watching/bidding events unavailable when buying_enabled is False."""
    coord = MagicMock(spec=EbayDataUpdateCoordinator)
    coord.last_update_success = True
    coord.options = {CONF_BUYING_ENABLED: False}
    entry = MagicMock(entry_id="e1")
    watch_desc = next(d for d in EVENTS if d.kind == "watching")
    sell_desc = next(d for d in EVENTS if d.kind == "selling")
    assert EbayActivityEvent(coord, entry, watch_desc).available is False
    assert EbayActivityEvent(coord, entry, sell_desc).available is True
    coord.options = {CONF_BUYING_ENABLED: True}
    assert EbayActivityEvent(coord, entry, watch_desc).available is True


async def test_coordinator_reads_scopes_from_entry_token_response(
    hass: HomeAssistant,
) -> None:
    """Coordinator passes token-response scopes to api.async_fetch_data."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="coord_token_scopes",
        data={
            CONF_ENVIRONMENT: ENV_PRODUCTION,
            CONF_CLIENT_ID: "cid",
            CONF_CLIENT_SECRET: "csec",
            CONF_RUNAME: "runame",
            CONF_SITE_ID: "0",
            CONF_OAUTH_SCOPES: CORE_SCOPE,
            "token": {
                "access_token": "tok",
                "refresh_token": "ref",
                "expires_in": 7200,
                "scope": EIGHT_GRANTED_SCOPES,
            },
        },
        options={
            **DEFAULT_OPTIONS,
            CONF_AUTH_MODE: AUTH_MODE_DUAL,
            CONF_MODERN_API_ENABLED: True,
        },
    )
    entry.add_to_hass(hass)
    api = MagicMock()
    now = datetime.now(UTC)
    api.async_fetch_data = AsyncMock(
        return_value={
            "watched": {},
            "bidding": {},
            "selling": {},
            "seller_ops": {},
            "selling_classification": {},
            "sold_item_ids": [],
            "unsold_item_ids": [],
            "summary": {},
            "last_update": now,
            "last_successful_update": now,
            "partial_failures": [],
            "truncated_collections": {},
            "api_warnings": [],
            "partial_failure_details": [],
            "last_api_failure": None,
            "missing_scopes": {},
            "missing_scope_features": [],
            "section_last_fetched": {},
            "section_last_attempt": {},
            "section_last_success": {},
            "sold_unsold_last_fetched": None,
            "section_providers": {},
            "refreshed_sections": ["buying", "selling"],
        }
    )
    coord = EbayDataUpdateCoordinator(hass, entry, api, dict(entry.options))
    await coord._async_update_data()
    assert api.async_fetch_data.await_args.kwargs["granted_scopes"] == join_scopes(
        parse_scope_set_helper(EIGHT_GRANTED_SCOPES)
    )


def parse_scope_set_helper(raw: str) -> list[str]:
    return sorted(raw.split())


def test_default_modern_capabilities_and_recommended_dual_defaults() -> None:
    """New setups default to recommended dual mode and preserve already-granted buyer scopes."""
    assert default_modern_capabilities_for_grant(None) == list(
        DEFAULT_MODERN_CAPABILITIES
    )
    assert default_modern_capabilities_for_grant(EIGHT_GRANTED_SCOPES) == list(
        DEFAULT_MODERN_CAPABILITIES
    )
    assert default_modern_capabilities_for_grant(
        f"{EIGHT_GRANTED_SCOPES} {SCOPE_BUY_WATCHLIST_READ}"
    ) == [
        MODERN_CAPABILITY_WATCHLIST,
        *DEFAULT_MODERN_CAPABILITIES,
    ]
    assert default_modern_capabilities_for_grant(
        f"{EIGHT_GRANTED_SCOPES} {SCOPE_BUY_WATCHLIST_READ} {SCOPE_BUY_AUCTION_READ}"
    ) == [
        MODERN_CAPABILITY_WATCHLIST,
        MODERN_CAPABILITY_BIDDING,
        *DEFAULT_MODERN_CAPABILITIES,
    ]

    assert "Recommended" in _AUTH_MODE_LABELS[AUTH_MODE_DUAL]
    mode_options = _auth_mode_select_options()
    assert mode_options[0]["value"] == AUTH_MODE_DUAL

    flow = EbayConfigFlow()
    schema = flow._credentials_schema({})
    auth_key = next(k for k in schema.schema if k == CONF_AUTH_MODE)
    assert auth_key.default() == AUTH_MODE_DUAL

    losses = modern_only_lost_functionality(
        {CONF_BUYING_ENABLED: True, CONF_SELLING_ENABLED: True},
        list(DEFAULT_MODERN_CAPABILITIES),
        previous_auth_mode=AUTH_MODE_DUAL,
    )
    assert losses == ["buying", "seller_xml_telemetry"]
    summary = format_modern_only_loss_summary(losses)
    assert "Watchlist and bidding" in summary
    assert "GetSellerList.HitCount" in summary
    assert (
        modern_only_lost_functionality(
            {CONF_BUYING_ENABLED: True, CONF_SELLING_ENABLED: False},
            [MODERN_CAPABILITY_WATCHLIST, MODERN_CAPABILITY_BIDDING],
            previous_auth_mode=AUTH_MODE_DUAL,
        )
        == []
    )


def test_independent_optional_buyer_graphql_activation() -> None:
    """Watchlist and bidding activate GraphQL independently based on granted token scopes."""
    # Watchlist scope only -> watched via GraphQL, bidding via Trading XML
    c_watch = _client()
    c_watch.async_fetch_modern_watchlist = AsyncMock(
        return_value=({"w1": _sample_item("watched", "w1")}, False)
    )
    c_watch.async_fetch_modern_bidding = AsyncMock(
        side_effect=AssertionError("Must not call GraphQL bidding without scope")
    )
    c_watch._fetch_buying_pages = AsyncMock(
        return_value=(
            {},
            {"b1": _sample_item("bidding", "b1", max_bid=25.0, winning=True)},
            False,
            False,
        )
    )
    p_watch = asyncio.run(
        c_watch.async_fetch_data(
            buying_enabled=True,
            selling_enabled=False,
            analytics_enabled=False,
            auth_mode=AUTH_MODE_DUAL,
            modern_api_enabled=True,
            ending_soon_threshold_seconds=3600,
            granted_scopes=f"{EIGHT_GRANTED_SCOPES} {SCOPE_BUY_WATCHLIST_READ}",
            sections={SECTION_BUYING},
        )
    )
    assert p_watch["section_providers"] == {
        "watched": "graphql",
        "bidding": "trading_xml",
    }
    assert p_watch["partial_failures"] == []
    assert set(p_watch["watched"]) == {"w1"}
    assert set(p_watch["bidding"]) == {"b1"}

    # Bidding scope only -> watched via Trading XML, bidding via GraphQL
    c_bid = _client()
    c_bid.async_fetch_modern_watchlist = AsyncMock(
        side_effect=AssertionError("Must not call GraphQL watchlist without scope")
    )
    c_bid.async_fetch_modern_bidding = AsyncMock(
        return_value=({"b2": _sample_item("bidding", "b2", winning=False)}, False)
    )
    c_bid._fetch_buying_pages = AsyncMock(
        return_value=({"w2": _sample_item("watched", "w2")}, {}, False, False)
    )
    p_bid = asyncio.run(
        c_bid.async_fetch_data(
            buying_enabled=True,
            selling_enabled=False,
            analytics_enabled=False,
            auth_mode=AUTH_MODE_DUAL,
            modern_api_enabled=True,
            ending_soon_threshold_seconds=3600,
            granted_scopes=f"{EIGHT_GRANTED_SCOPES} {SCOPE_BUY_AUCTION_READ}",
            sections={SECTION_BUYING},
        )
    )
    assert p_bid["section_providers"] == {
        "watched": "trading_xml",
        "bidding": "graphql",
    }
    assert p_bid["partial_failures"] == []
    assert set(p_bid["watched"]) == {"w2"}
    assert set(p_bid["bidding"]) == {"b2"}


async def test_modern_only_confirmation_gates_in_config_and_options_flow(
    hass: HomeAssistant,
) -> None:
    """Entering modern_only requires explicit confirmation whenever features would be lost."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="confirm_gate_entry",
        unique_id=f"{ENV_PRODUCTION}:EIAS-GATE-1",
        title="eBay (gate_user)",
        version=5,
        data={
            CONF_ENVIRONMENT: ENV_PRODUCTION,
            CONF_CLIENT_ID: "cid-gate",
            CONF_CLIENT_SECRET: "csec-gate",
            CONF_RUNAME: "Gate-Runame-PRD-1",
            CONF_SITE_ID: "0",
            CONF_OAUTH_SCOPES: EIGHT_GRANTED_SCOPES,
            CONF_AUTH_MODE: AUTH_MODE_DUAL,
        },
        options={
            **DEFAULT_OPTIONS,
            CONF_AUTH_MODE: AUTH_MODE_DUAL,
            CONF_MODERN_API_ENABLED: True,
        },
    )
    entry.add_to_hass(hass)

    # 1. Options flow: cancel preserves draft and buying_enabled=True
    opt_flow = EbayOptionsFlow(entry)
    opt_flow.hass = hass
    menu_res = await opt_flow.async_step_general(
        {
            CONF_POLL_INTERVAL: 15,
            CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            CONF_MODERN_API_ENABLED: True,
            CONF_MODERN_CAPABILITIES: list(DEFAULT_MODERN_CAPABILITIES),
        }
    )
    assert menu_res["type"] == "menu"
    assert menu_res["step_id"] == "confirm_modern_only"
    assert opt_flow._draft is not None
    assert opt_flow._draft[CONF_AUTH_MODE] == AUTH_MODE_DUAL
    assert opt_flow._draft[CONF_BUYING_ENABLED] is True

    cancelled = await opt_flow.async_step_confirm_modern_only_cancel()
    assert cancelled["step_id"] == "init"
    assert opt_flow._draft[CONF_AUTH_MODE] == AUTH_MODE_DUAL
    assert opt_flow._draft[CONF_BUYING_ENABLED] is True

    # 2. Options flow: keep_dual switches back to dual with buying_enabled=True
    menu_res2 = await opt_flow.async_step_api_authorization(
        {
            CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            CONF_MODERN_CAPABILITIES: list(DEFAULT_MODERN_CAPABILITIES),
        }
    )
    assert menu_res2["step_id"] == "confirm_modern_only"
    kept_dual = await opt_flow.async_step_confirm_modern_only_keep_dual()
    assert kept_dual["step_id"] == "init"
    assert opt_flow._draft[CONF_AUTH_MODE] == AUTH_MODE_DUAL
    assert opt_flow._draft[CONF_BUYING_ENABLED] is True

    # 3. Options flow: apply explicitly confirms disabling buying
    menu_res3 = await opt_flow.async_step_api_authorization(
        {
            CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            CONF_MODERN_CAPABILITIES: list(DEFAULT_MODERN_CAPABILITIES),
        }
    )
    assert menu_res3["step_id"] == "confirm_modern_only"
    applied = await opt_flow.async_step_confirm_modern_only_apply()
    assert applied["step_id"] == "init"
    assert opt_flow._draft[CONF_AUTH_MODE] == AUTH_MODE_MODERN_ONLY
    assert opt_flow._draft[CONF_BUYING_ENABLED] is False

    # 4. Config flow: new setup confirm_modern_only_use_dual switches to dual & keeps buying enabled
    cfg_flow = EbayConfigFlow()
    cfg_flow.hass = hass
    cfg_flow.context = {"source": "user"}
    with patch(
        "custom_components.ebay.config_flow.EbayConfigFlow.async_step_auth",
        AsyncMock(return_value={"type": "external", "step_id": "auth"}),
    ):
        cfg_menu = await cfg_flow.async_step_credentials(
            {
                CONF_ENVIRONMENT: ENV_PRODUCTION,
                CONF_CLIENT_ID: "cid-gate",
                CONF_CLIENT_SECRET: "csec-gate",
                CONF_RUNAME: "Gate-Runame-PRD-1",
                CONF_SITE_ID: "0",
                CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            }
        )
        assert cfg_menu["step_id"] == "confirm_modern_only"
        back_res = await cfg_flow.async_step_confirm_modern_only_back()
        assert back_res["step_id"] == "credentials"
        cfg_menu2 = await cfg_flow.async_step_credentials(
            {
                CONF_ENVIRONMENT: ENV_PRODUCTION,
                CONF_CLIENT_ID: "cid-gate",
                CONF_CLIENT_SECRET: "csec-gate",
                CONF_RUNAME: "Gate-Runame-PRD-1",
                CONF_SITE_ID: "0",
                CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            }
        )
        assert cfg_menu2["step_id"] == "confirm_modern_only"
        use_dual_res = await cfg_flow.async_step_confirm_modern_only_use_dual()
        assert use_dual_res["step_id"] == "auth"
        assert cfg_flow._data[CONF_AUTH_MODE] == AUTH_MODE_DUAL

    # 5. Config flow adjust_capabilities (reauth): back, use_dual, and continue confirmation
    adj_flow = EbayConfigFlow()
    adj_flow.hass = hass
    adj_flow.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": entry.entry_id,
    }
    adj_flow._get_reauth_entry = lambda: entry  # type: ignore[method-assign]
    adj_confirm = await adj_flow.async_step_adjust_capabilities(
        {
            CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            CONF_MODERN_CAPABILITIES: list(DEFAULT_MODERN_CAPABILITIES),
            CONF_BROWSE_ENRICHMENT_ENABLED: False,
            "manual_authorization": True,
        }
    )
    assert adj_confirm["step_id"] == "confirm_modern_only"
    assert CONF_PENDING_OPTIONS not in entry.data
    adj_back = await adj_flow.async_step_confirm_modern_only_back()
    assert adj_back["step_id"] == "adjust_capabilities"

    adj_confirm2 = await adj_flow.async_step_adjust_capabilities(
        {
            CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            CONF_MODERN_CAPABILITIES: list(DEFAULT_MODERN_CAPABILITIES),
            CONF_BROWSE_ENRICHMENT_ENABLED: False,
            "manual_authorization": True,
        }
    )
    assert adj_confirm2["step_id"] == "confirm_modern_only"
    adj_manual = await adj_flow.async_step_confirm_modern_only_continue()
    assert adj_manual["step_id"] == "manual"
    assert entry.data[CONF_PENDING_OPTIONS][CONF_AUTH_MODE] == AUTH_MODE_MODERN_ONLY
    assert entry.data[CONF_PENDING_OPTIONS][CONF_BUYING_ENABLED] is False

    # 6. Unconfirmed reauth to modern_only with buying_enabled=True never silently disables buying:
    #    with CORE_SCOPE it downgrades to dual via reauth_partial_grant; without CORE_SCOPE it aborts.
    dual_identity = AccountIdentity(
        environment=ENV_PRODUCTION,
        client_id="cid-gate",
        account_id="EIAS-GATE-1",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="gate_user",
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.DUAL_VERIFIED,
        eias_token="EIAS-GATE-1",
        modern_user_id="MOD-GATE-1",
    )
    hass.config_entries.async_update_entry(
        entry,
        data={
            **{k: v for k, v in entry.data.items() if k != CONF_PENDING_OPTIONS},
            CONF_ACCOUNT_ID: "EIAS-GATE-1",
            CONF_ACCOUNT_IDENTITY: dual_identity.to_config_entry_dict(),
        },
    )
    reauth_unconf = EbayConfigFlow()
    reauth_unconf.hass = hass
    reauth_unconf.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": entry.entry_id,
    }
    reauth_unconf._get_reauth_entry = lambda: entry  # type: ignore[method-assign]
    reauth_unconf._data = {
        CONF_ENVIRONMENT: ENV_PRODUCTION,
        CONF_CLIENT_ID: "cid-gate",
        CONF_CLIENT_SECRET: "csec-gate",
        CONF_RUNAME: "Gate-Runame-PRD-1",
        CONF_SITE_ID: "0",
        CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
    }
    reauth_unconf._requested_scopes = EIGHT_GRANTED_SCOPES
    with patch(
        "custom_components.ebay.config_flow.async_verify_authenticated_account",
        AsyncMock(return_value=dual_identity),
    ):
        partial_res = await reauth_unconf.async_oauth_create_entry(
            {
                "auth_implementation": f"{DOMAIN}:{ENV_PRODUCTION}:cid-gate",
                "token": {
                    "access_token": "acc",
                    "refresh_token": "ref",
                    "expires_in": 7200,
                    "scope": EIGHT_GRANTED_SCOPES,
                },
            }
        )
    assert partial_res["type"] == "menu"
    assert partial_res["step_id"] == "reauth_partial_grant"
    assert reauth_unconf._pending_reauth_commit is not None
    assert reauth_unconf._pending_reauth_commit["effective_auth_mode"] == AUTH_MODE_DUAL
    assert entry.options[CONF_BUYING_ENABLED] is True

    # Without CORE_SCOPE and without buyer scopes, unconfirmed reauth to modern_only aborts
    reauth_no_core = EbayConfigFlow()
    reauth_no_core.hass = hass
    reauth_no_core.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": entry.entry_id,
    }
    reauth_no_core._get_reauth_entry = lambda: entry  # type: ignore[method-assign]
    reauth_no_core._data = {
        CONF_ENVIRONMENT: ENV_PRODUCTION,
        CONF_CLIENT_ID: "cid-gate",
        CONF_CLIENT_SECRET: "csec-gate",
        CONF_RUNAME: "Gate-Runame-PRD-1",
        CONF_SITE_ID: "0",
        CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
    }
    no_core_scopes = join_scopes(
        (
            SCOPE_IDENTITY_READONLY,
            SCOPE_SELL_LISTING_READ,
            SCOPE_SELL_OFFER_READ,
            SCOPE_SELL_ORDER_READ,
            SCOPE_SELL_COMMITMENT_READ,
        )
    )
    reauth_no_core._requested_scopes = no_core_scopes
    abort_res = await reauth_no_core.async_oauth_create_entry(
        {
            "auth_implementation": f"{DOMAIN}:{ENV_PRODUCTION}:cid-gate",
            "token": {
                "access_token": "acc",
                "refresh_token": "ref",
                "expires_in": 7200,
                "scope": no_core_scopes,
            },
        }
    )
    assert abort_res["type"] == "abort"
    assert abort_res["reason"] == "insufficient_scopes"
    assert entry.options[CONF_BUYING_ENABLED] is True
