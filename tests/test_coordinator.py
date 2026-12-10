"""Coordinator update error and timer behavior."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, UTC
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.ebay.api import EbayApiError, EbayAuthError
from custom_components.ebay.const import DEFAULT_OPTIONS
from custom_components.ebay.coordinator import EbayDataUpdateCoordinator


def _coordinator(api: Any | None = None) -> EbayDataUpdateCoordinator:
    entry = Mock(entry_id="entry-1")
    entry.data = {}
    coordinator = object.__new__(EbayDataUpdateCoordinator)
    coordinator.hass = Mock()
    coordinator.hass.async_create_task.side_effect = lambda coro: coro.close()
    coordinator.entry = entry
    coordinator.api = api or Mock()
    coordinator.options = dict(DEFAULT_OPTIONS)
    coordinator.data = None
    coordinator.previous_payload = None
    coordinator.last_error_category = None
    coordinator.last_attempt_at = None
    coordinator.last_refresh_duration_seconds = None
    coordinator.last_refresh_result = "unknown"
    coordinator.selected_item_keys = set()
    coordinator.inactive_item_sensors = {}
    coordinator._item_entity_cleanup = None
    coordinator._event_callbacks = {}
    coordinator._timer_listeners = []
    coordinator._scheduled = {}
    coordinator._fired_ending_soon = set()
    coordinator._fired_ending_soon_dirty = False
    coordinator._ending_soon_fired_save_task = None
    coordinator._price_drop_below_active = set()
    from collections import deque

    from custom_components.ebay.const import RECENT_EVENTS_MAX

    coordinator._recent_events = {
        "watching": deque(maxlen=RECENT_EVENTS_MAX),
        "bidding": deque(maxlen=RECENT_EVENTS_MAX),
        "selling": deque(maxlen=RECENT_EVENTS_MAX),
        "seller_ops": deque(maxlen=RECENT_EVENTS_MAX),
    }
    coordinator._recent_history_ending_soon = set()
    coordinator._manual_refresh_last_requested = None
    coordinator._force_full_refresh = False
    coordinator._force_sections = None
    coordinator._repair_streaks = {}
    return coordinator


@pytest.fixture(autouse=True)
def _stub_repairs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "custom_components.ebay.repairs.async_sync_repair_issues",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.ebay.repairs.async_sync_reauth_issue",
        AsyncMock(),
    )


def test_auth_failure_becomes_config_entry_auth_failed() -> None:
    api = Mock()
    api.async_fetch_data = AsyncMock(side_effect=EbayAuthError("nope"))
    coordinator = _coordinator(api)

    with pytest.raises(ConfigEntryAuthFailed):
        asyncio.run(coordinator._async_update_data())

    assert coordinator.last_error_category == "auth"
    assert coordinator.previous_payload is None


def test_other_ebay_failure_becomes_update_failed() -> None:
    api = Mock()
    api.async_fetch_data = AsyncMock(side_effect=EbayApiError("boom"))
    coordinator = _coordinator(api)
    previous = {
        "selling": {"s1": {"item_id": "s1"}},
        "watched": {},
        "bidding": {},
        "truncated_collections": {},
    }
    coordinator.previous_payload = previous
    events: list[str] = []
    coordinator._event_callbacks["selling"] = lambda et, ed: events.append(et)

    with pytest.raises(UpdateFailed):
        asyncio.run(coordinator._async_update_data())

    assert coordinator.last_error_category == "EbayApiError"
    assert coordinator.previous_payload is previous
    assert events == []


def test_successful_update_clears_last_error_and_sets_baseline(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.ebay.coordinator")
    now = datetime.now(UTC)
    payload = {
        "selling": {"s1": {"item_id": "s1", "bid_count": 1}},
        "watched": {},
        "bidding": {},
        "summary": {},
        "last_update": now,
        "last_successful_update": now,
        "partial_failures": [],
        "truncated_collections": {
            "watched": False,
            "bidding": False,
            "selling": False,
            "seller_list_views": False,
            "active_offers": False,
        },
        "api_warnings": [],
    }
    api = Mock()
    api.async_fetch_data = AsyncMock(return_value=payload)
    coordinator = _coordinator(api)
    coordinator.last_error_category = "auth"

    result = asyncio.run(coordinator._async_update_data())

    assert result["summary"]["partial_failures"] == []
    assert coordinator.last_error_category is None
    assert coordinator.previous_payload is not None
    assert coordinator.previous_payload["selling"] == payload["selling"]
    assert "eBay coordinator refresh started entry_id=entry-1" in caplog.text
    assert "eBay coordinator refresh completed entry_id=entry-1" in caplog.text
    assert "watched_count=0 bidding_count=0 selling_count=1" in caplog.text
    assert "duration_ms=" in caplog.text


def test_summary_api_warnings_are_capped_for_state_attributes() -> None:
    from custom_components.ebay.clients.errors import API_WARNINGS_STATE_ATTR_MAX

    now = datetime.now(UTC)
    warnings = [
        {"code": str(index), "short_message": f"w{index}", "long_message": None}
        for index in range(API_WARNINGS_STATE_ATTR_MAX + 5)
    ]
    payload = {
        "selling": {},
        "watched": {},
        "bidding": {},
        "summary": {},
        "last_update": now,
        "last_successful_update": now,
        "partial_failures": ["trading_warning"],
        "truncated_collections": {},
        "api_warnings": warnings,
    }
    api = Mock()
    api.async_fetch_data = AsyncMock(return_value=payload)
    coordinator = _coordinator(api)

    result = asyncio.run(coordinator._async_update_data())

    assert result["api_warnings"] == warnings
    assert result["summary"]["api_warnings"] == warnings[:API_WARNINGS_STATE_ATTR_MAX]


def test_cancel_scheduled_events_clears_timers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.ebay.coordinator")
    coordinator = _coordinator()
    cancelled: list[bool] = []
    coordinator._scheduled[("entry-1", "watching", "1", 3600, "t")] = lambda: (
        cancelled.append(True)
    )
    coordinator.cancel_scheduled_events()
    assert cancelled == [True]
    assert coordinator._scheduled == {}
    assert "Cancelling eBay ending-soon timer kind=watching" in caplog.text
    assert "item_id=" not in caplog.text


def test_timers_reschedule_when_end_time_changes(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.ebay.coordinator")
    coordinator = _coordinator()
    events: list[str] = []
    coordinator._event_callbacks["watching"] = lambda et, ed: events.append(et)
    cancels: list[Mock] = []

    def fake_track(hass: Any, action: Any, point_in_time: datetime) -> Mock:
        cancel = Mock()
        cancels.append(cancel)
        return cancel

    monkeypatch.setattr(
        "custom_components.ebay.coordinator.async_track_point_in_utc_time",
        fake_track,
    )
    end_a = datetime.now(UTC) + timedelta(hours=3)
    end_b = datetime.now(UTC) + timedelta(hours=4)
    first = {
        "watched": {
            "123": {
                "item_id": "123",
                "title": "Item",
                "end_time": end_a,
                "seconds_left": 3 * 3600,
            }
        },
        "bidding": {},
        "selling": {},
        "summary": {},
    }
    second = {
        "watched": {
            "123": {
                "item_id": "123",
                "title": "Item",
                "end_time": end_b,
                "seconds_left": 4 * 3600,
            }
        },
        "bidding": {},
        "selling": {},
        "summary": {},
    }
    coordinator._rebuild_ending_soon_timers(first)
    first_keys = set(coordinator._scheduled)
    assert len(first_keys) == 1
    coordinator._rebuild_ending_soon_timers(second)
    assert set(coordinator._scheduled) != first_keys
    assert len(coordinator._scheduled) == 1
    assert cancels[0].called
    assert "Scheduling eBay ending-soon timer kind=watching" in caplog.text
    assert "Rescheduling eBay ending-soon timer kind=watching" in caplog.text
    assert "Cancelling eBay ending-soon timer kind=watching" in caplog.text
    assert "item_id=" not in caplog.text


def test_due_sections_skips_fresh_enrichments() -> None:
    coordinator = _coordinator()
    now = datetime.now(UTC)
    coordinator.options = {
        **dict(DEFAULT_OPTIONS),
        "feedback_enabled": True,
        "seller_standards_enabled": True,
        "analytics_enabled": True,
        "poll_interval": 30,
    }
    coordinator.data = {
        "section_last_fetched": {
            "buying": now,
            "selling": now,
            "feedback": now,
            "seller_standards": now,
            "analytics": now,
        }
    }
    due = coordinator._due_sections(force=False)
    assert "buying" not in due
    assert "selling" not in due
    assert "feedback" not in due
    assert "seller_standards" not in due
    assert "analytics" not in due


def test_due_sections_includes_stale_standards() -> None:
    coordinator = _coordinator()
    now = datetime.now(UTC)
    coordinator.options = {
        **dict(DEFAULT_OPTIONS),
        "seller_standards_enabled": True,
        "poll_interval": 30,
    }
    coordinator.data = {
        "section_last_fetched": {
            "buying": now,
            "selling": now,
            "seller_standards": now - timedelta(hours=25),
        }
    }
    due = coordinator._due_sections(force=False)
    assert due == {"seller_standards"}


def test_manual_refresh_forces_all_enabled_sections() -> None:
    coordinator = _coordinator()
    coordinator.options = {
        **dict(DEFAULT_OPTIONS),
        "feedback_enabled": True,
        "messages_enabled": True,
    }
    now = datetime.now(UTC)
    coordinator.data = {
        "section_last_fetched": {
            "buying": now,
            "selling": now,
            "feedback": now,
            "messages": now,
        }
    }
    assert coordinator._due_sections(force=False) == set()
    assert coordinator._due_sections(force=True) == {
        "buying",
        "selling",
        "feedback",
        "messages",
    }


def test_empty_due_sections_returns_cached_payload() -> None:
    now = datetime.now(UTC)
    cached = {
        "selling": {"s1": {"item_id": "s1"}},
        "watched": {},
        "bidding": {},
        "summary": {},
        "last_update": now,
        "last_successful_update": now,
        "partial_failures": [],
        "truncated_collections": {},
        "api_warnings": [],
        "section_last_fetched": {
            "buying": now,
            "selling": now,
        },
    }
    api = Mock()
    api.async_fetch_data = AsyncMock()
    coordinator = _coordinator(api)
    coordinator.data = cached
    coordinator.last_refresh_result = "success"

    result = asyncio.run(coordinator._async_update_data())

    assert result is cached
    api.async_fetch_data.assert_not_awaited()


def test_due_sections_retries_soft_failed_standards() -> None:
    coordinator = _coordinator()
    now = datetime.now(UTC)
    coordinator.options = {
        **dict(DEFAULT_OPTIONS),
        "seller_standards_enabled": True,
        "poll_interval": 30,
    }
    # Soft-fail: attempt newer than success, within normal 1440m window.
    coordinator.data = {
        "partial_failures": ["seller_standards"],
        "section_last_success": {
            "buying": now,
            "selling": now,
            "seller_standards": now - timedelta(hours=2),
        },
        "section_last_fetched": {
            "buying": now,
            "selling": now,
            "seller_standards": now - timedelta(hours=2),
        },
        "section_last_attempt": {
            "buying": now,
            "selling": now,
            "seller_standards": now - timedelta(minutes=61),
        },
    }
    due = coordinator._due_sections(force=False)
    assert due == {"seller_standards"}


def test_due_sections_does_not_retry_missing_scope() -> None:
    coordinator = _coordinator()
    now = datetime.now(UTC)
    coordinator.options = {
        **dict(DEFAULT_OPTIONS),
        "seller_standards_enabled": True,
        "poll_interval": 30,
    }
    coordinator.data = {
        "partial_failures": ["seller_standards_missing_scope"],
        "section_last_success": {
            "buying": now,
            "selling": now,
        },
        "section_last_fetched": {
            "buying": now,
            "selling": now,
        },
        "section_last_attempt": {
            "buying": now,
            "selling": now,
            "seller_standards": now - timedelta(hours=2),
        },
    }
    due = coordinator._due_sections(force=False)
    assert "seller_standards" not in due


def test_section_refresh_passes_due_sections_and_previous() -> None:
    now = datetime.now(UTC)
    previous = {
        "selling": {"s1": {"item_id": "s1"}},
        "watched": {},
        "bidding": {},
        "summary": {},
        "last_update": now - timedelta(minutes=40),
        "last_successful_update": now - timedelta(minutes=40),
        "partial_failures": [],
        "truncated_collections": {},
        "api_warnings": [],
        "section_last_fetched": {
            "buying": now - timedelta(minutes=40),
            "selling": now - timedelta(minutes=40),
            "feedback": now,
        },
    }
    payload = {
        "selling": {"s1": {"item_id": "s1", "bid_count": 2}},
        "watched": {},
        "bidding": {},
        "summary": {},
        "last_update": now,
        "last_successful_update": now,
        "partial_failures": [],
        "truncated_collections": {},
        "api_warnings": [],
        "section_last_fetched": {
            "buying": now,
            "selling": now,
            "feedback": now,
        },
        "refreshed_sections": ["buying", "selling"],
    }
    api = Mock()
    api.async_fetch_data = AsyncMock(return_value=payload)
    coordinator = _coordinator(api)
    coordinator.options = {
        **dict(DEFAULT_OPTIONS),
        "feedback_enabled": True,
        "poll_interval": 30,
    }
    coordinator.data = previous

    result = asyncio.run(coordinator._async_update_data())

    assert result["selling"]["s1"]["bid_count"] == 2
    kwargs = api.async_fetch_data.await_args.kwargs
    assert set(kwargs["sections"]) == {"buying", "selling"}
    assert kwargs["previous"] is previous


def test_stabilized_time_left_jitter_does_not_reschedule_or_duplicate_ending_soon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Minor ±2s TimeLeft clock jitter does not reschedule timers or repeat ending-soon events."""
    from custom_components.ebay.parsers.trading_items import (
        stabilize_estimated_end_times,
    )

    coordinator = _coordinator()
    events: list[tuple[str, dict[str, Any]]] = []
    coordinator._event_callbacks["watching"] = lambda et, ed: events.append((et, ed))
    cancels: list[Mock] = []

    def fake_track(hass: Any, action: Any, point_in_time: datetime) -> Mock:
        cancel = Mock()
        cancels.append(cancel)
        return cancel

    monkeypatch.setattr(
        "custom_components.ebay.coordinator.async_track_point_in_utc_time",
        fake_track,
    )

    base_end = (datetime.now(UTC) + timedelta(minutes=10)).replace(microsecond=0)
    first = {
        "watched": {
            "w1": {
                "item_id": "w1",
                "title": "Watched",
                "end_time": base_end,
                "end_time_estimated": True,
                "seconds_left": 600,
            }
        },
        "bidding": {},
        "selling": {},
        "summary": {},
    }
    coordinator._rebuild_ending_soon_timers(first)
    assert len(events) == 1
    assert len(coordinator._fired_ending_soon) == 1

    # Second poll arrives with +2s TimeLeft jitter; stabilizer preserves base_end.
    second = {
        "watched": {
            "w1": {
                "item_id": "w1",
                "title": "Watched",
                "end_time": base_end + timedelta(seconds=2),
                "end_time_estimated": True,
                "seconds_left": 542,
            }
        },
        "bidding": {},
        "selling": {},
        "summary": {},
    }
    stabilize_estimated_end_times(second["watched"], first["watched"])
    coordinator._rebuild_ending_soon_timers(second)
    assert len(events) == 1
    assert not cancels

    # A real >5s extension (e.g. +2 hours) still reschedules the timer cleanly.
    third = {
        "watched": {
            "w1": {
                "item_id": "w1",
                "title": "Watched",
                "end_time": base_end + timedelta(hours=2),
                "end_time_estimated": True,
                "seconds_left": 7800,
            }
        },
        "bidding": {},
        "selling": {},
        "summary": {},
    }
    stabilize_estimated_end_times(third["watched"], second["watched"])
    coordinator._rebuild_ending_soon_timers(third)
    assert len(coordinator._scheduled) == 1
