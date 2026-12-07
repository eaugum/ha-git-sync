"""Tests for the coordinator's persisted state (last push/fetch, first push)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from gitutil import seed_repo
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.git_sync.const import DOMAIN
from custom_components.git_sync.coordinator import GitSyncCoordinator

LAST_PUSH = "sensor.git_sync_remote_last_push"
LAST_FETCH = "sensor.git_sync_remote_last_fetch"


async def test_last_push_and_fetch_survive_reload(
    hass, hass_storage, setup_entry, freezer, config_dir: Path
) -> None:
    freezer.move_to("2026-12-05 10:00:00+00:00")
    entry = await setup_entry()
    freezer.move_to("2026-12-05 10:05:00+00:00")
    (config_dir / "automations.yaml").write_text("- id: local\n")
    assert await entry.runtime_data.async_sync_now() is None
    assert hass.states.get(LAST_PUSH).state == "2026-12-05T10:05:00+00:00"
    assert hass.states.get(LAST_FETCH).state == "2026-12-05T10:05:00+00:00"

    # Unloading flushes the state: the store holds both pre-reload values.
    freezer.move_to("2026-12-05 11:00:00+00:00")
    assert await hass.config_entries.async_unload(entry.entry_id)
    stored = hass_storage[f"git_sync.state.{entry.entry_id}"]["data"]
    assert stored["last_push"] == "2026-12-05T10:05:00+00:00"
    assert stored["last_fetch"] == "2026-12-05T10:05:00+00:00"

    # Loading alone (no first refresh) restores both.
    coordinator = GitSyncCoordinator(hass, entry)
    await coordinator.async_load_state()
    assert coordinator._last_push == datetime(2026, 12, 5, 10, 5, tzinfo=UTC)
    assert coordinator._last_fetch == datetime(2026, 12, 5, 10, 5, tzinfo=UTC)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(LAST_PUSH).state == "2026-12-05T10:05:00+00:00"


async def test_first_sync_push_is_shown(
    hass: HomeAssistant, config_dir: Path, bare_remote: Path
) -> None:
    seed_repo(config_dir, bare_remote)
    hass.config.config_dir = str(config_dir)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="remote",
        data={
            "url": str(bare_remote),
            "branch": "main",
            "username": None,
            "token": None,
            "first_push": "2026-12-06T14:03:37+00:00",
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get(LAST_PUSH).state == "2026-12-06T14:03:37+00:00"


async def test_state_store_missing_or_garbage_uses_defaults(
    hass, hass_storage, config_dir: Path, bare_remote: Path
) -> None:
    seed_repo(config_dir, bare_remote)
    hass.config.config_dir = str(config_dir)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="remote",
        data={
            "url": str(bare_remote),
            "branch": "main",
            "username": None,
            "token": None,
        },
    )
    entry.add_to_hass(hass)
    hass_storage[f"git_sync.state.{entry.entry_id}"] = {
        "version": 1,
        "data": "garbage",
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.runtime_data._paused is False
    assert hass.states.get(LAST_PUSH).state == "unknown"


async def test_state_store_bad_fields_use_defaults(
    hass, hass_storage, config_dir: Path, bare_remote: Path
) -> None:
    seed_repo(config_dir, bare_remote)
    hass.config.config_dir = str(config_dir)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="remote",
        data={
            "url": str(bare_remote),
            "branch": "main",
            "username": None,
            "token": None,
        },
    )
    entry.add_to_hass(hass)
    hass_storage[f"git_sync.state.{entry.entry_id}"] = {
        "version": 1,
        "data": {"paused": "yes", "last_push": 5, "last_fetch": "not a date"},
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.runtime_data._paused is False
    assert hass.states.get(LAST_PUSH).state == "unknown"


async def test_remove_entry_deletes_state_store(
    hass, hass_storage, setup_entry, config_dir: Path
) -> None:
    entry = await setup_entry()
    key = f"git_sync.state.{entry.entry_id}"
    assert await hass.config_entries.async_unload(entry.entry_id)  # flushes
    assert key in hass_storage

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage
