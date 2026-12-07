"""Diagnostics: the entry's settings and state, with credentials redacted."""

from __future__ import annotations

from typing import Any

import dulwich
from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import backups
from .const import CONF_AUTHOR_EMAIL, CONF_AUTHOR_NAME, CONF_TOKEN, CONF_USERNAME
from .coordinator import GitSyncConfigEntry, GitSyncData
from .errors import GitSyncError

TO_REDACT = {CONF_TOKEN, CONF_USERNAME, CONF_AUTHOR_NAME, CONF_AUTHOR_EMAIL}


def _data(data: GitSyncData, paused: bool) -> dict[str, Any]:
    """The coordinator state; findings by path and line only, never values."""
    incoming = data.incoming
    return {
        "status": data.status.value,
        "paused": paused,
        "head": data.head,
        "remote_tip": data.remote_tip,
        "incoming": None
        if incoming is None
        else {
            "latest": incoming.latest.decode(),
            "commits": len(incoming.commits),
            "files": [change.path for change in incoming.files],
            "not_applied": list(incoming.not_applied),
        },
        "incoming_commits": 0 if incoming is None else len(incoming.commits),
        "pending": len(data.pending),
        "conflicts": [conflict.path for conflict in data.conflicts],
        "findings": [
            {"path": finding.path, "line": finding.line} for finding in data.findings
        ],
        "last_push": None if data.last_push is None else data.last_push.isoformat(),
        "last_fetch": None if data.last_fetch is None else data.last_fetch.isoformat(),
        "error": data.error,
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: GitSyncConfigEntry
) -> dict[str, Any]:
    """Return the diagnostics for a config entry."""
    coordinator = entry.runtime_data
    engine = coordinator.engine
    backups_error: str | None = None
    try:
        names = await hass.async_add_executor_job(backups.list_names, engine.root)
    except (GitSyncError, OSError) as err:
        names, backups_error = [], str(err) or type(err).__name__
    return {
        "entry": {
            "data": async_redact_data(entry.data, TO_REDACT),
            "options": async_redact_data(entry.options, TO_REDACT),
        },
        "branch": engine.cfg.remote.branch,
        "dulwich_version": ".".join(map(str, dulwich.__version__)),
        "backups": names,
        "backups_error": backups_error,
        "data": _data(coordinator.data, coordinator.paused),
    }
