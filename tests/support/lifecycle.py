"""Shared config-entry setup patches for tracker lifecycle tests."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from custom_components.ebay.const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_ENVIRONMENT,
    CONF_OAUTH_SCOPES,
    CONF_REFRESH_TOKEN,
    CONF_RUNAME,
    CONF_SITE_ID,
)

_CORE_SCOPE = "https://api.ebay.com/oauth/api_scope"


def lifecycle_hass(*, forward_platforms: bool = False) -> Mock:
    """Return a hass mock with an empty data bucket."""
    hass = Mock()
    hass.data = {}
    if forward_platforms:
        hass.config_entries.async_forward_entry_setups = AsyncMock(return_value=True)
        hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    return hass


def lifecycle_entry(
    entry_id: str,
    client_id: str,
    *,
    listeners: bool = False,
) -> Mock:
    """Return a config entry with the credentials used by lifecycle tests."""
    entry = Mock()
    entry.entry_id = entry_id
    entry.data = {
        CONF_CLIENT_ID: client_id,
        CONF_CLIENT_SECRET: "secret",
        CONF_ENVIRONMENT: "production",
        CONF_RUNAME: "runame",
        CONF_REFRESH_TOKEN: "refresh",
        CONF_SITE_ID: "0",
        CONF_OAUTH_SCOPES: _CORE_SCOPE,
    }
    entry.options = {}
    if listeners:
        entry.add_update_listener = Mock()
        entry.async_on_unload = Mock()
    return entry


@contextmanager
def patched_entry_loads(*, first_refresh_side_effect: Any = None) -> Iterator[None]:
    """Patch storage loads and the coordinator's first refresh."""
    refresh_kwargs: dict[str, Any]
    if first_refresh_side_effect is not None:
        refresh_kwargs = {"side_effect": first_refresh_side_effect}
    else:
        refresh_kwargs = {"new_callable": AsyncMock}
    with (
        patch("homeassistant.helpers.aiohttp_client.async_get_clientsession"),
        patch(
            "custom_components.ebay.storage.async_load_repair_streaks",
            new=AsyncMock(return_value={}),
        ),
        patch(
            "custom_components.ebay.storage.async_load_ending_soon_fired",
            new=AsyncMock(return_value=set()),
        ),
        patch(
            "custom_components.ebay.storage.async_load_inactive_item_sensors",
            new=AsyncMock(return_value={}),
        ),
        patch(
            "custom_components.ebay.coordinator.EbayDataUpdateCoordinator.async_config_entry_first_refresh",
            **refresh_kwargs,
        ),
    ):
        yield


@contextmanager
def patched_entry_saves() -> Iterator[None]:
    """Patch storage saves performed while unloading an entry."""
    with (
        patch(
            "custom_components.ebay.storage.async_save_repair_streaks",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.ebay.storage.async_save_ending_soon_fired",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.ebay.storage.async_save_inactive_item_sensors",
            new=AsyncMock(),
        ),
    ):
        yield
