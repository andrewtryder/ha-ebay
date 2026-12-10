"""Comprehensive v2.0.0 upgrade, data-preservation, telemetry, and staging tests."""

from __future__ import annotations

from datetime import datetime, timedelta, UTC
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ebay import async_migrate_entry
from custom_components.ebay.account_identity import (
    AccountBindingState,
    AccountEquivalence,
    AccountIdentifierType,
    AccountIdentity,
    AccountIdentityProvenance,
    compare_account_identities,
)
from custom_components.ebay.api import EbayApiClient
from custom_components.ebay.clients.errors import (
    EbayTradingOperationUnavailableError,
)
from custom_components.ebay.clients.scopes import (
    CORE_SCOPE,
    SCOPE_ANALYTICS_READONLY,
    SCOPE_BUY_AUCTION_READ,
    SCOPE_BUY_WATCHLIST_READ,
    SCOPE_FULFILLMENT_READONLY,
    SCOPE_IDENTITY_READONLY,
    SCOPE_PAYMENT_DISPUTE,
    SCOPE_SELL_COMMITMENT_READ,
    SCOPE_SELL_LISTING_READ,
    SCOPE_SELL_OFFER_READ,
    SCOPE_SELL_ORDER_READ,
    join_scopes,
    missing_scopes_for_options,
)
from custom_components.ebay.config_flow import EbayConfigFlow
from custom_components.ebay.const import (
    AUTH_MODE_DUAL,
    AUTH_MODE_LEGACY,
    AUTH_MODE_MODERN_ONLY,
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_IDENTITY,
    CONF_ACCOUNT_USERNAME,
    CONF_ANALYTICS_ENABLED,
    CONF_AUTH_MODE,
    CONF_BROWSE_ENRICHMENT_ENABLED,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_ENTITY_MODE,
    CONF_ENVIRONMENT,
    CONF_FULFILLMENT_ENABLED,
    CONF_MODERN_API_ENABLED,
    CONF_MODERN_CAPABILITIES,
    CONF_OAUTH_SCOPES,
    CONF_PENDING_OPTIONS,
    CONF_PER_ITEM_CAP,
    CONF_PINNED_ITEM_IDS,
    CONF_PINNED_ITEM_PRICE_TARGETS,
    CONF_POLL_INTERVAL,
    CONF_REAUTH_GENERATION,
    CONF_RUNAME,
    CONF_SITE_ID,
    DEFAULT_OPTIONS,
    DOMAIN,
    ENTITY_MODE_DETAILED,
    ENV_PRODUCTION,
    MODERN_CAPABILITY_COMMITMENTS,
    MODERN_CAPABILITY_LISTINGS,
    MODERN_CAPABILITY_OFFERS,
    MODERN_CAPABILITY_ORDERS,
    SECTION_BUYING,
    SECTION_SELLING,
)
from custom_components.ebay.options_flow import OPTIONS_MENU, EbayOptionsFlow
from custom_components.ebay.storage import (
    async_save_ending_soon_fired,
    async_save_inactive_item_sensors,
    async_save_repair_streaks,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


def _v130_entry_data(
    *,
    scopes: str = join_scopes(
        [CORE_SCOPE, SCOPE_ANALYTICS_READONLY, SCOPE_FULFILLMENT_READONLY]
    ),
) -> dict[str, Any]:
    """Return a realistic v1.3.0 config entry data payload (version=5)."""
    return {
        CONF_ENVIRONMENT: ENV_PRODUCTION,
        CONF_CLIENT_ID: "v130-client-id",
        CONF_CLIENT_SECRET: "v130-client-secret",
        CONF_RUNAME: "v130-Test-Runame-PRD-123",
        CONF_SITE_ID: "0",
        CONF_OAUTH_SCOPES: scopes,
        CONF_ACCOUNT_ID: "EIAS-LEGACY-1",
        CONF_ACCOUNT_USERNAME: "legacy_seller",
        CONF_ACCOUNT_IDENTITY: {
            "entry_id": "v130_entry_id",
            "environment": ENV_PRODUCTION,
            "client_id": "v130-client-id",
            "account_id": "EIAS-LEGACY-1",
            "identifier_type": "eias_token",
            "username": "legacy_seller",
            "binding_state": "verified",
            "provenance": "authenticated_get_user",
            "verified_at": "2026-10-01T00:00:00+00:00",
            "failure_reason": "none",
            "eias_token": "EIAS-LEGACY-1",
            "modern_user_id": None,
            "reauth_generation": 0,
        },
        "auth_implementation": f"{DOMAIN}:{ENV_PRODUCTION}:v130-client-id",
        "token": {
            "access_token": "legacy-access-token",
            "refresh_token": "legacy-refresh-token",
            "expires_in": 7200,
            "expires_at": 4102444800.0,
            "token_type": "Bearer",
        },
    }


def _v130_options() -> dict[str, Any]:
    """Return user-customized v1.3.0 options with pins, price targets, and optional REST modules."""
    return {
        **DEFAULT_OPTIONS,
        CONF_POLL_INTERVAL: 15,
        CONF_ENTITY_MODE: ENTITY_MODE_DETAILED,
        CONF_PER_ITEM_CAP: 50,
        CONF_PINNED_ITEM_IDS: ["111000111", "222000222"],
        CONF_PINNED_ITEM_PRICE_TARGETS: [
            {"item_id": "111000111", "amount": "45.00", "currency": "USD"}
        ],
        CONF_ANALYTICS_ENABLED: True,
        CONF_FULFILLMENT_ENABLED: True,
    }


def _sample_legacy_payload() -> dict[str, Any]:
    """Return a realistic coordinator payload from Trading XML + optional REST."""
    now = datetime.now(UTC)
    end_soon = now + timedelta(minutes=25)
    end_later = now + timedelta(hours=12)
    return {
        "watched": {
            "111000111": {
                "item_id": "111000111",
                "title": "Watched Camera",
                "listing_type": "FixedPriceItem",
                "current_price": 40.0,
                "currency": "USD",
                "end_time": end_soon,
                "seconds_left": 1500,
                "bid_count": 0,
                "url": "https://www.ebay.com/itm/111000111",
                "image": "https://i.ebayimg.com/111.jpg",
            }
        },
        "bidding": {},
        "selling": {
            "222000222": {
                "item_id": "222000222",
                "title": "Selling Lens",
                "listing_type": "FixedPriceItem",
                "current_price": 199.0,
                "currency": "USD",
                "end_time": end_later,
                "seconds_left": 43200,
                "quantity": 2,
                "quantity_available": 1,
                "quantity_sold": 1,
                "watchers": 7,
                "views": 120,
                "analytics_views_30d": 35,
                "offers": 1,
                "questions": 0,
                "bid_count": 0,
                "url": "https://www.ebay.com/itm/222000222",
                "image": "https://i.ebayimg.com/222.jpg",
            }
        },
        "seller_ops": {
            "orders": {
                "awaiting_shipment": 1,
                "shipping_today": 0,
                "overdue": 0,
                "shipped": 2,
                "partially_fulfilled": 0,
                "by_id": {"ORD-1": {"order_id": "ORD-1"}},
            },
            "disputes": {"open_count": 0, "by_id": {}},
            "standards": {},
            "feedback": {},
            "messages": {},
            "account_privileges": {},
            "finances": {},
        },
        "selling_classification": {"333000333": "sold"},
        "sold_item_ids": ["333000333"],
        "unsold_item_ids": [],
        "summary": {
            "active_selling_items": 1,
            "watched_items": 1,
            "bidding_items": 0,
            "selling_total_bids": 0,
            "selling_total_offers": 1,
            "active_listings_quantity_sold": 1,
            "sold_items_count": 1,
            "unsold_items_count": 0,
            "selling_total_watchers": 7,
            "selling_total_views": 120,
            "watched_ending_soon": 1,
            "selling_ending_soon": 0,
            "items_ending_soon": [],
            "items_with_offers": [],
            "items_with_bids": [],
            "items_with_questions": [],
            "highest_watcher_count_item": None,
            "highest_view_count_item": None,
            "orders_awaiting_shipment": 1,
            "orders_shipping_today": 0,
            "orders_overdue": 0,
            "orders_shipped": 2,
            "orders_partially_fulfilled": 0,
            "open_payment_disputes": 0,
            "section_providers": {
                "watched": "trading_xml",
                "bidding": "trading_xml",
                "selling": "trading_xml",
                "sold_unsold": "trading_xml",
                "views": "trading_xml",
                "active_offers": "trading_xml",
            },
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
        "section_last_fetched": {
            "buying": now,
            "selling": now,
            "analytics": now,
            "fulfillment": now,
        },
        "section_last_attempt": {
            "buying": now,
            "selling": now,
            "analytics": now,
            "fulfillment": now,
        },
        "section_last_success": {
            "buying": now,
            "selling": now,
            "analytics": now,
            "fulfillment": now,
        },
        "sold_unsold_last_fetched": now,
        "section_providers": {
            "watched": "trading_xml",
            "bidding": "trading_xml",
            "selling": "trading_xml",
            "sold_unsold": "trading_xml",
            "views": "trading_xml",
            "active_offers": "trading_xml",
        },
        "refreshed_sections": ["buying", "selling", "analytics", "fulfillment"],
    }


async def test_v130_upgrade_staging_continuity_without_reauth(
    hass: HomeAssistant,
) -> None:
    """An existing v1.3.0 installation upgrades cleanly with all IDs, options, and state preserved."""
    hass.config.components.add("frontend")
    hass.config.components.add("my")
    assert await async_setup_component(hass, "calendar", {})
    assert await async_setup_component(hass, "event", {})

    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="v130_entry_id",
        unique_id="production:EIAS-LEGACY-1",
        title="eBay (legacy_seller)",
        version=5,
        data=_v130_entry_data(),
        options=_v130_options(),
    )
    entry.add_to_hass(hass)

    # Seed v1.3.0 persisted storage (ending-soon deduplication, repair streaks, inactive grace).
    future_end = (datetime.now(UTC) + timedelta(minutes=25)).isoformat()
    fired_key = ("v130_entry_id", "watching", "111000111", 900, future_end)
    await async_save_ending_soon_fired(hass, entry.entry_id, {fired_key})
    await async_save_repair_streaks(hass, entry.entry_id, {"partial_failure:orders": 1})
    await async_save_inactive_item_sensors(
        hass,
        entry.entry_id,
        {"v130_entry_id_watched_999000999_price": datetime.now(UTC)},
    )

    payload = _sample_legacy_payload()
    with patch(
        "custom_components.ebay.api.EbayApiClient.async_fetch_data",
        AsyncMock(return_value=payload),
    ) as mock_fetch:
        assert await async_migrate_entry(hass, entry) is True
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()

    # No forced reauthorization; runs cleanly in legacy compatibility mode.
    assert not any(
        flow.get("context", {}).get("source") == config_entries.SOURCE_REAUTH
        for flow in hass.config_entries.flow.async_progress()
    )
    assert mock_fetch.await_args.kwargs.get("auth_mode") is None
    assert entry.unique_id == "production:EIAS-LEGACY-1"
    assert entry.entry_id == "v130_entry_id"
    assert entry.options[CONF_PINNED_ITEM_IDS] == ["111000111", "222000222"]
    assert entry.options[CONF_ANALYTICS_ENABLED] is True
    assert entry.options[CONF_FULFILLMENT_ENABLED] is True
    assert fired_key in entry.runtime_data._fired_ending_soon

    dev_reg = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
    assert any((DOMAIN, entry.entry_id) in dev.identifiers for dev in devices)

    ent_reg = er.async_get(hass)
    entry_entities = er.async_entries_for_config_entry(ent_reg, entry.entry_id)
    unique_ids = {entity.unique_id for entity in entry_entities}
    assert f"{entry.entry_id}_active_selling_items" in unique_ids
    assert (
        ent_reg.async_get_entity_id(
            "calendar", DOMAIN, f"{entry.entry_id}_watched_items"
        )
        is not None
    )
    assert (
        ent_reg.async_get_entity_id(
            "calendar", DOMAIN, f"{entry.entry_id}_selling_items"
        )
        is not None
    )
    assert (
        ent_reg.async_get_entity_id(
            "event", DOMAIN, f"{entry.entry_id}_watching_activity"
        )
        is not None
    )
    assert (
        ent_reg.async_get_entity_id(
            "event", DOMAIN, f"{entry.entry_id}_selling_activity"
        )
        is not None
    )
    assert f"{entry.entry_id}_watched_111000111_price" in unique_ids
    assert f"{entry.entry_id}_selling_222000222_price" in unique_ids

    # Reload preserves every ID and entity association cleanly.
    with patch(
        "custom_components.ebay.api.EbayApiClient.async_fetch_data",
        AsyncMock(return_value=payload),
    ):
        assert await hass.config_entries.async_reload(entry.entry_id) is True
        await hass.async_block_till_done()

    ent_reg_after = er.async_get(hass)
    unique_ids_after = {
        entity.unique_id
        for entity in er.async_entries_for_config_entry(ent_reg_after, entry.entry_id)
    }
    assert unique_ids == unique_ids_after


async def test_guided_seller_only_upgrade_reuses_credentials_and_bridges_identity(
    hass: HomeAssistant,
) -> None:
    """Existing user upgrades via Options -> api_authorization -> reuses credentials -> dual verified."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="v130_upgrade_1",
        unique_id="production:EIAS-LEGACY-1",
        title="eBay (legacy_seller)",
        version=5,
        data=_v130_entry_data(),
        options=_v130_options(),
    )
    entry.add_to_hass(hass)

    options_flow = EbayOptionsFlow(entry)
    options_flow.hass = hass
    menu = await options_flow.async_step_init()
    assert "api_authorization" in menu["menu_options"]
    assert OPTIONS_MENU[0] == "api_authorization"

    auth_form = await options_flow.async_step_api_authorization()
    assert auth_form["step_id"] == "api_authorization"
    assert "Compatibility mode" in auth_form["description_placeholders"]["current_mode"]

    seller_caps = [
        MODERN_CAPABILITY_LISTINGS,
        MODERN_CAPABILITY_OFFERS,
        MODERN_CAPABILITY_ORDERS,
        MODERN_CAPABILITY_COMMITMENTS,
    ]
    next_menu = await options_flow.async_step_api_authorization(
        {
            CONF_AUTH_MODE: AUTH_MODE_DUAL,
            CONF_MODERN_CAPABILITIES: seller_caps,
            CONF_BROWSE_ENRICHMENT_ENABLED: True,
        }
    )
    assert next_menu["step_id"] == "init"

    with patch.object(hass.config_entries.flow, "async_init", AsyncMock()) as init_mock:
        save_res = await options_flow.async_step_save()
    assert save_res["type"] == "create_entry"
    # Live options stay unchanged while staged in pending_options.
    assert entry.options == _v130_options()
    assert CONF_PENDING_OPTIONS in entry.data
    assert entry.data[CONF_PENDING_OPTIONS][CONF_AUTH_MODE] == AUTH_MODE_DUAL
    assert entry.data[CONF_PENDING_OPTIONS][CONF_MODERN_CAPABILITIES] == seller_caps
    init_mock.assert_called_once()

    # Reauth flow offers credential reuse without re-entering Cert ID.
    reauth_flow = EbayConfigFlow()
    reauth_flow.hass = hass
    reauth_flow.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": entry.entry_id,
    }
    reauth_flow._get_reauth_entry = lambda: entry  # type: ignore[method-assign]

    confirm = await reauth_flow.async_step_reauth(entry.data)
    assert confirm["type"] == "menu"
    assert confirm["menu_options"] == [
        "reauth_reuse_credentials",
        "adjust_capabilities",
        "credentials",
    ]

    with patch.object(
        reauth_flow,
        "async_step_auth",
        AsyncMock(return_value={"type": "external", "step_id": "auth"}),
    ):
        reuse_res = await reauth_flow.async_step_reauth_reuse_credentials()
    assert reuse_res["type"] == "external"
    assert CORE_SCOPE in reauth_flow._requested_scopes
    assert SCOPE_IDENTITY_READONLY in reauth_flow._requested_scopes
    assert SCOPE_SELL_LISTING_READ in reauth_flow._requested_scopes
    assert SCOPE_ANALYTICS_READONLY in reauth_flow._requested_scopes
    assert SCOPE_FULFILLMENT_READONLY in reauth_flow._requested_scopes
    assert SCOPE_BUY_WATCHLIST_READ not in reauth_flow._requested_scopes
    assert SCOPE_BUY_AUCTION_READ not in reauth_flow._requested_scopes

    dual_identity = AccountIdentity(
        environment=ENV_PRODUCTION,
        client_id="v130-client-id",
        account_id="EIAS-LEGACY-1",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="legacy_seller",
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.DUAL_VERIFIED,
        eias_token="EIAS-LEGACY-1",
        modern_user_id="MOD-USER-99",
    )
    granted = join_scopes(
        [
            CORE_SCOPE,
            SCOPE_IDENTITY_READONLY,
            SCOPE_SELL_LISTING_READ,
            SCOPE_SELL_OFFER_READ,
            SCOPE_SELL_ORDER_READ,
            SCOPE_SELL_COMMITMENT_READ,
            SCOPE_ANALYTICS_READONLY,
            SCOPE_FULFILLMENT_READONLY,
            SCOPE_PAYMENT_DISPUTE,
        ]
    )
    with patch(
        "custom_components.ebay.config_flow.async_verify_authenticated_account",
        AsyncMock(return_value=dual_identity),
    ):
        finish_res = await reauth_flow.async_oauth_create_entry(
            {
                "auth_implementation": f"{DOMAIN}:{ENV_PRODUCTION}:v130-client-id",
                "token": {
                    "access_token": "new-access",
                    "refresh_token": "new-refresh",
                    "expires_in": 7200,
                    "scope": granted,
                },
            }
        )
    assert finish_res["type"] == "abort"
    assert finish_res["reason"] == "reauth_successful"
    assert entry.unique_id == "production:EIAS-LEGACY-1"
    assert entry.options[CONF_AUTH_MODE] == AUTH_MODE_DUAL
    assert entry.options[CONF_MODERN_API_ENABLED] is True
    assert entry.options[CONF_ANALYTICS_ENABLED] is True
    assert entry.options[CONF_FULFILLMENT_ENABLED] is True
    assert entry.options[CONF_MODERN_CAPABILITIES] == seller_caps
    assert CONF_PENDING_OPTIONS not in entry.data
    assert entry.data[CONF_REAUTH_GENERATION] == 1
    assert (
        missing_scopes_for_options(entry.data[CONF_OAUTH_SCOPES], entry.options) == {}
    )

    # Subsequent zero-XML reauth returning ONLY modern_user_id still matches SAME account!
    modern_only_identity = AccountIdentity(
        environment=ENV_PRODUCTION,
        client_id="v130-client-id",
        account_id="MOD-USER-99",
        identifier_type=AccountIdentifierType.MODERN_USER_ID,
        username="legacy_seller",
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.AUTHENTICATED_REST_IDENTITY,
        modern_user_id="MOD-USER-99",
    )
    assert (
        compare_account_identities(dual_identity, modern_only_identity)
        == AccountEquivalence.SAME
    )


async def test_unsupported_buyer_scope_retry_and_partial_grant_loop_prevention(
    hass: HomeAssistant,
) -> None:
    """Scope rejection routes to adjust_capabilities; partial grant narrows options to avoid loops."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="v130_retry_1",
        unique_id="production:EIAS-LEGACY-1",
        version=5,
        data=_v130_entry_data(),
        options={
            **DEFAULT_OPTIONS,
            CONF_AUTH_MODE: AUTH_MODE_DUAL,
            CONF_MODERN_API_ENABLED: True,
        },
    )
    entry.add_to_hass(hass)

    flow = EbayConfigFlow()
    flow.hass = hass
    flow.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": entry.entry_id,
    }
    flow._get_reauth_entry = lambda: entry  # type: ignore[method-assign]
    flow._requested_scopes = join_scopes(
        [
            CORE_SCOPE,
            SCOPE_IDENTITY_READONLY,
            SCOPE_BUY_WATCHLIST_READ,
            SCOPE_SELL_LISTING_READ,
        ]
    )

    # eBay rejects unsupported buyer scope -> routes safely to adjust_capabilities
    retry_form = await flow.async_step_auth({"error": "invalid_scope"})
    assert retry_form["type"] == "form"
    assert retry_form["step_id"] == "adjust_capabilities"
    assert retry_form["errors"] == {"base": "unsupported_scope_retry"}

    # User retries excluding buyer capabilities
    with patch.object(
        flow,
        "async_step_auth",
        AsyncMock(return_value={"type": "external", "step_id": "auth"}),
    ):
        retry_next = await flow.async_step_adjust_capabilities(
            {
                CONF_AUTH_MODE: AUTH_MODE_DUAL,
                CONF_MODERN_CAPABILITIES: [
                    MODERN_CAPABILITY_LISTINGS,
                    MODERN_CAPABILITY_OFFERS,
                ],
                CONF_BROWSE_ENRICHMENT_ENABLED: False,
            }
        )
    assert retry_next["type"] == "external"
    assert SCOPE_BUY_WATCHLIST_READ not in flow._requested_scopes
    assert SCOPE_SELL_LISTING_READ in flow._requested_scopes

    # Simulate partial grant: requested listings + offers, eBay grants listings only
    dual_identity = AccountIdentity(
        environment=ENV_PRODUCTION,
        client_id="v130-client-id",
        account_id="EIAS-LEGACY-1",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="legacy_seller",
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.DUAL_VERIFIED,
        eias_token="EIAS-LEGACY-1",
        modern_user_id="MOD-USER-99",
    )
    partial_granted = join_scopes(
        [CORE_SCOPE, SCOPE_IDENTITY_READONLY, SCOPE_SELL_LISTING_READ]
    )
    with patch(
        "custom_components.ebay.config_flow.async_verify_authenticated_account",
        AsyncMock(return_value=dual_identity),
    ):
        partial_menu = await flow.async_oauth_create_entry(
            {
                "auth_implementation": f"{DOMAIN}:{ENV_PRODUCTION}:v130-client-id",
                "token": {
                    "access_token": "tok",
                    "refresh_token": "ref",
                    "expires_in": 7200,
                    "scope": partial_granted,
                },
            }
        )
    # Must present limitations to user BEFORE committing partial grant.
    assert partial_menu["type"] == "menu"
    assert partial_menu["step_id"] == "reauth_partial_grant"
    assert (
        "offers" in partial_menu["description_placeholders"]["unavailable_capabilities"]
    )
    assert entry.data["token"]["refresh_token"] == "legacy-refresh-token"

    res = await flow.async_step_reauth_confirm_partial_grant()
    assert res["type"] == "abort"
    assert res["reason"] == "reauth_successful"
    # Narrowed to granted capabilities -> zero missing scope reauth loop!
    assert entry.options[CONF_MODERN_CAPABILITIES] == [MODERN_CAPABILITY_LISTINGS]
    assert (
        missing_scopes_for_options(entry.data[CONF_OAUTH_SCOPES], entry.options) == {}
    )

    # Cancelling partial-grant confirmation preserves original state untouched.
    cancel_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="v130_retry_cancel",
        unique_id="production:EIAS-LEGACY-1",
        version=5,
        data=_v130_entry_data(),
        options={**DEFAULT_OPTIONS, CONF_AUTH_MODE: AUTH_MODE_LEGACY},
    )
    cancel_entry.add_to_hass(hass)
    cancel_flow = EbayConfigFlow()
    cancel_flow.hass = hass
    cancel_flow.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": cancel_entry.entry_id,
    }
    cancel_flow._get_reauth_entry = lambda: cancel_entry  # type: ignore[method-assign]
    cancel_flow._data = {
        CONF_ENVIRONMENT: ENV_PRODUCTION,
        CONF_CLIENT_ID: "v130-client-id",
        CONF_CLIENT_SECRET: "v130-client-secret",
        CONF_RUNAME: "v130-Test-Runame-PRD-123",
        CONF_SITE_ID: "0",
        CONF_AUTH_MODE: AUTH_MODE_DUAL,
        CONF_MODERN_CAPABILITIES: [
            MODERN_CAPABILITY_LISTINGS,
            MODERN_CAPABILITY_OFFERS,
        ],
    }
    cancel_flow._requested_scopes = join_scopes(
        [
            CORE_SCOPE,
            SCOPE_IDENTITY_READONLY,
            SCOPE_SELL_LISTING_READ,
            SCOPE_SELL_OFFER_READ,
        ]
    )
    with patch(
        "custom_components.ebay.config_flow.async_verify_authenticated_account",
        AsyncMock(return_value=dual_identity),
    ):
        menu_2 = await cancel_flow.async_oauth_create_entry(
            {
                "auth_implementation": f"{DOMAIN}:{ENV_PRODUCTION}:v130-client-id",
                "token": {
                    "access_token": "new-tok",
                    "refresh_token": "new-ref",
                    "expires_in": 7200,
                    "scope": partial_granted,
                },
            }
        )
    assert menu_2["step_id"] == "reauth_partial_grant"
    abort_cancel = await cancel_flow.async_step_reauth_cancel_partial_grant()
    assert abort_cancel["type"] == "abort"
    assert abort_cancel["reason"] == "partial_grant_cancelled"
    assert cancel_entry.data["token"]["refresh_token"] == "legacy-refresh-token"
    assert cancel_entry.options[CONF_AUTH_MODE] == AUTH_MODE_LEGACY


async def test_reauth_aborts_and_cancel_preserve_credentials_and_options(
    hass: HomeAssistant,
) -> None:
    """Cancellation, wrong-account, unverifiable identity, and insufficient scopes preserve entry state."""
    base_data = _v130_entry_data()
    base_data[CONF_PENDING_OPTIONS] = {
        **_v130_options(),
        CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
    }
    base_opts = _v130_options()
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="v130_preserve_1",
        unique_id="production:EIAS-LEGACY-1",
        version=5,
        data=dict(base_data),
        options=dict(base_opts),
    )
    entry.add_to_hass(hass)

    # 1. Cancel reauth -> async_remove clears CONF_PENDING_OPTIONS without modifying tokens/options.
    flow_cancel = EbayConfigFlow()
    flow_cancel.hass = hass
    flow_cancel.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": entry.entry_id,
    }
    flow_cancel._get_reauth_entry = lambda: entry  # type: ignore[method-assign]
    flow_cancel.async_remove()
    assert CONF_PENDING_OPTIONS not in entry.data
    assert entry.options == base_opts
    assert entry.data["token"]["refresh_token"] == "legacy-refresh-token"

    # 2. Wrong account -> aborts with account_mismatch and clears pending_options.
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_PENDING_OPTIONS: {**_v130_options(), CONF_AUTH_MODE: AUTH_MODE_DUAL},
        },
    )
    flow_wrong = EbayConfigFlow()
    flow_wrong.hass = hass
    flow_wrong.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": entry.entry_id,
    }
    flow_wrong._get_reauth_entry = lambda: entry  # type: ignore[method-assign]
    flow_wrong._data = dict(base_data)
    flow_wrong._requested_scopes = join_scopes([CORE_SCOPE, SCOPE_IDENTITY_READONLY])

    wrong_identity = AccountIdentity(
        environment=ENV_PRODUCTION,
        client_id="v130-client-id",
        account_id="EIAS-OTHER-ACCOUNT",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="other_user",
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.AUTHENTICATED_GET_USER,
        eias_token="EIAS-OTHER-ACCOUNT",
    )
    with patch(
        "custom_components.ebay.config_flow.async_verify_authenticated_account",
        AsyncMock(return_value=wrong_identity),
    ):
        wrong_res = await flow_wrong.async_oauth_create_entry(
            {
                "auth_implementation": f"{DOMAIN}:{ENV_PRODUCTION}:v130-client-id",
                "token": {
                    "access_token": "wrong-tok",
                    "refresh_token": "wrong-ref",
                    "expires_in": 7200,
                    "scope": join_scopes([CORE_SCOPE, SCOPE_IDENTITY_READONLY]),
                },
            }
        )
    assert wrong_res["type"] == "abort"
    assert wrong_res["reason"] == "account_mismatch"
    assert CONF_PENDING_OPTIONS not in entry.data
    assert entry.data["token"]["refresh_token"] == "legacy-refresh-token"
    assert entry.options == base_opts

    # 3. Insufficient scopes for modern_only -> aborts cleanly preserving credentials.
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_PENDING_OPTIONS: {
                **_v130_options(),
                CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            },
        },
    )
    flow_insuff = EbayConfigFlow()
    flow_insuff.hass = hass
    flow_insuff.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": entry.entry_id,
    }
    flow_insuff._get_reauth_entry = lambda: entry  # type: ignore[method-assign]
    flow_insuff._data = {**base_data, CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY}
    flow_insuff._requested_scopes = join_scopes(
        [SCOPE_IDENTITY_READONLY, SCOPE_SELL_LISTING_READ]
    )

    insuff_res = await flow_insuff.async_oauth_create_entry(
        {
            "auth_implementation": f"{DOMAIN}:{ENV_PRODUCTION}:v130-client-id",
            "token": {
                "access_token": "tok",
                "refresh_token": "ref",
                "expires_in": 7200,
                "scope": CORE_SCOPE,  # Missing modern scopes requested for modern_only
            },
        }
    )
    assert insuff_res["type"] == "abort"
    assert insuff_res["reason"] == "insufficient_scopes"
    assert CONF_PENDING_OPTIONS not in entry.data
    assert entry.data["token"]["refresh_token"] == "legacy-refresh-token"


async def test_modern_only_zero_xml_full_fixtures_and_telemetry_honesty(
    hass: HomeAssistant,
) -> None:
    """Modern-only with Browse enrichment makes zero Trading XML calls and avoids false zeros/events."""
    all_modern = join_scopes(
        [
            CORE_SCOPE,
            SCOPE_IDENTITY_READONLY,
            SCOPE_BUY_WATCHLIST_READ,
            SCOPE_BUY_AUCTION_READ,
            SCOPE_SELL_LISTING_READ,
            SCOPE_SELL_OFFER_READ,
            SCOPE_SELL_ORDER_READ,
            SCOPE_SELL_COMMITMENT_READ,
            SCOPE_ANALYTICS_READONLY,
        ]
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="modern_only_1",
        unique_id="production:EIAS-LEGACY-1",
        version=5,
        data=_v130_entry_data(scopes=all_modern),
        options={
            **DEFAULT_OPTIONS,
            CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            CONF_MODERN_API_ENABLED: True,
            CONF_BROWSE_ENRICHMENT_ENABLED: True,
            CONF_ANALYTICS_ENABLED: True,
        },
    )
    entry.add_to_hass(hass)

    client = EbayApiClient(
        MagicMock(),
        environment=ENV_PRODUCTION,
        client_id="v130-client-id",
        client_secret="v130-client-secret",
        runame="v130-Test-Runame-PRD-123",
        refresh_token="legacy-refresh-token",
        site_id="0",
        allow_trading_xml=False,
    )
    client._access_token = "tok"
    client._access_token_expires_at = datetime.now(UTC) + timedelta(hours=1)
    client.async_call_trading_api = AsyncMock(
        side_effect=AssertionError(
            "Trading XML must never be called in modern_only mode"
        )
    )
    client._fetch_buying_pages = AsyncMock(
        side_effect=AssertionError("Trading XML buying must never be called")
    )
    client._fetch_selling_pages = AsyncMock(
        side_effect=AssertionError("Trading XML selling must never be called")
    )

    future_end = (datetime.now(UTC) + timedelta(hours=6)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )
    gql_responses = [
        # UserWatchList
        {
            "userWatchList": {
                "items": [
                    {
                        "startedWatchingAt": "2026-12-01T00:00:00Z",
                        "item": {
                            "itemId": "555000555",
                            "itemIdRestReference": "v1|555000555|0",
                            "currentBidPrice": {
                                "original": {"value": "25.00", "currency": "USD"}
                            },
                            "endTime": future_end,
                            "itemWebUrl": "https://www.ebay.com/itm/555000555",
                        },
                    }
                ],
                "pagination": {"nextCursor": None},
                "watchListCount": 1,
            }
        },
        # UserBiddingActivity
        {
            "userBiddingActivity": {
                "auctions": [],
                "paginationOutput": {"nextCursor": None},
            }
        },
        # ActiveListingsTelemetry (no watchCount / no lifetime HitCount)
        {
            "sellerListingSearch": {
                "activeListings": {
                    "__typename": "SellerListings",
                    "listings": [
                        {
                            "listingId": "666000666",
                            "listing": {
                                "listingId": "666000666",
                                "sellerProduct": {
                                    "title": "Modern GraphQL Listing",
                                    "images": [],
                                },
                                "unansweredQuestions": None,
                                "listingTerms": {
                                    "listingFormat": "FIXED_PRICE",
                                    "totalQuantityAvailable": 3,
                                    "lifecycleTerms": {
                                        "listingStatus": "ACTIVE",
                                        "scheduledEndAt": future_end,
                                    },
                                },
                                "items": [
                                    {
                                        "itemId": "666000666",
                                        "itemTerms": {
                                            "availability": {
                                                "quantityAvailable": 3,
                                                "quantitySold": 1,
                                            },
                                            "pricingTerms": {
                                                "fixedPrice": {
                                                    "original": {
                                                        "value": "75.00",
                                                        "currency": "USD",
                                                    }
                                                }
                                            },
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                    "pagination": {
                        "nextCursor": None,
                        "totalElements": 1,
                        "totalPages": 1,
                    },
                }
            }
        },
        # EndedListingsTelemetry
        {
            "sellerListingSearch": {
                "endedListings": {
                    "__typename": "SellerListings",
                    "listings": [],
                    "pagination": {
                        "nextCursor": None,
                        "totalElements": 0,
                        "totalPages": 1,
                    },
                }
            }
        },
        # SellerOrders
        {
            "orders": {
                "sellerOrders": {
                    "orders": [],
                    "pagination": {"nextCursor": None},
                }
            }
        },
        # SellerCommitments
        {
            "itemCommitments": {
                "sellerItemCommitments": {
                    "itemCommitments": [],
                    "pagination": {"nextCursor": None},
                }
            }
        },
        # SellerNegotiationHistory
        {
            "sellerNegotiationHistory": {
                "__typename": "SellerNegotiationHistorySuccess",
                "itemNegotiations": [],
                "pagination": {"nextCursor": None},
            }
        },
    ]
    client._async_graphql_query = AsyncMock(side_effect=gql_responses)
    client.async_fetch_browse_item_summary = AsyncMock(
        return_value={
            "title": "Enriched Browse Title",
            "image": {"imageUrl": "https://i.ebayimg.com/browse.jpg"},
            "itemWebUrl": "https://www.ebay.com/itm/555000555",
            "price": {"value": "25.00", "currency": "USD"},
        }
    )
    client.async_fetch_analytics_views = AsyncMock(
        return_value=({"666000666": 44}, False)
    )

    payload = await client.async_fetch_data(
        buying_enabled=True,
        selling_enabled=True,
        analytics_enabled=True,
        modern_api_enabled=True,
        auth_mode=AUTH_MODE_MODERN_ONLY,
        allow_trading_xml=False,
        browse_enrichment_enabled=True,
        ending_soon_threshold_seconds=3600,
        granted_scopes=all_modern,
    )

    assert payload["watched"]["555000555"]["title"] == "Enriched Browse Title"
    assert (
        payload["watched"]["555000555"]["image"] == "https://i.ebayimg.com/browse.jpg"
    )
    assert payload["selling"]["666000666"]["views"] is None
    assert payload["selling"]["666000666"]["analytics_views_30d"] == 44
    assert payload["selling"]["666000666"]["watchers"] is None
    assert payload["selling"]["666000666"]["questions"] is None
    assert payload["summary"]["selling_total_views"] is None
    assert payload["summary"]["selling_total_watchers"] is None
    assert payload["section_providers"]["views"] == "unavailable"
    client.async_call_trading_api.assert_not_awaited()


async def test_decommissioned_trading_operation_degrades_independently(
    hass: HomeAssistant,
) -> None:
    """Decommissioned GetMyeBayBuying retains prior data and lets GraphQL selling succeed."""
    client = EbayApiClient(
        MagicMock(),
        environment=ENV_PRODUCTION,
        client_id="cid",
        client_secret="sec",
        runame="runame",
        refresh_token="ref",
        site_id="0",
    )
    client._access_token = "tok"
    client._access_token_expires_at = datetime.now(UTC) + timedelta(hours=1)

    previous = _sample_legacy_payload()

    async def _raise_decommissioned(*_args: Any, **_kwargs: Any) -> Any:
        client.capability_cache.mark_denied(
            "trading:GetMyeBayBuying",
            "operation_decommissioned",
            environment=ENV_PRODUCTION,
            site_id="0",
        )
        raise EbayTradingOperationUnavailableError(
            "GetMyeBayBuying decommissioned", status=410, call_name="GetMyeBayBuying"
        )

    client._fetch_buying_pages = AsyncMock(side_effect=_raise_decommissioned)
    client.async_fetch_modern_selling_listings = AsyncMock(
        return_value=(previous["selling"], False)
    )
    client.async_fetch_modern_sold_unsold_classification = AsyncMock(
        return_value=({}, 0, 0, False)
    )
    client._fetch_seller_list_views = AsyncMock(
        return_value=({"222000222": 120}, False)
    )
    client.async_fetch_modern_active_offers = AsyncMock(
        return_value=({"222000222": 1}, False)
    )

    granted = join_scopes(
        [
            CORE_SCOPE,
            SCOPE_IDENTITY_READONLY,
            SCOPE_SELL_LISTING_READ,
            SCOPE_SELL_OFFER_READ,
            SCOPE_SELL_ORDER_READ,
        ]
    )
    payload = await client.async_fetch_data(
        buying_enabled=True,
        selling_enabled=True,
        analytics_enabled=False,
        modern_api_enabled=True,
        auth_mode=AUTH_MODE_DUAL,
        ending_soon_threshold_seconds=3600,
        granted_scopes=granted,
        sections={SECTION_BUYING, SECTION_SELLING},
        previous=previous,
    )

    assert "buying_trading_unavailable" in payload["partial_failures"]
    assert payload["section_providers"]["watched"] == "unavailable"
    assert payload["section_providers"]["selling"] == "graphql"
    # Prior watched item retained instead of dropping to 0
    assert "111000111" in payload["watched"]
    assert "222000222" in payload["selling"]

    # Second poll skips GetMyeBayBuying entirely due to cached denial.
    client._fetch_buying_pages.reset_mock()
    payload_2 = await client.async_fetch_data(
        buying_enabled=True,
        selling_enabled=True,
        analytics_enabled=False,
        modern_api_enabled=True,
        auth_mode=AUTH_MODE_DUAL,
        ending_soon_threshold_seconds=3600,
        granted_scopes=granted,
        sections={SECTION_BUYING, SECTION_SELLING},
        previous=payload,
    )
    client._fetch_buying_pages.assert_not_awaited()
    assert "buying_trading_unavailable" in payload_2["partial_failures"]
    assert "111000111" in payload_2["watched"]


async def test_cutover_suppresses_false_events_then_emits_legitimate_events(
    hass: HomeAssistant,
) -> None:
    """Provider cutover suppresses transition diffs without dropping subsequent real events."""
    from custom_components.ebay.coordinator import EbayDataUpdateCoordinator

    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="cutover_events_1",
        unique_id="production:EIAS-LEGACY-1",
        version=5,
        data=_v130_entry_data(),
        options={
            **DEFAULT_OPTIONS,
            CONF_AUTH_MODE: AUTH_MODE_DUAL,
            CONF_MODERN_API_ENABLED: True,
        },
    )
    entry.add_to_hass(hass)
    client = MagicMock()
    coordinator = EbayDataUpdateCoordinator(hass, entry, client, dict(entry.options))
    emitted: list[tuple[str, str]] = []
    coordinator.register_event_callback(
        "selling", lambda etype, _data: emitted.append(("selling", etype))
    )

    tick_xml = _sample_legacy_payload()
    tick_gql = _sample_legacy_payload()
    tick_gql["section_providers"]["selling"] = "graphql"
    tick_gql["selling"]["222000222"]["watchers"] = None
    tick_gql["selling"]["222000222"]["views"] = None
    tick_gql["selling"]["222000222"]["offers"] = 2  # suppressed on transition tick

    coordinator._detect_transition_events(tick_xml, tick_gql)
    assert emitted == []

    # Steady-state next GraphQL tick: legitimate offer increase fires, watchers=None never fires.
    tick_gql_2 = _sample_legacy_payload()
    tick_gql_2["section_providers"]["selling"] = "graphql"
    tick_gql_2["selling"]["222000222"]["watchers"] = None
    tick_gql_2["selling"]["222000222"]["views"] = None
    tick_gql_2["selling"]["222000222"]["offers"] = 3
    coordinator._detect_transition_events(tick_gql, tick_gql_2)
    assert ("selling", "offer_received") in emitted
    assert ("selling", "watcher_count_increased") not in emitted
    assert ("selling", "question_received") not in emitted


async def test_xml_decommissioned_selling_and_zero_xml_identity_guard() -> None:
    """XML ErrorCode 2 decommissions GetMyeBaySelling gracefully; zero-XML blocks GetUser."""
    import xml.etree.ElementTree as ET

    from custom_components.ebay.account_identity import (
        async_verify_authenticated_account,
    )
    from custom_components.ebay.clients.trading import TradingClientMixin
    from custom_components.ebay.parsers.xml import _decommissioned_error

    err_xml = ET.fromstring(
        '<GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
        "<Ack>Failure</Ack>"
        "<Errors><ErrorCode>2</ErrorCode><ShortMessage>API call has been decommissioned</ShortMessage></Errors>"
        "</GetMyeBaySellingResponse>"
    )
    assert _decommissioned_error(err_xml) is True

    # Zero-XML mode blocks Trading GetUser even when CORE_SCOPE is present (for Browse).
    mock_session = MagicMock()
    mock_session.get = MagicMock(
        return_value=MagicMock(
            __aenter__=AsyncMock(
                return_value=MagicMock(
                    status=200,
                    json=AsyncMock(
                        return_value={"userId": "MOD-ONLY-1", "username": "mod_user"}
                    ),
                )
            ),
            __aexit__=AsyncMock(return_value=None),
        )
    )
    mock_session.post = MagicMock(
        side_effect=AssertionError(
            "Trading GetUser XML must not run when allow_trading_xml=False"
        )
    )
    ident = await async_verify_authenticated_account(
        mock_session,
        environment=ENV_PRODUCTION,
        access_token="tok",
        client_id="cid",
        site_id="0",
        granted_scopes=join_scopes([CORE_SCOPE, SCOPE_IDENTITY_READONLY]),
        allow_trading_xml=False,
    )
    assert ident.is_verified is True
    assert ident.account_id == "MOD-ONLY-1"
    assert ident.identifier_type == AccountIdentifierType.MODERN_USER_ID
    mock_session.post.assert_not_called()

    # Decommissioned GetMyeBaySelling marks capability cache and degrades cleanly.
    client = EbayApiClient(
        MagicMock(),
        environment=ENV_PRODUCTION,
        client_id="cid",
        client_secret="sec",
        runame="runame",
        refresh_token="ref",
        site_id="0",
    )
    client._access_token = "tok"
    client._access_token_expires_at = datetime.now(UTC) + timedelta(hours=1)
    previous = _sample_legacy_payload()

    async def _decomm_selling(*_args: Any, **_kwargs: Any) -> Any:
        client.capability_cache.mark_denied(
            "trading:GetMyeBaySelling",
            "operation_decommissioned",
            environment=ENV_PRODUCTION,
            site_id="0",
        )
        raise EbayTradingOperationUnavailableError(
            "GetMyeBaySelling decommissioned", status=410, call_name="GetMyeBaySelling"
        )

    client._fetch_buying_pages = AsyncMock(
        return_value=(previous["watched"], {}, False, False)
    )
    client._fetch_selling_pages = AsyncMock(side_effect=_decomm_selling)
    client.async_fetch_sold_unsold_classification = AsyncMock(
        return_value=({}, 0, 0, False)
    )
    client._fetch_seller_list_views = AsyncMock(return_value=({}, False))
    client._async_call_trading_api_once = (
        TradingClientMixin._async_call_trading_api_once
    )  # type: ignore[assignment]

    payload = await client.async_fetch_data(
        buying_enabled=True,
        selling_enabled=True,
        analytics_enabled=False,
        auth_mode=AUTH_MODE_LEGACY,
        ending_soon_threshold_seconds=3600,
        granted_scopes=CORE_SCOPE,
        sections={SECTION_BUYING, SECTION_SELLING},
        previous=previous,
    )
    assert "selling_trading_unavailable" in payload["partial_failures"]
    assert payload["section_providers"]["selling"] == "unavailable"
    assert payload["section_providers"]["watched"] == "trading_xml"
    assert "222000222" in payload["selling"]


async def test_guided_upgrade_validation_and_http_410_decommission_branches(
    hass: HomeAssistant,
) -> None:
    """Exercise validation errors, manual reauth reuse, and HTTP 410/cached XML branches."""
    from custom_components.ebay.clients.capabilities import ApiCapabilityCache

    # 1. Options flow api_authorization validation + denied capabilities summary
    cache = ApiCapabilityCache()
    cache.mark_denied(
        "userWatchList", "forbidden", environment=ENV_PRODUCTION, site_id="0"
    )
    entry_with_denied = MockConfigEntry(
        domain=DOMAIN,
        entry_id="opt_cov_1",
        unique_id="production:EIAS-COV-1",
        version=5,
        data={k: v for k, v in _v130_entry_data().items() if k != CONF_OAUTH_SCOPES},
        options=_v130_options(),
    )
    entry_with_denied.runtime_data = MagicMock(
        api=MagicMock(capability_cache=cache),
        data={},
    )
    entry_with_denied.add_to_hass(hass)

    opt_flow = EbayOptionsFlow(entry_with_denied)
    opt_flow.hass = hass
    form = await opt_flow.async_step_api_authorization()
    assert (
        "userWatchList (forbidden)"
        in form["description_placeholders"]["denied_capabilities_summary"]
    )
    assert "Unknown" in form["description_placeholders"]["granted_scopes_summary"]

    err_mode = await opt_flow.async_step_api_authorization(
        {CONF_AUTH_MODE: "bogus", CONF_MODERN_CAPABILITIES: []}
    )
    assert err_mode["errors"] == {CONF_AUTH_MODE: "invalid_auth_mode"}

    err_caps = await opt_flow.async_step_api_authorization(
        {CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY, CONF_MODERN_CAPABILITIES: []}
    )
    assert err_caps["errors"] == {
        CONF_MODERN_CAPABILITIES: "modern_capabilities_required"
    }

    # Empty scopes string branch
    hass.config_entries.async_update_entry(
        entry_with_denied,
        data={**entry_with_denied.data, CONF_OAUTH_SCOPES: ""},
    )
    opt_flow2 = EbayOptionsFlow(entry_with_denied)
    opt_flow2.hass = hass
    form2 = await opt_flow2.async_step_api_authorization()
    assert form2["description_placeholders"]["granted_scopes_summary"] == "None"

    # 2. Config flow reauth_confirm without stored credentials -> ["credentials"] only
    incomplete_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="incomplete_1",
        version=5,
        data={CONF_ENVIRONMENT: ENV_PRODUCTION},
        options={},
    )
    incomplete_entry.add_to_hass(hass)
    inc_flow = EbayConfigFlow()
    inc_flow.hass = hass
    inc_flow.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": incomplete_entry.entry_id,
    }
    inc_flow._get_reauth_entry = lambda: incomplete_entry  # type: ignore[method-assign]
    inc_confirm = await inc_flow.async_step_reauth_confirm()
    assert inc_confirm["menu_options"] == ["credentials"]

    # 3. adjust_capabilities validation errors & manual reuse branch
    full_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="manual_reuse_1",
        unique_id="production:EIAS-LEGACY-1",
        version=5,
        data=_v130_entry_data(),
        options={**DEFAULT_OPTIONS, CONF_AUTH_MODE: AUTH_MODE_DUAL},
    )
    full_entry.add_to_hass(hass)
    adj_flow = EbayConfigFlow()
    adj_flow.hass = hass
    adj_flow.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": full_entry.entry_id,
    }
    adj_flow._get_reauth_entry = lambda: full_entry  # type: ignore[method-assign]
    bad_adj = await adj_flow.async_step_adjust_capabilities(
        {
            CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            CONF_MODERN_CAPABILITIES: [],
            "manual_authorization": True,
        }
    )
    assert bad_adj["errors"] == {
        CONF_MODERN_CAPABILITIES: "modern_capabilities_required"
    }
    manual_next = await adj_flow.async_step_adjust_capabilities(
        {
            CONF_AUTH_MODE: AUTH_MODE_DUAL,
            CONF_MODERN_CAPABILITIES: [MODERN_CAPABILITY_LISTINGS],
            "manual_authorization": True,
        }
    )
    assert manual_next["type"] == "form"
    assert manual_next["step_id"] == "manual"

    # 4. Real _async_call_trading_api_once HTTP 410 & confirmed retirement XML detection
    for resp_status, resp_body in (
        (410, ""),
        (
            200,
            '<GetMyeBayBuyingResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
            "<Ack>Failure</Ack>"
            "<Errors><ErrorCode>2</ErrorCode><ShortMessage>GetMyeBayBuying has been retired</ShortMessage></Errors>"
            "</GetMyeBayBuyingResponse>",
        ),
    ):
        mock_resp = MagicMock(
            status=resp_status,
            headers={},
            text=AsyncMock(return_value=resp_body),
        )
        mock_session = MagicMock()
        mock_session.post = MagicMock(
            return_value=MagicMock(
                __aenter__=AsyncMock(return_value=mock_resp),
                __aexit__=AsyncMock(return_value=None),
            )
        )
        tclient = EbayApiClient(
            mock_session,
            environment=ENV_PRODUCTION,
            client_id="cid",
            client_secret="sec",
            runame="runame",
            refresh_token="ref",
            site_id="0",
        )
        tclient._access_token = "tok"
        tclient._access_token_expires_at = datetime.now(UTC) + timedelta(hours=1)
        with pytest.raises(EbayTradingOperationUnavailableError):
            await tclient._async_call_trading_api_once(
                "GetMyeBayBuying", "<GetMyeBayBuyingRequest/>"
            )
        assert tclient.capability_cache.is_denied(
            "trading:GetMyeBayBuying",
            environment=ENV_PRODUCTION,
            site_id="0",
        )


async def test_trading_error_classification_never_permanently_disables_on_malformed_xml(
    hass: HomeAssistant,
) -> None:
    """ErrorCode 5 and bare ErrorCode 2 must not permanently disable working Trading capabilities."""
    import xml.etree.ElementTree as ET

    from custom_components.ebay.clients.errors import EbayApiError, EbayAuthError
    from custom_components.ebay.parsers.xml import (
        _decommissioned_error,
        classify_trading_xml_error,
    )

    xml_code_5 = ET.fromstring(
        '<GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
        "<Ack>Failure</Ack>"
        "<Errors><ErrorCode>5</ErrorCode><ShortMessage>XML parse error</ShortMessage>"
        "<LongMessage>XML Error Text: malformed tag</LongMessage></Errors>"
        "</GetMyeBaySellingResponse>"
    )
    assert classify_trading_xml_error(xml_code_5) == "malformed_request"
    assert _decommissioned_error(xml_code_5) is False

    xml_code_2_bare = ET.fromstring(
        '<GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
        "<Ack>Failure</Ack>"
        "<Errors><ErrorCode>2</ErrorCode><ShortMessage>Unsupported API call</ShortMessage></Errors>"
        "</GetMyeBaySellingResponse>"
    )
    assert classify_trading_xml_error(xml_code_2_bare) == "unsupported_operation"
    assert _decommissioned_error(xml_code_2_bare) is False

    xml_code_2_retired = ET.fromstring(
        '<GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
        "<Ack>Failure</Ack>"
        "<Errors><ErrorCode>2</ErrorCode><ShortMessage>API call has been decommissioned</ShortMessage></Errors>"
        "</GetMyeBaySellingResponse>"
    )
    assert classify_trading_xml_error(xml_code_2_retired) == "decommissioned"
    assert _decommissioned_error(xml_code_2_retired) is True

    xml_transient = ET.fromstring(
        '<GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
        "<Ack>Failure</Ack>"
        "<Errors><ErrorCode>10007</ErrorCode><ShortMessage>Internal error</ShortMessage></Errors>"
        "</GetMyeBaySellingResponse>"
    )
    assert classify_trading_xml_error(xml_transient) == "transient"

    xml_auth = ET.fromstring(
        '<GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
        "<Ack>Failure</Ack>"
        "<Errors><ErrorCode>931</ErrorCode><ShortMessage>Auth token invalid</ShortMessage></Errors>"
        "</GetMyeBaySellingResponse>"
    )
    assert classify_trading_xml_error(xml_auth) == "auth"

    # 1. Malformed XML (ErrorCode 5) raises EbayApiError(400), never caches denial, and next valid call succeeds.
    success_xml = (
        '<GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
        "<Ack>Success</Ack><ActiveList><PaginationResult><TotalNumberOfPages>1</TotalNumberOfPages></PaginationResult></ActiveList>"
        "</GetMyeBaySellingResponse>"
    )
    err5_xml = (
        '<GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
        "<Ack>Failure</Ack>"
        "<Errors><ErrorCode>5</ErrorCode><ShortMessage>XML parse error</ShortMessage></Errors>"
        "</GetMyeBaySellingResponse>"
    )
    err2_bare_xml = (
        '<GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
        "<Ack>Failure</Ack>"
        "<Errors><ErrorCode>2</ErrorCode><ShortMessage>Unsupported API call</ShortMessage></Errors>"
        "</GetMyeBaySellingResponse>"
    )

    def _mock_post(bodies: list[str]) -> MagicMock:
        ctxs = []
        for body in bodies:
            resp = MagicMock(status=200, headers={}, text=AsyncMock(return_value=body))
            ctxs.append(
                MagicMock(
                    __aenter__=AsyncMock(return_value=resp),
                    __aexit__=AsyncMock(return_value=None),
                )
            )
        sess = MagicMock()
        sess.post = MagicMock(side_effect=ctxs)
        return sess

    client5 = EbayApiClient(
        _mock_post([err5_xml, success_xml]),
        environment=ENV_PRODUCTION,
        client_id="cid-err5",
        client_secret="sec",
        runame="runame",
        refresh_token="ref",
        site_id="0",
    )
    client5._access_token = "tok"
    client5._access_token_expires_at = datetime.now(UTC) + timedelta(hours=1)

    with pytest.raises(EbayApiError) as exc_info:
        await client5._async_call_trading_api_once(
            "GetMyeBaySelling", "<GetMyeBaySellingRequest/>"
        )
    assert exc_info.value.status == 400
    assert not isinstance(exc_info.value, EbayTradingOperationUnavailableError)
    assert not client5.capability_cache.is_denied(
        "trading:GetMyeBaySelling", environment=ENV_PRODUCTION, site_id="0"
    )
    root_ok = await client5._async_call_trading_api_once(
        "GetMyeBaySelling", "<GetMyeBaySellingRequest/>"
    )
    assert root_ok.findtext("{urn:ebay:apis:eBLBaseComponents}Ack") == "Success"

    # 2. Bare ErrorCode 2 degrades one poll via permanent=False without caching denial, and next poll recovers.
    client2 = EbayApiClient(
        _mock_post([err2_bare_xml, success_xml]),
        environment=ENV_PRODUCTION,
        client_id="cid-err2",
        client_secret="sec",
        runame="runame",
        refresh_token="ref",
        site_id="0",
    )
    client2._access_token = "tok"
    client2._access_token_expires_at = datetime.now(UTC) + timedelta(hours=1)
    client2._fetch_buying_pages = AsyncMock(return_value=({}, {}, False, False))
    client2.async_fetch_sold_unsold_classification = AsyncMock(
        return_value=({}, 0, 0, False)
    )
    client2._fetch_seller_list_views = AsyncMock(return_value=({}, False))
    client2._fetch_legacy_best_offers_into = AsyncMock()
    previous = _sample_legacy_payload()

    payload_degraded = await client2.async_fetch_data(
        buying_enabled=True,
        selling_enabled=True,
        analytics_enabled=False,
        auth_mode=AUTH_MODE_LEGACY,
        ending_soon_threshold_seconds=3600,
        granted_scopes=CORE_SCOPE,
        sections={SECTION_BUYING, SECTION_SELLING},
        previous=previous,
    )
    assert "selling_trading_unavailable" in payload_degraded["partial_failures"]
    assert not client2.capability_cache.is_denied(
        "trading:GetMyeBaySelling", environment=ENV_PRODUCTION, site_id="0"
    )

    payload_recovered = await client2.async_fetch_data(
        buying_enabled=True,
        selling_enabled=True,
        analytics_enabled=False,
        auth_mode=AUTH_MODE_LEGACY,
        ending_soon_threshold_seconds=3600,
        granted_scopes=CORE_SCOPE,
        sections={SECTION_BUYING, SECTION_SELLING},
        previous=payload_degraded,
    )
    assert payload_recovered["section_providers"]["selling"] == "trading_xml"
    assert "selling_trading_unavailable" not in payload_recovered["partial_failures"]

    # 3. Auth XML ErrorCode 931 raises EbayAuthError without marking denial.
    client_auth = EbayApiClient(
        _mock_post(
            [
                '<GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
                "<Ack>Failure</Ack><Errors><ErrorCode>931</ErrorCode></Errors>"
                "</GetMyeBaySellingResponse>"
            ]
        ),
        environment=ENV_PRODUCTION,
        client_id="cid-auth",
        client_secret="sec",
        runame="runame",
        refresh_token="ref",
        site_id="0",
    )
    client_auth._access_token = "tok"
    client_auth._access_token_expires_at = datetime.now(UTC) + timedelta(hours=1)
    with pytest.raises(EbayAuthError):
        await client_auth._async_call_trading_api_once(
            "GetMyeBaySelling", "<GetMyeBaySellingRequest/>"
        )
    assert not client_auth.capability_cache.is_denied(
        "trading:GetMyeBaySelling", environment=ENV_PRODUCTION, site_id="0"
    )


async def test_partial_grant_preserves_rest_permissions_and_blocks_incomplete_modern_only(
    hass: HomeAssistant,
) -> None:
    """Partial grants cannot drop optional REST scopes, force incomplete modern_only, or auto-promote legacy."""
    # 1. Options flow & adjust_capabilities accept seller-only modern_only (turning off buying)
    # and reject modern_only when required selling listings or partial buyer pair is missing.
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="partial_guard_1",
        unique_id="production:EIAS-LEGACY-1",
        version=5,
        data=_v130_entry_data(),
        options=_v130_options(),
    )
    entry.add_to_hass(hass)

    opt_flow = EbayOptionsFlow(entry)
    opt_flow.hass = hass
    seller_only_opt = await opt_flow.async_step_api_authorization(
        {
            CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            CONF_MODERN_CAPABILITIES: [MODERN_CAPABILITY_LISTINGS],
        }
    )
    assert seller_only_opt["type"] == "menu"
    assert seller_only_opt["step_id"] == "confirm_modern_only"
    assert opt_flow._draft is not None
    assert opt_flow._draft["buying_enabled"] is True

    confirmed_opt = await opt_flow.async_step_confirm_modern_only_apply()
    assert confirmed_opt["type"] == "menu"
    assert confirmed_opt["step_id"] == "init"
    assert opt_flow._draft["buying_enabled"] is False

    # Partial buyer capability (only watchlist without bidding) or missing listings is rejected.
    opt_flow_bad = EbayOptionsFlow(entry)
    opt_flow_bad.hass = hass
    bad_opt = await opt_flow_bad.async_step_api_authorization(
        {
            CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            CONF_MODERN_CAPABILITIES: [
                MODERN_CAPABILITY_LISTINGS,
                "watchlist",
            ],  # partial buyer pair
        }
    )
    assert bad_opt["errors"] == {
        CONF_MODERN_CAPABILITIES: "modern_only_missing_required_capabilities"
    }
    bad_gen = await opt_flow_bad.async_step_general(
        {
            CONF_POLL_INTERVAL: 15,
            CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            CONF_MODERN_API_ENABLED: True,
            CONF_MODERN_CAPABILITIES: [MODERN_CAPABILITY_OFFERS],  # missing listings
        }
    )
    assert bad_gen["errors"] == {
        CONF_MODERN_CAPABILITIES: "modern_only_missing_required_capabilities"
    }

    adj_flow = EbayConfigFlow()
    adj_flow.hass = hass
    adj_flow.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": entry.entry_id,
    }
    adj_flow._get_reauth_entry = lambda: entry  # type: ignore[method-assign]
    bad_adj = await adj_flow.async_step_adjust_capabilities(
        {
            CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            CONF_MODERN_CAPABILITIES: [MODERN_CAPABILITY_OFFERS],  # missing listings
        }
    )
    assert bad_adj["errors"] == {
        CONF_MODERN_CAPABILITIES: "modern_only_missing_required_capabilities"
    }

    dual_identity = AccountIdentity(
        environment=ENV_PRODUCTION,
        client_id="v130-client-id",
        account_id="EIAS-LEGACY-1",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="legacy_seller",
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.DUAL_VERIFIED,
        eias_token="EIAS-LEGACY-1",
        modern_user_id="MOD-USER-99",
    )

    # 2. Dropping an already-enabled optional REST permission (e.g. sell.analytics.readonly) aborts safely.
    drop_rest_flow = EbayConfigFlow()
    drop_rest_flow.hass = hass
    drop_rest_flow.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": entry.entry_id,
    }
    drop_rest_flow._get_reauth_entry = lambda: entry  # type: ignore[method-assign]
    drop_rest_flow._data = {
        CONF_ENVIRONMENT: ENV_PRODUCTION,
        CONF_CLIENT_ID: "v130-client-id",
        CONF_CLIENT_SECRET: "v130-client-secret",
        CONF_RUNAME: "v130-Test-Runame-PRD-123",
        CONF_SITE_ID: "0",
        CONF_AUTH_MODE: AUTH_MODE_DUAL,
    }
    drop_rest_flow._requested_scopes = join_scopes(
        [
            CORE_SCOPE,
            SCOPE_IDENTITY_READONLY,
            SCOPE_SELL_LISTING_READ,
            SCOPE_ANALYTICS_READONLY,
            SCOPE_FULFILLMENT_READONLY,
        ]
    )
    with patch(
        "custom_components.ebay.config_flow.async_verify_authenticated_account",
        AsyncMock(return_value=dual_identity),
    ):
        drop_res = await drop_rest_flow.async_oauth_create_entry(
            {
                "auth_implementation": f"{DOMAIN}:{ENV_PRODUCTION}:v130-client-id",
                "token": {
                    "access_token": "tok-drop",
                    "refresh_token": "ref-drop",
                    "expires_in": 7200,
                    "scope": join_scopes(
                        [
                            CORE_SCOPE,
                            SCOPE_IDENTITY_READONLY,
                            SCOPE_SELL_LISTING_READ,
                            SCOPE_FULFILLMENT_READONLY,
                        ]
                    ),
                },
            }
        )
    assert drop_res["type"] == "abort"
    assert drop_res["reason"] == "missing_existing_permissions"
    assert entry.data["token"]["refresh_token"] == "legacy-refresh-token"
    assert SCOPE_ANALYTICS_READONLY in entry.data[CONF_OAUTH_SCOPES]

    # 3. Reauth requesting modern_only when eBay omits buyer scopes downgrades to dual via confirmation menu.
    mod_flow = EbayConfigFlow()
    mod_flow.hass = hass
    mod_flow.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": entry.entry_id,
    }
    mod_flow._get_reauth_entry = lambda: entry  # type: ignore[method-assign]
    mod_flow._data = {
        CONF_ENVIRONMENT: ENV_PRODUCTION,
        CONF_CLIENT_ID: "v130-client-id",
        CONF_CLIENT_SECRET: "v130-client-secret",
        CONF_RUNAME: "v130-Test-Runame-PRD-123",
        CONF_SITE_ID: "0",
        CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
    }
    mod_flow._requested_scopes = join_scopes(
        [
            CORE_SCOPE,
            SCOPE_IDENTITY_READONLY,
            SCOPE_BUY_WATCHLIST_READ,
            SCOPE_BUY_AUCTION_READ,
            SCOPE_SELL_LISTING_READ,
            SCOPE_ANALYTICS_READONLY,
            SCOPE_FULFILLMENT_READONLY,
            SCOPE_PAYMENT_DISPUTE,
        ]
    )
    with patch(
        "custom_components.ebay.config_flow.async_verify_authenticated_account",
        AsyncMock(return_value=dual_identity),
    ):
        mod_menu = await mod_flow.async_oauth_create_entry(
            {
                "auth_implementation": f"{DOMAIN}:{ENV_PRODUCTION}:v130-client-id",
                "token": {
                    "access_token": "tok-mod",
                    "refresh_token": "ref-mod",
                    "expires_in": 7200,
                    "scope": join_scopes(
                        [
                            CORE_SCOPE,
                            SCOPE_IDENTITY_READONLY,
                            SCOPE_SELL_LISTING_READ,
                            SCOPE_ANALYTICS_READONLY,
                            SCOPE_FULFILLMENT_READONLY,
                            SCOPE_PAYMENT_DISPUTE,
                        ]
                    ),
                },
            }
        )
    assert mod_menu["step_id"] == "reauth_partial_grant"
    assert (
        "Modern-only mode was not activated"
        in mod_menu["description_placeholders"]["limitations_summary"]
    )
    confirmed = await mod_flow.async_step_reauth_confirm_partial_grant()
    assert confirmed["reason"] == "reauth_successful"
    assert entry.options[CONF_AUTH_MODE] == AUTH_MODE_DUAL
    assert entry.data[CONF_AUTH_MODE] == AUTH_MODE_DUAL

    # 4. Legacy entry reauth without modern request does NOT auto-activate modern providers.
    leg_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="legacy_no_autopromo",
        unique_id="production:EIAS-LEGACY-1",
        version=5,
        data=_v130_entry_data(),
        options={**DEFAULT_OPTIONS, CONF_AUTH_MODE: AUTH_MODE_LEGACY},
    )
    leg_entry.add_to_hass(hass)
    leg_flow = EbayConfigFlow()
    leg_flow.hass = hass
    leg_flow.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": leg_entry.entry_id,
    }
    leg_flow._get_reauth_entry = lambda: leg_entry  # type: ignore[method-assign]
    leg_flow._data = {
        CONF_ENVIRONMENT: ENV_PRODUCTION,
        CONF_CLIENT_ID: "v130-client-id",
        CONF_CLIENT_SECRET: "v130-client-secret",
        CONF_RUNAME: "v130-Test-Runame-PRD-123",
        CONF_SITE_ID: "0",
    }
    leg_flow._requested_scopes = CORE_SCOPE
    with patch(
        "custom_components.ebay.config_flow.async_verify_authenticated_account",
        AsyncMock(return_value=dual_identity),
    ):
        leg_res = await leg_flow.async_oauth_create_entry(
            {
                "auth_implementation": f"{DOMAIN}:{ENV_PRODUCTION}:v130-client-id",
                "token": {
                    "access_token": "tok-leg",
                    "refresh_token": "ref-leg",
                    "expires_in": 7200,
                    "scope": join_scopes(
                        [CORE_SCOPE, SCOPE_IDENTITY_READONLY, SCOPE_SELL_LISTING_READ]
                    ),
                },
            }
        )
    assert leg_res["reason"] == "reauth_successful"
    assert leg_entry.data.get(CONF_AUTH_MODE) != AUTH_MODE_DUAL
    assert leg_entry.options[CONF_AUTH_MODE] == AUTH_MODE_LEGACY


async def test_cumulative_operation_budgets_shared_keyset_and_distinct_quotas() -> None:
    """Cumulative hourly/daily per-operation budgets enforce shared-keyset and distinct quotas."""
    from custom_components.ebay.clients.errors import (
        EbayApiError,
        EbayGraphQLRateLimitError,
        EbayPartialFailure,
    )
    from custom_components.ebay.clients.resilience import (
        DEFAULT_OPERATION_BUDGETS,
        OperationBudgetLimit,
        RateLimitTracker,
    )

    # Verify distinct official-aligned operation ceilings
    assert DEFAULT_OPERATION_BUDGETS["analytics.traffic_report"].daily_limit == 80
    assert DEFAULT_OPERATION_BUDGETS["seller_standards.profile"].daily_limit == 80
    assert DEFAULT_OPERATION_BUDGETS["seller_standards.metric"].daily_limit == 320
    assert DEFAULT_OPERATION_BUDGETS["fulfillment"].daily_limit == 80000
    assert DEFAULT_OPERATION_BUDGETS["browse.get_item"].daily_limit == 4000
    assert DEFAULT_OPERATION_BUDGETS["graphql:sellerListings"].daily_limit == 4000
    assert DEFAULT_OPERATION_BUDGETS["graphql:sellerListingSearch"].hourly_limit == 400
    assert DEFAULT_OPERATION_BUDGETS["trading"].daily_limit == 4000

    # Shared tracker across two accounts using the same user-owned client_id
    shared_tracker = RateLimitTracker(
        operation_budgets={
            "graphql:ActiveListingsTelemetry": OperationBudgetLimit(
                daily_limit=3, hourly_limit=2
            ),
            "browse.get_item": OperationBudgetLimit(daily_limit=3, hourly_limit=2),
            "analytics.traffic_report": OperationBudgetLimit(
                daily_limit=2, hourly_limit=2
            ),
            "trading": OperationBudgetLimit(daily_limit=3, hourly_limit=2),
            "fulfillment": OperationBudgetLimit(daily_limit=100, hourly_limit=50),
        }
    )

    gql_ok = MagicMock(
        status=200,
        headers={},
        json=AsyncMock(
            return_value={
                "data": {
                    "sellerListingSearch": {
                        "activeListings": {
                            "__typename": "SellerListings",
                            "listings": [],
                            "pagination": {"nextCursor": None},
                        }
                    }
                }
            }
        ),
    )
    gql_500 = MagicMock(status=500, headers={}, json=AsyncMock(return_value={}))
    sess_shared = MagicMock()
    sess_shared.post = MagicMock(
        side_effect=[
            MagicMock(
                __aenter__=AsyncMock(return_value=gql_500),
                __aexit__=AsyncMock(return_value=None),
            ),
            MagicMock(
                __aenter__=AsyncMock(return_value=gql_ok),
                __aexit__=AsyncMock(return_value=None),
            ),
        ]
    )

    acct_a = EbayApiClient(
        sess_shared,
        environment=ENV_PRODUCTION,
        client_id="shared-keyset-1",
        client_secret="sec-a",
        runame="runame-a",
        refresh_token="ref-a",
        site_id="0",
        rate_limit_tracker=shared_tracker,
    )
    acct_a._access_token = "tok-a"
    acct_a._access_token_expires_at = datetime.now(UTC) + timedelta(hours=1)
    # 1 retry (2 HTTP POSTs) consumes the hourly limit=2 for ActiveListingsTelemetry!
    await acct_a.async_fetch_modern_selling_listings()

    from custom_components.ebay.clients.graphql import ListingQuery

    acct_b = EbayApiClient(
        MagicMock(),
        environment=ENV_PRODUCTION,
        client_id="shared-keyset-1",
        client_secret="sec-b",
        runame="runame-b",
        refresh_token="ref-b",
        site_id="0",
        rate_limit_tracker=shared_tracker,
    )
    acct_b._access_token = "tok-b"
    acct_b._access_token_expires_at = datetime.now(UTC) + timedelta(hours=1)
    # High-level listing fetcher stops pagination cleanly without hitting the network.
    items_b, trunc_b = await acct_b.async_fetch_modern_selling_listings()
    assert items_b == {}
    assert trunc_b is True
    acct_b._session.post.assert_not_called()
    # Direct GraphQL query enforces the shared cumulative budget explicitly.
    with pytest.raises(EbayGraphQLRateLimitError, match="hourly_budget_exceeded"):
        await acct_b._async_graphql_query(ListingQuery.ACTIVE_TELEMETRY, {})

    # Different user-owned client_id remains strictly isolated.
    sess_other = MagicMock()
    sess_other.post = MagicMock(
        return_value=MagicMock(
            __aenter__=AsyncMock(return_value=gql_ok),
            __aexit__=AsyncMock(return_value=None),
        )
    )
    acct_other = EbayApiClient(
        sess_other,
        environment=ENV_PRODUCTION,
        client_id="other-keyset-2",
        client_secret="sec-c",
        runame="runame-c",
        refresh_token="ref-c",
        site_id="0",
        rate_limit_tracker=shared_tracker,
    )
    acct_other._access_token = "tok-c"
    acct_other._access_token_expires_at = datetime.now(UTC) + timedelta(hours=1)
    await acct_other.async_fetch_modern_selling_listings()

    # REST Browse & Analytics enforce their own independent budgets, while fulfillment stays high.
    rest_ok = MagicMock(
        status=200, headers={}, text=AsyncMock(return_value='{"orders": []}')
    )
    sess_rest = MagicMock()
    sess_rest.get = MagicMock(
        return_value=MagicMock(
            __aenter__=AsyncMock(return_value=rest_ok),
            __aexit__=AsyncMock(return_value=None),
        )
    )
    acct_a._session = sess_rest
    await acct_a.async_fetch_browse_item_summary("v1|100|0")
    await acct_a.async_fetch_browse_item_summary("v1|101|0")
    with pytest.raises(EbayPartialFailure):
        await acct_a.async_fetch_browse_item_summary("v1|102|0")
    # Fulfillment bucket is unaffected by Browse exhaustion.
    orders_summary, _ = await acct_a.async_fetch_orders()
    assert isinstance(orders_summary, dict)

    # Trading XML enforces cumulative budget on shared keyset.
    xml_ok = MagicMock(
        status=200,
        headers={},
        text=AsyncMock(
            return_value='<GetMyeBayBuyingResponse xmlns="urn:ebay:apis:eBLBaseComponents"><Ack>Success</Ack></GetMyeBayBuyingResponse>'
        ),
    )
    sess_xml = MagicMock()
    sess_xml.post = MagicMock(
        return_value=MagicMock(
            __aenter__=AsyncMock(return_value=xml_ok),
            __aexit__=AsyncMock(return_value=None),
        )
    )
    acct_a._session = sess_xml
    await acct_a._async_call_trading_api_once(
        "GetMyeBayBuying", "<GetMyeBayBuyingRequest/>"
    )
    await acct_a._async_call_trading_api_once(
        "GetMyeBayBuying", "<GetMyeBayBuyingRequest/>"
    )
    with pytest.raises(EbayApiError) as exc_tr:
        await acct_a._async_call_trading_api_once(
            "GetMyeBayBuying", "<GetMyeBayBuyingRequest/>"
        )
    assert exc_tr.value.status == 429

    # Diagnostics reports sanitized budget_usage without leaking client_id/secrets.
    diag = acct_a.get_rate_limiting_diagnostics()
    assert "budget_usage" in diag
    assert diag["budget_usage"]["graphql:sellerListingSearch"]["hourly_used"] == 2
    assert "shared-keyset-1" not in str(diag)


async def test_seller_listing_search_query_variants_share_canonical_budget() -> None:
    """All sellerListingSearch query variants consume the same canonical quota while other ops stay isolated."""
    from custom_components.ebay.clients.errors import EbayGraphQLRateLimitError
    from custom_components.ebay.clients.graphql import ListingQuery
    from custom_components.ebay.clients.resilience import (
        DEFAULT_OPERATION_BUDGETS,
        GRAPHQL_OPERATION_BUDGET_BUCKETS,
        OperationBudgetLimit,
        RateLimitTracker,
        graphql_budget_bucket,
    )

    # Every ListingQuery enum member must map to a canonical bucket in DEFAULT_OPERATION_BUDGETS.
    for query in ListingQuery:
        assert query.value in GRAPHQL_OPERATION_BUDGET_BUCKETS
        canonical = graphql_budget_bucket(query.value)
        assert canonical in DEFAULT_OPERATION_BUDGETS

    # All four sellerListingSearch variants map to the single shared bucket.
    for variant in (
        ListingQuery.ACTIVE,
        ListingQuery.ACTIVE_TELEMETRY,
        ListingQuery.ENDED,
        ListingQuery.ENDED_TELEMETRY,
    ):
        assert graphql_budget_bucket(variant.value) == "graphql:sellerListingSearch"

    tracker = RateLimitTracker(
        operation_budgets={
            "graphql:sellerListingSearch": OperationBudgetLimit(
                daily_limit=4, hourly_limit=3
            ),
            "graphql:sellerListings": OperationBudgetLimit(
                daily_limit=4, hourly_limit=3
            ),
            "graphql:sellerOrders": OperationBudgetLimit(daily_limit=4, hourly_limit=3),
        }
    )

    def _gql_resp(payload: dict) -> MagicMock:
        return MagicMock(
            __aenter__=AsyncMock(
                return_value=MagicMock(
                    status=200, headers={}, json=AsyncMock(return_value=payload)
                )
            ),
            __aexit__=AsyncMock(return_value=None),
        )

    sess_shared = MagicMock()
    sess_shared.post = MagicMock(
        side_effect=[
            # 1. ActiveListingsTelemetry
            _gql_resp(
                {
                    "data": {
                        "sellerListingSearch": {
                            "activeListings": {
                                "__typename": "SellerListings",
                                "listings": [],
                                "pagination": {"nextCursor": None},
                            }
                        }
                    }
                }
            ),
            # 2. ActiveListings
            _gql_resp(
                {
                    "data": {
                        "sellerListingSearch": {
                            "activeListings": {
                                "__typename": "SellerListings",
                                "listings": [],
                                "pagination": {"nextCursor": None},
                            }
                        }
                    }
                }
            ),
            # 3. EndedListingsTelemetry
            _gql_resp(
                {
                    "data": {
                        "sellerListingSearch": {
                            "endedListings": {
                                "__typename": "SellerListings",
                                "listings": [],
                                "pagination": {"nextCursor": None},
                            }
                        }
                    }
                }
            ),
            # 4. ListingDetails (unrelated root operation sellerListings)
            _gql_resp(
                {
                    "data": {
                        "sellerListings": {
                            "__typename": "ListingsSuccess",
                            "listings": [
                                {
                                    "__typename": "ListingSuccess",
                                    "listingId": "111222333",
                                    "listing": {"listingId": "111222333"},
                                }
                            ],
                        }
                    }
                }
            ),
            # 5. SellerOrders (unrelated root operation sellerOrders)
            _gql_resp(
                {
                    "data": {
                        "orders": {
                            "sellerOrders": {
                                "orders": [],
                                "pagination": {"nextCursor": None},
                            }
                        }
                    }
                }
            ),
        ]
    )

    client_a = EbayApiClient(
        sess_shared,
        environment=ENV_PRODUCTION,
        client_id="shared-keyset-canon",
        client_secret="sec-a",
        runame="runame-a",
        refresh_token="ref-a",
        site_id="0",
        rate_limit_tracker=tracker,
    )
    client_a._access_token = "tok-a"
    client_a._access_token_expires_at = datetime.now(UTC) + timedelta(hours=1)

    # Consume 3/3 hourly sellerListingSearch slots across 3 distinct query variants.
    await client_a.async_fetch_modern_selling_listings()
    await client_a._async_graphql_query(
        ListingQuery.ACTIVE, {"input": {"pagination": {"maxPageSize": 100}}}
    )
    await client_a.async_fetch_modern_ended_listings(lookback_days=7)

    # 4th call via EndedListings or ActiveListingsTelemetry on same keyset is blocked locally.
    client_b = EbayApiClient(
        MagicMock(),
        environment=ENV_PRODUCTION,
        client_id="shared-keyset-canon",
        client_secret="sec-b",
        runame="runame-b",
        refresh_token="ref-b",
        site_id="0",
        rate_limit_tracker=tracker,
    )
    client_b._access_token = "tok-b"
    client_b._access_token_expires_at = datetime.now(UTC) + timedelta(hours=1)

    with pytest.raises(EbayGraphQLRateLimitError, match="hourly_budget_exceeded"):
        await client_b._async_graphql_query(ListingQuery.ENDED, {})
    with pytest.raises(EbayGraphQLRateLimitError, match="hourly_budget_exceeded"):
        await client_b._async_graphql_query(ListingQuery.ACTIVE_TELEMETRY, {})
    client_b._session.post.assert_not_called()

    # Unrelated GraphQL operations on the same keyset remain unaffected.
    detail = await client_a.async_fetch_modern_listing("111222333")
    assert detail["listingId"] == "111222333"
    orders, _ = await client_a.async_fetch_modern_seller_orders()
    assert orders == []

    # Distinct user-owned developer keyset remains strictly isolated.
    sess_other = MagicMock()
    sess_other.post = MagicMock(
        return_value=_gql_resp(
            {
                "data": {
                    "sellerListingSearch": {
                        "activeListings": {
                            "__typename": "SellerListings",
                            "listings": [],
                            "pagination": {"nextCursor": None},
                        }
                    }
                }
            }
        )
    )
    client_other = EbayApiClient(
        sess_other,
        environment=ENV_PRODUCTION,
        client_id="other-keyset-canon",
        client_secret="sec-o",
        runame="runame-o",
        refresh_token="ref-o",
        site_id="0",
        rate_limit_tracker=tracker,
    )
    client_other._access_token = "tok-o"
    client_other._access_token_expires_at = datetime.now(UTC) + timedelta(hours=1)
    await client_other.async_fetch_modern_selling_listings()
    assert sess_other.post.call_count == 1

    # Operation-specific 429 throttling on one GraphQL variant shares cooldown
    # across all variants of the canonical root operation without leaking elsewhere.
    tracker.record_throttled(
        f"graphql:{ENV_PRODUCTION}:{ListingQuery.ENDED.value}",
        30.0,
        "other-keyset-canon",
    )
    assert tracker.is_throttled(
        f"graphql:{ENV_PRODUCTION}:{ListingQuery.ENDED.value}", "other-keyset-canon"
    )
    assert tracker.is_throttled(
        f"graphql:{ENV_PRODUCTION}:{ListingQuery.ACTIVE_TELEMETRY.value}",
        "other-keyset-canon",
    )
    assert tracker.is_throttled(
        f"graphql:{ENV_PRODUCTION}:sellerListingSearch", "other-keyset-canon"
    )
    assert not tracker.is_throttled(
        f"graphql:{ENV_PRODUCTION}:{ListingQuery.SELLER_ORDERS.value}",
        "other-keyset-canon",
    )
    assert not tracker.is_throttled(
        f"graphql:sandbox:{ListingQuery.ACTIVE_TELEMETRY.value}",
        "other-keyset-canon",
    )

    diag = client_a.get_rate_limiting_diagnostics()
    assert diag["budget_usage"]["graphql:sellerListingSearch"]["hourly_used"] == 3
    assert diag["budget_usage"]["graphql:sellerListings"]["hourly_used"] == 1
    assert diag["budget_usage"]["graphql:sellerOrders"]["hourly_used"] == 1


async def test_graphql_server_429_and_rate_limited_share_canonical_cooldown() -> None:
    """Server 429 and GraphQL RATE_LIMITED cooldowns propagate across canonical operation variants."""
    from custom_components.ebay.clients.errors import EbayGraphQLRateLimitError
    from custom_components.ebay.clients.graphql import ListingQuery
    from custom_components.ebay.clients.resilience import RateLimitTracker
    from custom_components.ebay.const import ENV_SANDBOX

    tracker = RateLimitTracker()
    sess_429 = MagicMock()
    sess_429.post = MagicMock(
        return_value=MagicMock(
            __aenter__=AsyncMock(
                return_value=MagicMock(
                    status=429,
                    headers={"Retry-After": "45"},
                    json=AsyncMock(return_value={}),
                )
            ),
            __aexit__=AsyncMock(return_value=None),
        )
    )
    client_prod_a = EbayApiClient(
        sess_429,
        environment=ENV_PRODUCTION,
        client_id="shared-keyset-429",
        client_secret="sec-a",
        runame="runame-a",
        refresh_token="ref-a",
        site_id="0",
        rate_limit_tracker=tracker,
    )
    client_prod_a._access_token = "tok-a"
    client_prod_a._access_token_expires_at = datetime.now(UTC) + timedelta(hours=1)

    with pytest.raises(EbayGraphQLRateLimitError) as err_429:
        await client_prod_a.async_fetch_modern_selling_listings()
    assert err_429.value.retry_after == pytest.approx(45.0)
    assert sess_429.post.call_count == 1

    # Second account sharing the same keyset fails fast with 0 HTTP calls for all
    # sellerListingSearch variants, while unrelated root ops and sandbox stay open.
    sess_prod_b = MagicMock()
    sess_prod_b.post = MagicMock(
        return_value=MagicMock(
            __aenter__=AsyncMock(
                return_value=MagicMock(
                    status=200,
                    headers={},
                    json=AsyncMock(
                        return_value={
                            "data": {
                                "sellerListings": {
                                    "__typename": "ListingsSuccess",
                                    "listings": [
                                        {
                                            "__typename": "ListingSuccess",
                                            "listingId": "111222333",
                                            "listing": {"listingId": "111222333"},
                                        }
                                    ],
                                }
                            },
                        }
                    ),
                )
            ),
            __aexit__=AsyncMock(return_value=None),
        )
    )
    client_prod_b = EbayApiClient(
        sess_prod_b,
        environment=ENV_PRODUCTION,
        client_id="shared-keyset-429",
        client_secret="sec-b",
        runame="runame-b",
        refresh_token="ref-b",
        site_id="0",
        rate_limit_tracker=tracker,
    )
    client_prod_b._access_token = "tok-b"
    client_prod_b._access_token_expires_at = datetime.now(UTC) + timedelta(hours=1)

    for variant in (
        ListingQuery.ACTIVE,
        ListingQuery.ACTIVE_TELEMETRY,
        ListingQuery.ENDED,
        ListingQuery.ENDED_TELEMETRY,
    ):
        with pytest.raises(EbayGraphQLRateLimitError):
            await client_prod_b._async_graphql_query(variant, {})
    sess_prod_b.post.assert_not_called()

    # Unrelated canonical root operation (ListingDetails -> sellerListings) still succeeds.
    await client_prod_b.async_fetch_modern_listing("111222333")
    assert sess_prod_b.post.call_count == 1

    # Distinct developer keyset and sandbox environment stay isolated.
    assert not tracker.is_throttled(
        f"graphql:{ENV_PRODUCTION}:{ListingQuery.ENDED_TELEMETRY.value}",
        "other-keyset-429",
    )
    assert not tracker.is_throttled(
        f"graphql:{ENV_SANDBOX}:{ListingQuery.ENDED_TELEMETRY.value}",
        "shared-keyset-429",
    )

    # HTTP 200 GraphQL RATE_LIMITED on EndedListings shares cooldown with ActiveListingsTelemetry.
    sess_gql_rl = MagicMock()
    sess_gql_rl.post = MagicMock(
        return_value=MagicMock(
            __aenter__=AsyncMock(
                return_value=MagicMock(
                    status=200,
                    headers={},
                    json=AsyncMock(
                        return_value={
                            "errors": [
                                {
                                    "message": "rate limited",
                                    "extensions": {"code": "RATE_LIMITED"},
                                }
                            ]
                        }
                    ),
                )
            ),
            __aexit__=AsyncMock(return_value=None),
        )
    )
    client_other = EbayApiClient(
        sess_gql_rl,
        environment=ENV_PRODUCTION,
        client_id="keyset-gql-200-rl",
        client_secret="sec-o",
        runame="runame-o",
        refresh_token="ref-o",
        site_id="0",
        rate_limit_tracker=tracker,
    )
    client_other._access_token = "tok-o"
    client_other._access_token_expires_at = datetime.now(UTC) + timedelta(hours=1)

    with pytest.raises(EbayGraphQLRateLimitError):
        await client_other._async_graphql_query(ListingQuery.ENDED, {})
    with pytest.raises(EbayGraphQLRateLimitError):
        await client_other._async_graphql_query(ListingQuery.ACTIVE_TELEMETRY, {})
    assert sess_gql_rl.post.call_count == 1

    mod_diag = client_other.get_modern_api_diagnostics()
    for variant in (
        ListingQuery.ACTIVE,
        ListingQuery.ACTIVE_TELEMETRY,
        ListingQuery.ENDED,
        ListingQuery.ENDED_TELEMETRY,
    ):
        assert mod_diag["graphql_cooldowns_seconds"][variant.value] > 0.0
    assert ListingQuery.DETAILS.value not in mod_diag["graphql_cooldowns_seconds"]


async def test_telemetry_questions_not_substituted_for_unanswered_and_browse_retained(
    hass: HomeAssistant,
) -> None:
    """unansweredQuestions.count is kept separate from questions; lifetime views stay separate."""
    from custom_components.ebay.coordinator import EbayDataUpdateCoordinator
    from custom_components.ebay.parsers.modern_items import (
        normalize_modern_selling_listing,
    )

    future_end = (datetime.now(UTC) + timedelta(hours=6)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )
    item = normalize_modern_selling_listing(
        {
            "listingId": "777000777",
            "sellerProduct": {"title": "Telemetry Item", "images": []},
            "unansweredQuestions": {"count": 3},
            "listingTerms": {
                "listingFormat": "FIXED_PRICE",
                "totalQuantityAvailable": 2,
                "lifecycleTerms": {
                    "listingStatus": "ACTIVE",
                    "scheduledEndAt": future_end,
                },
            },
            "items": [
                {
                    "itemId": "777000777",
                    "itemTerms": {
                        "availability": {"quantityAvailable": 2, "quantitySold": 0},
                        "pricingTerms": {
                            "fixedPrice": {
                                "original": {"value": "30.00", "currency": "USD"}
                            }
                        },
                    },
                }
            ],
        }
    )
    assert item is not None
    assert item["questions"] is None
    assert item["unanswered_questions"] == 3
    assert item["views"] is None
    assert item["analytics_views_30d"] is None

    from custom_components.ebay.parsers.payload import summarize_payload

    summary = summarize_payload(
        {},
        {},
        {"777000777": item},
        3600,
        section_providers={"selling": "graphql", "views": "unavailable"},
    )
    assert summary["items_with_questions"] == []
    assert summary["selling_total_views"] is None

    # question_received must not fire when questions remains None.
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="telemetry_events_1",
        unique_id="production:EIAS-LEGACY-1",
        version=5,
        data=_v130_entry_data(),
        options={**DEFAULT_OPTIONS, CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY},
    )
    coordinator = EbayDataUpdateCoordinator(
        hass, entry, MagicMock(), dict(entry.options)
    )
    emitted: list[str] = []
    coordinator.register_event_callback(
        "selling", lambda etype, _data: emitted.append(etype)
    )
    p1 = _sample_legacy_payload()
    p1["section_providers"]["selling"] = "graphql"
    p1["selling"]["222000222"]["questions"] = None
    p2 = _sample_legacy_payload()
    p2["section_providers"]["selling"] = "graphql"
    p2["selling"]["222000222"]["questions"] = None
    p2["selling"]["222000222"]["unanswered_questions"] = 3
    coordinator._detect_transition_events(p1, p2)
    assert "question_received" not in emitted


async def test_budget_tracker_windows_and_partial_grant_edge_branches(
    hass: HomeAssistant,
) -> None:
    """Cover daily/hourly pruning, bucket resolution, and partial-grant edge guards."""
    from custom_components.ebay.clients.resilience import (
        OperationBudgetLimit,
        RateLimitTracker,
        rest_budget_bucket,
    )
    from custom_components.ebay.clients.scopes import (
        SCOPE_FEEDBACK,
        lost_enabled_rest_module_scopes,
        missing_required_modern_capabilities,
    )
    from custom_components.ebay.const import (
        CONF_FEEDBACK_ENABLED,
        CONF_SELLING_ENABLED,
    )

    assert rest_budget_bucket("identity.get_user", "feedback") == "identity"
    assert rest_budget_bucket("trading.get_user", "feedback") == "trading"
    assert rest_budget_bucket(None, "unknown_cat") == "unknown_cat"
    assert missing_required_modern_capabilities({}, None) == []

    lost_none = lost_enabled_rest_module_scopes(
        {
            CONF_ANALYTICS_ENABLED: True,
            CONF_SELLING_ENABLED: False,
            CONF_FULFILLMENT_ENABLED: True,
        },
        None,
        {CORE_SCOPE},
    )
    assert CONF_ANALYTICS_ENABLED not in lost_none
    assert CONF_FULFILLMENT_ENABLED in lost_none

    tracker = RateLimitTracker(
        operation_budgets={
            "analytics.traffic_report": OperationBudgetLimit(
                daily_limit=3, hourly_limit=2
            )
        }
    )
    assert tracker.can_consume_budget("analytics.traffic_report", "k1", cost=0) is True
    assert tracker.try_consume_budget("analytics.traffic_report", "k1", cost=0) == (
        True,
        None,
    )
    assert tracker.can_consume_budget("unmapped_bucket", "k1") is True
    assert tracker.try_consume_budget("unmapped_bucket", "k1") == (True, None)

    t0 = 100000.0
    assert tracker.try_consume_budget("analytics.traffic_report", "k1", now=t0) == (
        True,
        None,
    )
    assert tracker.try_consume_budget("analytics.traffic_report", "k1", now=t0 + 1) == (
        True,
        None,
    )
    assert tracker.try_consume_budget("analytics.traffic_report", "k1", now=t0 + 2) == (
        False,
        "hourly_budget_exceeded",
    )
    # 2 hours later: hourly resets, 3rd daily succeeds, 4th hits daily_budget_exceeded
    assert tracker.try_consume_budget(
        "analytics.traffic_report", "k1", now=t0 + 7200
    ) == (True, None)
    assert tracker.try_consume_budget(
        "analytics.traffic_report", "k1", now=t0 + 7201
    ) == (False, "daily_budget_exceeded")
    # 25 hours later: 24h window prunes completely
    assert (
        tracker.can_consume_budget("analytics.traffic_report", "k1", now=t0 + 94000)
        is True
    )
    assert tracker.budget_usage_snapshot("k1", now=t0 + 94000) == {}

    # Partial-grant edge branches in EbayConfigFlow
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="partial_edge_1",
        unique_id="production:EIAS-LEGACY-1",
        version=5,
        data=_v130_entry_data(),
        options={
            **_v130_options(),
            CONF_PENDING_OPTIONS: None,
        },
    )
    entry.add_to_hass(hass)
    dual_identity = AccountIdentity(
        environment=ENV_PRODUCTION,
        client_id="v130-client-id",
        account_id="EIAS-LEGACY-1",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="legacy_seller",
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.DUAL_VERIFIED,
        eias_token="EIAS-LEGACY-1",
        modern_user_id="MOD-USER-99",
    )

    # 1. Missing commit in reauth_partial_grant / confirm_partial_grant aborts cleanly
    empty_flow = EbayConfigFlow()
    empty_flow.hass = hass
    empty_flow.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": entry.entry_id,
    }
    empty_flow._get_reauth_entry = lambda: entry  # type: ignore[method-assign]
    r_none1 = await empty_flow.async_step_reauth_partial_grant()
    assert r_none1["reason"] == "cannot_connect"
    r_none2 = await empty_flow.async_step_reauth_confirm_partial_grant()
    assert r_none2["reason"] == "cannot_connect"

    # 2. Legacy mode missing CORE_SCOPE or Dual mode missing required caps without CORE_SCOPE abort
    for mode_arg, granted_arg in (
        (
            AUTH_MODE_LEGACY,
            join_scopes([SCOPE_IDENTITY_READONLY, SCOPE_SELL_LISTING_READ]),
        ),
        (
            AUTH_MODE_DUAL,
            join_scopes([SCOPE_IDENTITY_READONLY, SCOPE_SELL_LISTING_READ]),
        ),
    ):
        bad_flow = EbayConfigFlow()
        bad_flow.hass = hass
        bad_flow.context = {
            "source": config_entries.SOURCE_REAUTH,
            "entry_id": entry.entry_id,
        }
        bad_flow._get_reauth_entry = lambda: entry  # type: ignore[method-assign]
        bad_flow._data = {
            CONF_ENVIRONMENT: ENV_PRODUCTION,
            CONF_CLIENT_ID: "v130-client-id",
            CONF_CLIENT_SECRET: "v130-client-secret",
            CONF_RUNAME: "v130-Test-Runame-PRD-123",
            CONF_SITE_ID: "0",
            CONF_AUTH_MODE: mode_arg,
        }
        bad_flow._requested_scopes = granted_arg
        bad_res = await bad_flow.async_oauth_create_entry(
            {
                "auth_implementation": f"{DOMAIN}:{ENV_PRODUCTION}:v130-client-id",
                "token": {
                    "access_token": "tok",
                    "refresh_token": "ref",
                    "expires_in": 7200,
                    "scope": granted_arg,
                },
            }
        )
        assert bad_res["reason"] == "insufficient_scopes"

    # 3. Browse unavailable + unavailable newly enabled module -> shown in partial grant, kept False on confirm
    hass.config_entries.async_update_entry(
        entry,
        data={
            **_v130_entry_data(),
            CONF_PENDING_OPTIONS: {
                **_v130_options(),
                CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
                CONF_BROWSE_ENRICHMENT_ENABLED: True,
                CONF_FEEDBACK_ENABLED: True,
            },
        },
    )
    all_req_caps_scopes = join_scopes(
        [
            CORE_SCOPE,
            SCOPE_IDENTITY_READONLY,
            SCOPE_BUY_WATCHLIST_READ,
            SCOPE_BUY_AUCTION_READ,
            SCOPE_SELL_LISTING_READ,
            SCOPE_ANALYTICS_READONLY,
            SCOPE_FULFILLMENT_READONLY,
            SCOPE_PAYMENT_DISPUTE,
            SCOPE_FEEDBACK,
        ]
    )
    granted_without_core_or_feedback = join_scopes(
        [
            SCOPE_IDENTITY_READONLY,
            SCOPE_BUY_WATCHLIST_READ,
            SCOPE_BUY_AUCTION_READ,
            SCOPE_SELL_LISTING_READ,
            SCOPE_ANALYTICS_READONLY,
            SCOPE_FULFILLMENT_READONLY,
            SCOPE_PAYMENT_DISPUTE,
        ]
    )
    mod_edge_flow = EbayConfigFlow()
    mod_edge_flow.hass = hass
    mod_edge_flow.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": entry.entry_id,
    }
    mod_edge_flow._get_reauth_entry = lambda: entry  # type: ignore[method-assign]
    mod_edge_flow._data = {
        CONF_ENVIRONMENT: ENV_PRODUCTION,
        CONF_CLIENT_ID: "v130-client-id",
        CONF_CLIENT_SECRET: "v130-client-secret",
        CONF_RUNAME: "v130-Test-Runame-PRD-123",
        CONF_SITE_ID: "0",
        CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
    }
    mod_edge_flow._requested_scopes = all_req_caps_scopes
    with patch(
        "custom_components.ebay.config_flow.async_verify_authenticated_account",
        AsyncMock(return_value=dual_identity),
    ):
        edge_menu = await mod_edge_flow.async_oauth_create_entry(
            {
                "auth_implementation": f"{DOMAIN}:{ENV_PRODUCTION}:v130-client-id",
                "token": {
                    "access_token": "tok-edge",
                    "refresh_token": "ref-edge",
                    "expires_in": 7200,
                    "scope": granted_without_core_or_feedback,
                },
            }
        )
    assert edge_menu["step_id"] == "reauth_partial_grant"
    summary_text = edge_menu["description_placeholders"]["limitations_summary"]
    assert "REST Browse buyer enrichment is unavailable" in summary_text
    assert "feedback_enabled" in summary_text
    edge_done = await mod_edge_flow.async_step_reauth_confirm_partial_grant()
    assert edge_done["reason"] == "reauth_successful"
    assert entry.options[CONF_FEEDBACK_ENABLED] is False
    assert entry.options[CONF_BROWSE_ENRICHMENT_ENABLED] is False
