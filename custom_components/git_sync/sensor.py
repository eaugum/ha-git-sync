"""Sensors: last push, last fetch and the sync status."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import Status
from .update import device_info

if TYPE_CHECKING:
    from .coordinator import GitSyncConfigEntry, GitSyncCoordinator, GitSyncData


@dataclass(frozen=True, kw_only=True)
class GitSyncSensorDescription(SensorEntityDescription):
    """A sensor and how to read its value from the coordinator data."""

    value_fn: Callable[[GitSyncData], datetime | str | None]


SENSORS: tuple[GitSyncSensorDescription, ...] = (
    GitSyncSensorDescription(
        key="last_push",
        translation_key="last_push",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda data: data.last_push,
    ),
    GitSyncSensorDescription(
        key="last_fetch",
        translation_key="last_fetch",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda data: data.last_fetch,
    ),
    GitSyncSensorDescription(
        key="status",
        translation_key="status",
        device_class=SensorDeviceClass.ENUM,
        options=[status.value for status in Status],
        value_fn=lambda data: data.status.value,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GitSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the sensors for this entry."""
    async_add_entities(
        GitSyncSensor(entry.runtime_data, description) for description in SENSORS
    )


class GitSyncSensor(CoordinatorEntity["GitSyncCoordinator"], SensorEntity):
    """One value of the coordinator data, on the entry's service device."""

    _attr_has_entity_name = True
    entity_description: GitSyncSensorDescription

    def __init__(
        self,
        coordinator: GitSyncCoordinator,
        description: GitSyncSensorDescription,
    ) -> None:
        """Create the sensor on the same device as the update entity."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{description.key}"
        self._attr_device_info = device_info(coordinator)

    @property
    def native_value(self) -> datetime | str | None:
        """The current value."""
        return self.entity_description.value_fn(self.coordinator.data)
