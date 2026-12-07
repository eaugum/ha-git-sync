"""Git Sync: sync /config with a git repository in both directions."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .coordinator import (
    GitSyncConfigEntry,
    GitSyncCoordinator,
    allowlist_store,
    state_store,
)
from .services import async_setup_services

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.UPDATE,
]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the services (once, for all entries)."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: GitSyncConfigEntry) -> bool:
    """Set up Git Sync from a config entry; never blocks on the network."""
    coordinator = GitSyncCoordinator(hass, entry)
    await coordinator.async_load_allowlist()
    await coordinator.async_load_state()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: GitSyncConfigEntry) -> bool:
    """Unload a config entry and cancel its timers."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_shutdown()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: GitSyncConfigEntry) -> None:
    """Delete the entry's stored secret allow list and state."""
    await allowlist_store(hass, entry.entry_id).async_remove()
    await state_store(hass, entry.entry_id).async_remove()
