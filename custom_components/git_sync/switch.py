"""Switch: pause syncing."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .update import device_info

if TYPE_CHECKING:
    from .coordinator import GitSyncConfigEntry, GitSyncCoordinator

PAUSED = "paused"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GitSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the pause switch for this entry."""
    async_add_entities([GitSyncPauseSwitch(entry.runtime_data)])


class GitSyncPauseSwitch(CoordinatorEntity["GitSyncCoordinator"], SwitchEntity):
    """On while Git Sync is paused: no git write and no network call."""

    _attr_has_entity_name = True
    _attr_translation_key = PAUSED
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: GitSyncCoordinator) -> None:
        """Create the switch on the entry's service device."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{PAUSED}"
        self._attr_device_info = device_info(coordinator)

    @property
    def is_on(self) -> bool:
        """True while syncing is paused."""
        return self.coordinator.paused

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Pause syncing."""
        await self.coordinator.async_set_paused(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Resume syncing; this syncs at once."""
        await self.coordinator.async_set_paused(False)
