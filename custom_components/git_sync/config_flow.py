"""Config flow for Git Sync: remote → local repository → scope → confirm.

Every filesystem, git and network call runs in the executor. Files in the
configuration directory are never changed; planning only fetches into the git
repository, and commits and pushes happen when the user confirms.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import voluptuous as vol
from dulwich.refs import check_ref_format
from dulwich.repo import Repo
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.util import dt as dt_util

from . import const, remote
from .const import (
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
    DEFAULT_AUTHOR_EMAIL,
    DEFAULT_AUTHOR_NAME,
    DEFAULT_DEBOUNCE,
    DEFAULT_FETCH_INTERVAL,
    DEFAULT_INCLUDE,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .coordinator import build_config, repo_slug
from .engine import FirstSyncKind, FirstSyncPlan, OutgoingResult, SyncConfig, SyncEngine
from .errors import (
    AuthError,
    BranchMismatch,
    GitSyncError,
    LockHeld,
    PushRejected,
    RemoteChanged,
    RemoteUnreachable,
)
from .gitrepo import LocalRepo
from .remote import RemoteConfig
from .secret_scan import SecretFinding

_LOGGER = logging.getLogger(__name__)

MAX_LISTED_CHANGES = 50
MAX_LISTED_FINDINGS = 10
CONF_CONFIRM = "confirm"

_KIND_TEXT = {
    FirstSyncKind.REMOTE_EMPTY: (
        "The remote branch is empty: the in-scope files will be committed and pushed."
    ),
    FirstSyncKind.SHARED_HISTORY: (
        "The remote branch shares history with the local repository: local "
        "changes are committed and synced as usual."
    ),
    FirstSyncKind.UNRELATED: (
        "The remote branch has no shared history with the local state: the "
        "local branch is pointed at the remote tip (the working tree is not "
        "touched) and Home Assistant's files are committed on top. The remote's "
        "previous content stays in the history."
    ),
}

_REMOTE_EMPTY_WITH_HISTORY = (
    "The remote branch is empty and the local repository already has commits: "
    "only the current in-scope files are pushed, as a single first commit. The "
    "earlier local history stays local only (kept as refs/git_sync/pre-adopt) "
    "and is never pushed, because its old commits were never scanned for secrets."
)

_TEXT = TextSelector()
_TEXT_LIST = TextSelector(TextSelectorConfig(multiple=True))


def _seconds(minimum: int, maximum: int) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(
            min=minimum,
            max=maximum,
            step=1,
            unit_of_measurement="s",
            mode=NumberSelectorMode.BOX,
        )
    )


# -- helpers (pure) ---------------------------------------------------------


def normalize_url(url: str) -> str:
    """Lowercase scheme and host, and drop a trailing `/` and `.git`."""
    parts = urlsplit(url.strip())
    path = parts.path.rstrip("/").removesuffix(".git").rstrip("/")
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), path, parts.query, "")
    )


def unique_id(url: str, branch: str) -> str:
    """The entry's unique id: normalised URL and branch."""
    return f"{normalize_url(url)}#{branch}"


def strip_userinfo(url: str) -> str:
    """Remove `user:password@` from a URL, for display."""
    parts = urlsplit(url)
    if parts.username is None and parts.password is None:
        return url
    netloc = parts.netloc.rsplit("@", 1)[1]
    return urlunsplit(parts._replace(netloc=netloc))


def _url_error(url: str) -> str | None:
    """Return the error key for an unusable URL, or None."""
    try:
        parts = urlsplit(url)
        has_userinfo = parts.username is not None or parts.password is not None
    except ValueError:
        return "invalid_url"
    if parts.scheme.lower() not in const.ALLOWED_URL_SCHEMES:
        return "invalid_url"
    if has_userinfo:
        return "credentials_in_url"
    return None


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _branch_valid(branch: str) -> bool:
    return bool(branch) and check_ref_format(b"refs/heads/" + branch.encode())


def _bullets(lines: Sequence[str], limit: int) -> str:
    shown = [f"- {line}" for line in lines[:limit]]
    if len(lines) > limit:
        shown.append(f"…and {len(lines) - limit} more")
    return "\n".join(shown)


def _render_plan(plan: FirstSyncPlan | None) -> dict[str, str]:
    if plan is None:
        return {"kind": "-", "will_change": "-", "denied_tracked": "-"}
    changes = [f"{c.path} ({c.change})" for c in plan.will_change]
    kind = _KIND_TEXT[plan.kind]
    if plan.kind is FirstSyncKind.REMOTE_EMPTY and plan.local_history:
        kind = _REMOTE_EMPTY_WITH_HISTORY
    return {
        "kind": kind,
        "will_change": _bullets(changes, MAX_LISTED_CHANGES) or "Nothing.",
        "denied_tracked": _bullets(plan.denied_tracked, MAX_LISTED_CHANGES) or "None.",
    }


def _render_findings(findings: Sequence[SecretFinding]) -> str:
    return "\n".join(
        f"{f.path}:{f.line} {f.kind} {f.masked}" for f in findings[:MAX_LISTED_FINDINGS]
    )


def _title(data: Mapping[str, Any]) -> str:
    return f"{repo_slug(data[CONF_URL])} ({data[CONF_BRANCH]})"


def _found_text(branch: str | None) -> str:
    return "a detached HEAD" if branch is None else f"branch `{branch}`"


# -- helpers (executor) -----------------------------------------------------


@dataclass(frozen=True)
class _LocalState:
    exists: bool
    branch: str | None = None
    remotes: tuple[tuple[str, str], ...] = ()


def _read_local(root: Path) -> _LocalState:
    """Describe the repository at `root`; reads only."""
    if not LocalRepo.exists(root):
        return _LocalState(exists=False)
    repo = Repo(str(root))
    try:
        branch = LocalRepo(root, repo).current_branch()
        config = repo.get_config()
        remotes = []
        for section in config.sections():
            if len(section) == 2 and section[0] == b"remote":
                try:
                    url = config.get(section, b"url").decode(errors="replace")
                except KeyError:
                    url = ""
                remotes.append((section[1].decode(errors="replace"), url))
        return _LocalState(True, branch, tuple(remotes))
    finally:
        repo.close()


def _describe(state: _LocalState) -> str:
    if not state.exists:
        return "No repository exists yet: a new repository will be initialised."
    if state.remotes:
        remotes = ", ".join(
            f"{name} ({strip_userinfo(url)})" for name, url in state.remotes
        )
    else:
        remotes = "none"
    return (
        f"Existing repository on branch `{state.branch}`, remotes: {remotes}. "
        "Git Sync uses it as it is and never changes its remotes."
    )


def _remote_config(data: Mapping[str, Any]) -> RemoteConfig:
    return RemoteConfig(
        url=data[CONF_URL],
        branch=data[CONF_BRANCH],
        username=data.get(CONF_USERNAME) or None,
        token=data.get(CONF_TOKEN) or None,
    )


@dataclass
class _ApplyOutcome:
    result: OutgoingResult | None = None
    error: str | None = None
    plan: FirstSyncPlan | None = None
    found: str | None = None


class GitSyncConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up Git Sync: remote, local repository, scope, then first sync."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialise the flow state."""
        self._data: dict[str, Any] = {}
        self._options: dict[str, Any] = {}
        self._plan: FirstSyncPlan | None = None
        self._local = _LocalState(exists=False)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> GitSyncOptionsFlow:
        """Return the options flow."""
        return GitSyncOptionsFlow()

    @property
    def _root(self) -> Path:
        return Path(self.hass.config.config_dir)

    # -- shared validation ------------------------------------------------------

    async def _validate_remote(
        self, user_input: dict[str, Any], current: ConfigEntry | None = None
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """Clean and check remote settings; returns (data, errors).

        Aborts the flow on a duplicate entry.
        """
        data = {
            CONF_URL: user_input[CONF_URL].strip(),
            CONF_BRANCH: user_input.get(CONF_BRANCH, "").strip(),
            CONF_USERNAME: (user_input.get(CONF_USERNAME) or "").strip() or None,
            CONF_TOKEN: user_input.get(CONF_TOKEN) or None,
        }
        if error := _url_error(data[CONF_URL]):
            return data, {CONF_URL: error}
        if current is not None and data[CONF_TOKEN] is None:
            stored = current.data.get(CONF_TOKEN)
            if stored and _host(data[CONF_URL]) != _host(current.data[CONF_URL]):
                # Never send the stored token to a different host.
                return data, {CONF_TOKEN: "token_required"}
            data[CONF_TOKEN] = stored
        if not _branch_valid(data[CONF_BRANCH]):
            return data, {CONF_BRANCH: "invalid_branch"}

        uid = unique_id(data[CONF_URL], data[CONF_BRANCH])
        if current is None:
            await self.async_set_unique_id(uid)
            self._abort_if_unique_id_configured()
        elif any(
            e.unique_id == uid and e.entry_id != current.entry_id
            for e in self._async_current_entries(include_ignore=False)
        ):
            raise _Abort("already_configured")

        try:
            async with asyncio.timeout(const.CYCLE_TIMEOUT):
                await self.hass.async_add_executor_job(
                    remote.ls_remote, _remote_config(data)
                )
        except TimeoutError:
            return data, {"base": "timeout"}
        except AuthError:
            return data, {"base": "invalid_auth"}
        except RemoteUnreachable:
            return data, {"base": "cannot_connect"}
        except Exception:
            _LOGGER.exception("Unexpected error while checking the remote")
            return data, {"base": "unknown"}
        return data, {}

    async def _check_branch(self, branch: str) -> _LocalState:
        """Read the local repository; abort if it is not on `branch`."""
        state = await self.hass.async_add_executor_job(_read_local, self._root)
        if state.exists and state.branch != branch:
            raise _Abort(
                "branch_mismatch",
                {"expected": branch, "found": _found_text(state.branch)},
            )
        return state

    def _remote_schema(self, defaults: Mapping[str, Any]) -> vol.Schema:
        return vol.Schema(
            {
                vol.Required(
                    CONF_URL, default=defaults.get(CONF_URL, "")
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
                vol.Required(
                    CONF_BRANCH, default=defaults.get(CONF_BRANCH) or "main"
                ): _TEXT,
                vol.Optional(
                    CONF_USERNAME,
                    description={"suggested_value": defaults.get(CONF_USERNAME)},
                ): _TEXT,
                vol.Optional(CONF_TOKEN): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }
        )

    # -- steps ----------------------------------------------------------------

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 1: the remote URL, branch and credentials."""
        errors: dict[str, str] = {}
        defaults: Mapping[str, Any] = {}
        if user_input is not None:
            try:
                data, errors = await self._validate_remote(user_input)
                if not errors:
                    self._data = data
                    self._local = await self._check_branch(data[CONF_BRANCH])
                    return await self.async_step_local_repo()
            except _Abort as abort:
                return self.async_abort(
                    reason=abort.reason, description_placeholders=abort.placeholders
                )
            defaults = data
        return self.async_show_form(
            step_id="user", data_schema=self._remote_schema(defaults), errors=errors
        )

    async def async_step_local_repo(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2: show what is in the configuration directory."""
        if user_input is not None:
            return await self.async_step_scope()
        return self.async_show_form(
            step_id="local_repo",
            data_schema=vol.Schema({}),
            description_placeholders={"state": _describe(self._local)},
        )

    async def async_step_scope(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 3: what to sync and who commits."""
        if user_input is not None:
            self._options = {
                CONF_INCLUDE: _clean_list(user_input.get(CONF_INCLUDE)),
                CONF_EXCLUDE: _clean_list(user_input.get(CONF_EXCLUDE)),
                CONF_AUTHOR_NAME: user_input[CONF_AUTHOR_NAME].strip(),
                CONF_AUTHOR_EMAIL: user_input[CONF_AUTHOR_EMAIL].strip(),
                CONF_DEBOUNCE: DEFAULT_DEBOUNCE,
                CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
                CONF_FETCH_INTERVAL: DEFAULT_FETCH_INTERVAL,
                CONF_SECRET_SCAN: True,
            }
            self._plan = None
            return await self.async_step_confirm()
        return self.async_show_form(
            step_id="scope",
            data_schema=vol.Schema(
                _scope_schema(
                    {
                        CONF_INCLUDE: DEFAULT_INCLUDE,
                        CONF_EXCLUDE: (),
                        CONF_AUTHOR_NAME: DEFAULT_AUTHOR_NAME,
                        CONF_AUTHOR_EMAIL: DEFAULT_AUTHOR_EMAIL,
                    }
                )
            ),
        )

    def _engine(self) -> SyncEngine:
        cfg = SyncConfig(
            remote=_remote_config(self._data),
            include=tuple(self._options[CONF_INCLUDE]),
            exclude=tuple(self._options[CONF_EXCLUDE]),
            author_name=self._options[CONF_AUTHOR_NAME],
            author_email=self._options[CONF_AUTHOR_EMAIL],
        )
        return SyncEngine(self._root, cfg)

    async def _make_plan(self) -> str | None:
        """Plan the first sync into `self._plan`; return an error key or None."""
        try:
            async with asyncio.timeout(const.CYCLE_TIMEOUT):
                self._plan = await self.hass.async_add_executor_job(
                    self._engine().plan_first_sync
                )
        except Exception as exc:  # noqa: BLE001
            self._plan = None
            return _error_key(exc)
        return None

    def _apply(self, plan: FirstSyncPlan) -> _ApplyOutcome:
        """Run the first sync; on failure re-plan. Runs in the executor."""
        engine = self._engine()
        outcome = _ApplyOutcome()
        try:
            result = engine.apply_first_sync(plan)
        except BranchMismatch:
            outcome.found = _found_text(_read_local(self._root).branch)
            return outcome
        except Exception as exc:  # noqa: BLE001
            outcome.error = _error_key(exc)
        else:
            if not result.findings:
                outcome.result = result
                return outcome
            outcome.result = result
            outcome.error = "secrets_found"
        # Something was not done: what the next submit does may have changed.
        try:
            outcome.plan = self._engine().plan_first_sync()
        except Exception:  # noqa: BLE001
            outcome.plan = None
        return outcome

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 4: review what the first sync will do, then run it."""
        errors: dict[str, str] = {}
        findings = ""
        if user_input is not None and self._plan is not None:
            try:
                async with asyncio.timeout(const.CYCLE_TIMEOUT):
                    outcome = await self.hass.async_add_executor_job(
                        self._apply, self._plan
                    )
            except TimeoutError:
                # The first sync may still finish in the background: plan
                # again when the form is next submitted.
                outcome = _ApplyOutcome(error="timeout")
            if outcome.found is not None:
                return self.async_abort(
                    reason="branch_mismatch",
                    description_placeholders={
                        "expected": self._data[CONF_BRANCH],
                        "found": outcome.found,
                    },
                )
            if outcome.error is None:
                if outcome.result is not None and outcome.result.conflicts:
                    _LOGGER.warning(
                        "First sync left %d conflict(s) to resolve",
                        len(outcome.result.conflicts),
                    )
                data = dict(self._data)
                if outcome.result is not None and outcome.result.pushed is not None:
                    data[CONF_FIRST_PUSH] = dt_util.utcnow().isoformat()
                return self.async_create_entry(
                    title=_title(self._data),
                    data=data,
                    options=self._options,
                )
            errors["base"] = outcome.error
            if outcome.result is not None:
                findings = _render_findings(outcome.result.findings)
            self._plan = outcome.plan
        elif self._plan is None:
            if error := await self._make_plan():
                errors["base"] = error
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders={**_render_plan(self._plan), "findings": findings},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the URL, branch or credentials; the repository stays put."""
        entry = self._get_reconfigure_entry()
        if entry.state is ConfigEntryState.LOADED and entry.runtime_data.paused:
            # Checking new settings contacts the remote: not while paused.
            return self.async_abort(reason="paused")
        errors: dict[str, str] = {}
        defaults: Mapping[str, Any] = entry.data
        if user_input is not None:
            try:
                data, errors = await self._validate_remote(user_input, entry)
                if not errors:
                    await self._check_branch(data[CONF_BRANCH])
                    return self.async_update_reload_and_abort(
                        entry,
                        unique_id=unique_id(data[CONF_URL], data[CONF_BRANCH]),
                        title=_title(data),
                        data_updates=data,
                    )
            except _Abort as abort:
                return self.async_abort(
                    reason=abort.reason, description_placeholders=abort.placeholders
                )
            defaults = data
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self._remote_schema(defaults),
            errors=errors,
        )


class _Abort(Exception):
    """Internal: end the flow with an abort."""

    def __init__(self, reason: str, placeholders: dict[str, str] | None = None):
        super().__init__(reason)
        self.reason = reason
        self.placeholders = placeholders


def _error_key(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, RemoteChanged):
        return "remote_changed"
    if isinstance(exc, AuthError):
        return "invalid_auth"
    if isinstance(exc, RemoteUnreachable):
        return "cannot_connect"
    if isinstance(exc, PushRejected):
        return "push_rejected"
    if isinstance(exc, LockHeld):
        return "lock_held"
    if not isinstance(exc, GitSyncError):
        _LOGGER.error("Unexpected error during the first sync", exc_info=exc)
    else:
        _LOGGER.error("First sync failed: %s", exc)
    return "unknown"


def _clean_list(values: Sequence[str] | None) -> list[str]:
    return [v.strip() for v in values or () if v and v.strip()]


def _scope_schema(defaults: Mapping[str, Any]) -> dict[vol.Marker, Any]:
    return {
        vol.Optional(CONF_INCLUDE, default=list(defaults[CONF_INCLUDE])): _TEXT_LIST,
        vol.Optional(CONF_EXCLUDE, default=list(defaults[CONF_EXCLUDE])): _TEXT_LIST,
        vol.Required(CONF_AUTHOR_NAME, default=defaults[CONF_AUTHOR_NAME]): _TEXT,
        vol.Required(CONF_AUTHOR_EMAIL, default=defaults[CONF_AUTHOR_EMAIL]): _TEXT,
    }


class GitSyncOptionsFlow(OptionsFlowWithReload):
    """Change scope, author, intervals and the secret scan; reloads on save."""

    def __init__(self) -> None:
        """Initialise the flow state."""
        self._new: dict[str, Any] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """All options on one form."""
        options = self.config_entry.options
        if user_input is not None:
            self._new = {
                CONF_INCLUDE: _clean_list(user_input.get(CONF_INCLUDE)),
                CONF_EXCLUDE: _clean_list(user_input.get(CONF_EXCLUDE)),
                CONF_AUTHOR_NAME: user_input[CONF_AUTHOR_NAME].strip(),
                CONF_AUTHOR_EMAIL: user_input[CONF_AUTHOR_EMAIL].strip(),
                CONF_DEBOUNCE: int(user_input[CONF_DEBOUNCE]),
                CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
                CONF_FETCH_INTERVAL: int(user_input[CONF_FETCH_INTERVAL]),
                CONF_SECRET_SCAN: bool(user_input[CONF_SECRET_SCAN]),
            }
            if options.get(CONF_SECRET_SCAN, True) and not self._new[CONF_SECRET_SCAN]:
                return await self.async_step_confirm_disable_secret_scan()
            return await self.async_step_confirm_scope()

        current = {
            CONF_INCLUDE: options.get(CONF_INCLUDE, DEFAULT_INCLUDE),
            CONF_EXCLUDE: options.get(CONF_EXCLUDE, ()),
            CONF_AUTHOR_NAME: options.get(CONF_AUTHOR_NAME, DEFAULT_AUTHOR_NAME),
            CONF_AUTHOR_EMAIL: options.get(CONF_AUTHOR_EMAIL, DEFAULT_AUTHOR_EMAIL),
        }
        schema = {
            **_scope_schema(current),
            vol.Required(
                CONF_DEBOUNCE, default=options.get(CONF_DEBOUNCE, DEFAULT_DEBOUNCE)
            ): _seconds(0, 3600),
            vol.Required(
                CONF_SCAN_INTERVAL,
                default=options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
            ): _seconds(30, 86400),
            vol.Required(
                CONF_FETCH_INTERVAL,
                default=options.get(CONF_FETCH_INTERVAL, DEFAULT_FETCH_INTERVAL),
            ): _seconds(60, 86400),
            vol.Required(
                CONF_SECRET_SCAN, default=options.get(CONF_SECRET_SCAN, True)
            ): BooleanSelector(),
        }
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema))

    async def async_step_confirm_disable_secret_scan(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Turning the secret scan off needs an explicit confirmation."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(CONF_CONFIRM):
                return await self.async_step_confirm_scope()
            errors[CONF_CONFIRM] = "confirm_required"
        return self.async_show_form(
            step_id="confirm_disable_secret_scan",
            data_schema=vol.Schema(
                {vol.Required(CONF_CONFIRM, default=False): BooleanSelector()}
            ),
            errors=errors,
        )

    async def async_step_confirm_scope(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """List files a wider scope would newly commit; skipped if there are none."""
        if user_input is not None:
            return self.async_create_entry(data=self._new)
        engine = SyncEngine(
            Path(self.hass.config.config_dir), build_config(self.config_entry)
        )
        paths = await self.hass.async_add_executor_job(
            engine.newly_in_scope, self._new[CONF_INCLUDE], self._new[CONF_EXCLUDE]
        )
        if not paths:
            return self.async_create_entry(data=self._new)
        return self.async_show_form(
            step_id="confirm_scope",
            data_schema=vol.Schema({}),
            description_placeholders={"paths": _bullets(paths, MAX_LISTED_CHANGES)},
        )
