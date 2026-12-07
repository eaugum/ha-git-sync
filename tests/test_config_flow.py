"""Tests for the config flow, the reconfigure step and the options flow."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from gitutil import (
    AUTHOR,
    BRANCH,
    make_remote_commit,
    remote_file,
    remote_tip,
    seed_repo,
)
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.git_sync import const
from custom_components.git_sync.config_flow import unique_id
from custom_components.git_sync.const import DEFAULT_INCLUDE, DOMAIN
from custom_components.git_sync.engine import SyncEngine
from custom_components.git_sync.errors import AuthError, RemoteUnreachable
from custom_components.git_sync.gitrepo import LocalRepo
from custom_components.git_sync.scope import Scope

SECRET = "api_key: abcdef123456\n"
COMPONENT = Path(__file__).parent.parent / "custom_components" / "git_sync"


@pytest.fixture(autouse=True)
def allow_file_urls(monkeypatch) -> None:
    """Let the flow accept `file://` remotes (local bare repositories)."""
    monkeypatch.setattr(const, "ALLOWED_URL_SCHEMES", ("https", "file"))


@pytest.fixture(autouse=True)
def use_config_dir(hass, config_dir: Path) -> None:
    hass.config.config_dir = str(config_dir)


def _url(bare: Path) -> str:
    return f"file://{bare}"


def _remote_input(bare: Path, **overrides) -> dict:
    data = {"url": _url(bare), "branch": BRANCH, "username": "", "token": "secret"}
    data.update(overrides)
    return data


def _disk(root: Path) -> dict[str, str]:
    """Every file below `root` (including `.git`) with its content hash."""
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


async def _start(hass) -> dict:
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


async def _to_confirm(hass, bare: Path, **remote) -> dict:
    """Run the flow up to (and including) showing the confirm step."""
    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _remote_input(bare, **remote)
    )
    assert result["type"] is FlowResultType.FORM, result
    assert result["step_id"] == "local_repo"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "scope"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "include": list(DEFAULT_INCLUDE),
            "exclude": [],
            "author_name": "Home Assistant",
            "author_email": "git-sync@homeassistant.local",
        },
    )
    assert result["type"] is FlowResultType.FORM, result
    assert result["step_id"] == "confirm"
    return result


async def _finish(hass, result: dict) -> dict:
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done(wait_background_tasks=True)
    return result


# -- config flow --------------------------------------------------------------


async def test_full_flow_remote_empty_creates_entry_and_pushes(
    hass, config_dir: Path, bare_remote: Path
) -> None:
    result = await _to_confirm(hass, bare_remote)
    assert "remote branch is empty" in result["description_placeholders"]["kind"]
    assert (
        "- configuration.yaml (added)"
        in (result["description_placeholders"]["will_change"])
    )

    result = await _finish(hass, result)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.unique_id == f"file://{bare_remote.with_suffix('')}#main"
    assert dict(entry.data) == {
        "url": _url(bare_remote),
        "branch": "main",
        "username": None,
        "token": "secret",
        "first_push": entry.data["first_push"],
    }
    assert dt_util.parse_datetime(entry.data["first_push"]) is not None
    assert dict(entry.options) == {
        "include": list(DEFAULT_INCLUDE),
        "exclude": [],
        "author_name": "Home Assistant",
        "author_email": "git-sync@homeassistant.local",
        "debounce": 60,
        "scan_interval": 300,
        "fetch_interval": 600,
        "secret_scan": True,
    }
    assert remote_tip(bare_remote, BRANCH) is not None
    assert remote_file(bare_remote, BRANCH, "configuration.yaml") == (
        (config_dir / "configuration.yaml").read_bytes()
    )
    assert remote_file(bare_remote, BRANCH, "secrets.yaml") is None
    assert LocalRepo.open(config_dir).current_branch() == BRANCH


async def test_first_sync_records_first_push(
    hass, config_dir: Path, bare_remote: Path, freezer
) -> None:
    freezer.move_to("2026-12-06 14:03:37+00:00")
    result = await _finish(hass, await _to_confirm(hass, bare_remote))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].data["first_push"] == "2026-12-06T14:03:37+00:00"


async def test_first_sync_without_push_records_no_first_push(
    hass, config_dir: Path, bare_remote: Path
) -> None:
    seed_repo(config_dir, bare_remote)
    result = await _finish(hass, await _to_confirm(hass, bare_remote))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "first_push" not in result["result"].data


async def test_invalid_scheme(hass, bare_remote: Path) -> None:
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _remote_input(bare_remote, url="ssh://host/repo.git")
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"url": "invalid_url"}


async def test_credentials_in_url(hass, bare_remote: Path) -> None:
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        _remote_input(bare_remote, url="https://me:hunter2@example.com/r.git"),
    )
    assert result["errors"] == {"url": "credentials_in_url"}


async def test_invalid_auth(hass, bare_remote: Path) -> None:
    result = await _start(hass)
    with patch(
        "custom_components.git_sync.config_flow.remote.ls_remote",
        side_effect=AuthError("nope"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _remote_input(bare_remote)
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_cannot_connect(hass, tmp_path: Path) -> None:
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _remote_input(tmp_path / "missing.git")
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}

    with patch(
        "custom_components.git_sync.config_flow.remote.ls_remote",
        side_effect=RemoteUnreachable("down"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _remote_input(tmp_path / "missing.git")
        )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_branch_mismatch_aborts(
    hass, config_dir: Path, bare_remote: Path
) -> None:
    repo = LocalRepo.init(config_dir, "dev")
    repo.dulwich_repo.close()
    before = _disk(config_dir)

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _remote_input(bare_remote)
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "branch_mismatch"
    assert result["description_placeholders"]["expected"] == "main"
    assert "dev" in result["description_placeholders"]["found"]
    assert _disk(config_dir) == before


async def test_existing_repo_origin_untouched(
    hass, config_dir: Path, bare_remote: Path
) -> None:
    repo = LocalRepo.init(config_dir, BRANCH)
    scope = Scope.for_repo(config_dir, DEFAULT_INCLUDE, ())
    with repo.lock() as lock:
        repo.commit_worktree(scope, repo.status(scope), AUTHOR, lock)
    config = repo.dulwich_repo.get_config()
    config.set((b"remote", b"origin"), b"url", b"https://me:pw@example.com/x.git")
    config.write_to_path()
    repo.dulwich_repo.close()
    git_config = (config_dir / ".git" / "config").read_bytes()

    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _remote_input(bare_remote)
    )
    assert result["step_id"] == "local_repo"
    state = result["description_placeholders"]["state"]
    assert "main" in state
    assert "origin" in state
    assert "https://example.com/x.git" in state
    assert "pw" not in state

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "include": list(DEFAULT_INCLUDE),
            "exclude": [],
            "author_name": "Home Assistant",
            "author_email": "git-sync@homeassistant.local",
        },
    )
    result = await _finish(hass, result)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert (config_dir / ".git" / "config").read_bytes() == git_config
    assert remote_tip(bare_remote, BRANCH) == LocalRepo.open(config_dir).head()


async def test_remote_empty_with_local_history_explains_fresh_root(
    hass, config_dir: Path, bare_remote: Path
) -> None:
    repo = LocalRepo.init(config_dir, BRANCH)
    scope = Scope.for_repo(config_dir, DEFAULT_INCLUDE, ())
    with repo.lock() as lock:
        old_head = repo.commit_worktree(scope, repo.status(scope), AUTHOR, lock)
    repo.dulwich_repo.close()

    result = await _to_confirm(hass, bare_remote)

    kind = result["description_placeholders"]["kind"]
    assert "single first commit" in kind
    assert "earlier local history stays local only" in kind

    result = await _finish(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    local = LocalRepo.open(config_dir)
    assert local.get_ref(b"refs/git_sync/pre-adopt") == old_head
    assert local.dulwich_repo[remote_tip(bare_remote, BRANCH)].parents == []
    local.dulwich_repo.close()


async def test_remote_empty_without_history_keeps_plain_text(
    hass, bare_remote: Path
) -> None:
    result = await _to_confirm(hass, bare_remote)

    kind = result["description_placeholders"]["kind"]
    assert "remote branch is empty" in kind
    assert "single first commit" not in kind


def _slow(*_args) -> None:
    time.sleep(0.5)


async def test_confirm_apply_timeout(hass, config_dir: Path, bare_remote: Path) -> None:
    result = await _to_confirm(hass, bare_remote)

    with (
        patch.object(const, "CYCLE_TIMEOUT", 0.05),
        patch.object(SyncEngine, "apply_first_sync", _slow),
    ):
        result = await _finish(hass, result)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["errors"] == {"base": "timeout"}
    assert not hass.config_entries.async_entries(DOMAIN)


async def test_confirm_plan_timeout(hass, bare_remote: Path) -> None:
    with (
        patch.object(const, "CYCLE_TIMEOUT", 0.05),
        patch.object(SyncEngine, "plan_first_sync", _slow),
    ):
        result = await _to_confirm(hass, bare_remote)

    assert result["errors"] == {"base": "timeout"}


async def test_unrelated_history_confirm_shows_overwrites(
    hass, config_dir: Path, bare_remote: Path
) -> None:
    make_remote_commit(
        bare_remote,
        BRANCH,
        {
            "configuration.yaml": b"homeassistant:\n  name: Old\n",
            "automations.yaml": b"[]\n",
            "old.yaml": b"x: 1\n",
            "notes.txt": b"out of scope\n",
        },
    )

    result = await _to_confirm(hass, bare_remote)

    placeholders = result["description_placeholders"]
    assert "no shared history" in placeholders["kind"]
    lines = placeholders["will_change"].splitlines()
    assert "- configuration.yaml (modified)" in lines
    assert "- old.yaml (deleted)" in lines
    assert not any("automations.yaml" in line for line in lines)
    assert not any("notes.txt" in line for line in lines)

    result = await _finish(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert remote_file(bare_remote, BRANCH, "old.yaml") is None
    assert remote_file(bare_remote, BRANCH, "notes.txt") == b"out of scope\n"


async def test_confirm_caps_long_change_list(
    hass, config_dir: Path, bare_remote: Path
) -> None:
    for i in range(60):
        (config_dir / f"file{i:02}.yaml").write_text(f"n: {i}\n")

    result = await _to_confirm(hass, bare_remote)

    lines = result["description_placeholders"]["will_change"].splitlines()
    assert len(lines) == 51
    assert lines[-1] == "…and 12 more"  # 62 files in scope


async def test_flow_changes_nothing_on_disk(
    hass, config_dir: Path, bare_remote: Path
) -> None:
    make_remote_commit(bare_remote, BRANCH, {"old.yaml": b"x: 1\n"})
    before = _disk(config_dir)

    result = await _to_confirm(hass, bare_remote)
    hass.config_entries.flow.async_abort(result["flow_id"])

    assert _disk(config_dir) == before
    assert not (config_dir / ".git").exists()


async def test_confirm_remote_changed(
    hass, config_dir: Path, bare_remote: Path
) -> None:
    result = await _to_confirm(hass, bare_remote)
    make_remote_commit(bare_remote, BRANCH, {"new.yaml": b"y: 2\n"})

    result = await _finish(hass, result)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["errors"] == {"base": "remote_changed"}
    assert "- new.yaml (deleted)" in result["description_placeholders"]["will_change"]

    result = await _finish(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_confirm_secrets_found(hass, config_dir: Path, bare_remote: Path) -> None:
    (config_dir / "automations.yaml").write_text(SECRET)
    result = await _to_confirm(hass, bare_remote)

    result = await _finish(hass, result)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["errors"] == {"base": "secrets_found"}
    findings = result["description_placeholders"]["findings"]
    assert "automations.yaml:1" in findings
    assert "abcdef123456" not in findings
    assert remote_tip(bare_remote, BRANCH) is None
    assert not hass.config_entries.async_entries(DOMAIN)

    (config_dir / "automations.yaml").write_text("[]\n")
    result = await _finish(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"[]\n"


async def test_single_instance_aborts(hass, bare_remote: Path) -> None:
    result = await _finish(hass, await _to_confirm(hass, bare_remote))
    assert result["type"] is FlowResultType.CREATE_ENTRY

    result = await _start(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


def test_unique_id_is_normalised() -> None:
    # With a single config entry allowed, the unique id mostly guards
    # reconfigure; check the normalisation directly.
    assert unique_id("HTTPS://GitHub.com/Me/Repo.git/", "main") == (
        "https://github.com/Me/Repo#main"
    )
    assert unique_id("https://github.com/Me/Repo", "dev") == (
        "https://github.com/Me/Repo#dev"
    )


# -- reconfigure ----------------------------------------------------------------


async def test_reconfigure_token(hass, setup_entry, bare_remote: Path) -> None:
    entry = await setup_entry()

    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _remote_input(bare_remote, url="ssh://host/r.git")
    )
    assert result["errors"] == {"url": "invalid_url"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _remote_input(bare_remote, token="new-token")
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["token"] == "new-token"
    assert entry.data["url"] == _url(bare_remote)
    assert entry.unique_id == f"file://{bare_remote.with_suffix('')}#main"


async def test_reconfigure_branch_mismatch(
    hass, setup_entry, bare_remote: Path
) -> None:
    entry = await setup_entry()
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _remote_input(bare_remote, branch="dev")
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "branch_mismatch"
    assert entry.data["branch"] == BRANCH


async def test_reconfigure_token_not_reused_for_other_host(hass) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="https://git.example.com/me/ha#main",
        data={
            "url": "https://git.example.com/me/ha.git",
            "branch": "main",
            "username": None,
            "token": "old-token",
        },
    )
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    other = {"url": "https://evil.example.net/me/ha.git", "branch": "main"}

    with patch("custom_components.git_sync.config_flow.remote.ls_remote") as ls_remote:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], other
        )
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"token": "token_required"}
        ls_remote.assert_not_called()

        with patch("custom_components.git_sync.async_setup_entry", return_value=True):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {"url": "https://GIT.example.com/me/other.git", "branch": "main"},
            )
            await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert ls_remote.call_args.args[0].token == "old-token"
    assert entry.data["token"] == "old-token"
    assert entry.data["url"] == "https://GIT.example.com/me/other.git"


# -- options flow -----------------------------------------------------------------


def _options_input(**overrides) -> dict:
    data = {
        "include": list(DEFAULT_INCLUDE),
        "exclude": [],
        "author_name": "Home Assistant",
        "author_email": "git-sync@homeassistant.local",
        "debounce": 60,
        "scan_interval": 300,
        "fetch_interval": 600,
        "secret_scan": True,
    }
    data.update(overrides)
    return data


async def test_options_simple_change_saves(hass, setup_entry) -> None:
    entry = await setup_entry()
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], _options_input(author_name="Me", debounce=30)
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["author_name"] == "Me"
    assert entry.options["debounce"] == 30
    assert isinstance(entry.options["debounce"], int)


async def test_options_disable_secret_scan_requires_confirm(hass, setup_entry) -> None:
    entry = await setup_entry()
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], _options_input(secret_scan=False)
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm_disable_secret_scan"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"confirm": False}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"confirm": "confirm_required"}
    assert entry.options.get("secret_scan", True) is True

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"confirm": True}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["secret_scan"] is False


async def test_options_widen_scope_lists_new_files(
    hass, setup_entry, config_dir: Path
) -> None:
    def prepare() -> None:
        scripts = config_dir / "scripts"
        scripts.mkdir()
        (scripts / "same.yaml").write_text("same: 1\n")
        repo = LocalRepo.open(config_dir)
        scope = Scope.for_repo(config_dir, ["scripts/same.yaml"], ())
        with repo.lock() as lock:
            repo.commit_worktree(scope, repo.status(scope), AUTHOR, lock)
        repo.dulwich_repo.close()
        (scripts / "new.yaml").write_text("new: 1\n")

    entry = await setup_entry(prepare=prepare)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    include = [*DEFAULT_INCLUDE, "scripts/**"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], _options_input(include=include)
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm_scope"
    assert result["description_placeholders"]["paths"] == "- scripts/new.yaml"
    assert entry.options.get("include") is None

    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["include"] == include


async def test_options_widen_scope_skips_confirm_when_nothing_new(
    hass, setup_entry
) -> None:
    entry = await setup_entry()
    result = await hass.config_entries.options.async_init(entry.entry_id)
    include = [*DEFAULT_INCLUDE, "scripts/**"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], _options_input(include=include)
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["include"] == include


# -- strings ------------------------------------------------------------------------


def test_translations_match_strings() -> None:
    strings = json.loads((COMPONENT / "strings.json").read_text())
    english = json.loads((COMPONENT / "translations" / "en.json").read_text())
    assert strings == english
    config = strings["config"]
    for key in (
        "invalid_url",
        "credentials_in_url",
        "invalid_auth",
        "cannot_connect",
        "remote_changed",
        "secrets_found",
        "push_rejected",
        "token_required",
    ):
        assert key in config["error"]
    for key in (
        "already_configured",
        "branch_mismatch",
        "reconfigure_successful",
        "single_instance_allowed",
    ):
        assert key in config["abort"]
    for step in ("user", "local_repo", "scope", "confirm", "reconfigure"):
        assert "title" in config["step"][step]
    for step in ("init", "confirm_disable_secret_scan", "confirm_scope"):
        assert "title" in strings["options"]["step"][step]
