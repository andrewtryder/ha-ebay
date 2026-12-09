"""Diagnostics redaction and payload tests."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import Mock

import pytest
from homeassistant.core import HomeAssistant

from custom_components.ebay.const import (
    CONF_ANALYTICS_ENABLED,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_ENVIRONMENT,
    CONF_FULFILLMENT_ENABLED,
    CONF_PINNED_ITEM_IDS,
    CONF_REFRESH_TOKEN,
    CONF_RUNAME,
    CONF_SITE_ID,
    DEFAULT_OPTIONS,
)
from custom_components.ebay.diagnostics import (
    TO_REDACT,
    async_get_config_entry_diagnostics,
)
from custom_components.ebay.sections import SECTION_SPECS
from datetime import UTC


def _coordinator(
    *, data: dict[str, Any] | None = None, error: str | None = None
) -> Mock:
    coordinator = Mock()
    coordinator.data = data
    coordinator.options = {
        **DEFAULT_OPTIONS,
        CONF_PINNED_ITEM_IDS: "1,2",
        CONF_ANALYTICS_ENABLED: True,
        CONF_FULFILLMENT_ENABLED: True,
    }
    coordinator.last_error_category = error
    coordinator.last_attempt_at = None
    coordinator.last_refresh_duration_seconds = None
    coordinator.last_refresh_result = "unknown"
    coordinator.scheduled_ending_soon_count = 0
    return coordinator


def test_diagnostics_without_coordinator_data() -> None:
    entry = Mock(
        data={
            CONF_ENVIRONMENT: "production",
            CONF_SITE_ID: "0",
            CONF_CLIENT_ID: "secret-client",
            CONF_CLIENT_SECRET: "secret-cert",
            CONF_REFRESH_TOKEN: "secret-refresh",
            CONF_RUNAME: "secret-runame",
            "token": {
                "access_token": "secret-access",
                "refresh_token": "secret-refresh",
            },
        },
        runtime_data=_coordinator(data=None),
    )
    result = asyncio.run(async_get_config_entry_diagnostics(Mock(), entry))
    assert result["counts"] == {
        "watched": 0,
        "bidding": 0,
        "selling": 0,
        "orders": 0,
        "open_payment_disputes": 0,
        "unread_conversations": 0,
    }
    assert result["partial_failure_categories"] == []
    assert result["partial_failure_details"] == []
    assert result["last_api_failure"] is None
    assert result["truncated_collections"] == {}
    assert result["api_warnings"] == []
    assert result["section_last_fetched_ages_minutes"] == {}
    assert result["last_error_category"] is None
    blob = str(result)
    assert "secret-client" not in blob
    assert "secret-cert" not in blob
    assert "secret-refresh" not in blob
    assert "secret-access" not in blob
    assert set(TO_REDACT).issubset(set(result["redacted"]))


def test_diagnostics_with_coordinator_data() -> None:
    entry = Mock(
        data={
            CONF_ENVIRONMENT: "sandbox",
            CONF_SITE_ID: "0",
        },
        runtime_data=_coordinator(
            data={
                "watched": {"w1": {}},
                "bidding": {"b1": {}, "b2": {}},
                "selling": {"s1": {}},
                "summary": {"last_successful_update": "2026-01-01T00:00:00+00:00"},
                "partial_failures": ["analytics_views"],
                "partial_failure_details": [
                    {
                        "mapped_category": "analytics_views",
                        "request_category": "analytics_views",
                        "http_status": 403,
                        "errors": [
                            {
                                "error_id": 1100,
                                "message": "Access denied",
                                "long_message": None,
                                "domain": "API_ANALYTICS",
                                "category": "REQUEST",
                            }
                        ],
                        "source": "rest",
                    }
                ],
                "last_api_failure": {
                    "operation": "analytics_views.get",
                    "endpoint_key": "/sell/analytics/v1/traffic_report",
                    "http_status": 403,
                    "ebay_error_id": 1100,
                    "ebay_domain": "API_ANALYTICS",
                    "ebay_category": "REQUEST",
                    "message": "Access denied",
                    "classification": "permission",
                    "mapped_category": "analytics_views",
                },
                "truncated_collections": {"selling": True},
                "api_warnings": [{"code": "1", "short_message": "warn"}],
                "section_last_fetched": {
                    "buying": "2026-01-01T00:00:00+00:00",
                },
            },
            error=None,
        ),
    )
    result = asyncio.run(async_get_config_entry_diagnostics(Mock(), entry))
    assert result["counts"] == {
        "watched": 1,
        "bidding": 2,
        "selling": 1,
        "orders": 0,
        "open_payment_disputes": 0,
        "unread_conversations": 0,
    }
    assert result["partial_failure_categories"] == ["analytics_views"]
    assert result["partial_failure_details"][0]["http_status"] == 403
    assert result["partial_failure_details"][0]["errors"][0]["error_id"] == 1100
    assert result["last_api_failure"] == {
        "operation": "analytics_views.get",
        "endpoint_key": "/sell/analytics/v1/traffic_report",
        "status": 403,
        "ebay_error_id": 1100,
        "domain": "API_ANALYTICS",
        "category": "REQUEST",
        "message": "[redacted]",
        "transient": False,
        "classification": "permission",
        "mapped_category": "analytics_views",
    }
    assert result["truncated_collections"] == {"selling": True}
    assert result["api_warnings"] == [{"code": "1", "short_message": "[redacted]"}]
    assert result["partial_failure_details"][0]["errors"][0]["message"] == "[redacted]"
    assert "buying" in result["section_last_fetched_ages_minutes"]
    assert result["section_last_fetched_ages_minutes"]["buying"] is not None
    assert result["enabled_features"]["analytics"] is True
    assert result["enabled_features"]["fulfillment"] is True
    assert set(result["enabled_features"]) == set(SECTION_SPECS)
    assert result["pinned_item_ids_count"] == 2
    assert result["seller_ops_summary"]["orders"]["order_count"] == 0
    assert result["seller_ops_summary"]["messages"]["unread_count"] is None


def test_diagnostics_account_privileges_includes_used_and_currency() -> None:
    entry = Mock(
        data={CONF_ENVIRONMENT: "production", CONF_SITE_ID: "0"},
        runtime_data=_coordinator(
            data={
                "watched": {},
                "bidding": {},
                "selling": {},
                "summary": {},
                "seller_ops": {
                    "account_privileges": {
                        "seller_registration_completed": True,
                        "amount_remaining": 100.0,
                        "amount_used": 900.0,
                        "amount_currency": "USD",
                        "quantity_remaining": 20,
                        "quantity_used": 180,
                        "near_limit": True,
                    },
                    "finances": {
                        "available_funds": 50.0,
                        "pending_funds": 5.0,
                        "held_funds": 2.0,
                        "funds_currency": "USD",
                        "failed_payout_count": 1,
                        "returned_payout_count": 0,
                        "recent_fees": 3.0,
                        "recent_refunds": 1.0,
                        "recent_net": 10.0,
                        "daily_payout_total": 4.0,
                        "monthly_payout_total": 40.0,
                    },
                },
            }
        ),
    )
    result = asyncio.run(async_get_config_entry_diagnostics(Mock(), entry))
    privileges = result["seller_ops_summary"]["account_privileges"]
    assert privileges == {
        "seller_registration_completed": True,
        "amount_remaining": 100.0,
        "amount_used": 900.0,
        "amount_currency": "USD",
        "quantity_remaining": 20,
        "quantity_used": 180,
        "near_limit": True,
    }
    finances = result["seller_ops_summary"]["finances"]
    assert finances["held_funds"] == 2.0
    assert finances["failed_payout_count"] == 1
    assert finances["recent_net"] == 10.0
    assert finances["monthly_payout_total"] == 40.0


def test_section_ages_handles_invalid_and_non_datetime_values() -> None:
    from datetime import datetime

    from custom_components.ebay.diagnostics import _section_ages_minutes

    now = datetime.now(UTC)
    ages = _section_ages_minutes(
        {
            "section_last_fetched": {
                "buying": "not-a-timestamp",
                "selling": 12345,
                "feedback": None,
                "analytics": now,
            }
        }
    )
    assert ages["buying"] is None
    assert ages["selling"] is None
    assert ages["feedback"] is None
    assert ages["analytics"] == 0.0


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_async_integration_version_reads_manifest_via_loader(
    hass: HomeAssistant,
) -> None:
    """_async_integration_version resolves the manifest version without direct disk I/O."""
    import json
    from pathlib import Path

    from custom_components.ebay.diagnostics import _async_integration_version

    manifest = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "custom_components"
            / "ebay"
            / "manifest.json"
        ).read_text(encoding="utf-8")
    )
    version = await _async_integration_version(hass)
    assert isinstance(version, str)
    assert version == manifest["version"]

    entry = Mock(
        data={CONF_ENVIRONMENT: "production", CONF_SITE_ID: "0"},
        runtime_data=_coordinator(data=None),
    )
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["integration_version"] == manifest["version"]


async def test_async_integration_version_handles_missing_and_mock_hass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_async_integration_version returns None on missing version, not found, or Mock hass."""
    from homeassistant.loader import IntegrationNotFound

    from custom_components.ebay import diagnostics as diagnostics_mod

    assert await diagnostics_mod._async_integration_version(Mock()) is None

    async def _returns_none_version(hass: Any, domain: str) -> Any:
        return Mock(version=None)

    monkeypatch.setattr(diagnostics_mod, "async_get_integration", _returns_none_version)
    assert await diagnostics_mod._async_integration_version(Mock()) is None

    async def _raises_not_found(hass: Any, domain: str) -> Any:
        raise IntegrationNotFound(domain)

    monkeypatch.setattr(diagnostics_mod, "async_get_integration", _raises_not_found)
    assert await diagnostics_mod._async_integration_version(Mock()) is None
