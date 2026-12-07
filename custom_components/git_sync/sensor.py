"""Sensors: timestamps, status, counts with file lists, and commit summaries."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import MAX_LENGTH_STATE_STATE, EntityCategory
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

    value_fn: Callable[[GitSyncData], datetime | str | int | None]
    attr_fn: Callable[[GitSyncData], dict[str, Any]] | None = None


MAX_FILES = 50


def _files(paths: Iterable[str]) -> dict[str, Any]:
    """The `files` attribute: at most MAX_FILES paths."""
    return {"files": list(paths)[:MAX_FILES]}


def _cap(text: str | None) -> str | None:
    """`text` cut to the longest state Home Assistant accepts."""
    if text is not None and len(text) > MAX_LENGTH_STATE_STATE:
        return text[: MAX_LENGTH_STATE_STATE - 1] + "\u2026"
    return text


def _count(
    key: str,
    value_fn: Callable[[GitSyncData], int],
    attr_fn: Callable[[GitSyncData], dict[str, Any]] | None = None,
) -> GitSyncSensorDescription:
    return GitSyncSensorDescription(
        key=key,
        translation_key=key,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=value_fn,
        attr_fn=attr_fn,
    )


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
    _count(
        "incoming_commits",
        lambda data: len(data.incoming.commits) if data.incoming else 0,
        lambda data: _files(
            change.path for change in (data.incoming.files if data.incoming else ())
        ),
    ),
    _count(
        "pending_changes",
        lambda data: len(data.pending),
        lambda data: _files(data.pending),
    ),
    _count(
        "conflicts",
        lambda data: len(data.conflicts),
        lambda data: _files(conflict.path for conflict in data.conflicts),
    ),
    _count(
        "secret_findings",
        lambda data: len(data.findings),
        lambda data: _files(dict.fromkeys(f.path for f in data.findings)),
    ),
    GitSyncSensorDescription(
        key="next_push",
        translation_key="next_push",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda data: data.next_push,
    ),
    GitSyncSensorDescription(
        key="last_error",
        translation_key="last_error",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _cap(data.error),
        attr_fn=lambda data: {"message": data.error},
    ),
    GitSyncSensorDescription(
        key="local_commit",
        translation_key="local_commit",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _cap(data.local_commit),
    ),
    GitSyncSensorDescription(
        key="remote_commit",
        translation_key="remote_commit",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: _cap(data.remote_commit),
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
    def native_value(self) -> datetime | str | int | None:
        """The current value."""
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """The file list of a count sensor, if it has one."""
        if (attr_fn := self.entity_description.attr_fn) is None:
            return None
        return attr_fn(self.coordinator.data)
