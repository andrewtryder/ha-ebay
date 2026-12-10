"""Shared v2 upgrade test fixtures and sample coordinator payloads."""

from __future__ import annotations

from datetime import datetime, timedelta, UTC
from typing import Any

from custom_components.ebay.account_identity import (
    AccountBindingState,
    AccountIdentifierType,
    AccountIdentity,
    AccountIdentityProvenance,
)
from custom_components.ebay.api import EbayApiClient
from custom_components.ebay.clients.scopes import (
    CORE_SCOPE,
    SCOPE_ANALYTICS_READONLY,
    SCOPE_FULFILLMENT_READONLY,
    join_scopes,
)
from custom_components.ebay.const import (
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_IDENTITY,
    CONF_ACCOUNT_USERNAME,
    CONF_ANALYTICS_ENABLED,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_ENTITY_MODE,
    CONF_ENVIRONMENT,
    CONF_FULFILLMENT_ENABLED,
    CONF_OAUTH_SCOPES,
    CONF_PER_ITEM_CAP,
    CONF_PINNED_ITEM_IDS,
    CONF_PINNED_ITEM_PRICE_TARGETS,
    CONF_POLL_INTERVAL,
    CONF_RUNAME,
    CONF_SITE_ID,
    DEFAULT_OPTIONS,
    DOMAIN,
    ENTITY_MODE_DETAILED,
    ENV_PRODUCTION,
)


def legacy_dual_identity() -> AccountIdentity:
    """Return the verified legacy seller used by partial-grant reauth cases."""
    return AccountIdentity(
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


def legacy_client(session: Any, *, client_id: str = "cid") -> EbayApiClient:
    """Build the common legacy client used in decommission regression cases."""
    return EbayApiClient(
        session,
        environment=ENV_PRODUCTION,
        client_id=client_id,
        client_secret="sec",
        runame="runame",
        refresh_token="ref",
        site_id="0",
    )


def v130_entry_data(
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


def v130_options() -> dict[str, Any]:
    """Return user-customized v1.3.0 options with pins and optional REST modules."""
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


def sample_legacy_payload() -> dict[str, Any]:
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
