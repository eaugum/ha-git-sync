"""Repair flows for Git Sync issues."""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast

import voluptuous as vol
from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow
from homeassistant.components.repairs.models import RepairsFlowResult
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import DOMAIN
from .coordinator import GitSyncCoordinator
from .engine import REMOTE_REF_PREFIX, SyncEngine
from .errors import GitSyncError, RemoteChanged
from .merge import Choice, Conflict, conflict_diff

CHOICE = "choice"
_CHOICE_SCHEMA = vol.Schema(
    {
        vol.Required(CHOICE): SelectSelector(
            SelectSelectorConfig(
                options=["ours", "theirs"],
                translation_key=CHOICE,
                mode=SelectSelectorMode.LIST,
            )
        )
    }
)


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Create the fix flow for a Git Sync issue."""
    if issue_id.startswith("conflict_") and data is not None:
        return ConflictRepairFlow(str(data["entry_id"]))
    return ConfirmRepairFlow()


@dataclass(frozen=True)
class _ConflictState:
    """The conflicts as shown to the user, with the remote tip they came from."""

    conflicts: tuple[Conflict, ...]
    diffs: tuple[str, ...]
    remote_tip: bytes | None
    ha_commit: str
    remote_commit: str


def _summary(engine: SyncEngine, sha: bytes | None) -> str:
    """Short sha and subject of a commit."""
    if sha is None:
        return ""
    message = engine.repo.dulwich_repo[sha].message
    subject = message.decode(errors="replace").strip().split("\n", 1)[0]
    return f"{sha.decode()[:7]} {subject}"


def _load(engine: SyncEngine) -> _ConflictState:
    """Read the open conflicts and their diffs (executor)."""
    repo = engine.repo
    tip = repo.get_ref(REMOTE_REF_PREFIX + engine.cfg.remote.branch.encode())
    conflicts = engine.conflicts()
    return _ConflictState(
        conflicts=conflicts,
        diffs=tuple(f"```diff\n{conflict_diff(repo, c)}\n```" for c in conflicts),
        remote_tip=tip,
        ha_commit=_summary(engine, repo.head()) if conflicts else "",
        remote_commit=_summary(engine, tip) if conflicts else "",
    )


class ConflictRepairFlow(RepairsFlow):
    """Resolve a conflict file by file, then push the merge."""

    def __init__(self, entry_id: str) -> None:
        """Remember which entry's conflict this flow resolves."""
        self._entry_id = entry_id
        self._state: _ConflictState | None = None
        self._choices: dict[str, Choice] = {}

    def _coordinator(self) -> GitSyncCoordinator | None:
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None or entry.state is not ConfigEntryState.LOADED:
            return None
        return entry.runtime_data

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """List the conflicting files; on submit, go through them one by one."""
        # The flow manager passes {"issue_id": ...} on the first call, so the
        # form counts as submitted only once its conflicts have been loaded.
        if user_input is not None and self._state is not None:
            self._choices = {}
            return await self.async_step_file()
        return await self._async_overview()

    async def _async_overview(
        self, error: str | None = None, detail: str = ""
    ) -> RepairsFlowResult:
        """(Re)load the conflicts and show them, or end if they are gone."""
        self._state = None
        coordinator = self._coordinator()
        if coordinator is None:
            return self.async_abort(reason="not_loaded")
        state = await self.hass.async_add_executor_job(_load, coordinator.engine)
        if not state.conflicts:
            ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
            return self.async_abort(reason="no_conflicts")
        self._state = state
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({}),
            errors={"base": error} if error else None,
            description_placeholders={
                "paths": "\n".join(f"- `{c.path}`" for c in state.conflicts),
                "ha_commit": state.ha_commit,
                "remote_commit": state.remote_commit,
                "error": detail,
            },
        )

    async def async_step_file(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Choose a side for one file; after the last one, resolve and push."""
        state = self._state
        assert state is not None
        if user_input is not None:
            index = len(self._choices)
            self._choices[state.conflicts[index].path] = cast(
                Choice, user_input[CHOICE]
            )
        index = len(self._choices)
        if index < len(state.conflicts):
            return self.async_show_form(
                step_id="file",
                data_schema=_CHOICE_SCHEMA,
                description_placeholders={
                    "path": state.conflicts[index].path,
                    "index": str(index + 1),
                    "total": str(len(state.conflicts)),
                    "ha_commit": state.ha_commit,
                    "remote_commit": state.remote_commit,
                    "diff": state.diffs[index],
                },
            )

        coordinator = self._coordinator()
        if coordinator is None:
            return self.async_abort(reason="not_loaded")
        try:
            await coordinator.async_resolve(self._choices, state.remote_tip)
        except RemoteChanged:
            return await self._async_overview("remote_changed")
        except (GitSyncError, ValueError, TimeoutError) as err:
            return await self._async_overview(
                "resolve_failed", str(err) or type(err).__name__
            )
        return self.async_create_entry(data={})
