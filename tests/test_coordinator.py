"""Tests for the coordinator: change detection, debounce, status and issues."""

from __future__ import annotations

import asyncio
import shutil
import threading
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from dulwich.repo import Repo
from gitutil import BRANCH, make_bare, make_remote_commit, remote_file, remote_tip
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.git_sync.const import DOMAIN, Status
from custom_components.git_sync.engine import SyncEngine
from custom_components.git_sync.errors import AuthError

SECRET = "api_key: abcdef123456\n"


async def advance(hass, freezer, seconds: int, step: int = 15) -> None:
    """Move time forward in poll-sized steps, letting all work finish."""
    remaining = seconds
    while remaining > 0:
        tick = min(step, remaining)
        freezer.tick(timedelta(seconds=tick))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        remaining -= tick


def issue(hass, prefix: str, entry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{prefix}_{entry.entry_id}")


async def test_file_change_pushed_after_debounce(
    hass, setup_entry, config_dir: Path, bare_remote: Path, freezer
) -> None:
    entry = await setup_entry()
    events = async_capture_events(hass, "git_sync_pushed")
    before = remote_tip(bare_remote, BRANCH)
    content = b"- id: one\n  alias: One\n"
    (config_dir / "automations.yaml").write_bytes(content)

    await advance(hass, freezer, 15)
    assert remote_tip(bare_remote, BRANCH) == before
    assert events == []

    await advance(hass, freezer, 60)
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == content
    tip = remote_tip(bare_remote, BRANCH)
    assert tip != before
    assert len(events) == 1
    assert events[0].data == {
        "entry_id": entry.entry_id,
        "sha": tip.decode(),
        "files": ["automations.yaml"],
    }
    data = entry.runtime_data.data
    assert data.status is Status.IN_SYNC
    assert data.head == tip.decode()
    assert data.remote_tip == tip.decode()
    assert data.last_push is not None
    assert data.last_fetch is not None
    assert data.error is None


async def test_repeated_edits_restart_debounce(
    hass, setup_entry, config_dir: Path, bare_remote: Path, freezer
) -> None:
    await setup_entry()
    events = async_capture_events(hass, "git_sync_pushed")
    before = remote_tip(bare_remote, BRANCH)
    target = config_dir / "automations.yaml"

    target.write_text("- id: one\n")
    await advance(hass, freezer, 30)  # detected at 15 s, due at 75 s
    target.write_text("- id: one\n- id: two\n")
    await advance(hass, freezer, 45)  # detected at 45 s, now due at 105 s
    assert remote_tip(bare_remote, BRANCH) == before
    assert events == []

    await advance(hass, freezer, 30)
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == (
        b"- id: one\n- id: two\n"
    )
    assert len(events) == 1


async def test_status_blocked_secret_and_issue_created(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    coordinator = entry.runtime_data
    before = remote_tip(bare_remote, BRANCH)
    (config_dir / "automations.yaml").write_text(SECRET)

    await coordinator.async_sync_now()

    assert coordinator.data.status is Status.BLOCKED_SECRET
    assert [f.path for f in coordinator.data.findings] == ["automations.yaml"]
    assert remote_tip(bare_remote, BRANCH) == before
    found = issue(hass, "secret", entry)
    assert found is not None
    assert found.is_fixable
    assert found.translation_key == "secret"
    assert found.data == {"entry_id": entry.entry_id}

    (config_dir / "automations.yaml").write_text("[]\n# fixed\n")
    await coordinator.async_sync_now()

    assert coordinator.data.status is Status.IN_SYNC
    assert coordinator.data.findings == ()
    assert issue(hass, "secret", entry) is None


async def test_denied_tracked_notice_only_after_the_commit(
    hass, setup_entry, config_dir: Path
) -> None:
    def track_secrets() -> None:
        from gitutil import AUTHOR

        from custom_components.git_sync.gitrepo import LocalRepo

        repo = LocalRepo.open(config_dir)
        head = repo.head()
        sha = repo.write_commit(
            head, {"secrets.yaml": b"wifi: hunter2\n"}, [head], AUTHOR, "oops"
        )
        repo.set_ref(b"refs/heads/main", sha)
        repo.dulwich_repo.close()
        (config_dir / "automations.yaml").write_text(SECRET)

    entry = await setup_entry(prepare=track_secrets)
    coordinator = entry.runtime_data
    await coordinator.async_sync_now()

    assert coordinator.data.status is Status.BLOCKED_SECRET
    assert issue(hass, "denied_tracked", entry) is None

    (config_dir / "automations.yaml").write_text("[]\n")
    await coordinator.async_sync_now()

    assert coordinator.data.status is Status.IN_SYNC
    assert issue(hass, "denied_tracked", entry) is not None


async def test_status_conflict_and_issue_created(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    coordinator = entry.runtime_data
    make_remote_commit(
        bare_remote, BRANCH, {"configuration.yaml": b"homeassistant:\n  name: R\n"}
    )
    (config_dir / "configuration.yaml").write_text("homeassistant:\n  name: L\n")

    await coordinator.async_sync_now()

    assert coordinator.data.status is Status.CONFLICT
    assert [c.path for c in coordinator.data.conflicts] == ["configuration.yaml"]
    found = issue(hass, "conflict", entry)
    assert found is not None
    assert found.is_fixable
    assert found.translation_key == "conflict"


async def test_push_rejected_raises_issue(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    coordinator = entry.runtime_data
    shutil.rmtree(bare_remote)
    make_bare(bare_remote)
    make_remote_commit(bare_remote, BRANCH, {"configuration.yaml": b"x: 1\n"})
    (config_dir / "automations.yaml").write_text("- id: one\n")

    await coordinator.async_sync_now()

    assert coordinator.data.status is Status.ERROR
    assert "unrelated" in coordinator.data.error
    found = issue(hass, "push_rejected", entry)
    assert found is not None
    assert found.severity is ir.IssueSeverity.ERROR
    assert not found.is_fixable

    # A fetch alone does not clear a rejected push.
    await coordinator.async_fetch()
    assert coordinator.data.status is Status.ERROR
    assert issue(hass, "push_rejected", entry) is not None


async def test_auth_issue_after_three_failures(hass, setup_entry) -> None:
    entry = await setup_entry()
    coordinator = entry.runtime_data
    fail = AuthError("the remote rejected the credentials (HTTP 401)")

    with patch("custom_components.git_sync.remote.fetch", side_effect=fail):
        await coordinator.async_fetch()
        await coordinator.async_fetch()
        assert issue(hass, "auth_failed", entry) is None
        await coordinator.async_fetch()

    assert coordinator.data.status is Status.ERROR
    assert "credentials" in coordinator.data.error
    found = issue(hass, "auth_failed", entry)
    assert found is not None
    assert found.translation_key == "auth_failed"

    await coordinator.async_fetch()
    assert coordinator.data.status is Status.IN_SYNC
    assert coordinator.data.error is None
    assert issue(hass, "auth_failed", entry) is None


async def test_fetch_backoff_doubles_and_resets(
    hass, setup_entry, bare_remote: Path, freezer
) -> None:
    entry = await setup_entry(fetch_interval=600, scan_interval=86400)
    coordinator = entry.runtime_data
    calls: list[str] = []
    original = SyncEngine.fetch

    def failing(self):
        calls.append("fetch")
        raise AuthError("rejected")

    with patch.object(SyncEngine, "fetch", failing):
        await advance(hass, freezer, 600, step=600)
        assert calls == ["fetch"]
        await advance(hass, freezer, 600, step=600)
        assert calls == ["fetch"]  # next attempt only after 1200 s
        await advance(hass, freezer, 600, step=600)
        assert calls == ["fetch", "fetch"]

    def ok(self):
        calls.append("ok")
        return original(self)

    with patch.object(SyncEngine, "fetch", ok):
        await advance(hass, freezer, 2400, step=600)
        assert calls[2:] == ["ok"]  # after 2400 s, then back to 600 s
        await advance(hass, freezer, 600, step=600)
        assert calls[2:] == ["ok", "ok"]
    assert coordinator.data.status is Status.IN_SYNC


async def test_branch_switch_stops_syncing_with_issue(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    coordinator = entry.runtime_data
    before = remote_tip(bare_remote, BRANCH)
    repo = Repo(str(config_dir))
    try:
        repo.refs[b"refs/heads/other"] = repo.refs[b"HEAD"]
        repo.refs.set_symbolic_ref(b"HEAD", b"refs/heads/other")
    finally:
        repo.close()
    (config_dir / "automations.yaml").write_text("- id: one\n")

    await coordinator.async_sync_now()

    assert coordinator.data.status is Status.ERROR
    assert "other" in coordinator.data.error
    assert "paused" not in coordinator.data.error
    assert remote_tip(bare_remote, BRANCH) == before
    assert issue(hass, "branch_mismatch", entry) is not None

    repo = Repo(str(config_dir))
    try:
        repo.refs.set_symbolic_ref(b"HEAD", b"refs/heads/" + BRANCH.encode())
    finally:
        repo.close()
    await coordinator.async_sync_now()

    assert coordinator.data.status is Status.IN_SYNC
    assert issue(hass, "branch_mismatch", entry) is None
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"- id: one\n"


async def test_lock_held_skips_cycle_then_reports_stale_lock(
    hass, setup_entry, config_dir: Path, bare_remote: Path, freezer
) -> None:
    entry = await setup_entry()
    coordinator = entry.runtime_data
    before = remote_tip(bare_remote, BRANCH)
    lock = config_dir / ".git" / "index.lock"
    lock.write_bytes(b"")
    (config_dir / "automations.yaml").write_text("- id: one\n")

    await advance(hass, freezer, 75)

    # A short-lived lock is normal: skipped quietly and retried.
    assert remote_tip(bare_remote, BRANCH) == before
    assert coordinator.data.status is Status.IN_SYNC
    assert coordinator.data.error is None
    assert issue(hass, "stale_lock", entry) is None

    await advance(hass, freezer, 540)  # 615 s after the edit, ~555 s locked

    assert issue(hass, "stale_lock", entry) is None
    assert coordinator.data.status is Status.IN_SYNC

    await advance(hass, freezer, 90)  # locked for more than 600 s

    assert coordinator.data.status is Status.ERROR
    assert "index.lock" in coordinator.data.error
    found = issue(hass, "stale_lock", entry)
    assert found is not None
    assert found.severity is ir.IssueSeverity.ERROR
    assert not found.is_fixable
    assert found.translation_placeholders["path"] == str(lock)
    assert remote_tip(bare_remote, BRANCH) == before

    lock.unlink()
    await advance(hass, freezer, 15)

    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"- id: one\n"
    assert issue(hass, "stale_lock", entry) is None
    assert coordinator.data.status is Status.IN_SYNC
    assert coordinator.data.error is None


async def test_stale_lock_timer_resets_when_lock_is_got(
    hass, setup_entry, config_dir: Path, freezer
) -> None:
    entry = await setup_entry()
    coordinator = entry.runtime_data
    lock = config_dir / ".git" / "index.lock"
    lock.write_bytes(b"")
    (config_dir / "automations.yaml").write_text("- id: one\n")
    await advance(hass, freezer, 500)
    lock.unlink()
    await advance(hass, freezer, 15)  # a sync gets the lock
    lock.write_bytes(b"")
    (config_dir / "automations.yaml").write_text("- id: two\n")

    await advance(hass, freezer, 500)  # locked again, but not for 600 s

    assert issue(hass, "stale_lock", entry) is None
    assert coordinator.data.status is Status.IN_SYNC


async def test_engine_runs_in_executor(
    hass, setup_entry, config_dir: Path, freezer
) -> None:
    calls: list[tuple[str, bool]] = []

    def in_event_loop() -> bool:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False
        return True

    def wrap(name: str):
        original = getattr(SyncEngine, name)

        def wrapper(self, *args, **kwargs):
            on_loop = in_event_loop() or threading.current_thread() is (
                threading.main_thread()
            )
            calls.append((name, on_loop))
            return original(self, *args, **kwargs)

        return wrapper

    names = ("outgoing_sync", "fetch", "snapshot", "incoming", "conflicts")
    with patch.multiple(SyncEngine, **{name: wrap(name) for name in names}):
        entry = await setup_entry()
        (config_dir / "automations.yaml").write_text("- id: one\n")
        await advance(hass, freezer, 75)
        await entry.runtime_data.async_fetch()

    assert {name for name, _ in calls} == set(names)
    assert [c for c in calls if c[1]] == []


async def test_unload_cancels_timers(
    hass, setup_entry, config_dir: Path, bare_remote: Path, freezer
) -> None:
    entry = await setup_entry()
    before = remote_tip(bare_remote, BRANCH)
    calls: list[str] = []

    def record(name: str):
        def wrapper(self, *args, **kwargs):
            calls.append(name)
            raise AssertionError(f"{name} called after unload")

        return wrapper

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED

    with patch.multiple(
        SyncEngine,
        snapshot=record("snapshot"),
        outgoing_sync=record("outgoing_sync"),
        fetch=record("fetch"),
    ):
        (config_dir / "automations.yaml").write_text("- id: one\n")
        await advance(hass, freezer, 3600, step=300)

    assert calls == []
    assert remote_tip(bare_remote, BRANCH) == before


async def test_edit_present_at_setup_is_pushed_on_startup(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    events = async_capture_events(hass, "git_sync_pushed")

    entry = await setup_entry(
        prepare=lambda: (config_dir / "automations.yaml").write_text("- id: x\n")
    )

    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"- id: x\n"
    assert len(events) == 1
    assert entry.runtime_data.data.status is Status.IN_SYNC


async def test_fetch_timer_survives_unexpected_error(
    hass, setup_entry, freezer
) -> None:
    await setup_entry(fetch_interval=600, scan_interval=86400)
    calls: list[str] = []

    def broken(self):
        calls.append("fetch")
        raise RuntimeError("boom")

    with patch.object(SyncEngine, "fetch", broken):
        await advance(hass, freezer, 600, step=600)
        assert calls == ["fetch"]
        await advance(hass, freezer, 600, step=600)
        assert calls == ["fetch", "fetch"]


async def test_timed_out_operation_blocks_engine_until_done(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    coordinator = entry.runtime_data
    events = async_capture_events(hass, "git_sync_pushed")
    release = threading.Event()
    original_sync = SyncEngine.outgoing_sync
    original_fetch = SyncEngine.fetch
    fetches: list[str] = []

    def slow_sync(self):
        assert release.wait(10)
        return original_sync(self)

    def counting_fetch(self):
        fetches.append("fetch")
        return original_fetch(self)

    (config_dir / "automations.yaml").write_text("- id: late\n")
    with (
        patch("custom_components.git_sync.coordinator.CYCLE_TIMEOUT", 0.05),
        patch.object(SyncEngine, "outgoing_sync", slow_sync),
        patch.object(SyncEngine, "fetch", counting_fetch),
    ):
        await coordinator.async_sync_now()
        assert coordinator.data.status is Status.ERROR
        assert "still running" in coordinator.data.error

        await coordinator.async_fetch()
        assert fetches == []
        assert events == []

        release.set()
        await hass.async_block_till_done(wait_background_tasks=True)

        assert remote_file(bare_remote, BRANCH, "automations.yaml") == (b"- id: late\n")
        assert len(events) == 1
        assert coordinator.data.status is Status.IN_SYNC
        assert coordinator.data.last_push is not None

        await coordinator.async_fetch()
        assert fetches == ["fetch"]
