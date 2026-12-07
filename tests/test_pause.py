"""Tests for the pause switch: while paused, nothing touches git or the remote."""

from __future__ import annotations

import asyncio
import threading
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from dulwich.repo import Repo
from gitutil import BRANCH, make_remote_commit, remote_file, remote_tip
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.git_sync.const import DOMAIN, Status
from custom_components.git_sync.engine import REMOTE_REF_PREFIX, SyncEngine
from custom_components.git_sync.errors import LockHeld

SWITCH = "switch.git_sync_remote_paused"
STATUS = "sensor.git_sync_remote_status"
UPDATE = "update.git_sync_remote"
TRACKING_REF = REMOTE_REF_PREFIX + BRANCH.encode()


async def advance(hass, freezer, seconds: int, step: int = 15) -> None:
    """Move time forward in poll-sized steps, letting all work finish."""
    remaining = seconds
    while remaining > 0:
        tick = min(step, remaining)
        freezer.tick(timedelta(seconds=tick))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        remaining -= tick


async def set_paused(hass, paused: bool) -> None:
    service = "turn_on" if paused else "turn_off"
    await hass.services.async_call(
        "switch", service, {"entity_id": SWITCH}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)


async def set_paused_without_waiting(hass) -> None:
    """Turn the switch on while an operation holds the lock (no block_till_done)."""
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": SWITCH}, blocking=True
    )


def local_ref(config_dir: Path, name: bytes) -> bytes | None:
    repo = Repo(str(config_dir))
    try:
        return repo.refs[name] if name in repo.refs else None
    finally:
        repo.close()


def local_head(config_dir: Path) -> bytes:
    repo = Repo(str(config_dir))
    try:
        return repo.head()
    finally:
        repo.close()


async def test_paused_makes_no_network_calls(
    hass, setup_entry, freezer, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    coordinator = entry.runtime_data
    assert hass.states.get(SWITCH).state == "off"
    await set_paused(hass, True)
    assert hass.states.get(SWITCH).state == "on"
    assert coordinator.paused is True

    tip = remote_tip(bare_remote, BRANCH)
    head = local_head(config_dir)
    tracked = local_ref(config_dir, TRACKING_REF)
    last_fetch = coordinator.data.last_fetch
    make_remote_commit(bare_remote, BRANCH, {"scripts.yaml": b"{}\n"})
    remote_after_commit = remote_tip(bare_remote, BRANCH)
    (config_dir / "automations.yaml").write_text("- id: paused\n")

    # Poll, debounce, fallback scan and the fetch interval all come due.
    await advance(hass, freezer, 700, step=15)

    for service in ("sync_now", "fetch"):
        with pytest.raises(HomeAssistantError) as err:
            await hass.services.async_call(DOMAIN, service, {}, blocking=True)
        assert err.value.translation_key == "paused"
    await hass.async_block_till_done(wait_background_tasks=True)

    assert remote_tip(bare_remote, BRANCH) == remote_after_commit != tip
    assert remote_file(bare_remote, BRANCH, "automations.yaml") != b"- id: paused\n"
    assert local_head(config_dir) == head
    assert local_ref(config_dir, TRACKING_REF) == tracked
    assert coordinator.data.last_fetch == last_fetch
    assert hass.states.get(STATUS).state == "paused"
    assert coordinator.data.status is Status.PAUSED


async def test_pause_cancels_scheduled_debounce_and_fetch(
    hass, setup_entry, freezer, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    coordinator = entry.runtime_data
    before = remote_tip(bare_remote, BRANCH)
    last_fetch = coordinator.data.last_fetch
    (config_dir / "automations.yaml").write_text("- id: queued\n")
    await advance(hass, freezer, 15)  # detected: the debounced sync is scheduled
    assert coordinator._debounce_unsub is not None
    assert coordinator._fetch_unsub is not None

    await set_paused(hass, True)
    assert coordinator._debounce_unsub is None
    assert coordinator._fetch_unsub is None

    await advance(hass, freezer, 700, step=15)

    assert remote_tip(bare_remote, BRANCH) == before
    assert coordinator.data.last_fetch == last_fetch
    assert coordinator._last_fetch == last_fetch
    assert coordinator._fetch_unsub is None


async def test_pause_survives_reload_and_first_refresh_is_quiet(
    hass, hass_storage, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    await set_paused(hass, True)
    tracked = local_ref(config_dir, TRACKING_REF)
    head = local_head(config_dir)
    make_remote_commit(bare_remote, BRANCH, {"scripts.yaml": b"{}\n"})
    (config_dir / "automations.yaml").write_text("- id: while down\n")

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass_storage[f"git_sync.state.{entry.entry_id}"]["data"]["paused"] is True
    assert hass.states.get(SWITCH).state == "on"
    assert entry.runtime_data.paused is True
    assert local_ref(config_dir, TRACKING_REF) == tracked
    assert local_head(config_dir) == head
    assert hass.states.get(STATUS).state == "paused"
    assert entry.runtime_data._fetch_unsub is None


async def test_unpause_syncs_edits_made_while_paused(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    await set_paused(hass, True)
    (config_dir / "automations.yaml").write_text("- id: later\n")

    await set_paused(hass, False)

    assert hass.states.get(SWITCH).state == "off"
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"- id: later\n"
    assert hass.states.get(STATUS).state == "in_sync"
    assert entry.runtime_data._fetch_unsub is not None


async def test_install_and_repairs_refuse_while_paused(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    await async_setup_component(hass, "repairs", {})
    (config_dir / "a.yaml").write_bytes(b"base: 1\n")
    entry = await setup_entry()
    coordinator = entry.runtime_data
    manager = repairs_flow_manager(hass)
    registry = ir.async_get(hass)

    async def assert_flow_aborts(prefix: str) -> None:
        issue_id = f"{prefix}_{entry.entry_id}"
        assert registry.async_get_issue(DOMAIN, issue_id) is not None, prefix
        result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
        assert result["type"] is FlowResultType.ABORT, prefix
        assert result["reason"] == "paused", prefix

    # Something to install: the update entity offers it.
    make_remote_commit(bare_remote, BRANCH, {"scripts.yaml": b"{}\n"})
    assert await coordinator.async_fetch() is None
    assert hass.states.get(UPDATE).state == "on"
    await set_paused(hass, True)
    tip = remote_tip(bare_remote, BRANCH)
    head = local_head(config_dir)

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            "update", "install", {"entity_id": UPDATE}, blocking=True
        )
    assert err.value.translation_key == "paused"
    assert not (config_dir / "scripts.yaml").exists()

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "restore_backup", {}, blocking=True)
    assert err.value.translation_key == "paused"

    for prefix in ("secret", "config_check_failed"):
        ir.async_create_issue(
            hass,
            DOMAIN,
            f"{prefix}_{entry.entry_id}",
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=prefix,
            data={"entry_id": entry.entry_id, "backup": None},
        )
        await assert_flow_aborts(prefix)

    await hass.async_block_till_done(wait_background_tasks=True)
    assert remote_tip(bare_remote, BRANCH) == tip
    assert local_head(config_dir) == head

    # A conflict (made while unpaused), then paused: its fix flow refuses.
    await set_paused(hass, False)
    make_remote_commit(bare_remote, BRANCH, {"a.yaml": b"a: remote\n"})
    (config_dir / "a.yaml").write_bytes(b"a: ha\n")
    await coordinator.async_sync_now()
    assert [c.path for c in coordinator.data.conflicts] == ["a.yaml"]
    await set_paused(hass, True)
    tip = remote_tip(bare_remote, BRANCH)

    await assert_flow_aborts("conflict")

    await hass.async_block_till_done(wait_background_tasks=True)
    assert remote_tip(bare_remote, BRANCH) == tip
    assert (config_dir / "a.yaml").read_bytes() == b"a: ha\n"


async def test_running_sync_finishes_but_nothing_new_starts(
    hass, setup_entry, freezer, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    coordinator = entry.runtime_data
    started = threading.Event()
    release = threading.Event()
    original_sync = SyncEngine.outgoing_sync
    calls: list[str] = []

    def blocking_sync(self):
        calls.append("sync")
        started.set()
        assert release.wait(10)
        return original_sync(self)

    (config_dir / "automations.yaml").write_text("- id: running\n")
    with patch.object(SyncEngine, "outgoing_sync", blocking_sync):
        try:
            first = hass.async_create_task(coordinator.async_sync_now())
            assert await hass.async_add_executor_job(started.wait, 10)
            # Queued behind the running sync, and a retry flagged for the poll.
            second = hass.async_create_task(coordinator.async_sync_now())
            coordinator._retry_sync = True

            async with asyncio.timeout(10):
                await set_paused_without_waiting(hass)
            assert coordinator.paused is True
            assert coordinator._retry_sync is False
        finally:
            release.set()

        async with asyncio.timeout(10):
            assert await first is None
            assert await second == "Git Sync is paused"
        await hass.async_block_till_done(wait_background_tasks=True)
        await advance(hass, freezer, 30)

    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"- id: running\n"
    assert calls == ["sync"]
    assert coordinator._retry_sync is False
    assert hass.states.get(STATUS).state == "paused"


async def test_reconfigure_refuses_while_paused(
    hass, setup_entry, bare_remote: Path
) -> None:
    entry = await setup_entry()
    new_remote = {"url": str(bare_remote), "branch": BRANCH, "token": "new"}
    with patch("custom_components.git_sync.config_flow.remote.ls_remote") as ls_remote:
        # Paused before the flow starts: it aborts at once.
        await set_paused(hass, True)
        result = await entry.start_reconfigure_flow(hass)
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "paused"

        # Paused while the form is open: the submit aborts, nothing is checked.
        await set_paused(hass, False)
        result = await entry.start_reconfigure_flow(hass)
        assert result["type"] is FlowResultType.FORM
        await set_paused(hass, True)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], new_remote
        )
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "paused"

        ls_remote.assert_not_called()
    assert entry.data["token"] is None


PENDING = "sensor.git_sync_remote_pending_changes"
LAST_ERROR = "sensor.git_sync_remote_last_error"


async def test_sensors_stay_current_while_paused(
    hass, setup_entry, freezer, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    await set_paused(hass, True)
    tip = remote_tip(bare_remote, BRANCH)
    head = local_head(config_dir)
    tracked = local_ref(config_dir, TRACKING_REF)
    assert hass.states.get(PENDING).state == "0"
    (config_dir / "automations.yaml").write_text("- id: paused edit\n")

    await advance(hass, freezer, 30)  # change poll ticks only

    state = hass.states.get(PENDING)
    assert state.state == "1"
    assert state.attributes["files"] == ["automations.yaml"]
    assert hass.states.get(STATUS).state == "paused"
    assert entry.runtime_data._debounce_unsub is None
    assert remote_tip(bare_remote, BRANCH) == tip
    assert local_head(config_dir) == head
    assert local_ref(config_dir, TRACKING_REF) == tracked


async def test_fallback_scan_refreshes_while_paused(
    hass, setup_entry, freezer, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    await set_paused(hass, True)
    tip = remote_tip(bare_remote, BRANCH)
    # A branch switch in a terminal changes no file, so only the scan sees it.
    repo = Repo(str(config_dir))
    try:
        repo.refs[b"refs/heads/other"] = repo.refs[b"HEAD"]
        repo.refs.set_symbolic_ref(b"HEAD", b"refs/heads/other")
    finally:
        repo.close()
    await advance(hass, freezer, 15)
    assert "other" not in (entry.runtime_data.data.error or "")

    await advance(hass, freezer, 300)  # the fallback scan comes due

    assert "other" in entry.runtime_data.data.error
    assert "other" in hass.states.get(LAST_ERROR).state
    assert hass.states.get(STATUS).state == "paused"
    assert remote_tip(bare_remote, BRANCH) == tip


async def test_unpause_while_index_locked_shows_unpaused_status(
    hass, setup_entry, config_dir: Path
) -> None:
    entry = await setup_entry()
    await set_paused(hass, True)
    assert hass.states.get(STATUS).state == "paused"

    with patch.object(SyncEngine, "outgoing_sync", side_effect=LockHeld("locked")):
        await set_paused(hass, False)

    assert hass.states.get(SWITCH).state == "off"
    assert entry.runtime_data.data.status is Status.IN_SYNC
    assert hass.states.get(STATUS).state == "in_sync"


async def test_reload_while_paused_never_shows_in_sync(
    hass, setup_entry, config_dir: Path
) -> None:
    entry = await setup_entry()
    await set_paused(hass, True)
    seen: list[str] = []

    @callback
    def _record(event) -> None:
        if event.data["entity_id"] == STATUS and event.data["new_state"]:
            seen.append(event.data["new_state"].state)

    unsub = hass.bus.async_listen("state_changed", _record)
    try:
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    finally:
        unsub()

    assert "paused" in seen
    assert "in_sync" not in seen
