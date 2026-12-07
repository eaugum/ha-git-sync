"""Binary sensor: on when Git Sync needs attention."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import Status
from .update import device_info

if TYPE_CHECKING:
    from .coordinator import GitSyncConfigEntry, GitSyncCoordinator

PROBLEM = "problem"
_PROBLEM_STATUSES = frozenset({Status.CONFLICT, Status.BLOCKED_SECRET, Status.ERROR})


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GitSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the Problem binary sensor for this entry."""
    async_add_entities([GitSyncProblemSensor(entry.runtime_data)])


class GitSyncProblemSensor(CoordinatorEntity["GitSyncCoordinator"], BinarySensorEntity):
    """On for a conflict, a blocked secret or an error; paused is no problem."""

    _attr_has_entity_name = True
    _attr_translation_key = PROBLEM
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: GitSyncCoordinator) -> None:
        """Create the sensor on the entry's service device."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{PROBLEM}"
        self._attr_device_info = device_info(coordinator)

    @property
    def is_on(self) -> bool:
        """Whether the status is a conflict, a blocked secret or an error."""
        return self.coordinator.data.status in _PROBLEM_STATUSES
