"""Diagnostics for the eBay integration."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.loader import IntegrationNotFound, async_get_integration

from .account_identity import get_entry_account_identity
from .clients.errors import sanitize_ebay_rest_errors
from .const import (
    CONF_ACCOUNT_ID,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_ENDING_SOON_THRESHOLD,
    CONF_ENTITY_MODE,
    CONF_ENVIRONMENT,
    CONF_PER_ITEM_CAP,
    CONF_PINNED_ITEM_IDS,
    CONF_PINNED_ITEM_PRICE_TARGETS,
    CONF_POLL_INTERVAL,
    CONF_REFRESH_TOKEN,
    CONF_RUNAME,
    CONF_SITE_ID,
    CONF_WATCHED_PRICE_CHANGE_MIN_PERCENT,
    CONF_WATCHED_PRICE_DROP_CURRENCY,
    CONF_WATCHED_PRICE_DROP_THRESHOLD,
    DOMAIN,
)
from .coordinator import EbayDataUpdateCoordinator
from .models import ApiFailure
from .options_parse import parse_price_targets, pinned_ids
from .sections import SECTION_SPECS

TO_REDACT = {
    CONF_ACCOUNT_ID,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_REFRESH_TOKEN,
    CONF_RUNAME,
    "authorization",
    "authorization_code",
    "code",
    "access_token",
    "refresh_token",
    "token",
}


def _price_targets_count(value: Any) -> int:
    """Count price targets without raising on legacy/invalid drafts."""
    try:
        return len(parse_price_targets(value))
    except ValueError:
        return 0


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return redacted diagnostics."""
    coordinator: EbayDataUpdateCoordinator = entry.runtime_data
    data = coordinator.data or {}
    summary = data.get("summary", {})
    options = coordinator.options
    return {
        "integration_version": await _async_integration_version(hass),
        "domain": DOMAIN,
        "environment": entry.data.get(CONF_ENVIRONMENT),
        "site_id": entry.data.get(CONF_SITE_ID),
        "account_identity": get_entry_account_identity(entry).to_diagnostic_dict(),
        "enabled_features": {
            key: options.get(spec.option_key) if spec.option_key else None
            for key, spec in SECTION_SPECS.items()
        },
        "poll_interval": options.get(CONF_POLL_INTERVAL),
        "section_last_fetched_ages_minutes": _section_ages_minutes(data),
        "ending_soon_threshold": options.get(CONF_ENDING_SOON_THRESHOLD),
        "entity_mode": options.get(CONF_ENTITY_MODE),
        "per_item_cap": options.get(CONF_PER_ITEM_CAP),
        "pinned_item_ids_count": len(pinned_ids(options.get(CONF_PINNED_ITEM_IDS, []))),
        "pinned_item_price_targets_count": _price_targets_count(
            options.get(CONF_PINNED_ITEM_PRICE_TARGETS, [])
        ),
        "watched_price_change_min_percent": options.get(
            CONF_WATCHED_PRICE_CHANGE_MIN_PERCENT
        ),
        "watched_price_drop_configured": bool(
            str(options.get(CONF_WATCHED_PRICE_DROP_THRESHOLD, "")).strip()
            and str(options.get(CONF_WATCHED_PRICE_DROP_CURRENCY, "")).strip()
        ),
        "counts": {
            "watched": len(data.get("watched", {})),
            "bidding": len(data.get("bidding", {})),
            "selling": len(data.get("selling", {})),
            "orders": len(
                ((data.get("seller_ops") or {}).get("orders") or {}).get("by_id") or {}
            ),
            "open_payment_disputes": (
                ((data.get("seller_ops") or {}).get("disputes") or {}).get("open_count")
                or 0
            ),
            "unread_conversations": (
                ((data.get("seller_ops") or {}).get("messages") or {}).get(
                    "unread_count"
                )
                or 0
            ),
        },
        "seller_ops_summary": _safe_seller_ops_summary(data.get("seller_ops") or {}),
        "last_successful_update": summary.get("last_successful_update"),
        "last_attempt_at": coordinator.last_attempt_at.isoformat()
        if coordinator.last_attempt_at
        else None,
        "last_refresh_duration_seconds": coordinator.last_refresh_duration_seconds,
        "last_refresh_result": coordinator.last_refresh_result,
        "last_error_category": coordinator.last_error_category,
        "partial_failure_categories": data.get("partial_failures", []),
        "partial_failure_details": _safe_failure_details(
            data.get("partial_failure_details", [])
        ),
        "last_api_failure": _last_api_failure_diagnostics(data),
        "missing_scope_features": data.get("missing_scope_features")
        or summary.get("missing_scope_features", []),
        "missing_scopes": data.get("missing_scopes")
        or summary.get("missing_scopes", {}),
        "truncated_collections": data.get("truncated_collections", {}),
        "api_warnings": _safe_warnings(data.get("api_warnings", [])),
        "scheduled_ending_soon_timer_count": coordinator.scheduled_ending_soon_count,
        "rate_limiting": (
            coordinator.api.get_rate_limiting_diagnostics()
            if hasattr(coordinator, "api")
            and hasattr(coordinator.api, "get_rate_limiting_diagnostics")
            else {
                "throttled": False,
                "rest_cooldown_remaining_seconds": 0.0,
                "trading_cooldown_remaining_seconds": 0.0,
                "last_retry_count": 0,
            }
        ),
        "modern_api": (
            coordinator.api.get_modern_api_diagnostics()
            if hasattr(coordinator, "api")
            and callable(getattr(coordinator.api, "get_modern_api_diagnostics", None))
            and isinstance(coordinator.api.get_modern_api_diagnostics(), dict)
            else {
                "active_providers": dict(data.get("section_providers") or {}),
                "denied_operations": {},
                "fallback_reasons": {},
                "graphql_cooldowns_seconds": {},
                "granted_modern_scopes": [],
            }
        ),
        "redacted": sorted(TO_REDACT),
    }


def _last_api_failure_diagnostics(data: dict[str, Any]) -> dict[str, Any] | None:
    """Return the diagnostics shape for the last structured API failure."""
    failure = ApiFailure.from_dict(data.get("last_api_failure"))
    if failure is None:
        return None
    return _safe_failure_record(failure.to_diagnostics())


def _safe_remote_error(record: dict[str, Any]) -> dict[str, Any]:
    """Revalidate cached or legacy API error metadata before diagnostic export."""
    errors = sanitize_ebay_rest_errors(
        {
            "errors": [
                {
                    "errorId": record.get("error_id"),
                    "domain": record.get("domain"),
                    "category": record.get("category"),
                    "message": record.get("message"),
                    "longMessage": record.get("long_message"),
                }
            ]
        }
    )
    return errors[0] if errors else {}


def _safe_failure_record(record: dict[str, Any]) -> dict[str, Any]:
    """Redact remote fields at the export boundary, including cached payloads."""
    result = dict(record)
    remote = _safe_remote_error(
        {
            "error_id": record.get("ebay_error_id"),
            "domain": record.get("ebay_domain", record.get("domain")),
            "category": record.get("ebay_category", record.get("category")),
            "message": record.get("message"),
        }
    )
    for key, source in (
        ("ebay_error_id", "error_id"),
        ("ebay_domain", "domain"),
        ("domain", "domain"),
        ("ebay_category", "category"),
        ("category", "category"),
        ("message", "message"),
    ):
        if key in result:
            result[key] = remote.get(source)
    if "errors" in result:
        result["errors"] = [
            _safe_remote_error(error)
            for error in result["errors"] or []
            if isinstance(error, dict)
        ]
    return result


def _safe_failure_details(details: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sanitize cached optional-section failure records."""
    return [
        _safe_failure_record(detail) for detail in details if isinstance(detail, dict)
    ]


def _safe_warnings(warnings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only numeric warning codes, symbolic severity and redacted text."""
    result = []
    for warning in warnings:
        if not isinstance(warning, dict):
            continue
        code = warning.get("code")
        safe = {
            "code": (
                code
                if isinstance(code, str) and code.isascii() and code.isdecimal()
                else None
            )
        }
        if "severity" in warning:
            safe["severity"] = "Warning"
        for key in ("short_message", "long_message"):
            if key in warning:
                safe[key] = "[redacted]" if warning[key] else None
        result.append(safe)
    return result


def _section_ages_minutes(data: dict[str, Any]) -> dict[str, float | None]:
    """Return minutes since each section was last fetched."""
    now = datetime.now(timezone.utc)
    ages: dict[str, float | None] = {}
    for section, value in (data.get("section_last_fetched") or {}).items():
        if isinstance(value, datetime):
            fetched = value
        elif isinstance(value, str):
            try:
                fetched = datetime.fromisoformat(value)
            except ValueError:
                ages[section] = None
                continue
        else:
            ages[section] = None
            continue
        ages[section] = round(max(0.0, (now - fetched).total_seconds() / 60.0), 1)
    return ages


def _safe_seller_ops_summary(seller_ops: dict[str, Any]) -> dict[str, Any]:
    """Return seller-ops diagnostics without usernames, comments, or message bodies."""
    orders = seller_ops.get("orders") or {}
    disputes = seller_ops.get("disputes") or {}
    standards = seller_ops.get("standards") or {}
    feedback = seller_ops.get("feedback") or {}
    messages = seller_ops.get("messages") or {}
    privileges = seller_ops.get("account_privileges") or {}
    finances = seller_ops.get("finances") or {}
    return {
        "orders": {
            "awaiting_shipment": orders.get("awaiting_shipment"),
            "shipping_today": orders.get("shipping_today"),
            "overdue": orders.get("overdue"),
            "shipped": orders.get("shipped"),
            "partially_fulfilled": orders.get("partially_fulfilled"),
            "order_count": len(orders.get("by_id") or {}),
        },
        "disputes": {"open_count": disputes.get("open_count")},
        "standards": {
            "seller_level": standards.get("seller_level"),
            "at_risk": standards.get("at_risk"),
            "next_evaluation_date": standards.get("next_evaluation_date"),
            "item_not_received_above_benchmark": standards.get(
                "item_not_received_above_benchmark"
            ),
            "item_not_as_described_above_benchmark": standards.get(
                "item_not_as_described_above_benchmark"
            ),
        },
        "feedback": {
            "score": feedback.get("score"),
            "positive_percent": feedback.get("positive_percent"),
            "recent_positive": feedback.get("recent_positive"),
            "recent_neutral": feedback.get("recent_neutral"),
            "recent_negative": feedback.get("recent_negative"),
            "awaiting_count": feedback.get("awaiting_count"),
        },
        "messages": {
            "unread_count": messages.get("unread_count"),
            "buyer_question_count": messages.get("buyer_question_count"),
            "oldest_unanswered_hours": messages.get("oldest_unanswered_hours"),
            "conversation_count": len(messages.get("by_id") or {}),
        },
        "account_privileges": {
            "seller_registration_completed": privileges.get(
                "seller_registration_completed"
            ),
            "amount_remaining": privileges.get("amount_remaining"),
            "amount_used": privileges.get("amount_used"),
            "amount_currency": privileges.get("amount_currency"),
            "quantity_remaining": privileges.get("quantity_remaining"),
            "quantity_used": privileges.get("quantity_used"),
            "near_limit": privileges.get("near_limit"),
        },
        "finances": {
            "available_funds": finances.get("available_funds"),
            "pending_funds": finances.get("pending_funds"),
            "held_funds": finances.get("held_funds"),
            "funds_currency": finances.get("funds_currency"),
            "last_payout_amount": finances.get("last_payout_amount"),
            "last_payout_status": finances.get("last_payout_status"),
            "last_payout_date": finances.get("last_payout_date"),
            "failed_payout_count": finances.get("failed_payout_count"),
            "returned_payout_count": finances.get("returned_payout_count"),
            "last_failed_payout_date": finances.get("last_failed_payout_date"),
            "recent_fees": finances.get("recent_fees"),
            "recent_refunds": finances.get("recent_refunds"),
            "recent_net": finances.get("recent_net"),
            "daily_fees": finances.get("daily_fees"),
            "daily_refunds": finances.get("daily_refunds"),
            "daily_net": finances.get("daily_net"),
            "daily_payout_total": finances.get("daily_payout_total"),
            "monthly_fees": finances.get("monthly_fees"),
            "monthly_refunds": finances.get("monthly_refunds"),
            "monthly_net": finances.get("monthly_net"),
            "monthly_payout_total": finances.get("monthly_payout_total"),
        },
    }


async def _async_integration_version(hass: HomeAssistant) -> str | None:
    """Return the integration version from Home Assistant's integration loader."""
    try:
        integration = await async_get_integration(hass, DOMAIN)
    except (IntegrationNotFound, KeyError, TypeError, AttributeError):
        return None
    return str(integration.version) if integration.version is not None else None
