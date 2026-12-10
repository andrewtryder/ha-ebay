"""Tests for modern API coordinator integration, capability fallback, cutover safety, and diagnostics."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, UTC
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from custom_components.ebay.api import EbayApiClient
from custom_components.ebay.clients.errors import (
    EbayApiError,
    EbayAuthError,
    EbayGraphQLPermissionError,
    EbayParseError,
)
from custom_components.ebay.clients.graphql import ListingQuery
from custom_components.ebay.clients.resilience import BoundedRetryPolicy
from custom_components.ebay.clients.scopes import (
    CORE_SCOPE,
    SCOPE_ANALYTICS_READONLY,
    SCOPE_BUY_AUCTION_READ,
    SCOPE_BUY_WATCHLIST_READ,
    SCOPE_FEEDBACK,
    SCOPE_IDENTITY_READONLY,
    SCOPE_SELL_COMMITMENT_READ,
    SCOPE_SELL_LISTING_READ,
    SCOPE_SELL_OFFER_READ,
    SCOPE_SELL_ORDER_READ,
    join_scopes,
)
from custom_components.ebay.const import (
    CONF_ENVIRONMENT,
    CONF_MODERN_API_ENABLED,
    CONF_OAUTH_SCOPES,
    CONF_SITE_ID,
    DEFAULT_OPTIONS,
    SECTION_BUYING,
    SECTION_FEEDBACK,
    SECTION_SELLING,
)
from custom_components.ebay.coordinator import EbayDataUpdateCoordinator
from custom_components.ebay.diagnostics import async_get_config_entry_diagnostics
from custom_components.ebay.events import EbayEventMixin


def _client(*, site_id: str = "0", environment: str = "production") -> EbayApiClient:
    client = EbayApiClient(
        MagicMock(),
        environment=environment,
        client_id="client-id",
        client_secret="client-secret",
        runame="runame",
        refresh_token="refresh-token",
        site_id=site_id,
        retry_policy=BoundedRetryPolicy(base_delay=0),
    )
    client.async_get_access_token = AsyncMock(return_value="access-token")
    client.async_refresh_access_token = AsyncMock(return_value="fresh-token")
    return client


def _sample_item(kind: str, item_id: str, **overrides: Any) -> dict[str, Any]:
    end_time = datetime.now(UTC) + timedelta(hours=4)
    base: dict[str, Any] = {
        "kind": kind,
        "item_id": item_id,
        "title": f"Item {item_id}",
        "listing_type": "FixedPriceItem",
        "end_time": end_time,
        "seconds_left": 14400,
        "time_left": "4h 0m",
        "current_price": 25.0,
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


def test_modern_only_mode_makes_zero_trading_xml_calls() -> None:
    """With modern scopes and no CORE_SCOPE, buying/selling/feedback run with 0 XML calls."""
    client = _client()
    client.async_call_trading_api = AsyncMock(
        side_effect=AssertionError("Trading XML must not be called in modern-only mode")
    )
    client._fetch_buying_pages = AsyncMock(
        side_effect=AssertionError("Trading buying must not be called")
    )
    client._fetch_selling_pages = AsyncMock(
        side_effect=AssertionError("Trading selling must not be called")
    )
    client._fetch_seller_list_views = AsyncMock(
        side_effect=AssertionError("Trading GetSellerList must not be called")
    )
    client.async_fetch_sold_unsold_classification = AsyncMock(
        side_effect=AssertionError("Trading sold/unsold must not be called")
    )

    client.async_fetch_modern_watchlist = AsyncMock(
        return_value=({"w1": _sample_item("watched", "w1")}, False)
    )
    client.async_fetch_modern_bidding = AsyncMock(
        return_value=(
            {"b1": _sample_item("bidding", "b1", winning=True, max_bid=50.0)},
            False,
        )
    )
    client.async_fetch_modern_selling_listings = AsyncMock(
        return_value=({"s1": _sample_item("selling", "s1")}, False)
    )
    client.async_fetch_modern_sold_unsold_classification = AsyncMock(
        return_value=({"s2": "sold", "s3": "unsold"}, 1, 1, False)
    )
    client.async_fetch_modern_active_offers = AsyncMock(return_value=({"s1": 2}, False))
    client._async_rest_get = AsyncMock(
        side_effect=[
            {"username": "modern_seller", "userId": "u-999"},
            {"feedbackRatingSummary": {"positiveFeedbackPercent": 100.0}},
            {"feedbackEntries": [], "total": 0},
            {"total": 0},
        ]
    )

    modern_only_scopes = join_scopes(
        (
            SCOPE_IDENTITY_READONLY,
            SCOPE_BUY_WATCHLIST_READ,
            SCOPE_BUY_AUCTION_READ,
            SCOPE_SELL_LISTING_READ,
            SCOPE_SELL_OFFER_READ,
            SCOPE_SELL_ORDER_READ,
            SCOPE_SELL_COMMITMENT_READ,
            SCOPE_FEEDBACK,
        )
    )

    payload = asyncio.run(
        client.async_fetch_data(
            buying_enabled=True,
            selling_enabled=True,
            analytics_enabled=False,
            feedback_enabled=True,
            ending_soon_threshold_seconds=3600,
            granted_scopes=modern_only_scopes,
            sections={SECTION_BUYING, SECTION_SELLING, SECTION_FEEDBACK},
        )
    )

    client.async_call_trading_api.assert_not_awaited()
    client._fetch_buying_pages.assert_not_awaited()
    client._fetch_selling_pages.assert_not_awaited()
    client._fetch_seller_list_views.assert_not_awaited()
    client.async_fetch_sold_unsold_classification.assert_not_awaited()

    assert payload["watched"]["w1"]["title"] == "Item w1"
    assert payload["bidding"]["b1"]["winning"] is True
    assert payload["selling"]["s1"]["offers"] == 2
    assert payload["selling"]["s1"]["views"] is None  # honest None, not 0
    assert payload["sold_item_ids"] == ["s2"]
    assert payload["unsold_item_ids"] == ["s3"]
    assert payload["section_providers"] == {
        "watched": "graphql",
        "bidding": "graphql",
        "selling": "graphql",
        "sold_unsold": "graphql",
        "views": "unavailable",
        "active_offers": "graphql",
    }


def test_xml_only_compatibility_makes_zero_graphql_calls() -> None:
    """Existing CORE_SCOPE-only installations stay on Trading XML with 0 GraphQL calls."""
    client = _client()
    client._async_graphql_query = AsyncMock(
        side_effect=AssertionError("GraphQL must not be called without modern scopes")
    )
    client._fetch_buying_pages = AsyncMock(
        return_value=(
            {"w1": _sample_item("watched", "w1")},
            {},
            False,
            False,
        )
    )
    client._fetch_selling_pages = AsyncMock(
        return_value=({"s1": _sample_item("selling", "s1", views=10)}, False)
    )
    client.async_fetch_sold_unsold_classification = AsyncMock(
        return_value=({}, 0, 0, False)
    )
    client._fetch_seller_list_views = AsyncMock(return_value=({"s1": 15}, False))
    client._fetch_legacy_best_offers_into = AsyncMock()

    payload = asyncio.run(
        client.async_fetch_data(
            buying_enabled=True,
            selling_enabled=True,
            analytics_enabled=False,
            ending_soon_threshold_seconds=3600,
            granted_scopes=CORE_SCOPE,
            sections={SECTION_BUYING, SECTION_SELLING},
        )
    )
    client._async_graphql_query.assert_not_awaited()
    assert payload["selling"]["s1"]["views"] == 15
    assert payload["section_providers"]["watched"] == "trading_xml"
    assert payload["section_providers"]["selling"] == "trading_xml"


def test_mixed_provider_buying_uses_graphql_for_watched_and_xml_for_bidding() -> None:
    """When only watchlist modern scope is granted, watched uses GraphQL and bidding uses XML."""
    client = _client()
    client.async_fetch_modern_watchlist = AsyncMock(
        return_value=({"w1": _sample_item("watched", "w1")}, False)
    )
    client.async_fetch_modern_bidding = AsyncMock(
        side_effect=AssertionError("bidding lacks scope")
    )
    client._fetch_buying_pages = AsyncMock(
        return_value=(
            {"w_xml": _sample_item("watched", "w_xml")},
            {"b1": _sample_item("bidding", "b1", winning=False)},
            False,
            False,
        )
    )

    payload = asyncio.run(
        client.async_fetch_data(
            buying_enabled=True,
            selling_enabled=False,
            analytics_enabled=False,
            ending_soon_threshold_seconds=3600,
            granted_scopes=join_scopes((CORE_SCOPE, SCOPE_BUY_WATCHLIST_READ)),
            modern_api_enabled=True,
            sections={SECTION_BUYING},
        )
    )
    assert set(payload["watched"]) == {"w1"}
    assert set(payload["bidding"]) == {"b1"}
    assert payload["section_providers"]["watched"] == "graphql"
    assert payload["section_providers"]["bidding"] == "trading_xml"


def test_403_entitlement_failure_caches_denial_and_falls_back_to_xml_once() -> None:
    """Permanent 403 falls back to XML when CORE_SCOPE is present and stops re-probing."""
    client = _client()
    client._session.post.return_value = MagicMock()

    async def _denied_selling() -> tuple[dict[str, Any], bool]:
        client.capability_cache.mark_denied(
            ListingQuery.ACTIVE_TELEMETRY.value,
            "http_403",
            environment="production",
            site_id="0",
        )
        raise EbayGraphQLPermissionError("forbidden")

    client.async_fetch_modern_selling_listings = AsyncMock(side_effect=_denied_selling)
    client._fetch_selling_pages = AsyncMock(
        return_value=({"s1": _sample_item("selling", "s1")}, False)
    )
    client.async_fetch_sold_unsold_classification = AsyncMock(
        return_value=({}, 0, 0, False)
    )
    client._fetch_seller_list_views = AsyncMock(return_value=({}, False))
    client._fetch_legacy_best_offers_into = AsyncMock()

    scopes = join_scopes((CORE_SCOPE, SCOPE_SELL_LISTING_READ))
    first = asyncio.run(
        client.async_fetch_data(
            buying_enabled=False,
            selling_enabled=True,
            analytics_enabled=False,
            ending_soon_threshold_seconds=3600,
            granted_scopes=scopes,
            modern_api_enabled=True,
            sections={SECTION_SELLING},
        )
    )
    assert first["section_providers"]["selling"] == "trading_xml"
    assert client.async_fetch_modern_selling_listings.await_count == 1
    assert client.capability_cache.fallback_reasons["selling"] == "permission_denied"

    # Second refresh must NOT probe ActiveListingsTelemetry again
    second = asyncio.run(
        client.async_fetch_data(
            buying_enabled=False,
            selling_enabled=True,
            analytics_enabled=False,
            ending_soon_threshold_seconds=3600,
            granted_scopes=scopes,
            modern_api_enabled=True,
            sections={SECTION_SELLING},
            previous=first,
        )
    )
    assert second["section_providers"]["selling"] == "trading_xml"
    assert client.async_fetch_modern_selling_listings.await_count == 1


@pytest.mark.parametrize(
    "exc",
    [
        EbayAuthError("expired"),
        EbayParseError("bad json"),
        EbayApiError("server down", status=503),
    ],
)
def test_non_permission_errors_do_not_hide_behind_xml_fallback(exc: Exception) -> None:
    """Auth, parse, and transient errors must propagate rather than silently falling back."""
    client = _client()
    client.async_fetch_modern_selling_listings = AsyncMock(side_effect=exc)
    client._fetch_selling_pages = AsyncMock()

    with pytest.raises(type(exc)):
        asyncio.run(
            client.async_fetch_data(
                buying_enabled=False,
                selling_enabled=True,
                analytics_enabled=False,
                ending_soon_threshold_seconds=3600,
                granted_scopes=join_scopes((CORE_SCOPE, SCOPE_SELL_LISTING_READ)),
                modern_api_enabled=True,
                sections={SECTION_SELLING},
            )
        )
    client._fetch_selling_pages.assert_not_awaited()


def test_multi_account_capability_caches_are_isolated() -> None:
    """Two accounts (same or different app/env) do not share denied capabilities."""
    client_a = _client(environment="production", site_id="0")
    client_b = _client(environment="production", site_id="0")

    client_a.capability_cache.mark_denied(
        ListingQuery.USER_WATCH_LIST.value,
        "http_403",
        environment="production",
        site_id="0",
    )
    assert not client_a.capability_cache.can_use_modern(
        ListingQuery.USER_WATCH_LIST.value,
        granted_scopes={SCOPE_BUY_WATCHLIST_READ},
        site_id="0",
        required_scopes=(SCOPE_BUY_WATCHLIST_READ,),
        environment="production",
    )
    assert client_b.capability_cache.can_use_modern(
        ListingQuery.USER_WATCH_LIST.value,
        granted_scopes={SCOPE_BUY_WATCHLIST_READ},
        site_id="0",
        required_scopes=(SCOPE_BUY_WATCHLIST_READ,),
        environment="production",
    )


def test_provider_cutover_and_rollback_suppress_false_events() -> None:
    """Switching trading_xml <-> graphql must never emit spurious transition events."""

    class Emitter(EbayEventMixin):
        def __init__(self) -> None:
            self.options = dict(DEFAULT_OPTIONS)
            self._event_callbacks = {}
            self._recent_events = {
                "watching": [],
                "bidding": [],
                "selling": [],
                "seller_ops": [],
            }
            self._recent_history_ending_soon = set()
            self._price_drop_below_active = set()
            self.emitted: list[tuple[str, str]] = []

        def _emit(
            self,
            kind: str,
            event_type: str,
            item: dict[str, Any],
            *,
            record_history: bool | None = None,
            history_key: Any = None,
            **extra: Any,
        ) -> bool:
            self.emitted.append((kind, event_type))
            return True

    emitter = Emitter()
    xml_snapshot = {
        "watched": {"w1": _sample_item("watched", "w1")},
        "bidding": {"b1": _sample_item("bidding", "b1", winning=True)},
        "selling": {
            "s1": _sample_item("selling", "s1", offers=0),
            "s_only_xml": _sample_item("selling", "s_only_xml"),
        },
        "sold_item_ids": [],
        "unsold_item_ids": [],
        "selling_classification": {"s_only_xml": "sold"},
        "partial_failures": [],
        "truncated_collections": {},
        "section_providers": {
            "watched": "trading_xml",
            "bidding": "trading_xml",
            "selling": "trading_xml",
            "sold_unsold": "trading_xml",
            "active_offers": "trading_xml",
        },
    }
    graphql_snapshot = {
        "watched": {"w2": _sample_item("watched", "w2")},
        "bidding": {"b1": _sample_item("bidding", "b1", winning=False)},
        "selling": {
            "s1": _sample_item("selling", "s1", offers=2),
            "s_only_gql": _sample_item("selling", "s_only_gql"),
        },
        "sold_item_ids": ["s_only_xml"],
        "unsold_item_ids": [],
        "selling_classification": {"s_only_xml": "sold"},
        "partial_failures": [],
        "truncated_collections": {},
        "section_providers": {
            "watched": "graphql",
            "bidding": "graphql",
            "selling": "graphql",
            "sold_unsold": "graphql",
            "active_offers": "graphql",
        },
    }

    # Cutover tick: zero false added/disappeared/sold/outbid/offer events
    emitter._detect_transition_events(xml_snapshot, graphql_snapshot)
    assert emitter.emitted == []

    # Rollback tick: zero false events
    emitter._detect_transition_events(graphql_snapshot, xml_snapshot)
    assert emitter.emitted == []

    # Next steady-state tick on same provider: normal events resume
    graphql_next = {
        **graphql_snapshot,
        "selling": {
            "s1": _sample_item("selling", "s1", offers=3),
            "s_only_gql": _sample_item("selling", "s_only_gql"),
        },
    }
    emitter._detect_transition_events(graphql_snapshot, graphql_next)
    assert ("selling", "offer_received") in emitter.emitted


def test_diagnostics_modern_api_block_is_sanitized(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Diagnostics exposes modern_api capabilities/cooldowns with zero secrets or listing IDs."""
    client = _client(environment="production", site_id="0")
    client._granted_scopes = {
        SCOPE_IDENTITY_READONLY,
        SCOPE_BUY_WATCHLIST_READ,
        SCOPE_ANALYTICS_READONLY,
    }
    client.capability_cache.mark_denied(
        ListingQuery.SELLER_NEGOTIATION_HISTORY.value,
        "http_403",
        environment="production",
        site_id="0",
    )
    client.capability_cache.last_provider_by_section["watched"] = "graphql"
    client.rate_limit_tracker.record_throttled(
        f"graphql:production:{ListingQuery.USER_WATCH_LIST.value}", 45.0, "client-id"
    )

    coordinator = Mock()
    coordinator.api = client
    coordinator.data = {
        "watched": {"secret-item-9999": {}},
        "bidding": {},
        "selling": {},
        "summary": {},
        "section_providers": {"watched": "graphql"},
    }
    coordinator.options = dict(DEFAULT_OPTIONS)
    coordinator.last_error_category = None
    coordinator.last_attempt_at = None
    coordinator.last_refresh_duration_seconds = None
    coordinator.last_refresh_result = "success"
    coordinator.scheduled_ending_soon_count = 0

    entry = Mock(
        data={
            CONF_ENVIRONMENT: "production",
            CONF_SITE_ID: "0",
            CONF_OAUTH_SCOPES: SCOPE_IDENTITY_READONLY,
        },
        runtime_data=coordinator,
    )
    diag = asyncio.run(async_get_config_entry_diagnostics(Mock(), entry))
    assert "modern_api" in diag
    mod = diag["modern_api"]
    assert mod["active_providers"] == {"watched": "graphql"}
    assert mod["denied_operations"] == {
        ListingQuery.SELLER_NEGOTIATION_HISTORY.value: "http_403"
    }
    assert mod["graphql_cooldowns_seconds"][ListingQuery.USER_WATCH_LIST.value] > 0.0
    assert SCOPE_BUY_WATCHLIST_READ in mod["granted_modern_scopes"]
    blob = str(diag)
    assert "secret-item-9999" not in blob
    assert "refresh-token" not in blob
    assert "access-token" not in blob


def test_coordinator_passes_modern_api_enabled_when_opted_in(hass: Any) -> None:
    """EbayDataUpdateCoordinator passes modern_api_enabled=True when configured."""
    entry = Mock()
    entry.entry_id = "entry-modern"
    entry.data = {CONF_OAUTH_SCOPES: CORE_SCOPE}
    api = Mock()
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
            "last_update": datetime.now(UTC),
            "last_successful_update": datetime.now(UTC),
            "partial_failures": [],
            "truncated_collections": {},
            "api_warnings": [],
            "section_last_fetched": {},
            "section_last_attempt": {},
            "section_last_success": {},
            "section_providers": {},
        }
    )
    options = {**DEFAULT_OPTIONS, CONF_MODERN_API_ENABLED: True}
    coordinator = EbayDataUpdateCoordinator(hass, entry, api, options)
    asyncio.run(coordinator._async_update_data())
    assert api.async_fetch_data.await_args.kwargs["modern_api_enabled"] is True


def test_section_fetch_modern_only_missing_scopes_and_fallbacks() -> None:
    """Cover modern-only missing scope guards and mixed 403 XML fallback branches."""
    client = _client()
    # Modern-only missing buying/selling scopes -> skips XML and marks unavailable
    client.async_call_trading_api = AsyncMock(
        side_effect=AssertionError("Trading XML must not be called")
    )
    client.async_fetch_modern_active_offers = AsyncMock()
    payload = asyncio.run(
        client.async_fetch_data(
            buying_enabled=True,
            selling_enabled=True,
            analytics_enabled=False,
            ending_soon_threshold_seconds=3600,
            granted_scopes=join_scopes(
                (SCOPE_IDENTITY_READONLY, SCOPE_SELL_ORDER_READ)
            ),
            sections={SECTION_BUYING, SECTION_SELLING},
        )
    )
    assert "buying_missing_scope" in payload["partial_failures"]
    assert "selling_missing_scope" in payload["partial_failures"]
    assert payload["section_providers"]["watched"] == "unavailable"
    assert payload["section_providers"]["bidding"] == "unavailable"
    assert payload["section_providers"]["selling"] == "unavailable"
    assert payload["section_providers"]["active_offers"] == "unavailable"

    # Mixed 403 fallback when CORE_SCOPE is present for buying & offers & sold_unsold
    client2 = _client()
    client2.async_fetch_modern_watchlist = AsyncMock(
        side_effect=EbayGraphQLPermissionError("denied")
    )
    client2.async_fetch_modern_bidding = AsyncMock(
        side_effect=EbayGraphQLPermissionError("denied")
    )
    client2._fetch_buying_pages = AsyncMock(
        return_value=(
            {"w1": _sample_item("watched", "w1")},
            {"b1": _sample_item("bidding", "b1")},
            False,
            False,
        )
    )
    client2.async_fetch_modern_selling_listings = AsyncMock(
        return_value=({"s1": _sample_item("selling", "s1")}, False)
    )
    client2.async_fetch_modern_sold_unsold_classification = AsyncMock(
        side_effect=EbayGraphQLPermissionError("denied")
    )
    client2.async_fetch_sold_unsold_classification = AsyncMock(
        return_value=({"s2": "sold"}, 1, 0, False)
    )
    client2._fetch_seller_list_views = AsyncMock(return_value=({"s1": 5}, False))
    client2.async_fetch_modern_active_offers = AsyncMock(
        side_effect=EbayGraphQLPermissionError("denied")
    )
    client2._fetch_legacy_best_offers_into = AsyncMock()

    payload2 = asyncio.run(
        client2.async_fetch_data(
            buying_enabled=True,
            selling_enabled=True,
            analytics_enabled=False,
            ending_soon_threshold_seconds=3600,
            granted_scopes=join_scopes(
                (
                    CORE_SCOPE,
                    SCOPE_BUY_WATCHLIST_READ,
                    SCOPE_BUY_AUCTION_READ,
                    SCOPE_SELL_LISTING_READ,
                    SCOPE_SELL_OFFER_READ,
                    SCOPE_SELL_ORDER_READ,
                )
            ),
            modern_api_enabled=True,
            sections={SECTION_BUYING, SECTION_SELLING},
        )
    )
    assert payload2["section_providers"]["watched"] == "trading_xml"
    assert payload2["section_providers"]["bidding"] == "trading_xml"
    assert payload2["section_providers"]["selling"] == "graphql"
    assert payload2["section_providers"]["sold_unsold"] == "trading_xml"
    assert payload2["section_providers"]["active_offers"] == "trading_xml"
    assert payload2["sold_item_ids"] == ["s2"]
    client2._fetch_legacy_best_offers_into.assert_awaited_once()

    # Modern-only 403 and transient failure on active_offers preserve previous_selling offers
    client3 = _client()
    client3.async_fetch_modern_selling_listings = AsyncMock(
        return_value=({"s1": _sample_item("selling", "s1")}, False)
    )
    client3.async_fetch_modern_sold_unsold_classification = AsyncMock(
        return_value=({}, 0, 0, False)
    )
    client3.async_fetch_modern_active_offers = AsyncMock(
        side_effect=EbayGraphQLPermissionError("denied")
    )
    modern_selling_scopes = join_scopes(
        (
            SCOPE_IDENTITY_READONLY,
            SCOPE_SELL_LISTING_READ,
            SCOPE_SELL_OFFER_READ,
            SCOPE_SELL_ORDER_READ,
        )
    )
    prev = {"selling": {"s1": {**_sample_item("selling", "s1"), "offers": 3}}}
    payload3 = asyncio.run(
        client3.async_fetch_data(
            buying_enabled=False,
            selling_enabled=True,
            analytics_enabled=False,
            ending_soon_threshold_seconds=3600,
            granted_scopes=modern_selling_scopes,
            previous=prev,
            sections={SECTION_SELLING},
        )
    )
    assert "active_offers" in payload3["partial_failures"]
    assert payload3["selling"]["s1"]["offers"] == 3

    client3.capability_cache.clear()
    client3.async_fetch_modern_active_offers = AsyncMock(
        side_effect=TimeoutError("timed out")
    )
    payload4 = asyncio.run(
        client3.async_fetch_data(
            buying_enabled=False,
            selling_enabled=True,
            analytics_enabled=False,
            ending_soon_threshold_seconds=3600,
            granted_scopes=modern_selling_scopes,
            previous=prev,
            sections={SECTION_SELLING},
        )
    )
    assert "active_offers" in payload4["partial_failures"]
    assert payload4["selling"]["s1"]["offers"] == 3


def test_modern_api_disabled_dual_uses_xml_and_non_core_never_calls_xml() -> None:
    """Dual scopes with modern_api_enabled=False use XML; missing CORE_SCOPE never calls XML."""
    dual_scopes = join_scopes(
        (
            CORE_SCOPE,
            SCOPE_BUY_WATCHLIST_READ,
            SCOPE_BUY_AUCTION_READ,
            SCOPE_SELL_LISTING_READ,
            SCOPE_SELL_OFFER_READ,
            SCOPE_SELL_ORDER_READ,
            SCOPE_IDENTITY_READONLY,
        )
    )
    client = _client()
    client.async_fetch_modern_watchlist = AsyncMock(
        side_effect=AssertionError("GraphQL must not run when modern_api_enabled=False")
    )
    client.async_fetch_modern_selling_listings = AsyncMock(
        side_effect=AssertionError("GraphQL must not run when modern_api_enabled=False")
    )
    client._fetch_buying_pages = AsyncMock(
        return_value=({"w1": _sample_item("watched", "w1")}, {}, False, False)
    )
    client._fetch_selling_pages = AsyncMock(
        return_value=({"s1": _sample_item("selling", "s1")}, False)
    )
    client.async_fetch_sold_unsold_classification = AsyncMock(
        return_value=({}, 0, 0, False)
    )
    client._fetch_seller_list_views = AsyncMock(return_value=({}, False))
    client._fetch_legacy_best_offers_into = AsyncMock()

    payload_disabled = asyncio.run(
        client.async_fetch_data(
            buying_enabled=True,
            selling_enabled=True,
            analytics_enabled=False,
            ending_soon_threshold_seconds=3600,
            granted_scopes=dual_scopes,
            modern_api_enabled=False,
            sections={SECTION_BUYING, SECTION_SELLING},
        )
    )
    assert payload_disabled["section_providers"]["watched"] == "trading_xml"
    assert payload_disabled["section_providers"]["selling"] == "trading_xml"
    client.async_fetch_modern_watchlist.assert_not_awaited()
    client.async_fetch_modern_selling_listings.assert_not_awaited()

    # Non-CORE_SCOPE grants (partial modern, modern-only, no applicable scopes) make 0 XML calls
    for grant in (
        "",
        SCOPE_ANALYTICS_READONLY,
        join_scopes((SCOPE_BUY_WATCHLIST_READ, SCOPE_SELL_ORDER_READ)),
    ):
        no_xml = _client()
        no_xml.async_call_trading_api = AsyncMock(
            side_effect=AssertionError("Trading XML must NEVER run without CORE_SCOPE")
        )
        no_xml._fetch_buying_pages = AsyncMock(
            side_effect=AssertionError("Buying XML must NEVER run without CORE_SCOPE")
        )
        no_xml._fetch_selling_pages = AsyncMock(
            side_effect=AssertionError("Selling XML must NEVER run without CORE_SCOPE")
        )
        no_xml.async_fetch_modern_watchlist = AsyncMock(return_value=({}, False))
        no_xml.async_fetch_modern_sold_unsold_classification = AsyncMock(
            return_value=({}, 0, 0, False)
        )
        res = asyncio.run(
            no_xml.async_fetch_data(
                buying_enabled=True,
                selling_enabled=True,
                analytics_enabled=False,
                ending_soon_threshold_seconds=3600,
                granted_scopes=grant,
                modern_api_enabled=True,
                sections={SECTION_BUYING, SECTION_SELLING},
            )
        )
        assert "trading_xml" not in res["section_providers"].values()
        no_xml.async_call_trading_api.assert_not_awaited()
        no_xml._fetch_buying_pages.assert_not_awaited()
        no_xml._fetch_selling_pages.assert_not_awaited()

    # async_get_feedback_user_id also refuses XML when explicit scopes lack CORE_SCOPE & identity
    fb_client = _client()
    fb_client._granted_scopes = {SCOPE_SELL_ORDER_READ}
    fb_client._granted_scopes_explicit = True
    fb_client._has_legacy_xml = False
    fb_client.async_call_trading_api = AsyncMock(
        side_effect=AssertionError("GetUser XML must NOT run without CORE_SCOPE")
    )
    from custom_components.ebay.clients.errors import EbayPartialFailure

    with pytest.raises(EbayPartialFailure, match="feedback_user_lookup"):
        asyncio.run(fb_client.async_get_feedback_user_id())
    fb_client.async_call_trading_api.assert_not_awaited()


def test_cutover_suppresses_metric_events_and_unavailable_telemetry_is_none() -> None:
    """Cutover transitions suppress false events; unknown telemetry returns None (never 0)."""
    from homeassistant.const import STATE_UNKNOWN
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.ebay.parsers.payload import summarize_payload
    from custom_components.ebay.sensor import EbaySummarySensor, SUMMARY_SENSORS

    class Emitter(EbayEventMixin):
        def __init__(self) -> None:
            self.options = dict(DEFAULT_OPTIONS)
            self._event_callbacks = {}
            self._recent_events = {
                "watching": [],
                "bidding": [],
                "selling": [],
                "seller_ops": [],
            }
            self._recent_history_ending_soon = set()
            self._price_drop_below_active = set()
            self.emitted: list[tuple[str, str]] = []

        def _emit(
            self,
            kind: str,
            event_type: str,
            item: dict[str, Any],
            *,
            record_history: bool | None = None,
            history_key: Any = None,
            **extra: Any,
        ) -> bool:
            self.emitted.append((kind, event_type))
            return True

    # 1. Price-drop & bid/watcher/view metric changes are suppressed on cutover, then resume
    events_host = Emitter()
    prev_item = {
        **_sample_item("watched", "w100"),
        "current_price": 50.0,
        "bid_count": 2,
        "watchers": 4,
    }
    curr_cutover = {
        **_sample_item("watched", "w100"),
        "current_price": 40.0,  # would normally fire price drop if not cutover
        "bid_count": None,
        "watchers": None,
    }
    old_data = {
        "watched": {"w100": prev_item},
        "bidding": {},
        "selling": {},
        "selling_classification": {},
        "section_providers": {"watched": "trading_xml", "bidding": "trading_xml"},
    }
    cutover_data = {
        "watched": {"w100": curr_cutover},
        "bidding": {},
        "selling": {},
        "selling_classification": {},
        "section_providers": {"watched": "graphql", "bidding": "trading_xml"},
    }
    events_host._detect_transition_events(old_data, cutover_data)
    assert events_host.emitted == []

    # Baseline price updated during cutover, so next steady-state drop triggers normally
    next_steady = {
        "watched": {"w100": {**_sample_item("watched", "w100"), "current_price": 30.0}},
        "bidding": {},
        "selling": {},
        "selling_classification": {},
        "section_providers": {"watched": "graphql", "bidding": "trading_xml"},
    }
    events_host._detect_transition_events(cutover_data, next_steady)
    assert any(ev[1] == "watched_item_price_decreased" for ev in events_host.emitted)

    # 2. Unknown selling views/watchers/offers return None (not 0) across payload & HA sensor
    selling_unknown_metrics = {
        "s1": {
            "item_id": "s1",
            "title": "Modern Item",
            "current_price": 25.0,
            "currency": "USD",
            "end_time": None,
            "seconds_left": 3600,
            "url": "https://www.ebay.com/itm/s1",
            "bid_count": None,
            "watchers": None,
            "views": None,
            "offers": None,
            "questions": None,
            "quantity_sold": 0,
        }
    }
    summary = summarize_payload({}, {}, selling_unknown_metrics, 3600)
    assert summary["selling_total_views"] is None
    assert summary["selling_total_watchers"] is None
    assert summary["selling_total_offers"] is None
    assert summary["highest_view_count_item"] is None
    assert summary["highest_watcher_count_item"] is None

    coord = MagicMock()
    coord.data = {"summary": summary, "selling": selling_unknown_metrics}
    entry = MockConfigEntry(domain="ebay", entry_id="entry-none-test")
    views_desc = next(d for d in SUMMARY_SENSORS if d.key == "selling_total_views")
    watchers_desc = next(
        d for d in SUMMARY_SENSORS if d.key == "selling_total_watchers"
    )
    views_sensor = EbaySummarySensor(coord, entry, views_desc)
    watchers_sensor = EbaySummarySensor(coord, entry, watchers_desc)
    assert views_sensor.native_value is None
    assert watchers_sensor.native_value is None
    assert STATE_UNKNOWN  # HA maps None native_value to unknown


def test_unknown_sold_unsold_does_not_overwrite_reliable_previous_classification() -> (
    None
):
    """'unknown' or truncated sold/unsold status preserves prior 'sold'/'unsold' state."""
    client = _client()
    client.async_fetch_modern_selling_listings = AsyncMock(return_value=({}, False))
    client.async_fetch_modern_sold_unsold_classification = AsyncMock(
        return_value=({"s1": "unknown", "s2": "unpaid", "s3": "cancelled"}, 0, 0, True)
    )
    prev = {
        "selling_classification": {"s1": "sold", "s2": "unpaid"},
        "summary": {"sold_items_count": 1, "unsold_items_count": 0},
    }
    payload = asyncio.run(
        client.async_fetch_data(
            buying_enabled=False,
            selling_enabled=True,
            analytics_enabled=False,
            ending_soon_threshold_seconds=3600,
            granted_scopes=join_scopes(
                (SCOPE_SELL_LISTING_READ, SCOPE_SELL_ORDER_READ)
            ),
            modern_api_enabled=True,
            previous=prev,
            sections={SECTION_SELLING},
        )
    )
    assert payload["selling_classification"]["s1"] == "sold"
    assert payload["selling_classification"]["s3"] == "cancelled"
    assert payload["sold_item_ids"] == ["s1"]


def test_capability_selection_and_scope_change_invalidation() -> None:
    """Changing granted_scopes clears capability_cache; disabled capabilities skip GraphQL."""
    from custom_components.ebay.const import (
        MODERN_CAPABILITY_LISTINGS,
        MODERN_CAPABILITY_WATCHLIST,
    )

    client = _client()
    client.capability_cache.mark_denied(
        ListingQuery.USER_WATCH_LIST.value,
        "http_403",
        environment="production",
        site_id="0",
    )
    client.async_fetch_modern_watchlist = AsyncMock(return_value=({}, False))
    client.async_fetch_modern_bidding = AsyncMock(
        side_effect=AssertionError("Bidding capability disabled")
    )
    client.async_fetch_modern_selling_listings = AsyncMock(return_value=({}, False))
    client.async_fetch_modern_active_offers = AsyncMock(
        side_effect=AssertionError("Offers capability disabled")
    )
    client.async_fetch_modern_sold_unsold_classification = AsyncMock(
        side_effect=AssertionError("Orders/commitments capability disabled")
    )

    # First poll establishes granted_scopes snapshot
    asyncio.run(
        client.async_fetch_data(
            buying_enabled=True,
            selling_enabled=True,
            analytics_enabled=False,
            ending_soon_threshold_seconds=3600,
            granted_scopes=join_scopes(
                (SCOPE_IDENTITY_READONLY, SCOPE_BUY_WATCHLIST_READ)
            ),
            modern_api_enabled=True,
            modern_capabilities=[
                MODERN_CAPABILITY_WATCHLIST,
                MODERN_CAPABILITY_LISTINGS,
            ],
            sections={SECTION_BUYING, SECTION_SELLING},
        )
    )
    assert client.capability_cache.is_denied(
        ListingQuery.USER_WATCH_LIST.value, environment="production", site_id="0"
    )
    client.async_fetch_modern_watchlist.assert_not_awaited()

    # Second poll with changed granted_scopes invalidates prior 403 cache entry
    asyncio.run(
        client.async_fetch_data(
            buying_enabled=True,
            selling_enabled=True,
            analytics_enabled=False,
            ending_soon_threshold_seconds=3600,
            granted_scopes=join_scopes(
                (
                    SCOPE_IDENTITY_READONLY,
                    SCOPE_BUY_WATCHLIST_READ,
                    SCOPE_BUY_AUCTION_READ,
                    SCOPE_SELL_LISTING_READ,
                    SCOPE_SELL_OFFER_READ,
                    SCOPE_SELL_ORDER_READ,
                )
            ),
            modern_api_enabled=True,
            modern_capabilities=[
                MODERN_CAPABILITY_WATCHLIST,
                MODERN_CAPABILITY_LISTINGS,
            ],
            sections={SECTION_BUYING, SECTION_SELLING},
        )
    )
    assert not client.capability_cache.is_denied(
        ListingQuery.USER_WATCH_LIST.value, environment="production", site_id="0"
    )
    client.async_fetch_modern_watchlist.assert_awaited_once()
    client.async_fetch_modern_selling_listings.assert_awaited_once()


def test_optional_rest_sections_partial_failures_and_truncation_in_modern_only() -> (
    None
):
    """Optional REST sections propagate partial failures & truncation without XML."""
    from custom_components.ebay.clients.errors import EbayPartialFailure
    from custom_components.ebay.clients.scopes import (
        SCOPE_ANALYTICS_READONLY,
        SCOPE_FULFILLMENT_READONLY,
        SCOPE_PAYMENT_DISPUTE,
    )
    from custom_components.ebay.const import (
        SECTION_FULFILLMENT,
        SECTION_SELLER_STANDARDS,
    )

    client = _client()
    client.async_call_trading_api = AsyncMock(
        side_effect=AssertionError("Trading XML must not run in modern-only")
    )
    client.async_fetch_orders = AsyncMock(return_value=({"by_id": {}}, True))
    client.async_fetch_payment_disputes = AsyncMock(
        side_effect=EbayApiError("disputes down", status=503)
    )
    client.async_fetch_seller_standards = AsyncMock(
        side_effect=EbayApiError("standards down", status=503)
    )
    client.async_fetch_feedback = AsyncMock(
        side_effect=EbayPartialFailure("feedback_user_lookup")
    )

    scopes = join_scopes(
        (
            SCOPE_IDENTITY_READONLY,
            SCOPE_FULFILLMENT_READONLY,
            SCOPE_PAYMENT_DISPUTE,
            SCOPE_ANALYTICS_READONLY,
            SCOPE_FEEDBACK,
        )
    )
    res = asyncio.run(
        client.async_fetch_data(
            buying_enabled=False,
            selling_enabled=False,
            analytics_enabled=False,
            fulfillment_enabled=True,
            seller_standards_enabled=True,
            feedback_enabled=True,
            ending_soon_threshold_seconds=3600,
            granted_scopes=scopes,
            modern_api_enabled=True,
            sections={
                SECTION_FULFILLMENT,
                SECTION_SELLER_STANDARDS,
                SECTION_FEEDBACK,
            },
        )
    )
    assert "orders_truncated" in res["partial_failures"]
    assert "payment_disputes" in res["partial_failures"]
    assert "seller_standards" in res["partial_failures"]
    assert "feedback_user_lookup" in res["partial_failures"]


def test_zero_xml_policy_with_core_scope_retained_for_browse_and_manual_refresh(
    hass: Any,
) -> None:
    """AUTH_MODE_MODERN_ONLY with CORE_SCOPE retained allows Browse REST while rejecting 100% of Trading XML."""
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.ebay.button import EbayRefreshButton
    from custom_components.ebay.clients.errors import EbayPartialFailure
    from custom_components.ebay.clients.scopes import (
        RuntimeApiPolicy,
        missing_scopes_for_options,
        resolve_provider_policy,
        scopes_for_options,
    )
    from custom_components.ebay.const import (
        AUTH_MODE_MODERN_ONLY,
        CONF_AUTH_MODE,
        CONF_BROWSE_ENRICHMENT_ENABLED,
        CONF_BUYING_ENABLED,
        CONF_SELLING_ENABLED,
        SECTION_BUYING,
        SECTION_SELLING,
    )
    from custom_components.ebay.parsers.payload import summarize_payload

    # 1. Scope & policy decoupling: CORE_SCOPE + modern_only -> zero XML, REST Browse enabled
    from custom_components.ebay.const import (
        CONF_MODERN_CAPABILITIES,
        MODERN_CAPABILITY_BIDDING,
        MODERN_CAPABILITY_WATCHLIST,
    )

    requested = scopes_for_options(
        {
            CONF_BUYING_ENABLED: True,
            CONF_SELLING_ENABLED: False,
            CONF_BROWSE_ENRICHMENT_ENABLED: True,
            CONF_MODERN_CAPABILITIES: [
                MODERN_CAPABILITY_WATCHLIST,
                MODERN_CAPABILITY_BIDDING,
            ],
        },
        auth_mode=AUTH_MODE_MODERN_ONLY,
    )
    assert CORE_SCOPE in requested.split()
    assert SCOPE_BUY_WATCHLIST_READ in requested.split()
    assert missing_scopes_for_options(
        {SCOPE_IDENTITY_READONLY, SCOPE_BUY_WATCHLIST_READ, SCOPE_BUY_AUCTION_READ},
        {
            CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            CONF_BUYING_ENABLED: True,
            CONF_SELLING_ENABLED: False,
            CONF_BROWSE_ENRICHMENT_ENABLED: True,
        },
    ) == {CONF_BROWSE_ENRICHMENT_ENABLED: [CORE_SCOPE]}

    from custom_components.ebay.const import AUTH_MODE_DUAL, AUTH_MODE_LEGACY

    with pytest.raises(ValueError, match="Unsupported auth mode"):
        resolve_provider_policy(CORE_SCOPE, auth_mode="invalid_mode")
    dual_with_core_check = join_scopes((CORE_SCOPE, SCOPE_BUY_WATCHLIST_READ))
    leg_pol = resolve_provider_policy(dual_with_core_check, auth_mode=AUTH_MODE_LEGACY)
    assert leg_pol.allow_trading_xml is True
    assert leg_pol.allow_modern is False
    dual_pol = resolve_provider_policy(
        dual_with_core_check, auth_mode=AUTH_MODE_DUAL, modern_api_enabled=True
    )
    assert dual_pol.runtime_policy == RuntimeApiPolicy.TRANSITIONAL_DUAL
    assert dual_pol.allow_trading_xml is True
    assert dual_pol.allow_rest_browse is True
    no_auth_pol = resolve_provider_policy(set(), modern_api_enabled=True)
    assert no_auth_pol.allow_trading_xml is False
    assert no_auth_pol.allow_modern is False

    dual_with_core = join_scopes(
        (
            CORE_SCOPE,
            SCOPE_IDENTITY_READONLY,
            SCOPE_BUY_WATCHLIST_READ,
            SCOPE_BUY_AUCTION_READ,
            SCOPE_SELL_LISTING_READ,
            SCOPE_SELL_OFFER_READ,
            SCOPE_SELL_ORDER_READ,
        )
    )
    policy = resolve_provider_policy(
        dual_with_core,
        options={
            CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            CONF_BROWSE_ENRICHMENT_ENABLED: True,
        },
    )
    assert policy.runtime_policy == RuntimeApiPolicy.ZERO_XML_MODERN
    assert policy.allow_trading_xml is False
    assert policy.allow_modern is True
    assert policy.allow_rest_browse is True

    # 2. Direct Trading XML guard rejects any attempted Trading XML call when _allow_trading_xml=False
    guarded = _client()
    guarded._allow_trading_xml = False
    guarded._session.post = MagicMock(
        side_effect=AssertionError("HTTP POST to Trading XML must never execute")
    )
    with pytest.raises(EbayApiError, match="zero-XML runtime policy"):
        asyncio.run(guarded.async_call_trading_api("GetMyeBayBuying", "<xml/>"))
    with pytest.raises(EbayApiError, match="zero-XML runtime policy"):
        asyncio.run(guarded._async_call_trading_api_once("GetUser", "<xml/>"))

    # 3. Full zero-XML polling WITH CORE_SCOPE granted: Browse REST enrichment works,
    #    GraphQL 403 does NOT fall back to XML, feedback lookup does NOT call XML GetUser.
    client = _client()
    client._session.post = MagicMock(
        side_effect=AssertionError(
            "Trading XML HTTP POST must never run under modern_only"
        )
    )
    client.async_call_trading_api = AsyncMock(
        side_effect=AssertionError(
            "Trading XML must not run when auth_mode=modern_only"
        )
    )
    client._fetch_buying_pages = AsyncMock(
        side_effect=AssertionError("Buying XML must not run when auth_mode=modern_only")
    )
    client._fetch_selling_pages = AsyncMock(
        side_effect=AssertionError(
            "Selling XML must not run when auth_mode=modern_only"
        )
    )
    client._fetch_seller_list_views = AsyncMock(
        side_effect=AssertionError(
            "GetSellerList XML must not run when auth_mode=modern_only"
        )
    )
    client.async_fetch_sold_unsold_classification = AsyncMock(
        side_effect=AssertionError(
            "Sold/Unsold XML must not run when auth_mode=modern_only"
        )
    )

    browse_calls: list[tuple[str, dict[str, Any] | None]] = []

    async def _rest_get(url: str, **kwargs: Any) -> dict[str, Any]:
        browse_calls.append((url, kwargs.get("params")))
        return {
            "itemId": "v1|111222333|0",
            "title": "Browse Enriched Title",
            "image": {"imageUrl": "https://i.ebayimg.com/enriched.jpg"},
            "itemWebUrl": "https://www.ebay.com/itm/111222333",
            "price": {"value": "25.00", "currency": "USD"},
        }

    client._async_rest_get = AsyncMock(side_effect=_rest_get)
    client._async_graphql_query = AsyncMock(
        side_effect=[
            {
                "userWatchList": {
                    "items": [
                        {
                            "item": {
                                "itemId": "111222333",
                                "itemIdRestReference": "v1|111222333|0",
                                "itemTerms": {
                                    "pricingTerms": {
                                        "fixedPrice": {
                                            "original": {
                                                "value": "25.00",
                                                "currency": "USD",
                                            }
                                        }
                                    }
                                },
                            }
                        }
                    ],
                    "pagination": {"nextCursor": None},
                    "watchListCount": 1,
                }
            },
            {
                "userBiddingActivity": {
                    "auctions": [],
                    "paginationOutput": {"nextCursor": None},
                }
            },
        ]
    )

    # Mock selling to simulate 403 permission error -> MUST NOT fall back to XML even with CORE_SCOPE!
    client.async_fetch_modern_selling_listings = AsyncMock(
        side_effect=EbayGraphQLPermissionError("forbidden")
    )
    with pytest.raises(EbayGraphQLPermissionError):
        asyncio.run(
            client.async_fetch_data(
                buying_enabled=True,
                selling_enabled=True,
                analytics_enabled=False,
                ending_soon_threshold_seconds=3600,
                granted_scopes=dual_with_core,
                auth_mode=AUTH_MODE_MODERN_ONLY,
                browse_enrichment_enabled=True,
                sections={SECTION_BUYING, SECTION_SELLING},
            )
        )
    client.async_call_trading_api.assert_not_awaited()
    client._fetch_buying_pages.assert_not_awaited()
    client._fetch_selling_pages.assert_not_awaited()
    assert len(browse_calls) == 1
    assert "/item/v1%7C111222333%7C0" in browse_calls[0][0]
    assert browse_calls[0][1] is None  # default full Browse payload (not COMPACT)

    # Verify buying-only fetch preserves Browse title, image, price, and URL
    client._async_graphql_query = AsyncMock(
        side_effect=[
            {
                "userWatchList": {
                    "items": [
                        {
                            "item": {
                                "itemId": "111222333",
                                "itemIdRestReference": "v1|111222333|0",
                            }
                        }
                    ],
                    "pagination": {"nextCursor": None},
                    "watchListCount": 1,
                }
            },
            {
                "userBiddingActivity": {
                    "auctions": [],
                    "paginationOutput": {"nextCursor": None},
                }
            },
        ]
    )
    buying_payload = asyncio.run(
        client.async_fetch_data(
            buying_enabled=True,
            selling_enabled=False,
            analytics_enabled=False,
            ending_soon_threshold_seconds=3600,
            granted_scopes=dual_with_core,
            auth_mode=AUTH_MODE_MODERN_ONLY,
            browse_enrichment_enabled=True,
            sections={SECTION_BUYING},
        )
    )
    watched_1 = buying_payload["watched"]["111222333"]
    assert watched_1["title"] == "Browse Enriched Title"
    assert watched_1["image"] == "https://i.ebayimg.com/enriched.jpg"
    assert watched_1["current_price"] == 25.0
    assert watched_1["url"] == "https://www.ebay.com/itm/111222333"
    assert client.get_modern_api_diagnostics()["runtime_policy"] == "zero_xml_modern"
    assert client.get_modern_api_diagnostics()["allow_trading_xml"] is False
    assert client.get_modern_api_diagnostics()["allow_rest_browse"] is True

    # Feedback lookup without identity scope under zero-XML policy WITH CORE_SCOPE refuses GetUser XML
    fb_client = _client()
    fb_client._granted_scopes = {CORE_SCOPE}
    fb_client._granted_scopes_explicit = True
    fb_client._allow_trading_xml = False
    fb_client.async_call_trading_api = AsyncMock(
        side_effect=AssertionError("GetUser XML must NOT run under zero-XML policy")
    )
    with pytest.raises(EbayPartialFailure, match="feedback_user_lookup"):
        asyncio.run(fb_client.async_get_feedback_user_id())
    fb_client.async_call_trading_api.assert_not_awaited()

    # 4. Manual refresh & Coordinator propagate auth_mode=modern_only and allow_trading_xml=False
    entry = MockConfigEntry(
        domain="ebay",
        entry_id="entry-zero-xml",
        data={CONF_OAUTH_SCOPES: dual_with_core, CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY},
        options={
            **DEFAULT_OPTIONS,
            CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            CONF_MODERN_API_ENABLED: True,
            CONF_BROWSE_ENRICHMENT_ENABLED: True,
        },
    )
    api = Mock()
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
            "last_update": datetime.now(UTC),
            "last_successful_update": datetime.now(UTC),
            "partial_failures": [],
            "truncated_collections": {},
            "api_warnings": [],
            "section_last_fetched": {},
            "section_last_attempt": {},
            "section_last_success": {},
            "section_providers": {},
        }
    )
    coordinator = EbayDataUpdateCoordinator(hass, entry, api, dict(entry.options))
    coordinator.async_request_refresh = AsyncMock(
        side_effect=coordinator._async_update_data
    )
    refresh_btn = EbayRefreshButton(coordinator, entry)
    asyncio.run(refresh_btn.async_press())
    assert api.async_fetch_data.await_args.kwargs["auth_mode"] == AUTH_MODE_MODERN_ONLY
    assert api.async_fetch_data.await_args.kwargs["allow_trading_xml"] is False
    assert api.async_fetch_data.await_args.kwargs["browse_enrichment_enabled"] is True

    # 5. Unavailable telemetry never becomes 0 even when selling == {} under GraphQL/zero-XML
    empty_modern_summary = summarize_payload(
        {},
        {},
        {},
        3600,
        section_providers={
            "selling": "graphql",
            "views": "unavailable",
            "active_offers": "unavailable",
        },
    )
    assert empty_modern_summary["selling_total_views"] is None
    assert empty_modern_summary["selling_total_watchers"] is None
    assert empty_modern_summary["selling_total_offers"] is None
