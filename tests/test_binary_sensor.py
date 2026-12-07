"""Tests for the Problem binary sensor."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from gitutil import BRANCH, make_remote_commit

from custom_components.git_sync.engine import SyncEngine
from custom_components.git_sync.errors import RemoteUnreachable

PROBLEM = "binary_sensor.git_sync_remote_problem"


async def test_problem_binary_sensor(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    (config_dir / "a.yaml").write_bytes(b"base: 1\n")
    entry = await setup_entry()
    coordinator = entry.runtime_data
    state = hass.states.get(PROBLEM)
    assert state.state == "off"
    assert state.attributes["device_class"] == "problem"

    # A conflict: both sides changed a.yaml.
    make_remote_commit(bare_remote, BRANCH, {"a.yaml": b"a: remote\n"})
    (config_dir / "a.yaml").write_bytes(b"a: ha\n")
    await coordinator.async_sync_now()
    assert coordinator.data.conflicts
    assert hass.states.get(PROBLEM).state == "on"

    # Paused is not a problem, even on top of a conflict.
    await coordinator.async_set_paused(True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(PROBLEM).state == "off"


async def test_problem_on_for_unreachable_remote(
    hass, setup_entry, config_dir: Path
) -> None:
    entry = await setup_entry()
    (config_dir / "a.yaml").write_text("a: 1\n")
    with patch.object(
        SyncEngine, "outgoing_sync", side_effect=RemoteUnreachable("down")
    ):
        await entry.runtime_data.async_sync_now()
    assert hass.states.get(PROBLEM).state == "on"

    await entry.runtime_data.async_set_paused(True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(PROBLEM).state == "off"
