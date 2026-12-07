"""Services: sync_now, fetch and restore_backup."""

from __future__ import annotations

from typing import TYPE_CHECKING

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv

from . import backups
from .const import DOMAIN
from .errors import PAUSED_MESSAGE, GitSyncError, Paused

if TYPE_CHECKING:
    from .coordinator import GitSyncCoordinator

SERVICE_SYNC_NOW = "sync_now"
SERVICE_FETCH = "fetch"
SERVICE_RESTORE_BACKUP = "restore_backup"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_BACKUP = "backup"

_ENTRY_SCHEMA = vol.Schema({vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string})
_RESTORE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_BACKUP): cv.string,
    }
)


def _invalid(key: str, **placeholders: str) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders=placeholders or None,
    )


def _failed(key: str, error: str) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders={"error": error},
    )


def _paused() -> HomeAssistantError:
    return HomeAssistantError(translation_domain=DOMAIN, translation_key="paused")


def _raise_errors(key: str, errors: list[str]) -> None:
    """Raise if any entry failed; a refusal because of the pause wins."""
    if PAUSED_MESSAGE in errors:
        raise _paused()
    if errors:
        raise _failed(key, "; ".join(errors))


def raise_for_result(key: str, result: str | None) -> None:
    """Raise the translated error for a coordinator result; None means success."""
    _raise_errors(key, [] if result is None else [result])


def _coordinators(hass: HomeAssistant, call: ServiceCall) -> list[GitSyncCoordinator]:
    """The entry named in the call, else every loaded entry."""
    entry_id: str | None = call.data.get(ATTR_CONFIG_ENTRY_ID)
    if entry_id is not None:
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN:
            raise _invalid("entry_not_found", entry_id=entry_id)
        if entry.state is not ConfigEntryState.LOADED:
            raise _invalid("entry_not_loaded", entry_id=entry_id)
        return [entry.runtime_data]
    coordinators = [
        entry.runtime_data for entry in hass.config_entries.async_loaded_entries(DOMAIN)
    ]
    if not coordinators:
        raise _invalid("no_loaded_entries")
    return coordinators


async def _async_sync_now(call: ServiceCall) -> None:
    """Run an outgoing sync for each entry; raise if one failed."""
    errors = [
        error
        for coordinator in _coordinators(call.hass, call)
        if (error := await coordinator.async_sync_now()) is not None
    ]
    _raise_errors("sync_failed", errors)


async def _async_fetch(call: ServiceCall) -> None:
    """Fetch for each entry; raise if one failed."""
    errors = [
        error
        for coordinator in _coordinators(call.hass, call)
        if (error := await coordinator.async_fetch()) is not None
    ]
    _raise_errors("fetch_failed", errors)


async def _async_restore_backup(call: ServiceCall) -> None:
    """Restore a backup (the latest by default), then sync it."""
    # Git Sync allows a single config entry.
    coordinator = _coordinators(call.hass, call)[0]
    if coordinator.paused:
        raise _paused()
    try:
        names = await call.hass.async_add_executor_job(
            backups.list_names, coordinator.engine.root
        )
    except (GitSyncError, OSError) as err:
        raise _failed("restore_failed", str(err) or type(err).__name__) from err
    if not names:
        raise _invalid("no_backups")
    name: str = call.data.get(ATTR_BACKUP) or names[0]
    if name not in names:
        raise _invalid("unknown_backup", backup=name)
    try:
        result = await coordinator.async_restore_backup(name)
    except Paused as err:
        raise _paused() from err
    except (GitSyncError, TimeoutError) as err:
        error = coordinator.last_error or str(err) or type(err).__name__
        raise _failed("restore_failed", error) from err
    if result.sync_error is not None:
        raise _failed("restore_sync_failed", result.sync_error)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the integration's services."""
    hass.services.async_register(
        DOMAIN, SERVICE_SYNC_NOW, _async_sync_now, schema=_ENTRY_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_FETCH, _async_fetch, schema=_ENTRY_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_RESTORE_BACKUP, _async_restore_backup, schema=_RESTORE_SCHEMA
    )
