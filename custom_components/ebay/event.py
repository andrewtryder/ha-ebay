"""Event entities for eBay automation triggers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.event import EventEntity, EventEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    BIDDING_EVENT_TYPES,
    CONF_BUYING_ENABLED,
    DOMAIN,
    SELLER_OPS_EVENT_TYPES,
    SELLING_EVENT_TYPES,
    WATCHING_EVENT_TYPES,
)
from .coordinator import EbayDataUpdateCoordinator

# Updates are driven by the shared DataUpdateCoordinator.
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class EbayEventEntityDescription(EventEntityDescription):
    """Describe an eBay event entity."""

    kind: str
    requires_buying: bool = False


EVENTS = [
    EbayEventEntityDescription(
        key="selling_activity",
        translation_key="selling_activity",
        kind="selling",
        event_types=SELLING_EVENT_TYPES,
    ),
    EbayEventEntityDescription(
        key="watching_activity",
        translation_key="watching_activity",
        kind="watching",
        event_types=WATCHING_EVENT_TYPES,
        requires_buying=True,
    ),
    EbayEventEntityDescription(
        key="bidding_activity",
        translation_key="bidding_activity",
        kind="bidding",
        event_types=BIDDING_EVENT_TYPES,
        requires_buying=True,
    ),
    EbayEventEntityDescription(
        key="seller_ops_activity",
        translation_key="seller_ops_activity",
        kind="seller_ops",
        event_types=SELLER_OPS_EVENT_TYPES,
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up eBay event entities."""
    coordinator: EbayDataUpdateCoordinator = entry.runtime_data
    async_add_entities(
        EbayActivityEvent(coordinator, entry, description) for description in EVENTS
    )


class EbayActivityEvent(CoordinatorEntity[EbayDataUpdateCoordinator], EventEntity):
    """Fixed eBay activity event entity."""

    entity_description: EbayEventEntityDescription
    _attr_has_entity_name = True
    _unrecorded_attributes = frozenset({"recent_events"})

    def __init__(
        self,
        coordinator: EbayDataUpdateCoordinator,
        entry: ConfigEntry,
        description: EbayEventEntityDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "eBay",
        }
        self._unsubscribe_event_callback: CALLBACK_TYPE | None = None

    @property
    def available(self) -> bool:
        """Return False when the related buying section is disabled."""
        if not super().available:
            return False
        if self.entity_description.requires_buying and not self.coordinator.options.get(
            CONF_BUYING_ENABLED, True
        ):
            return False
        return True

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return bounded recent activity for this kind only."""
        return {
            "recent_events": self.coordinator.recent_events(
                self.entity_description.kind
            )
        }

    async def async_added_to_hass(self) -> None:
        """Register coordinator event callback once HA has added the entity."""
        await super().async_added_to_hass()
        self._unsubscribe_event_callback = self.coordinator.register_event_callback(
            self.entity_description.kind, self._handle_event
        )

    async def async_will_remove_from_hass(self) -> None:
        """Deregister coordinator event callback."""
        await super().async_will_remove_from_hass()
        if self._unsubscribe_event_callback is not None:
            self._unsubscribe_event_callback()
            self._unsubscribe_event_callback = None

    def _handle_event(self, event_type: str, event_data: dict[str, Any]) -> None:
        """Publish an event on this entity."""
        if event_type not in self.event_types:
            return
        self._trigger_event(event_type, event_data)
        self.async_write_ha_state()
