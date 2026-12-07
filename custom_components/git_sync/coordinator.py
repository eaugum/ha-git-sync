"""Coordinator: change polling, debounce, intervals, status, events and issues."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import check_config
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .const import (
    AUTH_FAILURES_FOR_ISSUE,
    CHANGE_POLL_SECONDS,
    CONF_AUTHOR_EMAIL,
    CONF_AUTHOR_NAME,
    CONF_BRANCH,
    CONF_DEBOUNCE,
    CONF_EXCLUDE,
    CONF_FETCH_INTERVAL,
    CONF_FIRST_PUSH,
    CONF_INCLUDE,
    CONF_SCAN_INTERVAL,
    CONF_SECRET_SCAN,
    CONF_TOKEN,
    CONF_URL,
    CONF_USERNAME,
    CYCLE_TIMEOUT,
    DEFAULT_AUTHOR_EMAIL,
    DEFAULT_AUTHOR_NAME,
    DEFAULT_DEBOUNCE,
    DEFAULT_FETCH_INTERVAL,
    DEFAULT_INCLUDE,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    EVENT_INSTALLED,
    EVENT_PUSHED,
    MAX_FETCH_DELAY,
    STALE_LOCK_SECONDS,
    STATE_STORE_VERSION,
    Status,
)
from .engine import (
    REMOTE_REF_PREFIX,
    Incoming,
    InstallResult,
    OutgoingResult,
    SyncConfig,
    SyncEngine,
)
from .errors import (
    PAUSED_MESSAGE,
    AuthError,
    GitSyncError,
    LockHeld,
    Paused,
    PushRejected,
    RemoteUnreachable,
)
from .gitrepo import LocalRepo
from .merge import Choice, Conflict
from .remote import RemoteConfig
from .secret_scan import SecretFinding
from .update import reload_hints

_LOGGER = logging.getLogger(__name__)
_STILL_RUNNING = "the previous operation is still running"
_LOCKED = "another git process holds the repository lock"
ALLOWLIST_STORE_VERSION = 1

type GitSyncConfigEntry = ConfigEntry[GitSyncCoordinator]


@dataclass
class GitSyncData:
    """The state shown by the entities."""

    status: Status
    head: str | None = None
    remote_tip: str | None = None
    incoming: Incoming | None = None
    conflicts: tuple[Conflict, ...] = ()
    findings: tuple[SecretFinding, ...] = ()
    last_push: datetime | None = None
    last_fetch: datetime | None = None
    error: str | None = None
    pending: tuple[str, ...] = ()
    next_push: datetime | None = None
    local_commit: str | None = None
    remote_commit: str | None = None


@dataclass(frozen=True)
class RestoreResult:
    """What a restore changed, and why the sync after it failed (if it did)."""

    changed: list[str]
    sync_error: str | None


@dataclass(frozen=True)
class _RepoState:
    """What one state read found in the repository."""

    branch: str | None
    head: bytes | None
    remote_tip: bytes | None
    incoming: Incoming | None
    conflicts: tuple[Conflict, ...]
    pending: tuple[str, ...] = ()
    local_commit: str | None = None
    remote_commit: str | None = None


def _commit_summary(repo: LocalRepo, sha: bytes | None) -> str | None:
    """The short sha and subject of a commit, e.g. `abc1234 Fix lights`."""
    if sha is None:
        return None
    message = repo.dulwich_repo[sha].message.decode(errors="replace")
    subject = message.strip().split("\n", 1)[0]
    return f"{sha.decode()[:7]} {subject}".strip()


def repo_slug(url: str) -> str:
    """The last path segment of `url` without `.git`, slugified."""
    name = url.rstrip("/").rsplit("/", 1)[-1]
    name = name.rsplit(":", 1)[-1]  # scp-like "host:repo.git"
    name = name.removesuffix(".git")
    return slugify(name) or "repo"


def _hex(sha: bytes | None) -> str | None:
    return None if sha is None else sha.decode()


def install_message(
    result: InstallResult, check_errors: list[str], check_failure: str | None = None
) -> str:
    """The Markdown body of the post-install notification.

    `check_failure` is set when the configuration check could not run.
    """
    old, new = result.old.decode()[:7], result.new.decode()[:7]
    parts = [f"Installed {old} \u2192 {new}."]
    if result.files:
        parts.append(
            "Changed files:\n" + "\n".join(f"- `{path}`" for path in result.files)
        )
    else:
        parts.append("No files in the sync scope changed.")
    if check_failure is not None:
        parts.append(f"Configuration check: could not run ({check_failure})")
    elif check_errors:
        parts.append(
            "Configuration check: failed\n"
            + "\n".join(f"- {error}" for error in check_errors)
        )
    else:
        parts.append("Configuration check: passed")
    if hints := reload_hints(result.files):
        parts.append(
            "To apply the changes:\n" + "\n".join(f"- {hint}" for hint in hints)
        )
    if result.backup is not None:
        parts.append("To undo, call the git_sync.restore_backup action.")
    return "\n\n".join(parts)


def allowlist_store(
    hass: HomeAssistant, entry_id: str
) -> Store[dict[str, list[list[str]]]]:
    """The store holding an entry's secret allow list."""
    return Store(hass, ALLOWLIST_STORE_VERSION, f"git_sync.allowlist.{entry_id}")


def state_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """The store holding an entry's persisted state (pause, last push/fetch)."""
    return Store(hass, STATE_STORE_VERSION, f"git_sync.state.{entry_id}")


def _parse_time(value: Any) -> datetime | None:
    """A stored ISO-8601 string as a datetime; anything else counts as missing."""
    if not isinstance(value, str):
        return None
    parsed = dt_util.parse_datetime(value)
    return dt_util.as_utc(parsed) if parsed is not None else None


def build_config(entry: ConfigEntry) -> SyncConfig:
    """Build the engine configuration from a config entry."""
    data, options = entry.data, entry.options
    return SyncConfig(
        remote=RemoteConfig(
            url=data[CONF_URL],
            branch=data[CONF_BRANCH],
            username=data.get(CONF_USERNAME) or None,
            token=data.get(CONF_TOKEN) or None,
        ),
        include=tuple(options.get(CONF_INCLUDE, DEFAULT_INCLUDE)),
        exclude=tuple(options.get(CONF_EXCLUDE, ())),
        author_name=options.get(CONF_AUTHOR_NAME, DEFAULT_AUTHOR_NAME),
        author_email=options.get(CONF_AUTHOR_EMAIL, DEFAULT_AUTHOR_EMAIL),
        secret_scan=options.get(CONF_SECRET_SCAN, True),
    )


class GitSyncCoordinator(DataUpdateCoordinator[GitSyncData]):
    """Schedules every engine call and turns the results into state.

    All scheduling is explicit (`update_interval` is None): a change poll, a
    debounced outgoing sync, a fallback scan and a fetch timer with backoff.
    One lock serialises the engine calls; each runs in the executor with a
    timeout.
    """

    config_entry: GitSyncConfigEntry

    def __init__(self, hass: HomeAssistant, entry: GitSyncConfigEntry) -> None:
        """Set up the coordinator; nothing runs until `async_start`."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=None,
        )
        options = entry.options
        cfg = build_config(entry)
        self._branch = cfg.remote.branch
        self._engine = SyncEngine(Path(hass.config.config_dir), cfg)
        self.repo_slug = repo_slug(cfg.remote.url)
        self._debounce = options.get(CONF_DEBOUNCE, DEFAULT_DEBOUNCE)
        self._scan_interval = options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        self._fetch_interval = options.get(CONF_FETCH_INTERVAL, DEFAULT_FETCH_INTERVAL)
        self._fetch_delay = self._fetch_interval

        self._lock = asyncio.Lock()
        self._snapshot: dict[str, tuple[int, int]] | None = None
        self._polling = False
        self._retry_sync = False
        self._stopped = False
        self._timers: list[CALLBACK_TYPE] = []
        self._debounce_unsub: CALLBACK_TYPE | None = None
        self._next_push: datetime | None = None
        self._fetch_unsub: CALLBACK_TYPE | None = None

        self._findings: tuple[SecretFinding, ...] = ()
        self._paused = False
        self._last_push: datetime | None = None
        self._last_fetch: datetime | None = None
        self._op_error: str | None = None
        self._push_error: str | None = None
        self._auth_failures = 0
        self._orphan: asyncio.Future[Any] | None = None
        self._allowlist_store = allowlist_store(hass, entry.entry_id)
        self._state_store = state_store(hass, entry.entry_id)
        self._run_error: str | None = None
        # When LockHeld started being seen continuously, and the error once
        # that has lasted longer than STALE_LOCK_SECONDS.
        self._locked_since: datetime | None = None
        self._stale_lock_error: str | None = None
        self.data = GitSyncData(status=Status.IN_SYNC)

    @property
    def last_error(self) -> str | None:
        """Why the last operation failed or did not run; None if it succeeded."""
        return self._run_error

    @property
    def paused(self) -> bool:
        """True while syncing is paused: no git write and no network call."""
        return self._paused

    @property
    def debounce(self) -> int:
        """Seconds to wait after the last detected change before pushing."""
        return self._debounce

    @property
    def fetch_interval(self) -> int:
        """Seconds between checks for remote changes."""
        return self._fetch_interval

    async def async_set_debounce(self, seconds: int) -> None:
        """Apply a new push delay; a pending push is re-armed with it."""
        self._debounce = seconds
        if self._debounce_unsub is not None:
            self._schedule_debounced_sync()

    async def async_set_fetch_interval(self, seconds: int) -> None:
        """Apply a new fetch interval; a pending fetch is re-armed with it."""
        self._fetch_interval = self._fetch_delay = seconds
        if self._fetch_unsub is not None:
            self._arm_fetch()

    async def async_set_paused(self, paused: bool) -> None:
        """Pause or resume syncing; the choice is persisted.

        Pausing cancels the scheduled debounced sync, the fetch timer and a
        queued retry; an operation already running may finish, but nothing
        new starts. Resuming syncs at once (pushing edits made meanwhile)
        and re-arms the fetch timer.
        """
        if paused == self._paused:
            return
        self._paused = paused
        self._save_state()
        if paused:
            self._retry_sync = False
            for unsub in (self._debounce_unsub, self._fetch_unsub):
                if unsub is not None:
                    unsub()
            self._debounce_unsub = self._fetch_unsub = None
            self._next_push = None
            # Paused wins over every other status, so it shows at once; the
            # full state is re-read once a running operation has finished.
            self.async_set_updated_data(
                replace(self.data, status=Status.PAUSED, next_push=None)
            )
            self._background(self.async_refresh(), "refresh after pause")
            return
        # Drop the paused status first: a sync that is skipped (index lock
        # held) restores the data from before it, which must not say paused.
        await self.async_refresh()
        try:
            await self.async_sync_now()
        finally:
            self._arm_fetch()

    @property
    def engine(self) -> SyncEngine:
        """The sync engine (call it only from the executor)."""
        return self._engine

    # -- persisted state ------------------------------------------------------

    async def async_load_state(self) -> None:
        """Load the paused flag and last push/fetch; bad data means defaults."""
        stored = await self._state_store.async_load()
        if not isinstance(stored, dict):
            stored = {}
        paused = stored.get("paused")
        self._paused = paused if isinstance(paused, bool) else False
        self._last_push = _parse_time(stored.get("last_push")) or _parse_time(
            self.config_entry.data.get(CONF_FIRST_PUSH)
        )
        self._last_fetch = _parse_time(stored.get("last_fetch"))
        # A paused entry shows paused from the start, not in_sync first.
        self.data = replace(
            self.data,
            status=Status.PAUSED if self._paused else self.data.status,
            last_push=self._last_push,
            last_fetch=self._last_fetch,
        )

    def _state_data(self) -> dict[str, Any]:
        return {
            "paused": self._paused,
            "last_push": self._last_push.isoformat() if self._last_push else None,
            "last_fetch": self._last_fetch.isoformat() if self._last_fetch else None,
        }

    @callback
    def _save_state(self) -> None:
        """Write the state soon; bursts of changes collapse into one write."""
        self._state_store.async_delay_save(self._state_data, 1)

    # -- secret allow list ----------------------------------------------------

    async def async_load_allowlist(self) -> None:
        """Load the stored allow list into the engine configuration."""
        stored = await self._allowlist_store.async_load() or {}
        entries = stored.get("entries", [])
        self._set_allowlist(
            (str(e[0]), str(e[1]))
            for e in entries
            if isinstance(e, list) and len(e) == 2
        )

    async def async_allow(self, findings: Iterable[SecretFinding]) -> str | None:
        """Allow these findings from now on, then run the outgoing sync again.

        Returns what `async_sync_now` returns. Raises Paused while paused.
        """
        if self._paused:
            raise Paused
        # Updated in memory before awaiting the save, so concurrent calls
        # each build on the other's additions.
        self._set_allowlist(
            self._engine.cfg.allowlist | {(f.path, f.line_hash) for f in findings}
        )
        await self._allowlist_store.async_save(
            {"entries": [list(pair) for pair in sorted(self._engine.cfg.allowlist)]}
        )
        return await self.async_sync_now()

    def _set_allowlist(self, allowlist: Iterable[tuple[str, str]]) -> None:
        # SyncConfig is frozen: the engine gets a new one. An outgoing sync
        # takes one snapshot of the configuration when it starts, so a sync
        # running now uses the old allow list and the next one the new.
        self._engine.cfg = replace(self._engine.cfg, allowlist=frozenset(allowlist))

    # -- lifecycle ------------------------------------------------------------

    @callback
    def async_start(self) -> None:
        """Start the timers and the first refresh (in the background)."""
        self._timers.append(
            async_track_time_interval(
                self.hass,
                self._poll_due,
                timedelta(seconds=CHANGE_POLL_SECONDS),
                name="git_sync change poll",
            )
        )
        self._timers.append(
            async_track_time_interval(
                self.hass,
                self._scan_due,
                timedelta(seconds=self._scan_interval),
                name="git_sync fallback scan",
            )
        )
        self._background(self._async_first_refresh(), "first refresh")

    async def async_shutdown(self) -> None:
        """Cancel every timer."""
        self._stopped = True
        for unsub in self._timers:
            unsub()
        self._timers.clear()
        for unsub in (self._debounce_unsub, self._fetch_unsub):
            if unsub is not None:
                unsub()
        self._debounce_unsub = self._fetch_unsub = None
        # A reload must not lose a save still waiting out its delay.
        await self._state_store.async_save(self._state_data())
        await super().async_shutdown()

    @callback
    def _background(self, coro: Coroutine[Any, Any, Any], name: str) -> None:
        self.config_entry.async_create_background_task(
            self.hass, coro, f"git_sync {name}"
        )

    async def _async_first_refresh(self) -> None:
        await self._async_poll()  # the baseline snapshot (read-only)
        if self._paused:
            # No sync and no fetch timer: only the read-only state refresh.
            await self.async_refresh()
            return
        try:
            # Push edits made while Home Assistant was down; this also fetches.
            await self.async_sync_now()
        finally:
            self._arm_fetch()

    # -- timers ---------------------------------------------------------------

    @callback
    def _poll_due(self, _now: datetime) -> None:
        # Also while paused: the poll only reads, and it schedules no sync
        # while paused (`_schedule_debounced_sync` is gated).
        self._background(self._async_poll(), "change poll")

    @callback
    def _scan_due(self, _now: datetime) -> None:
        if self._paused:
            # Only the read-only refresh, so a branch or HEAD change made in
            # a terminal still shows up.
            self._background(self.async_refresh(), "fallback refresh")
            return
        self._background(self.async_sync_now(), "fallback scan")

    @callback
    def _debounce_due(self, _now: datetime) -> None:
        self._debounce_unsub = None
        self._set_next_push(None)
        if self._paused:
            return
        self._background(self.async_sync_now(), "debounced sync")

    @callback
    def _fetch_due(self, _now: datetime) -> None:
        self._fetch_unsub = None
        if self._paused:
            return
        self._background(self._async_fetch_cycle(), "fetch")

    @callback
    def _schedule_debounced_sync(self) -> None:
        if self._paused:
            return
        if self._debounce_unsub is not None:
            self._debounce_unsub()
        self._debounce_unsub = async_call_later(
            self.hass, self._debounce, self._debounce_due
        )
        self._set_next_push(dt_util.utcnow() + timedelta(seconds=self._debounce))

    @callback
    def _set_next_push(self, when: datetime | None) -> None:
        """Record when the debounced sync is due and tell the entities."""
        self._next_push = when
        if self.data.next_push != when:
            self.async_set_updated_data(replace(self.data, next_push=when))

    async def _async_fetch_cycle(self) -> None:
        try:
            await self.async_fetch()
        finally:
            # Re-armed whatever happened, so periodic fetching never stops.
            self._arm_fetch()

    @callback
    def _arm_fetch(self) -> None:
        if self._stopped or self._paused:
            return
        if self._fetch_unsub is not None:
            # Never two fetch timers (for example after a quick unpause
            # while a fetch cycle was still running).
            self._fetch_unsub()
        self._fetch_unsub = async_call_later(
            self.hass, self._fetch_delay, self._fetch_due
        )

    async def _async_poll(self) -> None:
        """Compare the in-scope snapshot with the last one; refresh on a change.

        Read-only: it runs while paused too, but then schedules no sync.
        """
        if self._polling or self._stopped:
            return
        self._polling = True
        try:
            async with asyncio.timeout(CYCLE_TIMEOUT):
                snapshot = await self.hass.async_add_executor_job(self._engine.snapshot)
        except (GitSyncError, TimeoutError) as err:
            _LOGGER.debug("Change poll failed: %s", err)
            return
        except Exception:
            _LOGGER.exception("Unexpected error while polling for changes")
            return
        finally:
            self._polling = False
        previous, self._snapshot = self._snapshot, snapshot
        if self._stopped:
            return
        if previous is not None and snapshot != previous:
            self._retry_sync = False
            self._schedule_debounced_sync()
            # Keep the sensors (pending changes) current until the sync runs.
            await self.async_refresh()
        elif self._retry_sync and not self._paused:
            self._retry_sync = False
            self._background(self.async_sync_now(), "retried sync")

    # -- operations -----------------------------------------------------------

    async def async_sync_now(self) -> str | None:
        """Outgoing sync (commit, fetch, push or merge), then refresh.

        Returns None if the sync ran to the end (findings or conflicts
        included), else why it failed or did not run.
        """
        await self._async_run(
            self._engine.outgoing_sync,
            on_success=self._outgoing_done,
            on_failure=self._outgoing_failed,
            pushing=True,
            locking=True,
        )
        return self._run_error

    async def async_fetch(self) -> str | None:
        """Fetch only, then refresh.

        Returns None if the fetch succeeded, else why it failed or did not run.
        """
        await self._async_run(self._engine.fetch, on_success=self._network_op_done)
        return self._run_error

    async def async_install(self) -> InstallResult:
        """Install the remote tip into the working tree, then report on it.

        If the install outlives the timeout it keeps running in the executor;
        it is then reported when it finishes (see `_install_late`).
        """
        result: InstallResult = await self._async_run(
            self._engine.install,
            dt_util.utcnow(),
            on_success=self._install_done,
            late=self._install_late,
            reraise=True,
            locking=True,
        )
        await self._async_report_install(result)
        return result

    @callback
    def _install_done(self, result: InstallResult) -> None:
        """Install ran an outgoing sync first: report it like any other."""
        self._outgoing_done(result.outgoing)

    @callback
    def _install_late(self, result: InstallResult) -> None:
        """An install that timed out finished after all: report it now."""
        self._install_done(result)
        self._background(self._async_report_install(result), "install report")

    async def _async_report_install(self, result: InstallResult) -> None:
        """Check the configuration, notify, raise or clear the issue, fire the event.

        Nothing is reloaded or restarted.
        """
        errors: list[str] = []
        check_failure: str | None = None
        try:
            checked = await check_config.async_check_ha_config_file(self.hass)
        except Exception as err:
            _LOGGER.exception("Configuration check failed to run after install")
            check_failure = str(err) or type(err).__name__
        else:
            errors = [error.message for error in checked.errors]
        entry_id = self.config_entry.entry_id
        persistent_notification.async_create(
            self.hass,
            install_message(result, errors, check_failure),
            title="Git Sync: changes installed",
            notification_id=f"git_sync_install_{entry_id}",
        )
        if errors:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._issue_id("config_check_failed"),
                is_fixable=True,
                severity=ir.IssueSeverity.ERROR,
                translation_key="config_check_failed",
                translation_placeholders={
                    "errors": "\n".join(f"- {error}" for error in errors)
                },
                data={"entry_id": entry_id, "backup": result.backup},
            )
        elif check_failure is None:
            self._delete_issue("config_check_failed")
        self.hass.bus.async_fire(
            EVENT_INSTALLED,
            {
                "entry_id": entry_id,
                "old_sha": result.old.decode(),
                "new_sha": result.new.decode(),
                "files": list(result.files),
            },
        )
        await self.async_refresh()

    async def async_resolve(
        self, choices: Mapping[str, Choice], expected_tip: bytes | None = None
    ) -> bytes | None:
        """Merge with the chosen sides and push the merge, then refresh.

        Returns the pushed merge, or None if the branches no longer diverged.
        Raises RemoteChanged if the remote tip is no longer `expected_tip`.
        """
        result: OutgoingResult = await self._async_run(
            self._resolve,
            choices,
            expected_tip,
            on_success=self._resolve_done,
            reraise=True,
            locking=True,
        )
        return result.pushed

    def _resolve(
        self, choices: Mapping[str, Choice], expected_tip: bytes | None
    ) -> OutgoingResult:
        """Resolve the conflicts (executor); `files` are the conflicted paths."""
        head = self._engine.repo.head()
        files = tuple(c.path for c in self._engine.conflicts())
        sha = self._engine.resolve_conflicts(choices, expected_tip)
        if sha == head:
            return OutgoingResult()
        return OutgoingResult(pushed=sha, files=files)

    async def async_restore_backup(self, name: str | None) -> RestoreResult:
        """Restore a backup (the latest by default), then sync it.

        The restored files are Home Assistant changes: they are committed and
        pushed by the outgoing sync that follows. A failed restore raises; a
        failed sync after it is returned as `sync_error`.
        """
        changed: list[str] = await self._async_run(
            self._engine.restore_backup,
            name,
            on_success=self._local_op_done,
            reraise=True,
            locking=True,
        )
        return RestoreResult(changed, await self.async_sync_now())

    async def _async_run(
        self,
        func: Callable[..., Any],
        *args: Any,
        on_success: Callable[[Any], None],
        on_failure: Callable[[], None] | None = None,
        late: Callable[[Any], None] | None = None,
        pushing: bool = False,
        reraise: bool = False,
        locking: bool = False,
    ) -> Any:
        """Run one engine call under the lock and timeout, then refresh.

        `locking` marks calls that take the git index lock: if one finishes
        without LockHeld, the lock was free and a stale-lock report clears.

        `on_failure` runs after the call raised (not when it was skipped).
        `late` handles the result of a call that finishes after timing out
        (default: `on_success`). `_run_error` is set to None on success, or
        to why the call failed or was skipped.

        While a timed-out call is still running in the executor, nothing else
        touches the engine: the call is skipped (an outgoing sync is retried on
        the next poll tick).

        While paused every call is refused, also one that was waiting for
        the lock when the pause began: `_run_error` is the paused message,
        or Paused is raised when `reraise`.
        """
        async with self._lock:
            if self._paused:
                _LOGGER.debug("Git Sync is paused; skipping")
                self._run_error = PAUSED_MESSAGE
                if reraise:
                    raise Paused
                return None
            if self._orphan is not None:
                _LOGGER.debug("A timed-out operation is still running; skipping")
                self._run_error = _STILL_RUNNING
                if pushing:
                    self._retry_sync = True
                if reraise:
                    raise GitSyncError(_STILL_RUNNING)
                return None
            before = self.data
            if pushing:
                self.data = replace(before, status=Status.PUSHING)
                self.async_update_listeners()
            try:
                result = await self._async_engine_call(
                    func, *args, late=late or on_success
                )
            except LockHeld:
                _LOGGER.debug("Repository is locked; skipping this cycle")
                self._run_error = _LOCKED
                if pushing:
                    self._retry_sync = True
                if self._lock_seen():
                    self.async_set_updated_data(await self._async_compute_data())
                elif pushing:
                    self.data = before
                    self.async_update_listeners()
                if reraise:
                    raise
                return None
            except Exception as err:
                if locking:
                    self._lock_got()
                self._run_error = self._record_error(err)
                if on_failure is not None:
                    on_failure()
                self.async_set_updated_data(await self._async_compute_data())
                if reraise:
                    raise
                return None
            self._run_error = None
            if locking:
                self._lock_got()
            on_success(result)
            self.async_set_updated_data(await self._async_compute_data())
            return result

    async def _async_engine_call(
        self, func: Callable[..., Any], *args: Any, late: Callable[[Any], None]
    ) -> Any:
        """Run `func` in the executor; on timeout keep it as the orphan.

        The executor thread cannot be stopped, so a timed-out call keeps
        running. It is remembered in `_orphan` until it finishes; its result
        is then processed with `late` and the state is refreshed.
        """
        future = self.hass.async_add_executor_job(func, *args)
        try:
            async with asyncio.timeout(CYCLE_TIMEOUT):
                return await asyncio.shield(future)
        except TimeoutError:
            if not future.done():
                self._orphan = future
                # An asyncio future: the callback runs on the event loop.
                future.add_done_callback(partial(self._orphan_done, late))
            raise

    @callback
    def _orphan_done(self, late: Callable[[Any], None], future: asyncio.Future) -> None:
        self._orphan = None
        if future.cancelled():
            return
        err = future.exception()
        if err is None:
            late(future.result())
        elif not isinstance(err, LockHeld):
            self._record_error(err)
        if not self._stopped:
            self._background(self.async_refresh(), "refresh after late operation")

    async def _async_update_data(self) -> GitSyncData:
        """Recompute the state (used by `async_refresh`)."""
        async with self._lock:
            return await self._async_compute_data()

    # -- bookkeeping ----------------------------------------------------------

    def _record_error(self, err: BaseException) -> str:
        """Remember a failed engine call; return its message."""
        if isinstance(err, GitSyncError):
            message = str(err) or type(err).__name__
        elif isinstance(err, TimeoutError):
            message = f"the operation timed out after {CYCLE_TIMEOUT} s"
            if self._orphan is not None:
                message += f"; {_STILL_RUNNING}"
        else:
            _LOGGER.error("Unexpected error in Git Sync", exc_info=err)
            message = f"unexpected error ({type(err).__name__})"
        _LOGGER.debug("Git Sync operation failed: %s", message)

        if isinstance(err, (AuthError, RemoteUnreachable)):
            self._fetch_delay = min(self._fetch_delay * 2, MAX_FETCH_DELAY)
        if isinstance(err, AuthError):
            self._auth_failures += 1
            if self._auth_failures >= AUTH_FAILURES_FOR_ISSUE:
                self._create_issue("auth_failed", {"repo": self.repo_slug})
        if isinstance(err, PushRejected):
            self._push_error = message
            self._create_issue(
                "push_rejected",
                {"repo": self.repo_slug, "branch": self._branch, "error": message},
            )
        else:
            self._op_error = message
        return message

    @callback
    def _lock_seen(self) -> bool:
        """Track a continuously held index lock; True once it counts as stale."""
        now = dt_util.utcnow()
        if self._locked_since is None:
            self._locked_since = now
        if (now - self._locked_since).total_seconds() <= STALE_LOCK_SECONDS:
            return False
        path = Path(self.hass.config.config_dir) / ".git" / "index.lock"
        self._stale_lock_error = (
            f"{path} has existed for more than {STALE_LOCK_SECONDS // 60} minutes; "
            "if no git command is running, delete it"
        )
        self._create_issue("stale_lock", {"path": str(path)})
        return True

    @callback
    def _lock_got(self) -> None:
        """An operation got the index lock: it is not stale (any more)."""
        self._locked_since = None
        if self._stale_lock_error is not None:
            self._stale_lock_error = None
            self._delete_issue("stale_lock")

    @callback
    def _local_op_done(self, _result: Any) -> None:
        self._op_error = None

    @callback
    def _network_op_done(self, _result: Any) -> None:
        """The remote answered: reset the error, backoff and auth counter."""
        self._op_error = None
        self._last_fetch = dt_util.utcnow()
        self._fetch_delay = self._fetch_interval
        self._auth_failures = 0
        self._delete_issue("auth_failed")
        self._save_state()

    @callback
    def _outgoing_done(self, result: OutgoingResult) -> None:
        self._findings = result.findings
        if result.denied_tracked:
            # A one-time notice, never deleted automatically: the commit that
            # raises it also untracks the paths, so its condition clears at
            # once, yet the files remain in the repository's history.
            self._create_issue(
                "denied_tracked",
                {"paths": "\n".join(f"- `{p}`" for p in result.denied_tracked)},
                severity=ir.IssueSeverity.WARNING,
            )
        if result.findings:
            # Stopped before fetching: the remote was not contacted.
            self._op_error = None
            return
        self._network_op_done(result)
        self._push_error = None
        self._delete_issue("push_rejected")
        self._record_push(result)

    @callback
    def _outgoing_failed(self) -> None:
        """A failed sync may still have scanned: keep the findings current."""
        if self._engine.last_scan is not None:
            self._findings = self._engine.last_scan

    @callback
    def _resolve_done(self, result: OutgoingResult) -> None:
        self._network_op_done(result)
        if result.pushed is not None:
            self._push_error = None
            self._delete_issue("push_rejected")
        self._record_push(result)

    @callback
    def _record_push(self, result: OutgoingResult) -> None:
        """Set `last_push` and fire `git_sync_pushed` if something was pushed."""
        if result.pushed is None:
            return
        self._last_push = dt_util.utcnow()
        self._save_state()
        self.hass.bus.async_fire(
            EVENT_PUSHED,
            {
                "entry_id": self.config_entry.entry_id,
                "sha": result.pushed.decode(),
                "files": list(result.files),
            },
        )

    # -- state ----------------------------------------------------------------

    def _read_state(self) -> _RepoState:
        """Read HEAD, the remote tip, incoming and conflicts (executor)."""
        repo = self._engine.repo
        branch = repo.current_branch()
        head = repo.head()
        tip = repo.get_ref(REMOTE_REF_PREFIX + self._branch.encode())
        local_commit = _commit_summary(repo, head)
        remote_commit = _commit_summary(repo, tip)
        if branch != self._branch:
            return _RepoState(
                branch=branch,
                head=head,
                remote_tip=tip,
                incoming=None,
                conflicts=(),
                local_commit=local_commit,
                remote_commit=remote_commit,
            )
        return _RepoState(
            branch=branch,
            head=head,
            remote_tip=tip,
            incoming=self._engine.incoming(),
            conflicts=self._engine.conflicts(),
            pending=self._engine.pending_changes(),
            local_commit=local_commit,
            remote_commit=remote_commit,
        )

    async def _async_compute_data(self) -> GitSyncData:
        """Read the repository and derive status, error and issues."""
        previous = self.data
        state: _RepoState | None = None
        state_error: str | None = None
        try:
            if self._orphan is None:  # else keep the previous state
                state = await self._async_engine_call(
                    self._read_state, late=lambda _state: None
                )
        except GitSyncError as err:
            state_error = str(err)
        except TimeoutError:
            state_error = f"reading the repository timed out after {CYCLE_TIMEOUT} s"
        except Exception:
            _LOGGER.exception("Unexpected error while reading the repository")
            state_error = "unexpected error while reading the repository"

        if state is None:
            head, tip = previous.head, previous.remote_tip
            incoming, conflicts = previous.incoming, previous.conflicts
            pending = previous.pending
            local_commit = previous.local_commit
            remote_commit = previous.remote_commit
            error = state_error
        else:
            head, tip = _hex(state.head), _hex(state.remote_tip)
            incoming, conflicts = state.incoming, state.conflicts
            pending = state.pending
            local_commit, remote_commit = state.local_commit, state.remote_commit
            error = None
            if state.branch != self._branch:
                found = "a detached HEAD" if state.branch is None else state.branch
                error = (
                    f"the repository is on {found}, not {self._branch}; "
                    "Git Sync has stopped syncing"
                )
                self._create_issue(
                    "branch_mismatch",
                    {"expected": self._branch, "found": found},
                )
            else:
                self._delete_issue("branch_mismatch")
            self._sync_conflict_issue(conflicts)
        self._sync_secret_issue()

        error = error or self._stale_lock_error or self._push_error or self._op_error
        if self._paused:
            status = Status.PAUSED
        elif self._findings:
            status = Status.BLOCKED_SECRET
        elif conflicts:
            status = Status.CONFLICT
        elif error:
            status = Status.ERROR
        elif incoming is not None:
            status = Status.INCOMING
        else:
            status = Status.IN_SYNC
        return GitSyncData(
            status=status,
            head=head,
            remote_tip=tip,
            incoming=incoming,
            conflicts=conflicts,
            findings=self._findings,
            last_push=self._last_push,
            last_fetch=self._last_fetch,
            error=error,
            pending=pending,
            next_push=self._next_push,
            local_commit=local_commit,
            remote_commit=remote_commit,
        )

    # -- issues ---------------------------------------------------------------

    def _issue_id(self, key: str) -> str:
        return f"{key}_{self.config_entry.entry_id}"

    @callback
    def _create_issue(
        self,
        key: str,
        placeholders: dict[str, str],
        *,
        fixable: bool = False,
        severity: ir.IssueSeverity = ir.IssueSeverity.ERROR,
    ) -> None:
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._issue_id(key),
            is_fixable=fixable,
            severity=severity,
            translation_key=key,
            translation_placeholders=placeholders,
            data={"entry_id": self.config_entry.entry_id},
        )

    @callback
    def _delete_issue(self, key: str) -> None:
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(key))

    @callback
    def _sync_conflict_issue(self, conflicts: tuple[Conflict, ...]) -> None:
        if not conflicts:
            self._delete_issue("conflict")
            return
        self._create_issue(
            "conflict",
            {"paths": "\n".join(f"- `{c.path}`" for c in conflicts)},
            fixable=True,
            severity=ir.IssueSeverity.WARNING,
        )

    @callback
    def _sync_secret_issue(self) -> None:
        if not self._findings:
            self._delete_issue("secret")
            return
        self._create_issue(
            "secret",
            {
                "findings": "\n".join(
                    f"- `{f.path}` line {f.line}: {f.kind} ({f.masked})"
                    for f in self._findings
                )
            },
            fixable=True,
            severity=ir.IssueSeverity.WARNING,
        )
