"""Update entity: incoming remote changes, installed only when the user asks."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .engine import render_release_notes
from .errors import ConflictsOpen, GitSyncError, Paused, SecretsFound

if TYPE_CHECKING:
    from .coordinator import GitSyncConfigEntry, GitSyncCoordinator

SHORT_SHA = 7
RESTART = "Restart Home Assistant"

# (pattern, hint) in the order the hints are shown; the first match wins.
_HINT_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"automations\.yaml"), "automation.reload"),
    (re.compile(r"scripts\.yaml"), "script.reload"),
    (re.compile(r"scenes\.yaml"), "scene.reload"),
    (re.compile(r"configuration\.yaml|packages/.+"), RESTART),
    (re.compile(r"themes/.+"), "frontend.reload_themes"),
    (
        re.compile(r"blueprints/.+"),
        "Reload automations/scripts using the blueprint",
    ),
    (re.compile(r"esphome/[^/]+"), "Recompile/upload in ESPHome"),
    (re.compile(r".+\.yaml"), "Reload the affected integration or restart"),
)
# The display order of the hints.
_HINT_ORDER = (
    "automation.reload",
    "script.reload",
    "scene.reload",
    RESTART,
    "Reload the affected integration or restart",
    "frontend.reload_themes",
    "Reload automations/scripts using the blueprint",
    "Recompile/upload in ESPHome",
)


def reload_hints(files: Sequence[str]) -> list[str]:
    """What the user should reload or restart to apply the changed `files`.

    Hints are deduplicated and always come in the same order. Git Sync never
    acts on them itself.
    """
    found: set[str] = set()
    for path in files:
        for pattern, hint in _HINT_RULES:
            if pattern.fullmatch(path):
                found.add(hint)
                break
    return [hint for hint in _HINT_ORDER if hint in found]


def device_info(coordinator: GitSyncCoordinator) -> DeviceInfo:
    """The entry's service device, shared by all Git Sync entities."""
    return DeviceInfo(
        identifiers={(DOMAIN, coordinator.config_entry.entry_id)},
        name=f"Git Sync {coordinator.repo_slug}",
        entry_type=DeviceEntryType.SERVICE,
    )


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GitSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the update entity for this entry."""
    async_add_entities([GitSyncUpdate(entry.runtime_data)])


class GitSyncUpdate(CoordinatorEntity["GitSyncCoordinator"], UpdateEntity):
    """The remote branch tip as an update to the installed commit."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL | UpdateEntityFeature.RELEASE_NOTES
    )

    def __init__(self, coordinator: GitSyncCoordinator) -> None:
        """Create the entity on the entry's service device."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_update"
        self._attr_device_info = device_info(coordinator)

    @property
    def installed_version(self) -> str | None:
        """The short sha of HEAD; None while HEAD is unknown."""
        head = self.coordinator.data.head
        return None if head is None else head[:SHORT_SHA]

    @property
    def latest_version(self) -> str | None:
        """The short remote tip when there is something to install."""
        incoming = self.coordinator.data.incoming
        if incoming is None:
            return self.installed_version
        return incoming.latest.decode()[:SHORT_SHA]

    @property
    def release_summary(self) -> str | None:
        """A count of incoming commits and files."""
        incoming = self.coordinator.data.incoming
        if incoming is None:
            return None
        summary = (
            f"{_plural(len(incoming.commits), 'commit')}, "
            f"{_plural(len(incoming.files), 'file')}"
        )
        return summary[:255]

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        """Shas have no order: a different remote tip is always an update."""
        return True

    async def async_release_notes(self) -> str | None:
        """The incoming commits and files as Markdown."""
        incoming = self.coordinator.data.incoming
        return None if incoming is None else render_release_notes(incoming)

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Install the remote tip; never reloads or restarts anything."""
        try:
            await self.coordinator.async_install()
        except Paused as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="paused"
            ) from err
        except ConflictsOpen as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="conflict_open"
            ) from err
        except SecretsFound as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="secret_blocked"
            ) from err
        except TimeoutError as err:
            # The install keeps running in the executor and is reported
            # (notification and event) when it finishes.
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="install_still_running"
            ) from err
        except GitSyncError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="install_failed",
                translation_placeholders={"error": str(err) or type(err).__name__},
            ) from err
