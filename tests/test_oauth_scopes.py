"""Tests for modular OAuth scope helpers and seller-ops fetch gating."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

from custom_components.ebay.api import EbayApiClient
from custom_components.ebay.clients.scopes import (
    CORE_SCOPE,
    DEFAULT_SCOPE,
    SCOPE_ACCOUNT_READONLY,
    SCOPE_ANALYTICS_READONLY,
    SCOPE_FEEDBACK,
    SCOPE_FINANCES,
    SCOPE_FULFILLMENT_READONLY,
    SCOPE_PAYMENT_DISPUTE,
    has_core_scope,
    join_scopes,
    missing_scopes_for_options,
    parse_scope_set,
    resolve_granted_scopes,
    scopes_for_config_authorization,
    scopes_for_options,
)
from custom_components.ebay.const import (
    AUTH_MODE_LEGACY,
    CONF_ACCOUNT_PRIVILEGES_ENABLED,
    CONF_AUTH_MODE,
    CONF_BROWSE_ENRICHMENT_ENABLED,
    DEFAULT_OPTIONS,
    CONF_ANALYTICS_ENABLED,
    CONF_FEEDBACK_ENABLED,
    CONF_FINANCES_ENABLED,
    CONF_FULFILLMENT_ENABLED,
    CONF_MESSAGES_ENABLED,
    CONF_SELLER_STANDARDS_ENABLED,
    CONF_SELLING_ENABLED,
    SECTION_ACCOUNT_PRIVILEGES,
    SECTION_ANALYTICS,
    SECTION_FINANCES,
)


def test_scopes_for_options_core_only_by_default() -> None:
    assert scopes_for_options({}) == CORE_SCOPE
    assert (
        scopes_for_options(
            {
                CONF_ANALYTICS_ENABLED: False,
                CONF_FULFILLMENT_ENABLED: False,
                CONF_FEEDBACK_ENABLED: False,
                CONF_MESSAGES_ENABLED: False,
                CONF_SELLER_STANDARDS_ENABLED: False,
            }
        )
        == CORE_SCOPE
    )


def test_scopes_for_options_unions_enabled_modules() -> None:
    scopes = parse_scope_set(
        scopes_for_options(
            {
                CONF_FULFILLMENT_ENABLED: True,
                CONF_FEEDBACK_ENABLED: True,
            }
        )
    )
    assert CORE_SCOPE in scopes
    assert SCOPE_FULFILLMENT_READONLY in scopes
    assert SCOPE_PAYMENT_DISPUTE in scopes
    assert SCOPE_FEEDBACK in scopes
    assert len(scopes) == 4


def test_scopes_for_options_analytics_requires_selling() -> None:
    alone = parse_scope_set(
        scopes_for_options(
            {
                CONF_ANALYTICS_ENABLED: True,
                CONF_SELLING_ENABLED: False,
            }
        )
    )
    assert SCOPE_ANALYTICS_READONLY not in alone

    both = parse_scope_set(
        scopes_for_options(
            {
                CONF_ANALYTICS_ENABLED: True,
                CONF_SELLING_ENABLED: True,
            }
        )
    )
    assert SCOPE_ANALYTICS_READONLY in both

    assert (
        missing_scopes_for_options(
            CORE_SCOPE,
            {CONF_ANALYTICS_ENABLED: True, CONF_SELLING_ENABLED: False},
        )
        == {}
    )


def test_scopes_for_options_dedupes_shared_analytics_scope() -> None:
    scopes = scopes_for_options(
        {
            CONF_ANALYTICS_ENABLED: True,
            CONF_SELLING_ENABLED: True,
            CONF_SELLER_STANDARDS_ENABLED: True,
        }
    ).split()
    assert (
        scopes.count("https://api.ebay.com/oauth/api_scope/sell.analytics.readonly")
        == 1
    )


def test_missing_scopes_for_options() -> None:
    missing = missing_scopes_for_options(
        CORE_SCOPE,
        {CONF_FEEDBACK_ENABLED: True, CONF_FULFILLMENT_ENABLED: False},
    )
    assert list(missing) == [CONF_FEEDBACK_ENABLED]
    assert missing[CONF_FEEDBACK_ENABLED] == [SCOPE_FEEDBACK]
    assert (
        missing_scopes_for_options(DEFAULT_SCOPE, {CONF_FEEDBACK_ENABLED: True}) == {}
    )


def test_missing_scopes_analytics_skipped_without_selling_key() -> None:
    """Omitting CONF_SELLING_ENABLED skips Analytics (same as selling off)."""
    assert (
        missing_scopes_for_options(
            CORE_SCOPE,
            {CONF_ANALYTICS_ENABLED: True},
        )
        == {}
    )


def test_missing_scopes_analytics_with_selling_mirrors_runtime() -> None:
    """Runtime feature_options include selling so Analytics missing scope is detected."""
    missing = missing_scopes_for_options(
        CORE_SCOPE,
        {
            CONF_SELLING_ENABLED: True,
            CONF_ANALYTICS_ENABLED: True,
        },
    )
    assert list(missing) == [CONF_ANALYTICS_ENABLED]
    assert missing[CONF_ANALYTICS_ENABLED] == [SCOPE_ANALYTICS_READONLY]


def test_has_core_scope_and_resolve_granted_scopes() -> None:
    assert has_core_scope(CORE_SCOPE)
    assert has_core_scope(DEFAULT_SCOPE)
    assert not has_core_scope("https://api.ebay.com/oauth/api_scope/commerce.feedback")
    assert not has_core_scope(None)
    assert resolve_granted_scopes(CORE_SCOPE, {"scope": DEFAULT_SCOPE}) == join_scopes(
        parse_scope_set(DEFAULT_SCOPE)
    )
    assert resolve_granted_scopes(CORE_SCOPE, {}) == CORE_SCOPE


def test_seller_ops_fetch_without_selling_when_scopes_granted() -> None:
    """Seller-ops REST calls run even when active-listing selling is disabled."""

    class Client(EbayApiClient):
        def __init__(self) -> None:
            super().__init__(
                None,  # type: ignore[arg-type]
                environment="production",
                client_id="client",
                client_secret="secret",
                runame="runame",
                refresh_token="refresh",
                site_id="0",
            )
            self.async_fetch_orders = AsyncMock(
                return_value=({"awaiting_shipment": 1, "by_id": {}}, False)
            )
            self.async_fetch_payment_disputes = AsyncMock(
                return_value=({"open_count": 0}, False)
            )
            self.async_fetch_seller_standards = AsyncMock(return_value={})
            self.async_fetch_feedback = AsyncMock(return_value={})
            self.async_fetch_messages = AsyncMock(return_value=({}, False))

    client = Client()

    async def run() -> dict[str, Any]:
        return await client.async_fetch_data(
            buying_enabled=False,
            selling_enabled=False,
            analytics_enabled=False,
            fulfillment_enabled=True,
            ending_soon_threshold_seconds=3600,
            granted_scopes=join_scopes(
                (CORE_SCOPE, SCOPE_FULFILLMENT_READONLY, SCOPE_PAYMENT_DISPUTE)
            ),
        )

    payload = asyncio.run(run())
    assert client.async_fetch_orders.await_count == 1
    assert client.async_fetch_payment_disputes.await_count == 1
    assert payload["seller_ops"]["orders"]["awaiting_shipment"] == 1
    assert "orders_missing_scope" not in payload["partial_failures"]


def test_seller_ops_missing_scope_skips_fetch() -> None:
    """Enabled seller-ops without scopes soft-fail and skip API calls."""

    class Client(EbayApiClient):
        def __init__(self) -> None:
            super().__init__(
                None,  # type: ignore[arg-type]
                environment="production",
                client_id="client",
                client_secret="secret",
                runame="runame",
                refresh_token="refresh",
                site_id="0",
            )
            self.async_fetch_orders = AsyncMock()
            self.async_fetch_payment_disputes = AsyncMock()
            self.async_fetch_feedback = AsyncMock()

    client = Client()

    async def run() -> dict[str, Any]:
        return await client.async_fetch_data(
            buying_enabled=False,
            selling_enabled=False,
            analytics_enabled=False,
            fulfillment_enabled=True,
            feedback_enabled=True,
            ending_soon_threshold_seconds=3600,
            granted_scopes=CORE_SCOPE,
        )

    payload = asyncio.run(run())
    assert client.async_fetch_orders.await_count == 0
    assert client.async_fetch_feedback.await_count == 0
    assert "orders_missing_scope" in payload["partial_failures"]
    assert "feedback_missing_scope" in payload["partial_failures"]
    assert CONF_FEEDBACK_ENABLED in payload["missing_scopes"]
    assert CONF_FULFILLMENT_ENABLED in payload["missing_scope_features"]


def test_analytics_unknown_site_becomes_partial_failure() -> None:
    """Analytics is skipped for unknown site IDs without calling traffic report."""

    class Client(EbayApiClient):
        def __init__(self) -> None:
            super().__init__(
                None,  # type: ignore[arg-type]
                environment="production",
                client_id="client",
                client_secret="secret",
                runame="runame",
                refresh_token="refresh",
                site_id="999",
            )
            self.async_fetch_analytics_views = AsyncMock()

    client = Client()
    previous = {
        "selling": {"s1": {"item_id": "s1", "title": "Item"}},
        "watched": {},
        "bidding": {},
        "summary": {"sold_items_count": None, "unsold_items_count": None},
        "seller_ops": {},
        "partial_failures": [],
        "truncated_collections": {},
        "section_last_fetched": {},
        "selling_classification": {},
        "api_warnings": [],
    }

    async def run() -> dict[str, Any]:
        return await client.async_fetch_data(
            buying_enabled=False,
            selling_enabled=True,
            analytics_enabled=True,
            ending_soon_threshold_seconds=3600,
            granted_scopes=join_scopes((CORE_SCOPE, SCOPE_ANALYTICS_READONLY)),
            previous=previous,
            sections={SECTION_ANALYTICS},
        )

    payload = asyncio.run(run())
    assert client.async_fetch_analytics_views.await_count == 0
    assert "analytics_views_unsupported" in payload["partial_failures"]


def test_analytics_missing_scope_classified_when_selling_enabled() -> None:
    """Runtime refresh reports analytics_views_missing_scope when scope absent."""
    from custom_components.ebay.const import CONF_ANALYTICS_ENABLED

    class Client(EbayApiClient):
        def __init__(self) -> None:
            super().__init__(
                None,  # type: ignore[arg-type]
                environment="production",
                client_id="client",
                client_secret="secret",
                runame="runame",
                refresh_token="refresh",
                site_id="0",
            )
            self.async_fetch_analytics_views = AsyncMock()

    client = Client()
    previous = {
        "selling": {"s1": {"item_id": "s1", "title": "Item"}},
        "watched": {},
        "bidding": {},
        "summary": {"sold_items_count": None, "unsold_items_count": None},
        "seller_ops": {},
        "partial_failures": [],
        "truncated_collections": {},
        "section_last_fetched": {},
        "selling_classification": {},
        "api_warnings": [],
    }

    async def run() -> dict[str, Any]:
        return await client.async_fetch_data(
            buying_enabled=False,
            selling_enabled=True,
            analytics_enabled=True,
            ending_soon_threshold_seconds=3600,
            granted_scopes=CORE_SCOPE,
            previous=previous,
            sections={SECTION_ANALYTICS},
        )

    payload = asyncio.run(run())
    assert client.async_fetch_analytics_views.await_count == 0
    assert "analytics_views_missing_scope" in payload["partial_failures"]
    assert CONF_ANALYTICS_ENABLED in payload["missing_scope_features"]
    assert "analytics_views" not in payload["partial_failures"]


def test_scopes_for_options_account_privileges_and_finances() -> None:
    scopes = parse_scope_set(
        scopes_for_options(
            {
                CONF_ACCOUNT_PRIVILEGES_ENABLED: True,
                CONF_FINANCES_ENABLED: True,
            }
        )
    )
    assert SCOPE_ACCOUNT_READONLY in scopes
    assert SCOPE_FINANCES in scopes
    assert CORE_SCOPE in scopes


def test_finances_unsupported_marketplace_skips_fetch() -> None:
    """FR and similar marketplaces soft-fail finances without calling the API."""

    class Client(EbayApiClient):
        def __init__(self) -> None:
            super().__init__(
                None,  # type: ignore[arg-type]
                environment="production",
                client_id="client",
                client_secret="secret",
                runame="runame",
                refresh_token="refresh",
                site_id="71",  # EBAY_FR
            )
            self.async_fetch_finances = AsyncMock()

    client = Client()

    async def run() -> dict[str, Any]:
        return await client.async_fetch_data(
            buying_enabled=False,
            selling_enabled=False,
            analytics_enabled=False,
            finances_enabled=True,
            ending_soon_threshold_seconds=3600,
            granted_scopes=join_scopes((CORE_SCOPE, SCOPE_FINANCES)),
            sections={SECTION_FINANCES},
        )

    payload = asyncio.run(run())
    assert client.async_fetch_finances.await_count == 0
    assert "finances_unsupported" in payload["partial_failures"]


def test_account_privileges_fetch_when_enabled() -> None:

    class Client(EbayApiClient):
        def __init__(self) -> None:
            super().__init__(
                None,  # type: ignore[arg-type]
                environment="production",
                client_id="client",
                client_secret="secret",
                runame="runame",
                refresh_token="refresh",
                site_id="0",
            )
            self.async_fetch_account_privileges = AsyncMock(
                return_value={
                    "seller_registration_completed": True,
                    "amount_remaining": 100.0,
                    "amount_used": 900.0,
                    "amount_currency": "USD",
                    "quantity_remaining": 20,
                    "quantity_used": 180,
                    "near_limit": False,
                }
            )

    client = Client()

    async def run() -> dict[str, Any]:
        return await client.async_fetch_data(
            buying_enabled=False,
            selling_enabled=False,
            analytics_enabled=False,
            account_privileges_enabled=True,
            ending_soon_threshold_seconds=3600,
            granted_scopes=join_scopes((CORE_SCOPE, SCOPE_ACCOUNT_READONLY)),
            sections={SECTION_ACCOUNT_PRIVILEGES},
        )

    payload = asyncio.run(run())
    assert client.async_fetch_account_privileges.await_count == 1
    assert payload["summary"]["selling_registered"] is True
    assert payload["summary"]["listing_amount_remaining"] == 100.0
    assert payload["summary"]["listing_amount_used"] == 900.0
    assert payload["summary"]["listing_amount_currency"] == "USD"
    assert payload["summary"]["listing_quantity_used"] == 180


def test_scopes_for_config_authorization_matches_legacy_flow_helper() -> None:
    """Config-flow scope resolution uses the shared authorization helper."""
    requested = scopes_for_config_authorization(
        is_reauth=False,
        flow_data={
            CONF_AUTH_MODE: AUTH_MODE_LEGACY,
            CONF_BROWSE_ENRICHMENT_ENABLED: True,
        },
        default_options=DEFAULT_OPTIONS,
    )
    assert CORE_SCOPE in requested.split()
    assert scopes_for_config_authorization(
        is_reauth=False,
        flow_data={CONF_AUTH_MODE: AUTH_MODE_LEGACY},
        default_options=DEFAULT_OPTIONS,
    ) == scopes_for_options(
        {**DEFAULT_OPTIONS, CONF_AUTH_MODE: AUTH_MODE_LEGACY},
        auth_mode=AUTH_MODE_LEGACY,
    )
