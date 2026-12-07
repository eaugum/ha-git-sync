"""Tests for the last push, last fetch and status sensors."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from gitutil import BRANCH, make_remote_commit, remote_file
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.helpers import entity_registry as er

from custom_components.git_sync.const import Status
from custom_components.git_sync.coordinator import GitSyncData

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
