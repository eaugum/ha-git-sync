"""Buttons: sync now and fetch now."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .services import raise_for_result
from .update import device_info

if TYPE_CHECKING:
    from .coordinator import GitSyncConfigEntry, GitSyncCoordinator


@dataclass(frozen=True, kw_only=True)
class GitSyncButtonDescription(ButtonEntityDescription):
    """A button that runs one coordinator operation."""

    press_fn: Callable[[GitSyncCoordinator], Awaitable[str | None]]
    error_key: str


BUTTONS: tuple[GitSyncButtonDescription, ...] = (
    GitSyncButtonDescription(
        key="sync_now",
        translation_key="sync_now",
        press_fn=lambda coordinator: coordinator.async_sync_now(),
        error_key="sync_failed",
    ),
    GitSyncButtonDescription(
        key="fetch_now",
        translation_key="fetch_now",
        press_fn=lambda coordinator: coordinator.async_fetch(),
        error_key="fetch_failed",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GitSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the sync and fetch buttons for this entry."""
    async_add_entities(
        GitSyncButton(entry.runtime_data, description) for description in BUTTONS
    )


class GitSyncButton(CoordinatorEntity["GitSyncCoordinator"], ButtonEntity):
    """Runs a sync or a fetch now; a failure or the pause raises."""

    entity_description: GitSyncButtonDescription
    _attr_has_entity_name = True

    def __init__(
        self, coordinator: GitSyncCoordinator, description: GitSyncButtonDescription
    ) -> None:
        """Create the button on the entry's service device."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{description.key}"
        self._attr_device_info = device_info(coordinator)

    async def async_press(self) -> None:
        """Run the operation; raise the translated error if it did not succeed."""
        result = await self.entity_description.press_fn(self.coordinator)
        raise_for_result(self.entity_description.error_key, result)
