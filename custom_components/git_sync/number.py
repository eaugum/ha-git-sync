"""Numbers: push delay and fetch interval."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_DEBOUNCE, CONF_FETCH_INTERVAL
from .update import device_info

if TYPE_CHECKING:
    from .coordinator import GitSyncConfigEntry, GitSyncCoordinator


@dataclass(frozen=True, kw_only=True)
class GitSyncNumberDescription(NumberEntityDescription):
    """A number backed by an option, applied live through the coordinator."""

    option_key: str
    value_fn: Callable[[GitSyncCoordinator], int]
    apply_fn: Callable[[GitSyncCoordinator, int], Awaitable[None]]


NUMBERS: tuple[GitSyncNumberDescription, ...] = (
    GitSyncNumberDescription(
        key="debounce",
        translation_key="debounce",
        option_key=CONF_DEBOUNCE,
        native_min_value=10,
        native_max_value=3600,
        native_step=10,
        value_fn=lambda c: c.debounce,
        apply_fn=lambda c, v: c.async_set_debounce(v),
    ),
    GitSyncNumberDescription(
        key="fetch_interval",
        translation_key="fetch_interval",
        option_key=CONF_FETCH_INTERVAL,
        native_min_value=60,
        native_max_value=86400,
        native_step=60,
        value_fn=lambda c: c.fetch_interval,
        apply_fn=lambda c, v: c.async_set_fetch_interval(v),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GitSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the number entities for this entry."""
    async_add_entities(
        GitSyncNumber(entry.runtime_data, description) for description in NUMBERS
    )


class GitSyncNumber(CoordinatorEntity["GitSyncCoordinator"], NumberEntity):
    """A timing option, editable at runtime without reloading the entry."""

    entity_description: GitSyncNumberDescription
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_device_class = NumberDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_mode = NumberMode.BOX

    def __init__(
        self, coordinator: GitSyncCoordinator, description: GitSyncNumberDescription
    ) -> None:
        """Create the number on the entry's service device."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{description.key}"
        self._attr_device_info = device_info(coordinator)

    @property
    def native_value(self) -> float:
        """The value currently in effect."""
        return self.entity_description.value_fn(self.coordinator)

    async def async_set_native_value(self, value: float) -> None:
        """Persist the value and apply it at once (no reload: no update listener)."""
        seconds = int(value)
        entry = self.coordinator.config_entry
        self.hass.config_entries.async_update_entry(
            entry,
            options={**entry.options, self.entity_description.option_key: seconds},
        )
        await self.entity_description.apply_fn(self.coordinator, seconds)
        self.async_write_ha_state()
