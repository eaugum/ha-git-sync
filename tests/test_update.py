"""Tests for the Update entity, Install and the post-install work."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from gitutil import BRANCH, make_remote_commit, remote_tip
from homeassistant.components import persistent_notification
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.check_config import HomeAssistantConfig
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_mock_service,
)

from custom_components.git_sync.const import DOMAIN, Status
from custom_components.git_sync.coordinator import GitSyncData
from custom_components.git_sync.engine import SyncEngine
from custom_components.git_sync.errors import GitSyncError
from custom_components.git_sync.update import reload_hints

ENTITY_ID = "update.git_sync_remote"
REMOTE_AUTOMATIONS = b"- id: remote\n  alias: Remote\n"
NO_CALL_SERVICES = (
    ("automation", "reload"),
    ("script", "reload"),
    ("scene", "reload"),
    ("homeassistant", "restart"),
    ("frontend", "reload_themes"),
)


def mock_reload_services(hass) -> list:
    """Register mocks for every reload/restart service; return their calls."""
    calls: list = []
    for domain, service in NO_CALL_SERVICES:
        calls.append(async_mock_service(hass, domain, service))
    return calls


async def install(hass) -> None:
    await hass.services.async_call(
        "update", "install", {"entity_id": ENTITY_ID}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)


async def incoming(entry, bare_remote: Path, files: dict[str, bytes | None]) -> bytes:
    tip = make_remote_commit(bare_remote, BRANCH, files, message="Remote edit")
    await entry.runtime_data.async_fetch()
    return tip


def notification(hass, entry) -> dict | None:
    return persistent_notification._async_get_or_create_notifications(hass).get(
        f"git_sync_install_{entry.entry_id}"
    )


def config_issue(hass, entry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"config_check_failed_{entry.entry_id}"
    )


async def test_entity_id_and_versions_in_sync(hass, setup_entry) -> None:
    entry = await setup_entry()
    head = entry.runtime_data.data.head

    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.state == "off"
    assert state.attributes["installed_version"] == head[:7]
    assert state.attributes["latest_version"] == head[:7]
    assert state.attributes["release_summary"] is None

    registry_entry = er.async_get(hass).async_get(ENTITY_ID)
    assert registry_entry.unique_id == f"{entry.entry_id}_update"
    device = dr.async_get(hass).async_get(registry_entry.device_id)
    assert device.name == "Git Sync remote"
    assert device.identifiers == {(DOMAIN, entry.entry_id)}
    assert device.entry_type is dr.DeviceEntryType.SERVICE


async def test_versions_unknown_while_head_unborn(hass, setup_entry) -> None:
    entry = await setup_entry()
    entry.runtime_data.async_set_updated_data(GitSyncData(status=Status.IN_SYNC))
    state = hass.states.get(ENTITY_ID)
    assert state.state == "unknown"
    assert state.attributes["installed_version"] is None
    assert state.attributes["latest_version"] is None


async def test_incoming_shows_latest_and_release_notes(
    hass, hass_ws_client, setup_entry, bare_remote: Path
) -> None:
    entry = await setup_entry()
    head = entry.runtime_data.data.head
    tip = await incoming(
        entry,
        bare_remote,
        {"automations.yaml": REMOTE_AUTOMATIONS, "scripts.yaml": b"{}\n"},
    )

    state = hass.states.get(ENTITY_ID)
    assert state.state == "on"
    assert state.attributes["installed_version"] == head[:7]
    assert state.attributes["latest_version"] == tip.decode()[:7]
    assert state.attributes["release_summary"] == "1 commit, 2 files"

    client = await hass_ws_client(hass)
    await client.send_json(
        {"id": 1, "type": "update/release_notes", "entity_id": ENTITY_ID}
    )
    result = await client.receive_json()
    assert result["success"]
    notes = result["result"]
    assert "Remote edit" in notes
    assert "`automations.yaml` (modified, +2 −1)" in notes
    assert "`scripts.yaml` (added, +1 −0)" in notes


async def test_update_available_whatever_the_sha_order(hass, setup_entry) -> None:
    """Short shas are not versions: any difference means an update."""
    entry = await setup_entry()
    entity = hass.data["entity_components"]["update"].get_entity(ENTITY_ID)
    assert entity.version_is_newer("0000000", "fffffff")
    assert entity.version_is_newer("fffffff", "0000000")
    assert entry.runtime_data.data.incoming is None


async def test_install_applies_files_and_fires_event(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    calls = mock_reload_services(hass)
    events = async_capture_events(hass, "git_sync_installed")
    states = async_capture_events(hass, "state_changed")
    old = entry.runtime_data.data.head
    tip = await incoming(entry, bare_remote, {"automations.yaml": REMOTE_AUTOMATIONS})

    await install(hass)

    assert (config_dir / "automations.yaml").read_bytes() == REMOTE_AUTOMATIONS
    assert [e.data for e in events] == [
        {
            "entry_id": entry.entry_id,
            "old_sha": old,
            "new_sha": tip.decode(),
            "files": ["automations.yaml"],
        }
    ]
    assert all(c == [] for c in calls)
    in_progress = [
        s.data["new_state"].attributes["in_progress"]
        for s in states
        if s.data["entity_id"] == ENTITY_ID
    ]
    assert True in in_progress
    state = hass.states.get(ENTITY_ID)
    assert state.state == "off"
    assert state.attributes["in_progress"] is False
    assert state.attributes["installed_version"] == tip.decode()[:7]
    assert entry.runtime_data.data.head == tip.decode()


async def test_install_reports_its_own_push(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    coordinator = entry.runtime_data
    assert coordinator.data.last_push is None
    pushed = async_capture_events(hass, "git_sync_pushed")
    await incoming(entry, bare_remote, {"automations.yaml": REMOTE_AUTOMATIONS})
    # A local edit not synced yet: Install's outgoing sync commits and pushes it.
    (config_dir / "configuration.yaml").write_text("homeassistant:\n  name: New\n")

    await install(hass)

    assert len(pushed) == 1
    data = pushed[0].data
    assert data["entry_id"] == entry.entry_id
    assert data["sha"] == remote_tip(bare_remote, BRANCH).decode()
    assert data["files"] == ["configuration.yaml"]
    assert coordinator.data.last_push is not None


async def test_install_creates_notification_with_hints(
    hass, setup_entry, bare_remote: Path
) -> None:
    entry = await setup_entry()
    calls = mock_reload_services(hass)
    old = entry.runtime_data.data.head
    tip = await incoming(
        entry,
        bare_remote,
        {
            "automations.yaml": REMOTE_AUTOMATIONS,
            "packages/lights.yaml": b"light: []\n",
        },
    )

    await install(hass)

    found = notification(hass, entry)
    assert found is not None
    assert found["title"] == "Git Sync: changes installed"
    message = found["message"]
    assert f"Installed {old[:7]} → {tip.decode()[:7]}." in message
    assert "- `automations.yaml`" in message
    assert "- `packages/lights.yaml`" in message
    assert "Configuration check: passed" in message
    assert (
        "To apply the changes:\n- automation.reload\n- Restart Home Assistant"
        in message
    )
    assert message.endswith("To undo, call the git_sync.restore_backup action.")
    assert all(c == [] for c in calls)
    assert config_issue(hass, entry) is None


async def test_failed_config_check_creates_issue(
    hass, setup_entry, bare_remote: Path
) -> None:
    entry = await setup_entry()
    calls = mock_reload_services(hass)
    await incoming(entry, bare_remote, {"configuration.yaml": b"broken: [\n"})
    failed = HomeAssistantConfig()
    failed.add_error("Invalid config for 'broken'")

    with patch(
        "homeassistant.helpers.check_config.async_check_ha_config_file",
        return_value=failed,
    ):
        await install(hass)

    message = notification(hass, entry)["message"]
    assert "Configuration check: failed\n- Invalid config for 'broken'" in message
    found = config_issue(hass, entry)
    assert found is not None
    assert found.is_fixable
    assert found.severity is ir.IssueSeverity.ERROR
    assert found.translation_key == "config_check_failed"
    backup = found.data["backup"]
    assert found.data == {"entry_id": entry.entry_id, "backup": backup}
    assert backup is not None
    assert all(c == [] for c in calls)

    # The next install whose check passes clears the issue.
    await incoming(entry, bare_remote, {"configuration.yaml": b"homeassistant:\n"})
    await install(hass)
    assert config_issue(hass, entry) is None


async def test_install_blocked_by_conflict_raises_ha_error(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    events = async_capture_events(hass, "git_sync_installed")
    await incoming(
        entry, bare_remote, {"configuration.yaml": b"homeassistant:\n  name: R\n"}
    )
    (config_dir / "configuration.yaml").write_text("homeassistant:\n  name: L\n")

    with pytest.raises(HomeAssistantError) as err:
        await install(hass)

    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "conflict_open"
    assert "Repairs" in str(err.value)
    assert events == []
    assert notification(hass, entry) is None
    assert hass.states.get(ENTITY_ID).attributes["in_progress"] is False


async def test_install_blocked_by_secret_raises_ha_error(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    await incoming(entry, bare_remote, {"scripts.yaml": b"{}\n"})
    (config_dir / "automations.yaml").write_text("api_key: abcdef123456\n")

    with pytest.raises(HomeAssistantError) as err:
        await install(hass)

    assert err.value.translation_key == "secret_blocked"
    assert notification(hass, entry) is None


async def test_install_other_error_raises_install_failed(
    hass, setup_entry, bare_remote: Path
) -> None:
    entry = await setup_entry()
    await incoming(entry, bare_remote, {"scripts.yaml": b"{}\n"})

    with (
        patch.object(
            entry.runtime_data.engine, "install", side_effect=GitSyncError("boom")
        ),
        pytest.raises(HomeAssistantError) as err,
    ):
        await install(hass)

    assert err.value.translation_key == "install_failed"
    assert err.value.translation_placeholders == {"error": "boom"}
    assert "boom" in str(err.value)


@pytest.mark.parametrize(
    ("files", "hints"),
    [
        ([], []),
        (["automations.yaml"], ["automation.reload"]),
        (["scripts.yaml"], ["script.reload"]),
        (["scenes.yaml"], ["scene.reload"]),
        (["configuration.yaml"], ["Restart Home Assistant"]),
        (["packages/a/lights.yaml"], ["Restart Home Assistant"]),
        (["groups.yaml"], ["Reload the affected integration or restart"]),
        (["themes/dark.yaml"], ["frontend.reload_themes"]),
        (
            ["blueprints/automation/x.yaml"],
            ["Reload automations/scripts using the blueprint"],
        ),
        (["esphome/kitchen.yaml"], ["Recompile/upload in ESPHome"]),
        (["notes.txt"], []),
        # Deduplicated, in a stable order whatever the file order.
        (
            [
                "scripts.yaml",
                "packages/x.yaml",
                "automations.yaml",
                "configuration.yaml",
                "packages/y.yaml",
            ],
            ["automation.reload", "script.reload", "Restart Home Assistant"],
        ),
        (
            ["configuration.yaml", "automations.yaml"],
            ["automation.reload", "Restart Home Assistant"],
        ),
    ],
)
def test_reload_hints(files: list[str], hints: list[str]) -> None:
    assert reload_hints(files) == hints


async def test_install_finishing_after_timeout_is_reported(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    calls = mock_reload_services(hass)
    events = async_capture_events(hass, "git_sync_installed")
    tip = await incoming(entry, bare_remote, {"automations.yaml": REMOTE_AUTOMATIONS})
    release = threading.Event()
    original = SyncEngine.install

    def slow_install(self, now):
        assert release.wait(10)
        return original(self, now)

    with (
        patch("custom_components.git_sync.coordinator.CYCLE_TIMEOUT", 0.05),
        patch.object(SyncEngine, "install", slow_install),
    ):
        with pytest.raises(HomeAssistantError) as err:
            await install(hass)
        assert err.value.translation_key == "install_still_running"
        assert "notification" in str(err.value)
        assert notification(hass, entry) is None
        assert events == []

        release.set()
        await hass.async_block_till_done(wait_background_tasks=True)

    assert (config_dir / "automations.yaml").read_bytes() == REMOTE_AUTOMATIONS
    assert len(events) == 1
    assert events[0].data["new_sha"] == tip.decode()
    found = notification(hass, entry)
    assert found is not None
    assert "Configuration check: passed" in found["message"]
    assert all(c == [] for c in calls)
    assert entry.runtime_data.data.head == tip.decode()
    assert hass.states.get(ENTITY_ID).state == "off"


async def test_config_check_crash_still_reported(
    hass, setup_entry, bare_remote: Path, caplog
) -> None:
    entry = await setup_entry()
    events = async_capture_events(hass, "git_sync_installed")
    await incoming(entry, bare_remote, {"automations.yaml": REMOTE_AUTOMATIONS})

    with patch(
        "homeassistant.helpers.check_config.async_check_ha_config_file",
        side_effect=RuntimeError("loader exploded"),
    ):
        await install(hass)

    message = notification(hass, entry)["message"]
    assert "Configuration check: could not run (loader exploded)" in message
    assert len(events) == 1
    assert config_issue(hass, entry) is None
    assert "Configuration check failed to run" in caplog.text
