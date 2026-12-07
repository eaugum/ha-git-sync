"""Tests for the last push, last fetch and status sensors."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from gitutil import BRANCH, make_remote_commit, remote_file
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.git_sync.const import Status
from custom_components.git_sync.coordinator import GitSyncData
from custom_components.git_sync.engine import SyncEngine
from custom_components.git_sync.errors import RemoteUnreachable

LAST_PUSH = "sensor.git_sync_remote_last_push"
LAST_FETCH = "sensor.git_sync_remote_last_fetch"
STATUS = "sensor.git_sync_remote_status"


async def test_sensors_created_with_ids(hass, setup_entry) -> None:
    entry = await setup_entry()
    registry = er.async_get(hass)
    update = registry.async_get("update.git_sync_remote")

    for entity_id, key in (
        (LAST_PUSH, "last_push"),
        (LAST_FETCH, "last_fetch"),
        (STATUS, "status"),
    ):
        registry_entry = registry.async_get(entity_id)
        assert registry_entry is not None, entity_id
        assert registry_entry.unique_id == f"{entry.entry_id}_{key}"
        assert registry_entry.device_id == update.device_id
        assert hass.states.get(entity_id) is not None

    assert hass.states.get(LAST_PUSH).attributes["device_class"] == "timestamp"
    assert hass.states.get(LAST_FETCH).attributes["device_class"] == "timestamp"


async def test_status_sensor_enum_options(hass, setup_entry) -> None:
    entry = await setup_entry()
    state = hass.states.get(STATUS)
    assert state.state == "in_sync"
    assert state.attributes["device_class"] == SensorDeviceClass.ENUM
    assert state.attributes["options"] == [
        "in_sync",
        "pushing",
        "incoming",
        "conflict",
        "blocked_secret",
        "error",
        "paused",
    ]
    assert state.attributes["options"] == [s.value for s in Status]

    entry.runtime_data.async_set_updated_data(GitSyncData(status=Status.CONFLICT))
    assert hass.states.get(STATUS).state == "conflict"


async def test_last_push_updates_after_push(
    hass, setup_entry, freezer, config_dir: Path, bare_remote: Path
) -> None:
    freezer.move_to("2026-12-05 10:00:00+00:00")
    entry = await setup_entry()
    # The seeded repository is already pushed: the first sync only fetched.
    assert hass.states.get(LAST_PUSH).state == "unknown"
    assert hass.states.get(LAST_FETCH).state == "2026-12-05T10:00:00+00:00"

    freezer.move_to("2026-12-05 10:05:00+00:00")
    (config_dir / "automations.yaml").write_text("- id: local\n")
    assert await entry.runtime_data.async_sync_now() is None

    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"- id: local\n"
    assert hass.states.get(LAST_PUSH).state == "2026-12-05T10:05:00+00:00"
    assert entry.runtime_data.data.last_push == datetime(2026, 12, 5, 10, 5, tzinfo=UTC)

    freezer.move_to("2026-12-05 10:07:00+00:00")
    make_remote_commit(bare_remote, BRANCH, {"scripts.yaml": b"{}\n"})
    await entry.runtime_data.async_fetch()
    assert hass.states.get(LAST_FETCH).state == "2026-12-05T10:07:00+00:00"
    assert hass.states.get(LAST_PUSH).state == "2026-12-05T10:05:00+00:00"
    assert hass.states.get(STATUS).state == "incoming"


NEW_KEYS = (
    "incoming_commits",
    "pending_changes",
    "conflicts",
    "secret_findings",
    "next_push",
    "last_error",
    "local_commit",
    "remote_commit",
)


def sensor_id(key: str) -> str:
    return f"sensor.git_sync_remote_{key}"


async def test_new_sensors_created_with_ids(hass, setup_entry) -> None:
    entry = await setup_entry()
    registry = er.async_get(hass)
    device_id = registry.async_get("update.git_sync_remote").device_id

    for key in NEW_KEYS:
        registry_entry = registry.async_get(sensor_id(key))
        assert registry_entry is not None, key
        assert registry_entry.unique_id == f"{entry.entry_id}_{key}"
        assert registry_entry.device_id == device_id
        assert hass.states.get(sensor_id(key)) is not None
    problem = registry.async_get("binary_sensor.git_sync_remote_problem")
    assert problem is not None
    assert problem.unique_id == f"{entry.entry_id}_problem"
    assert problem.device_id == device_id

    for key in ("last_error", "local_commit", "remote_commit"):
        assert registry.async_get(sensor_id(key)).entity_category == "diagnostic"
    assert hass.states.get(sensor_id("next_push")).attributes["device_class"] == (
        "timestamp"
    )
    for key in ("incoming_commits", "pending_changes", "conflicts", "secret_findings"):
        attrs = hass.states.get(sensor_id(key)).attributes
        assert attrs["state_class"] == "measurement"
        assert "unit_of_measurement" not in attrs


async def test_incoming_commits_and_files(hass, setup_entry, bare_remote: Path) -> None:
    entry = await setup_entry()
    assert hass.states.get(sensor_id("incoming_commits")).state == "0"
    make_remote_commit(bare_remote, BRANCH, {"a.yaml": b"a: 1\n"})
    make_remote_commit(bare_remote, BRANCH, {"b.yaml": b"b: 1\n"})
    await entry.runtime_data.async_fetch()

    state = hass.states.get(sensor_id("incoming_commits"))
    assert state.state == "2"
    assert state.attributes["files"] == ["a.yaml", "b.yaml"]


async def test_pending_changes_counts_unsynced_edits(
    hass, setup_entry, config_dir: Path
) -> None:
    entry = await setup_entry(debounce=3600)
    assert hass.states.get(sensor_id("pending_changes")).state == "0"
    (config_dir / "a.yaml").write_text("a: 1\n")
    await entry.runtime_data.async_refresh()

    state = hass.states.get(sensor_id("pending_changes"))
    assert state.state == "1"
    assert state.attributes["files"] == ["a.yaml"]

    await entry.runtime_data.async_sync_now()
    assert hass.states.get(sensor_id("pending_changes")).state == "0"


async def test_pending_changes_update_on_poll_before_push(
    hass, setup_entry, freezer, config_dir: Path, bare_remote: Path
) -> None:
    await setup_entry(debounce=3600)
    (config_dir / "a.yaml").write_text("a: 1\n")

    freezer.tick(timedelta(seconds=15))  # one change poll tick, no manual refresh
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    state = hass.states.get(sensor_id("pending_changes"))
    assert state.state == "1"
    assert state.attributes["files"] == ["a.yaml"]
    assert hass.states.get(sensor_id("next_push")).state != "unknown"
    assert remote_file(bare_remote, BRANCH, "a.yaml") is None


async def test_pending_files_attribute_capped_at_50(
    hass, setup_entry, config_dir: Path
) -> None:
    entry = await setup_entry(debounce=3600)
    for i in range(60):
        (config_dir / f"f{i:02}.yaml").write_text(f"v: {i}\n")
    await entry.runtime_data.async_refresh()

    state = hass.states.get(sensor_id("pending_changes"))
    assert state.state == "60"
    assert len(state.attributes["files"]) == 50


async def test_next_push_set_while_debounce_pending(
    hass, setup_entry, freezer, config_dir: Path
) -> None:
    freezer.move_to("2026-12-05 10:00:00+00:00")
    entry = await setup_entry()
    assert hass.states.get(sensor_id("next_push")).state == "unknown"
    (config_dir / "a.yaml").write_text("a: 1\n")
    freezer.tick(timedelta(seconds=15))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get(sensor_id("next_push")).state == "2026-12-05T10:01:15+00:00"

    for _ in range(4):
        freezer.tick(timedelta(seconds=15))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(sensor_id("next_push")).state == "unknown"
    assert entry.runtime_data.data.next_push is None


async def test_next_push_cleared_when_paused(
    hass, setup_entry, freezer, config_dir: Path
) -> None:
    entry = await setup_entry()
    (config_dir / "a.yaml").write_text("a: 1\n")
    freezer.tick(timedelta(seconds=15))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(sensor_id("next_push")).state != "unknown"

    await entry.runtime_data.async_set_paused(True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(sensor_id("next_push")).state == "unknown"


async def test_commit_summary_sensors(hass, setup_entry, bare_remote: Path) -> None:
    entry = await setup_entry()
    data = entry.runtime_data.data
    local = hass.states.get(sensor_id("local_commit")).state
    assert local.startswith(f"{data.head[:7]} ")
    assert len(local) > 8
    assert hass.states.get(sensor_id("remote_commit")).state.startswith(
        f"{data.remote_tip[:7]} "
    )

    make_remote_commit(bare_remote, BRANCH, {"a.yaml": b"a: 1\n"}, message="Add a\n\nx")
    await entry.runtime_data.async_fetch()
    assert hass.states.get(sensor_id("remote_commit")).state.endswith(" Add a")


async def test_last_error_sensor(hass, setup_entry, config_dir: Path) -> None:
    entry = await setup_entry()
    assert hass.states.get(sensor_id("last_error")).state == "unknown"
    (config_dir / "a.yaml").write_text("a: 1\n")
    with patch.object(
        SyncEngine, "outgoing_sync", side_effect=RemoteUnreachable("down")
    ):
        await entry.runtime_data.async_sync_now()
    assert "down" in hass.states.get(sensor_id("last_error")).state


async def test_long_text_states_capped_at_255(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    long = "x" * 400
    (config_dir / "a.yaml").write_text("a: 1\n")
    with patch.object(SyncEngine, "outgoing_sync", side_effect=RemoteUnreachable(long)):
        await entry.runtime_data.async_sync_now()
    state = hass.states.get(sensor_id("last_error"))
    assert len(state.state) == 255
    assert long in state.attributes["message"]

    make_remote_commit(bare_remote, BRANCH, {"b.yaml": b"b: 1\n"}, message=long)
    await entry.runtime_data.async_fetch()
    state = hass.states.get(sensor_id("remote_commit"))
    assert state.state != "unknown"
    assert len(state.state) == 255
