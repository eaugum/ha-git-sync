"""Tests for the Sync now and Fetch now buttons."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from gitutil import BRANCH, make_remote_commit, remote_file
from homeassistant.exceptions import HomeAssistantError

from custom_components.git_sync.engine import SyncEngine
from custom_components.git_sync.errors import RemoteUnreachable

SYNC_NOW = "button.git_sync_remote_sync_now"
FETCH_NOW = "button.git_sync_remote_fetch_now"
UPDATE = "update.git_sync_remote"


async def press(hass, entity_id: str) -> None:
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_sync_now_button_pushes(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    await setup_entry()
    (config_dir / "automations.yaml").write_text("- id: one\n")
    await press(hass, SYNC_NOW)
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"- id: one\n"


async def test_fetch_now_button_updates_update_entity(
    hass, setup_entry, bare_remote: Path
) -> None:
    await setup_entry()
    assert hass.states.get(UPDATE).state == "off"
    make_remote_commit(bare_remote, BRANCH, {"scripts.yaml": b"{}\n"})
    await press(hass, FETCH_NOW)
    assert hass.states.get(UPDATE).state == "on"


async def test_button_failure_raises(hass, setup_entry) -> None:
    await setup_entry()
    with (
        patch.object(
            SyncEngine, "outgoing_sync", side_effect=RemoteUnreachable("down")
        ),
        pytest.raises(HomeAssistantError) as err,
    ):
        await press(hass, SYNC_NOW)
    assert err.value.translation_key == "sync_failed"
    assert "down" in str(err.value.translation_placeholders)


@pytest.mark.parametrize("button", [SYNC_NOW, FETCH_NOW])
async def test_buttons_refuse_while_paused(hass, setup_entry, button: str) -> None:
    await setup_entry()
    await hass.services.async_call(
        "switch",
        "turn_on",
        {"entity_id": "switch.git_sync_remote_paused"},
        blocking=True,
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    with pytest.raises(HomeAssistantError) as err:
        await press(hass, button)
    assert err.value.translation_key == "paused"
