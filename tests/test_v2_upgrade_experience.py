"""Comprehensive v2.0.0 upgrade, data-preservation, telemetry, and staging tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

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
    now = datetime.now(timezone.utc)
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
    future_end = (datetime.now(timezone.utc) + timedelta(minutes=25)).isoformat()
    fired_key = ("v130_entry_id", "watching", "111000111", 900, future_end)
    await async_save_ending_soon_fired(hass, entry.entry_id, {fired_key})
    await async_save_repair_streaks(hass, entry.entry_id, {"partial_failure:orders": 1})
    await async_save_inactive_item_sensors(
        hass,
        entry.entry_id,
        {"v130_entry_id_watched_999000999_price": datetime.now(timezone.utc)},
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
        res = await flow.async_oauth_create_entry(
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
    assert res["type"] == "abort"
    assert res["reason"] == "reauth_successful"
    # Narrowed to granted capabilities -> zero missing scope reauth loop!
    assert entry.options[CONF_MODERN_CAPABILITIES] == [MODERN_CAPABILITY_LISTINGS]
    assert (
        missing_scopes_for_options(entry.data[CONF_OAUTH_SCOPES], entry.options) == {}
    )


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
    client._access_token_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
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

    future_end = (datetime.now(timezone.utc) + timedelta(hours=6)).strftime(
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
    client._access_token_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)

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
        "<Errors><ErrorCode>2</ErrorCode><ShortMessage>Unsupported verb</ShortMessage></Errors>"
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
    client._access_token_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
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

    # 4. Real _async_call_trading_api_once HTTP 410 & XML ErrorCode 2 decommission detection
    for resp_status, resp_body in (
        (410, ""),
        (
            200,
            '<GetMyeBayBuyingResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
            "<Ack>Failure</Ack>"
            "<Errors><ErrorCode>2</ErrorCode><ShortMessage>Unsupported verb</ShortMessage></Errors>"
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
        tclient._access_token_expires_at = datetime.now(timezone.utc) + timedelta(
            hours=1
        )
        with pytest.raises(EbayTradingOperationUnavailableError):
            await tclient._async_call_trading_api_once(
                "GetMyeBayBuying", "<GetMyeBayBuyingRequest/>"
            )
        assert tclient.capability_cache.is_denied(
            "trading:GetMyeBayBuying",
            environment=ENV_PRODUCTION,
            site_id="0",
        )
