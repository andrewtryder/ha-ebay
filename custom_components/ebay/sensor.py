"""Sensor entities for eBay telemetry."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, UTC
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_platform
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .clients.errors import API_WARNINGS_STATE_ATTR_MAX
from .parsers.trading_builders import SOLD_UNSOLD_DURATION_DAYS
from .const import (
    CONF_ACCOUNT_PRIVILEGES_ENABLED,
    CONF_BUYING_ENABLED,
    CONF_FEEDBACK_ENABLED,
    CONF_FINANCES_ENABLED,
    CONF_FULFILLMENT_ENABLED,
    CONF_ITEM_ENTITY_GRACE_DAYS,
    CONF_MESSAGES_ENABLED,
    CONF_SELLER_STANDARDS_ENABLED,
    CONF_SELLING_ENABLED,
    DEFAULT_ITEM_ENTITY_GRACE_DAYS,
    DEFAULT_OPTIONS,
    DOMAIN,
    REFRESH_RESULT_UNKNOWN,
)
from .coordinator import EbayDataUpdateCoordinator, SelectedItemKey
from .storage import async_save_inactive_item_sensors

_LOGGER = logging.getLogger(__name__)

# Updates are driven by the shared DataUpdateCoordinator.
PARALLEL_UPDATES = 0

ENUM_UNKNOWN = "UNKNOWN"

SELLER_LEVEL_OPTIONS = [
    "TOP_RATED",
    "ABOVE_STANDARD",
    "BELOW_STANDARD",
    ENUM_UNKNOWN,
]

CUSTOMER_SERVICE_RATING_OPTIONS = [
    "VERY_HIGH",
    "HIGH",
    "AVERAGE",
    "LOW",
    "VERY_LOW",
    "ABOVE_STANDARD",
    "BELOW_STANDARD",
    ENUM_UNKNOWN,
]


@dataclass(frozen=True, kw_only=True)
class EbaySummarySensorDescription(SensorEntityDescription):
    """Describe a summary sensor."""

    value_key: str
    feature: str | None = None


@dataclass(frozen=True, kw_only=True)
class EbayDiagnosticSensorDescription(SensorEntityDescription):
    """Describe a disabled-by-default diagnostic sensor."""

    value_fn: Callable[[EbayDataUpdateCoordinator], StateType | datetime]
    attrs_fn: Callable[[EbayDataUpdateCoordinator], dict[str, Any]] | None = None


def _summary(
    key: str,
    feature: str | None = None,
    /,
    **kwargs: Any,
) -> EbaySummarySensorDescription:
    """Describe a summary sensor whose translation key matches its entity key."""
    value_key = kwargs.pop("value_key", key)
    return EbaySummarySensorDescription(
        key=key,
        translation_key=key,
        value_key=value_key,
        feature=feature,
        **kwargs,
    )


def _count(key: str, feature: str, **kwargs: Any) -> EbaySummarySensorDescription:
    """Describe an enabled measurement summary sensor."""
    return _summary(key, feature, state_class=SensorStateClass.MEASUREMENT, **kwargs)


def _hidden_count(
    key: str, feature: str, **kwargs: Any
) -> EbaySummarySensorDescription:
    """Describe a disabled-by-default measurement summary sensor."""
    return _count(key, feature, entity_registry_enabled_default=False, **kwargs)


def _diagnostic_count(
    key: str, feature: str, **kwargs: Any
) -> EbaySummarySensorDescription:
    """Describe a disabled diagnostic measurement summary sensor."""
    return _hidden_count(
        key, feature, entity_category=EntityCategory.DIAGNOSTIC, **kwargs
    )


def _enum_sensor(
    key: str,
    feature: str,
    options: list[str],
    **kwargs: Any,
) -> EbaySummarySensorDescription:
    """Describe an enum summary sensor."""
    return _summary(
        key,
        feature,
        device_class=SensorDeviceClass.ENUM,
        options=options,
        **kwargs,
    )


def _timestamp_sensor(
    key: str,
    feature: str | None = None,
    /,
    **kwargs: Any,
) -> EbaySummarySensorDescription:
    """Describe a timestamp summary sensor."""
    return _summary(key, feature, device_class=SensorDeviceClass.TIMESTAMP, **kwargs)


SUMMARY_SENSORS = [
    _count("active_selling_items", CONF_SELLING_ENABLED),
    _count("watched_items", CONF_BUYING_ENABLED),
    _count("bidding_items", CONF_BUYING_ENABLED),
    _count("selling_total_bids", CONF_SELLING_ENABLED),
    _count("selling_total_offers", CONF_SELLING_ENABLED),
    _count("active_listings_quantity_sold", CONF_SELLING_ENABLED),
    _count("sold_items_count", CONF_SELLING_ENABLED),
    _count("unsold_items_count", CONF_SELLING_ENABLED),
    _count("selling_total_watchers", CONF_SELLING_ENABLED),
    _count("selling_total_views", CONF_SELLING_ENABLED),
    _count("watched_ending_soon", CONF_BUYING_ENABLED),
    _count("selling_ending_soon", CONF_SELLING_ENABLED),
    _hidden_count("orders_awaiting_shipment", CONF_FULFILLMENT_ENABLED),
    _hidden_count("orders_shipping_today", CONF_FULFILLMENT_ENABLED),
    _count("orders_overdue", CONF_FULFILLMENT_ENABLED),
    _hidden_count("orders_shipped", CONF_FULFILLMENT_ENABLED),
    _hidden_count("orders_partially_fulfilled", CONF_FULFILLMENT_ENABLED),
    _count("open_payment_disputes", CONF_FULFILLMENT_ENABLED),
    _enum_sensor("seller_level", CONF_SELLER_STANDARDS_ENABLED, SELLER_LEVEL_OPTIONS),
    _diagnostic_count(
        "transaction_defect_rate",
        CONF_SELLER_STANDARDS_ENABLED,
        native_unit_of_measurement=PERCENTAGE,
    ),
    _diagnostic_count(
        "late_shipment_rate",
        CONF_SELLER_STANDARDS_ENABLED,
        native_unit_of_measurement=PERCENTAGE,
    ),
    _diagnostic_count(
        "cases_closed_without_seller_resolution",
        CONF_SELLER_STANDARDS_ENABLED,
    ),
    _enum_sensor(
        "item_not_received_metric",
        CONF_SELLER_STANDARDS_ENABLED,
        CUSTOMER_SERVICE_RATING_OPTIONS,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    _enum_sensor(
        "item_not_as_described_metric",
        CONF_SELLER_STANDARDS_ENABLED,
        CUSTOMER_SERVICE_RATING_OPTIONS,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    _timestamp_sensor(
        "seller_next_evaluation_date",
        CONF_SELLER_STANDARDS_ENABLED,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    _count("feedback_score", CONF_FEEDBACK_ENABLED),
    _count(
        "positive_feedback_percent",
        CONF_FEEDBACK_ENABLED,
        native_unit_of_measurement=PERCENTAGE,
    ),
    _hidden_count("recent_positive_feedback", CONF_FEEDBACK_ENABLED),
    _hidden_count("recent_neutral_feedback", CONF_FEEDBACK_ENABLED),
    _hidden_count("recent_negative_feedback", CONF_FEEDBACK_ENABLED),
    _hidden_count("items_awaiting_feedback", CONF_FEEDBACK_ENABLED),
    _count("unread_conversations", CONF_MESSAGES_ENABLED),
    _hidden_count("buyer_question_conversations", CONF_MESSAGES_ENABLED),
    _hidden_count(
        "oldest_unanswered_message_hours",
        CONF_MESSAGES_ENABLED,
        native_unit_of_measurement=UnitOfTime.HOURS,
    ),
    _hidden_count("listing_amount_remaining", CONF_ACCOUNT_PRIVILEGES_ENABLED),
    _hidden_count("listing_amount_used", CONF_ACCOUNT_PRIVILEGES_ENABLED),
    _hidden_count("listing_quantity_remaining", CONF_ACCOUNT_PRIVILEGES_ENABLED),
    _hidden_count("listing_quantity_used", CONF_ACCOUNT_PRIVILEGES_ENABLED),
    _hidden_count("available_funds", CONF_FINANCES_ENABLED),
    _hidden_count("pending_funds", CONF_FINANCES_ENABLED),
    _hidden_count("held_funds", CONF_FINANCES_ENABLED),
    _hidden_count("last_payout_amount", CONF_FINANCES_ENABLED),
    _summary(
        "last_payout_status",
        CONF_FINANCES_ENABLED,
        entity_registry_enabled_default=False,
    ),
    _timestamp_sensor(
        "last_payout_date",
        CONF_FINANCES_ENABLED,
        entity_registry_enabled_default=False,
    ),
    _hidden_count("failed_payout_count", CONF_FINANCES_ENABLED),
    _hidden_count("returned_payout_count", CONF_FINANCES_ENABLED),
    _timestamp_sensor(
        "last_failed_payout_date",
        CONF_FINANCES_ENABLED,
        entity_registry_enabled_default=False,
    ),
    _hidden_count("recent_fees", CONF_FINANCES_ENABLED),
    _hidden_count("recent_refunds", CONF_FINANCES_ENABLED),
    _hidden_count("recent_net", CONF_FINANCES_ENABLED),
    _hidden_count("daily_fees", CONF_FINANCES_ENABLED),
    _hidden_count("daily_refunds", CONF_FINANCES_ENABLED),
    _hidden_count("daily_net", CONF_FINANCES_ENABLED),
    _hidden_count("daily_payout_total", CONF_FINANCES_ENABLED),
    _hidden_count("monthly_fees", CONF_FINANCES_ENABLED),
    _hidden_count("monthly_refunds", CONF_FINANCES_ENABLED),
    _hidden_count("monthly_net", CONF_FINANCES_ENABLED),
    _hidden_count("monthly_payout_total", CONF_FINANCES_ENABLED),
    _timestamp_sensor(
        "refresh_context",
        value_key="last_successful_update",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
]


def summary_sensors_for_options(
    options: dict[str, Any],
) -> list[EbaySummarySensorDescription]:
    """Return summary sensors whose feature group is enabled."""
    merged = {**DEFAULT_OPTIONS, **options}
    return [
        description
        for description in SUMMARY_SENSORS
        if description.feature is None or bool(merged.get(description.feature))
    ]


def _truncated_collection_names(coordinator: EbayDataUpdateCoordinator) -> list[str]:
    val = getattr(coordinator, "truncated_collection_names", None)
    if isinstance(val, list):
        return val
    truncated = (coordinator.data or {}).get("truncated_collections") or {}
    return sorted(name for name, is_truncated in truncated.items() if is_truncated)


def _partial_failure_categories(coordinator: EbayDataUpdateCoordinator) -> list[str]:
    val = getattr(coordinator, "partial_failure_categories", None)
    if isinstance(val, list):
        return val
    data = coordinator.data or {}
    return list(
        data.get("partial_failures")
        or data.get("summary", {}).get("partial_failures")
        or []
    )


def _api_warnings_all(coordinator: EbayDataUpdateCoordinator) -> list[Any]:
    """Return the full deduplicated warning list from coordinator payload."""
    data = coordinator.data or {}
    return list(data.get("api_warnings") or [])


def _api_warnings_for_attrs(coordinator: EbayDataUpdateCoordinator) -> list[Any]:
    """Return a capped warning list suitable for entity state attributes."""
    return _api_warnings_all(coordinator)[:API_WARNINGS_STATE_ATTR_MAX]


def _coerce_optional_datetime(value: Any) -> datetime | None:
    """Return a datetime from a datetime or ISO string, otherwise None."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _parse_successful_update(coordinator: EbayDataUpdateCoordinator) -> datetime | None:
    raw = (coordinator.data or {}).get("summary", {}).get("last_successful_update")
    return _coerce_optional_datetime(raw)


def _diagnostic(
    key: str,
    value_fn: Callable[[EbayDataUpdateCoordinator], StateType | datetime],
    /,
    **kwargs: Any,
) -> EbayDiagnosticSensorDescription:
    """Describe a disabled-by-default diagnostic sensor."""
    return EbayDiagnosticSensorDescription(
        key=key,
        translation_key=key,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=value_fn,
        **kwargs,
    )


DIAGNOSTIC_SENSORS = [
    _diagnostic(
        "last_successful_update",
        _parse_successful_update,
        device_class=SensorDeviceClass.TIMESTAMP,
    ),
    _diagnostic(
        "partial_failure_count",
        lambda coordinator: len(_partial_failure_categories(coordinator)),
        state_class=SensorStateClass.MEASUREMENT,
        attrs_fn=lambda coordinator: {
            "partial_failure_categories": _partial_failure_categories(coordinator)
        },
    ),
    _diagnostic(
        "truncated_collection_count",
        lambda coordinator: len(_truncated_collection_names(coordinator)),
        state_class=SensorStateClass.MEASUREMENT,
        attrs_fn=lambda coordinator: {
            "truncated_collections": _truncated_collection_names(coordinator)
        },
    ),
    _diagnostic(
        "api_warning_count",
        lambda coordinator: len(_api_warnings_all(coordinator)),
        state_class=SensorStateClass.MEASUREMENT,
        attrs_fn=lambda coordinator: {
            "api_warnings": _api_warnings_for_attrs(coordinator)
        },
    ),
    _diagnostic(
        "last_refresh_duration",
        lambda coordinator: coordinator.last_refresh_duration_seconds,
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    _diagnostic(
        "last_refresh_result",
        lambda coordinator: coordinator.last_refresh_result or REFRESH_RESULT_UNKNOWN,
        device_class=SensorDeviceClass.ENUM,
        options=["unknown", "success", "partial", "error", "auth_error"],
        attrs_fn=lambda coordinator: {
            "error_category": coordinator.last_error_category
        },
    ),
    _diagnostic(
        "scheduled_ending_soon_timer_count",
        lambda coordinator: coordinator.scheduled_ending_soon_count,
        state_class=SensorStateClass.MEASUREMENT,
    ),
]

ITEM_SENSOR_FIELDS: dict[str, list[tuple[str, str, str | None]]] = {
    "selling": [
        ("price", "current_price", None),
        ("views", "views", None),
        ("analytics_views_30d", "analytics_views_30d", None),
        ("watchers", "watchers", None),
        ("bids", "bid_count", None),
        ("offers", "offers", None),
        ("questions", "questions", None),
        ("seconds_left", "seconds_left", UnitOfTime.SECONDS),
        ("end_time", "end_time", None),
        ("quantity_available", "quantity_available", None),
        ("quantity_sold", "quantity_sold", None),
    ],
    "watched": [
        ("price", "current_price", None),
        ("bids", "bid_count", None),
        ("seconds_left", "seconds_left", UnitOfTime.SECONDS),
        ("end_time", "end_time", None),
    ],
    "bidding": [
        ("current_price", "current_price", None),
        ("max_bid", "max_bid", None),
        ("seconds_left", "seconds_left", UnitOfTime.SECONDS),
        ("end_time", "end_time", None),
    ],
}

_MONETARY_ITEM_FIELDS = frozenset({"current_price", "max_bid"})
MAX_SUMMARY_ITEMS_ATTRIBUTE = 25
_SUMMARY_ITEM_COLLECTIONS = {
    "active_selling_items": "selling",
    "watched_items": "watched",
    "bidding_items": "bidding",
}
_SOLD_UNSOLD_COUNT_KEYS = frozenset({"sold_items_count", "unsold_items_count"})
_LISTING_AMOUNT_KEYS = frozenset({"listing_amount_remaining", "listing_amount_used"})
_FUNDS_CURRENCY_KEYS = frozenset(
    {
        "available_funds",
        "pending_funds",
        "held_funds",
        "last_payout_amount",
        "recent_fees",
        "recent_refunds",
        "recent_net",
        "daily_fees",
        "daily_refunds",
        "daily_net",
        "daily_payout_total",
        "monthly_fees",
        "monthly_refunds",
        "monthly_net",
        "monthly_payout_total",
    }
)
_KIND_SUMMARY_FIELDS = {
    "selling": (
        "watchers",
        "views",
        "offers",
        "quantity_available",
        "quantity_sold",
    ),
    "bidding": ("max_bid", "winning"),
}


def _copy_present(
    entry: dict[str, Any], item: dict[str, Any], fields: tuple[str, ...]
) -> None:
    """Copy item fields that have a value into a summary attribute."""
    for field in fields:
        value = item.get(field)
        if value is not None:
            entry[field] = value


def _assign_currency(
    attrs: dict[str, Any], summary: dict[str, Any], source: str
) -> None:
    """Attach a currency attribute when the summary provides one."""
    currency = summary.get(source)
    if currency is not None:
        attrs["currency"] = currency


def _entry_device_info(entry_id: str) -> dict[str, Any]:
    """Return the stable eBay device identity shared by sensors for one entry."""
    return {"identifiers": {(DOMAIN, entry_id)}, "name": "eBay"}


def _item_sensor_unique_id(entry_id: str, kind: str, item_id: str, suffix: str) -> str:
    """Return the registry unique ID for one per-item sensor."""
    return f"{entry_id}_{kind}_{item_id}_{suffix}"


def _format_summary_items(
    items_dict: dict[str, dict[str, Any]],
    kind: str,
    max_items: int = MAX_SUMMARY_ITEMS_ATTRIBUTE,
) -> list[dict[str, Any]]:
    """Format and cap a list of items for summary sensor attributes."""
    if not items_dict:
        return []

    def _sort_key(item: dict[str, Any]) -> tuple[int, datetime]:
        end_time = item.get("end_time")
        if isinstance(end_time, datetime):
            return (0, end_time)
        return (1, datetime.max.replace(tzinfo=UTC))

    sorted_items = sorted(items_dict.values(), key=_sort_key)[:max_items]
    formatted: list[dict[str, Any]] = []
    for item in sorted_items:
        raw_id = item.get("item_id")
        item_id_str = str(raw_id) if raw_id is not None else ""
        raw_url = item.get("url")
        item_url = raw_url or (
            f"https://www.ebay.com/itm/{item_id_str}" if item_id_str else None
        )

        entry: dict[str, Any] = {
            "item_id": item_id_str,
            "title": str(item.get("title") or ""),
            "current_price": item.get("current_price"),
            "currency": item.get("currency"),
            "end_time": (
                item["end_time"].isoformat()
                if isinstance(item.get("end_time"), datetime)
                else item.get("end_time")
            ),
            "item_url": item_url,
        }
        _copy_present(entry, item, ("bid_count",))
        kind_fields = _KIND_SUMMARY_FIELDS.get(kind)
        if kind_fields is not None:
            _copy_present(entry, item, kind_fields)

        formatted.append(entry)
    return formatted


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up eBay sensors."""
    coordinator: EbayDataUpdateCoordinator = entry.runtime_data
    known_item_ids: set[str] = set()
    registry = _entity_registry(hass)
    platform = _current_entity_platform()

    def _grace_period() -> timedelta:
        raw = coordinator.options.get(
            CONF_ITEM_ENTITY_GRACE_DAYS, DEFAULT_ITEM_ENTITY_GRACE_DAYS
        )
        try:
            days = int(raw)
        except TypeError, ValueError:
            days = DEFAULT_ITEM_ENTITY_GRACE_DAYS
        return timedelta(days=max(days, 0))

    async def _async_persist_inactive() -> None:
        await async_save_inactive_item_sensors(
            hass, entry.entry_id, coordinator.inactive_item_sensors
        )

    async def _async_remove_item_sensor(unique_id: str) -> bool:
        if registry is None:
            return False
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
        if entity_id is None:
            return False
        registry.async_remove(entity_id)
        if platform is not None and entity_id in platform.entities:
            try:
                await platform.async_remove_entity(entity_id)
            except KeyError:
                pass
        return True

    async def _async_remove_stale_item_sensors(
        selected_ids: set[str], *, force: bool = False
    ) -> int:
        """Remove inactive item sensors past grace, or all inactive when force."""
        now = datetime.now(UTC)
        grace = _grace_period()
        registered = (
            _registered_item_sensor_unique_ids(registry, entry.entry_id)
            if registry is not None
            else set()
        )
        candidate_ids = (known_item_ids | registered) - selected_ids
        inactive = coordinator.inactive_item_sensors
        changed = False

        for unique_id in list(inactive):
            if unique_id in selected_ids:
                inactive.pop(unique_id, None)
                changed = True

        removed_count = 0
        for unique_id in candidate_ids:
            if unique_id not in inactive:
                inactive[unique_id] = now
                changed = True
            inactive_since = inactive[unique_id]
            if not force and now - inactive_since < grace:
                continue
            if await _async_remove_item_sensor(unique_id):
                removed_count += 1
            known_item_ids.discard(unique_id)
            if unique_id in inactive:
                inactive.pop(unique_id, None)
                changed = True

        if changed:
            await _async_persist_inactive()
        return removed_count

    def _new_item_sensors(selected: set[SelectedItemKey]) -> list[EbayItemSensor]:
        sensors: list[EbayItemSensor] = []
        for kind, item_id in selected:
            for suffix, field, unit in ITEM_SENSOR_FIELDS[kind]:
                unique_id = _item_sensor_unique_id(
                    entry.entry_id, kind, item_id, suffix
                )
                if unique_id in known_item_ids:
                    continue
                known_item_ids.add(unique_id)
                sensors.append(
                    EbayItemSensor(
                        coordinator, entry, kind, item_id, suffix, field, unit
                    )
                )
        return sensors

    def _retained_inactive_item_sensors(selected_ids: set[str]) -> list[EbayItemSensor]:
        """Re-create inactive registry sensors still within the grace period."""
        if registry is None:
            return []
        now = datetime.now(UTC)
        grace = _grace_period()
        sensors: list[EbayItemSensor] = []
        for unique_id, inactive_since in list(
            coordinator.inactive_item_sensors.items()
        ):
            if unique_id in selected_ids or unique_id in known_item_ids:
                continue
            if now - inactive_since >= grace:
                continue
            if registry.async_get_entity_id("sensor", DOMAIN, unique_id) is None:
                continue
            parsed = _parse_item_sensor_unique_id(entry.entry_id, unique_id)
            if parsed is None:
                continue
            kind, item_id, suffix, field, unit = parsed
            known_item_ids.add(unique_id)
            sensors.append(
                EbayItemSensor(coordinator, entry, kind, item_id, suffix, field, unit)
            )
        return sensors

    selected = coordinator.refresh_selected_item_keys()
    selected_ids = _item_sensor_unique_ids(entry.entry_id, selected)
    initial_removed = await _async_remove_stale_item_sensors(selected_ids)
    entities: list[SensorEntity] = [
        EbaySummarySensor(coordinator, entry, description)
        for description in summary_sensors_for_options(coordinator.options)
    ]
    entities.extend(
        EbayDiagnosticSensor(coordinator, entry, description)
        for description in DIAGNOSTIC_SENSORS
    )
    initial_item_sensors = _new_item_sensors(selected)
    retained_item_sensors = _retained_inactive_item_sensors(selected_ids)
    entities.extend(initial_item_sensors)
    entities.extend(retained_item_sensors)
    _LOGGER.debug(
        "Reconciled eBay item sensors entry_id=%s selected_count=%s added_count=%s "
        "retained_count=%s removed_count=%s known_count=%s inactive_count=%s",
        entry.entry_id,
        len(selected),
        len(initial_item_sensors),
        len(retained_item_sensors),
        initial_removed,
        len(known_item_ids),
        len(coordinator.inactive_item_sensors),
    )
    async_add_entities(entities)

    async def _async_reconcile_item_sensors(*, force: bool = False) -> int:
        selected = coordinator.refresh_selected_item_keys()
        selected_ids = _item_sensor_unique_ids(entry.entry_id, selected)
        removed_count = await _async_remove_stale_item_sensors(
            selected_ids, force=force
        )
        new_sensors = _new_item_sensors(selected)
        retained_sensors = (
            [] if force else _retained_inactive_item_sensors(selected_ids)
        )
        _LOGGER.debug(
            "Reconciled eBay item sensors entry_id=%s selected_count=%s added_count=%s "
            "retained_count=%s removed_count=%s known_count=%s inactive_count=%s force=%s",
            entry.entry_id,
            len(selected),
            len(new_sensors),
            len(retained_sensors),
            removed_count,
            len(known_item_ids),
            len(coordinator.inactive_item_sensors),
            force,
        )
        to_add = new_sensors + retained_sensors
        if to_add:
            async_add_entities(to_add)
        return removed_count

    @callback
    def _handle_coordinator_update() -> None:
        hass.async_create_task(_async_reconcile_item_sensors())

    coordinator.register_item_entity_cleanup(
        lambda *, force=False: _async_reconcile_item_sensors(force=force)
    )
    entry.async_on_unload(coordinator.async_add_listener(_handle_coordinator_update))
    entry.async_on_unload(lambda: coordinator.register_item_entity_cleanup(None))


def _current_entity_platform() -> entity_platform.EntityPlatform | None:
    """Return the current entity platform when running inside HA setup."""
    try:
        return entity_platform.async_get_current_platform()
    except RuntimeError:
        return None


def _entity_registry(hass: HomeAssistant) -> er.EntityRegistry | None:
    """Return the entity registry when a real Home Assistant object is available."""
    try:
        return er.async_get(hass)
    except AttributeError, TypeError:
        return None


_SUMMARY_SENSOR_KEYS = {description.key for description in SUMMARY_SENSORS}
_DIAGNOSTIC_SENSOR_KEYS = {description.key for description in DIAGNOSTIC_SENSORS}
_FIXED_SENSOR_KEYS = _SUMMARY_SENSOR_KEYS | _DIAGNOSTIC_SENSOR_KEYS


def _item_sensor_unique_ids(entry_id: str, selected: set[SelectedItemKey]) -> set[str]:
    """Return unique IDs for the current capped selection without building entities."""
    unique_ids: set[str] = set()
    for kind, item_id in selected:
        for suffix, _, _ in ITEM_SENSOR_FIELDS[kind]:
            unique_ids.add(_item_sensor_unique_id(entry_id, kind, item_id, suffix))
    return unique_ids


def _registered_item_sensor_unique_ids(
    registry: er.EntityRegistry, entry_id: str
) -> set[str]:
    """Return per-item sensor unique IDs already registered for this entry."""
    return {
        registry_entry.unique_id
        for registry_entry in er.async_entries_for_config_entry(registry, entry_id)
        if registry_entry.domain == "sensor"
        and registry_entry.platform == DOMAIN
        and _is_item_sensor_unique_id(entry_id, registry_entry.unique_id)
    }


def _is_item_sensor_unique_id(entry_id: str, unique_id: str) -> bool:
    """Return whether a unique ID belongs to a generated per-item sensor."""
    return _parse_item_sensor_unique_id(entry_id, unique_id) is not None


def _parse_item_sensor_unique_id(
    entry_id: str, unique_id: str
) -> tuple[str, str, str, str, str | None] | None:
    """Parse kind/item_id/suffix/field/unit from a per-item sensor unique ID."""
    if unique_id.removeprefix(f"{entry_id}_") in _FIXED_SENSOR_KEYS:
        return None
    for kind, fields in ITEM_SENSOR_FIELDS.items():
        prefix = f"{entry_id}_{kind}_"
        if not unique_id.startswith(prefix):
            continue
        remainder = unique_id[len(prefix) :]
        for suffix, field, unit in fields:
            ending = f"_{suffix}"
            if remainder.endswith(ending):
                item_id = remainder[: -len(ending)]
                if item_id:
                    return (kind, item_id, suffix, field, unit)
        return None
    return None


class EbaySummarySensor(CoordinatorEntity[EbayDataUpdateCoordinator], SensorEntity):
    """Stable eBay summary sensor."""

    entity_description: EbaySummarySensorDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EbayDataUpdateCoordinator,
        entry: ConfigEntry,
        description: EbaySummarySensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = _entry_device_info(entry.entry_id)

    def _unlisted_enum_value(self) -> str | None:
        """Return an enum raw value that is outside the published options."""
        description = self.entity_description
        if description.device_class != SensorDeviceClass.ENUM:
            return None
        raw = self.coordinator.data["summary"].get(description.value_key)
        if raw is None:
            return None
        text = str(raw)
        options = description.options or []
        if options and text not in options:
            return text
        return None

    @property
    def native_value(self) -> StateType | datetime:
        """Return the summary value."""
        description = self.entity_description
        value = self.coordinator.data["summary"].get(description.value_key)
        if description.device_class == SensorDeviceClass.TIMESTAMP and isinstance(
            value, str
        ):
            return _coerce_optional_datetime(value)
        if description.device_class == SensorDeviceClass.ENUM and value is not None:
            return (
                ENUM_UNKNOWN if self._unlisted_enum_value() is not None else str(value)
            )
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return attributes relevant to this sensor."""
        summary = self.coordinator.data["summary"]
        key = self.entity_description.key
        if key == "refresh_context":
            return {
                "items_ending_soon": summary.get("items_ending_soon"),
                "items_with_offers": summary.get("items_with_offers"),
                "items_with_bids": summary.get("items_with_bids"),
                "items_with_questions": summary.get("items_with_questions"),
                "highest_watcher_count_item": summary.get("highest_watcher_count_item"),
                "highest_view_count_item": summary.get("highest_view_count_item"),
                "last_update": summary.get("last_update"),
                "last_successful_update": summary.get("last_successful_update"),
                "partial_failures": summary.get("partial_failures"),
                "truncated_collections": summary.get("truncated_collections"),
                "api_warnings": summary.get("api_warnings"),
            }
        attrs: dict[str, Any] = {"last_update": summary.get("last_update")}
        collection = _SUMMARY_ITEM_COLLECTIONS.get(key)
        if collection is not None:
            items = (self.coordinator.data or {}).get(collection) or {}
            attrs["items"] = _format_summary_items(items, collection)
        if key in _SOLD_UNSOLD_COUNT_KEYS:
            attrs["window_days"] = summary.get(
                "sold_unsold_window_days", SOLD_UNSOLD_DURATION_DAYS
            )
        if key in _LISTING_AMOUNT_KEYS:
            _assign_currency(attrs, summary, "listing_amount_currency")
        if key in _FUNDS_CURRENCY_KEYS:
            _assign_currency(attrs, summary, "funds_currency")
        unlisted = self._unlisted_enum_value()
        if unlisted is not None:
            attrs["raw_value"] = unlisted
        return attrs


class EbayDiagnosticSensor(CoordinatorEntity[EbayDataUpdateCoordinator], SensorEntity):
    """Disabled-by-default diagnostic health sensor."""

    entity_description: EbayDiagnosticSensorDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EbayDataUpdateCoordinator,
        entry: ConfigEntry,
        description: EbayDiagnosticSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = _entry_device_info(entry.entry_id)

    async def async_added_to_hass(self) -> None:
        """Subscribe to coordinator updates and optional timer-count changes."""
        await super().async_added_to_hass()
        if self.entity_description.key != "scheduled_ending_soon_timer_count":
            return

        @callback
        def _timer_updated() -> None:
            self.async_write_ha_state()

        self.async_on_remove(self.coordinator.async_add_timer_listener(_timer_updated))

    @property
    def available(self) -> bool:
        """Keep health telemetry visible after a failed refresh."""
        return (
            self.coordinator.last_attempt_at is not None
            or self.coordinator.data is not None
        )

    @property
    def native_value(self) -> StateType | datetime:
        """Return the diagnostic value."""
        return self.entity_description.value_fn(self.coordinator)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return safe diagnostic attributes."""
        if self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(self.coordinator)


class EbayItemSensor(CoordinatorEntity[EbayDataUpdateCoordinator], SensorEntity):
    """Optional capped per-item sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EbayDataUpdateCoordinator,
        entry: ConfigEntry,
        kind: str,
        item_id: str,
        suffix: str,
        field: str,
        unit: str | None,
    ) -> None:
        super().__init__(coordinator)
        self.kind = kind
        self.item_id = item_id
        self.suffix = suffix
        self.field = field
        self._static_unit = unit
        self._attr_unique_id = _item_sensor_unique_id(
            entry.entry_id, kind, item_id, suffix
        )
        # Disable per-item sensors by default to prevent entity registry bloat.
        # User-pinned items remain enabled by default (except redundant seconds_left).
        pinned = getattr(coordinator, "pinned_item_ids", None)
        is_pinned = (
            item_id in pinned
            if isinstance(pinned, (set, list, tuple, frozenset))
            else False
        )
        self._attr_entity_registry_enabled_default = (
            is_pinned and suffix != "seconds_left"
        )
        self._attr_device_info = _entry_device_info(entry.entry_id)

    @property
    def _item(self) -> dict[str, Any] | None:
        if not self._is_selected:
            return None
        return self.coordinator.data.get(self.kind, {}).get(self.item_id)

    @property
    def _is_selected(self) -> bool:
        return (self.kind, self.item_id) in self.coordinator.selected_item_keys

    @property
    def _is_monetary(self) -> bool:
        return self.field in _MONETARY_ITEM_FIELDS

    @property
    def name(self) -> str:
        """Return listing title plus field label for the entity name."""
        item = self._item
        title = item.get("title") if item else None
        if not title:
            title = f"Item {self.item_id}"
        label = self.suffix.replace("_", " ").title()
        return f"{title} {label}"

    @property
    def device_class(self) -> SensorDeviceClass | None:
        """Return TIMESTAMP or MONETARY when the field warrants it."""
        if self.field == "end_time":
            return SensorDeviceClass.TIMESTAMP
        if self._is_monetary:
            return SensorDeviceClass.MONETARY
        return None

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return currency for monetary sensors when available."""
        if self._is_monetary:
            item = self._item
            if item is None:
                return None
            currency = item.get("currency")
            return str(currency) if currency else None
        return self._static_unit

    @property
    def available(self) -> bool:
        """Return whether item is currently inside the capped selection."""
        return super().available and self._item is not None

    @property
    def native_value(self) -> Any:
        """Return the item field value."""
        item = self._item
        if item is None:
            return None
        value = item.get(self.field)
        if self.field == "end_time":
            return _coerce_optional_datetime(value)
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return item context attributes."""
        item = self._item
        if item is None:
            return {"item_id": self.item_id}
        end_time = item.get("end_time")
        return {
            "title": item.get("title"),
            "item_id": item.get("item_id") or self.item_id,
            "url": item.get("url"),
            "image": item.get("image"),
            "currency": item.get("currency"),
            "end_time": end_time.isoformat()
            if hasattr(end_time, "isoformat")
            else end_time,
            "time_left": item.get("time_left"),
        }
