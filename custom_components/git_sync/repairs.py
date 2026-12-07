"""Repair flows for Git Sync issues."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import voluptuous as vol
from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow
from homeassistant.components.repairs.models import RepairsFlowResult
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from . import backups
from .const import DOMAIN
from .coordinator import GitSyncCoordinator
from .engine import REMOTE_REF_PREFIX, SyncEngine
from .errors import PAUSED_MESSAGE, GitSyncError, Paused, RemoteChanged
from .merge import Choice, Conflict, conflict_diff
from .secret_scan import SecretFinding

MAX_FINDINGS_SHOWN = 20
MAX_FILES_SHOWN = 50
FINDINGS = "findings"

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
    if data is not None:
        entry_id = str(data["entry_id"])
        if issue_id.startswith("conflict_"):
            return ConflictRepairFlow(entry_id)
        if issue_id.startswith("secret_"):
            return SecretRepairFlow(entry_id)
        if issue_id.startswith("config_check_failed_"):
            backup = data.get("backup")
            return RestoreRepairFlow(entry_id, None if backup is None else str(backup))
    return ConfirmRepairFlow()


def _loaded_coordinator(
    hass: HomeAssistant, entry_id: str
) -> GitSyncCoordinator | None:
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.state is not ConfigEntryState.LOADED:
        return None
    return entry.runtime_data


def _capped(lines: Sequence[str], limit: int) -> str:
    """`lines` as a Markdown list of at most `limit` items."""
    shown = [f"- {line}" for line in lines[:limit]]
    if len(lines) > limit:
        shown.append(f"- \u2026and {len(lines) - limit} more")
    return "\n".join(shown)


def finding_label(finding: SecretFinding) -> str:
    """One finding as `path:line kind masked`."""
    return f"{finding.path}:{finding.line} {finding.kind} {finding.masked}"


def findings_text(findings: Sequence[SecretFinding]) -> str:
    """The findings as a Markdown list (at most MAX_FINDINGS_SHOWN items)."""
    return _capped([f"`{finding_label(f)}`" for f in findings], MAX_FINDINGS_SHOWN)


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
        return _loaded_coordinator(self.hass, self._entry_id)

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
        if coordinator.paused:
            return self.async_abort(reason="paused")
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
        except Paused:
            return self.async_abort(reason="paused")
        except RemoteChanged:
            return await self._async_overview("remote_changed")
        except (GitSyncError, ValueError, TimeoutError) as err:
            return await self._async_overview(
                "resolve_failed", str(err) or type(err).__name__
            )
        return self.async_create_entry(data={})


class SecretRepairFlow(RepairsFlow):
    """Check again after the user fixed the files, or allow findings."""

    def __init__(self, entry_id: str) -> None:
        """Remember which entry's findings this flow handles."""
        self._entry_id = entry_id
        self._shown: tuple[SecretFinding, ...] = ()

    def _coordinator(self) -> GitSyncCoordinator | None:
        return _loaded_coordinator(self.hass, self._entry_id)

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """List the findings and offer to check again or allow them."""
        coordinator = self._coordinator()
        if coordinator is None:
            return self.async_abort(reason="not_loaded")
        if coordinator.paused:
            return self.async_abort(reason="paused")
        findings = coordinator.data.findings
        if not findings:
            ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
            return self.async_abort(reason="no_findings")
        return self.async_show_menu(
            step_id="init",
            menu_options=["fixed", "allow"],
            description_placeholders={FINDINGS: findings_text(findings)},
        )

    async def async_step_fixed(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """On submit, sync again; finish once the sync ran without findings."""
        coordinator = self._coordinator()
        if coordinator is None:
            return self.async_abort(reason="not_loaded")
        if coordinator.paused:
            return self.async_abort(reason="paused")
        if user_input is None:
            return self._fixed_form(coordinator)
        return await self._async_after_sync(
            coordinator, await coordinator.async_sync_now(), "still_found"
        )

    async def _async_after_sync(
        self, coordinator: GitSyncCoordinator, sync_error: str | None, found: str
    ) -> RepairsFlowResult:
        """Continue after a sync: finish, or show why the flow cannot yet.

        If findings remain after a sync that ran, `found` says what to do:
        "still_found" shows the error on the `fixed` form, "menu" returns
        to the menu. Finishing deletes the issue (the repairs manager does
        so), so the flow finishes only when nothing is blocking.
        """
        if sync_error == PAUSED_MESSAGE:
            return self.async_abort(reason="paused")
        if sync_error is not None:
            return self._fixed_form(coordinator, "sync_failed", sync_error)
        if not coordinator.data.findings:
            return self.async_create_entry(data={})
        if found == "menu":
            return await self.async_step_init()
        return self._fixed_form(coordinator, found)

    def _fixed_form(
        self,
        coordinator: GitSyncCoordinator,
        error: str | None = None,
        detail: str = "",
    ) -> RepairsFlowResult:
        return self.async_show_form(
            step_id="fixed",
            data_schema=vol.Schema({}),
            errors={"base": error} if error else None,
            description_placeholders={
                FINDINGS: findings_text(coordinator.data.findings),
                "error": detail,
            },
        )

    async def async_step_allow(
        self, user_input: dict[str, list[str]] | None = None
    ) -> RepairsFlowResult:
        """Choose the findings to allow; allowing them syncs again.

        The flow finishes once nothing is blocking any more; otherwise it
        returns to the menu with the remaining findings, or to the `fixed`
        form if the sync failed or did not run.
        """
        coordinator = self._coordinator()
        if coordinator is None:
            return self.async_abort(reason="not_loaded")
        if coordinator.paused:
            return self.async_abort(reason="paused")
        error = None
        if user_input is not None and self._shown:
            chosen = [self._shown[int(i)] for i in user_input.get(FINDINGS, [])]
            if chosen:
                return await self._async_after_sync(
                    coordinator, await coordinator.async_allow(chosen), "menu"
                )
            error = "none_selected"
        self._shown = coordinator.data.findings
        if not self._shown:
            return self.async_abort(reason="no_findings")
        options = [
            SelectOptionDict(value=str(i), label=finding_label(f))
            for i, f in enumerate(self._shown)
        ]
        return self.async_show_form(
            step_id="allow",
            data_schema=vol.Schema(
                {
                    vol.Required(FINDINGS): SelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            multiple=True,
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
            errors={"base": error} if error else None,
        )


def _load_backup(root: Path, preferred: str | None) -> tuple[str, str] | None:
    """The backup to offer (`preferred` if it exists, else the latest) and
    its files as Markdown; None if there is no backup (executor)."""
    names = backups.list_names(root)
    if not names:
        return None
    name = preferred if preferred in names else names[0]
    files = [
        f"`{path}`" if existed else f"`{path}` (did not exist; will be deleted)"
        for path, existed in backups.manifest_files(root, name)
    ]
    return name, _capped(files, MAX_FILES_SHOWN)


class RestoreRepairFlow(RepairsFlow):
    """Restore the files a failed install changed, then push them."""

    def __init__(self, entry_id: str, backup: str | None) -> None:
        """Remember the entry and the backup the install took (if any)."""
        self._entry_id = entry_id
        self._preferred = backup
        self._name: str | None = None
        self._files = ""
        self._errors = ""

    def _coordinator(self) -> GitSyncCoordinator | None:
        return _loaded_coordinator(self.hass, self._entry_id)

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Show the backup and its files; on submit, restore and push it."""
        coordinator = self._coordinator()
        if coordinator is None:
            return self.async_abort(reason="not_loaded")
        if coordinator.paused:
            return self.async_abort(reason="paused")
        # The flow manager passes {"issue_id": ...} on the first call, so the
        # form counts as submitted only once a backup has been shown.
        if user_input is not None and self._name is not None:
            try:
                await coordinator.async_restore_backup(self._name)
            except Paused:
                return self.async_abort(reason="paused")
            except (GitSyncError, TimeoutError) as err:
                return self._form("restore_failed", str(err) or type(err).__name__)
            ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
            return self.async_create_entry(data={})
        try:
            loaded = await self.hass.async_add_executor_job(
                _load_backup, coordinator.engine.root, self._preferred
            )
        except GitSyncError:
            loaded = None
        if loaded is None:
            return self.async_abort(reason="no_backup")
        self._name, self._files = loaded
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, self.issue_id)
        if issue is not None and issue.translation_placeholders:
            self._errors = issue.translation_placeholders.get("errors", "")
        return self._form()

    def _form(self, error: str | None = None, detail: str = "") -> RepairsFlowResult:
        assert self._name is not None
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({}),
            errors={"base": error} if error else None,
            description_placeholders={
                "backup": self._name,
                "files": self._files,
                "errors": self._errors,
                "error": detail,
            },
        )
