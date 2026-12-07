"""Tests for the push delay and fetch interval number entities."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from gitutil import BRANCH, make_remote_commit, remote_file
from pytest_homeassistant_custom_component.common import async_fire_time_changed

DEBOUNCE = "number.git_sync_remote_debounce"
FETCH_INTERVAL = "number.git_sync_remote_fetch_interval"
PAUSED = "switch.git_sync_remote_paused"
NEXT_PUSH = "sensor.git_sync_remote_next_push"
UPDATE = "update.git_sync_remote"


async def advance(hass, freezer, seconds: int, step: int = 15) -> None:
    """Move time forward in poll-sized steps, letting all work finish."""
    remaining = seconds
    while remaining > 0:
        tick = min(step, remaining)
        freezer.tick(timedelta(seconds=tick))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        remaining -= tick


async def set_value(hass, entity_id: str, value: float) -> None:
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_debounce_number_applies_live_and_persists(
    hass, freezer, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    coordinator = entry.runtime_data
    assert float(hass.states.get(DEBOUNCE).state) == 60

    await set_value(hass, DEBOUNCE, 120)
    assert entry.options["debounce"] == 120
    assert entry.runtime_data is coordinator  # no reload
    assert float(hass.states.get(DEBOUNCE).state) == 120

    (config_dir / "automations.yaml").write_text("- id: one\n")
    await advance(hass, freezer, 60)
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"[]\n"
    await advance(hass, freezer, 90)
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"- id: one\n"

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert float(hass.states.get(DEBOUNCE).state) == 120


async def test_debounce_change_rearms_pending_push(
    hass, freezer, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    (config_dir / "automations.yaml").write_text("- id: one\n")
    await advance(hass, freezer, 15)  # detected, due in 60 s
    pending = entry.runtime_data.data.next_push
    assert pending is not None

    await set_value(hass, DEBOUNCE, 300)
    assert entry.runtime_data.data.next_push > pending
    await advance(hass, freezer, 150)
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"[]\n"
    await advance(hass, freezer, 180)
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"- id: one\n"


async def test_number_change_while_paused_arms_nothing(
    hass, freezer, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": PAUSED}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = entry.runtime_data

    await set_value(hass, DEBOUNCE, 120)
    await set_value(hass, FETCH_INTERVAL, 60)
    assert entry.options["debounce"] == 120
    assert entry.options["fetch_interval"] == 60
    assert coordinator._debounce_unsub is None
    assert coordinator._fetch_unsub is None

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": PAUSED}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator._fetch_delay == 60
    assert coordinator._fetch_unsub is not None


async def test_fetch_interval_number_applies_live(
    hass, freezer, setup_entry, bare_remote: Path
) -> None:
    entry = await setup_entry()
    await set_value(hass, FETCH_INTERVAL, 60)
    assert entry.options["fetch_interval"] == 60
    make_remote_commit(bare_remote, BRANCH, {"scripts.yaml": b"{}\n"})
    await advance(hass, freezer, 60)
    assert hass.states.get(UPDATE).state == "on"


async def test_number_ranges(hass, setup_entry) -> None:
    await setup_entry()
    debounce = hass.states.get(DEBOUNCE).attributes
    assert (debounce["min"], debounce["max"], debounce["step"]) == (10, 3600, 10)
    fetch = hass.states.get(FETCH_INTERVAL).attributes
    assert (fetch["min"], fetch["max"], fetch["step"]) == (60, 86400, 60)
