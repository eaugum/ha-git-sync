"""Tests for the sync_now, fetch and restore_backup services."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from gitutil import BRANCH, make_remote_commit, remote_file, remote_tip
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.git_sync import backups
from custom_components.git_sync.const import DOMAIN
from custom_components.git_sync.engine import SyncEngine
from custom_components.git_sync.errors import GitSyncError, RemoteUnreachable

UPDATE = "update.git_sync_remote"


async def call(hass, service: str, data: dict | None = None) -> None:
    await hass.services.async_call(DOMAIN, service, data or {}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)


def make_backups(config_dir: Path) -> tuple[str, str]:
    """Two backups of automations.yaml: "older" then "newer"; the file is
    then changed again."""
    target = config_dir / "automations.yaml"
    target.write_bytes(b"- id: older\n")
    first = backups.create(
        config_dir,
        ["automations.yaml"],
        "a" * 40,
        "b" * 40,
        datetime(2026, 12, 1, tzinfo=UTC),
    )
    target.write_bytes(b"- id: newer\n")
    second = backups.create(
        config_dir,
        ["automations.yaml"],
        "b" * 40,
        "c" * 40,
        datetime(2026, 12, 2, tzinfo=UTC),
    )
    target.write_bytes(b"- id: current\n")
    return first, second


async def test_services_registered(hass, setup_entry) -> None:
    await setup_entry()
    for service in ("sync_now", "fetch", "restore_backup"):
        assert hass.services.has_service(DOMAIN, service)


async def test_sync_now_service_pushes(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    (config_dir / "automations.yaml").write_text("- id: one\n")
    await call(hass, "sync_now")
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"- id: one\n"

    (config_dir / "automations.yaml").write_text("- id: two\n")
    await call(hass, "sync_now", {"config_entry_id": entry.entry_id})
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"- id: two\n"


async def test_sync_now_service_raises_on_failure(hass, setup_entry) -> None:
    await setup_entry()
    with (
        patch.object(
            SyncEngine, "outgoing_sync", side_effect=RemoteUnreachable("unreachable")
        ),
        pytest.raises(HomeAssistantError) as err,
    ):
        await call(hass, "sync_now")
    assert not isinstance(err.value, ServiceValidationError)
    assert err.value.translation_key == "sync_failed"
    assert err.value.translation_placeholders == {"error": "unreachable"}


async def test_fetch_service_updates_update_entity(
    hass, setup_entry, bare_remote: Path
) -> None:
    await setup_entry()
    assert hass.states.get(UPDATE).state == "off"
    tip = make_remote_commit(bare_remote, BRANCH, {"scripts.yaml": b"{}\n"})

    await call(hass, "fetch")

    state = hass.states.get(UPDATE)
    assert state.state == "on"
    assert state.attributes["latest_version"] == tip.decode()[:7]


async def test_fetch_service_raises_on_failure(hass, setup_entry) -> None:
    entry = await setup_entry()
    with (
        patch.object(SyncEngine, "fetch", side_effect=RemoteUnreachable("down")),
        pytest.raises(HomeAssistantError) as err,
    ):
        await call(hass, "fetch", {"config_entry_id": entry.entry_id})
    assert err.value.translation_key == "fetch_failed"
    assert err.value.translation_placeholders == {"error": "down"}


async def test_restore_backup_service_latest_and_named(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    entry = await setup_entry()
    older, _newer = make_backups(config_dir)
    await call(hass, "sync_now")  # the current content is synced
    target = config_dir / "automations.yaml"

    await call(hass, "restore_backup")
    assert target.read_bytes() == b"- id: newer\n"
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"- id: newer\n"

    await call(
        hass,
        "restore_backup",
        {"config_entry_id": entry.entry_id, "backup": older},
    )
    assert target.read_bytes() == b"- id: older\n"
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"- id: older\n"


async def test_restore_backup_service_refuses_unsynced_local_edit(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    await setup_entry()
    make_remote_commit(bare_remote, BRANCH, {"automations.yaml": b"- id: remote\n"})
    await call(hass, "fetch")
    await hass.services.async_call(
        "update", "install", {"entity_id": UPDATE}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    target = config_dir / "automations.yaml"
    assert target.read_bytes() == b"- id: remote\n"
    target.write_bytes(b"- id: user edit\n")

    with pytest.raises(HomeAssistantError) as err:
        await call(hass, "restore_backup")

    assert err.value.translation_key == "restore_failed"
    assert err.value.translation_placeholders == {
        "error": "local changes not yet synced: automations.yaml"
    }
    assert target.read_bytes() == b"- id: user edit\n"


async def test_restore_unknown_backup_raises_validation_error(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    await setup_entry()
    tip = remote_tip(bare_remote, BRANCH)

    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "restore_backup")
    assert err.value.translation_key == "no_backups"

    make_backups(config_dir)
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "restore_backup", {"backup": "20990101-000000"})
    assert err.value.translation_key == "unknown_backup"
    assert err.value.translation_placeholders == {"backup": "20990101-000000"}

    assert (config_dir / "automations.yaml").read_bytes() == b"- id: current\n"
    assert remote_tip(bare_remote, BRANCH) == tip


async def test_restore_backup_service_raises_on_restore_error(
    hass, setup_entry, config_dir: Path
) -> None:
    await setup_entry()
    make_backups(config_dir)
    with (
        patch.object(SyncEngine, "restore_backup", side_effect=GitSyncError("bad")),
        pytest.raises(HomeAssistantError) as err,
    ):
        await call(hass, "restore_backup")
    assert err.value.translation_key == "restore_failed"
    assert err.value.translation_placeholders == {"error": "bad"}


async def test_unknown_or_unloaded_entry_raises_validation_error(
    hass, setup_entry
) -> None:
    entry = await setup_entry()

    for service in ("sync_now", "fetch", "restore_backup"):
        with pytest.raises(ServiceValidationError) as err:
            await call(hass, service, {"config_entry_id": "nope"})
        assert err.value.translation_key == "entry_not_found"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    for service in ("sync_now", "fetch", "restore_backup"):
        with pytest.raises(ServiceValidationError) as err:
            await call(hass, service, {"config_entry_id": entry.entry_id})
        assert err.value.translation_key == "entry_not_loaded"
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "sync_now")
    assert err.value.translation_key == "no_loaded_entries"


async def test_restore_backup_service_raises_when_sync_after_restore_fails(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    await setup_entry()
    make_backups(config_dir)
    await call(hass, "sync_now")  # the current content is synced
    tip = remote_tip(bare_remote, BRANCH)

    with (
        patch.object(
            SyncEngine, "outgoing_sync", side_effect=RemoteUnreachable("down")
        ),
        pytest.raises(HomeAssistantError) as err,
    ):
        await call(hass, "restore_backup")

    assert not isinstance(err.value, ServiceValidationError)
    assert err.value.translation_key == "restore_sync_failed"
    assert err.value.translation_placeholders == {"error": "down"}
    # The restore itself happened; only the push did not.
    assert (config_dir / "automations.yaml").read_bytes() == b"- id: newer\n"
    assert remote_tip(bare_remote, BRANCH) == tip


async def test_restore_backup_timeout_reports_recorded_error(
    hass, setup_entry, config_dir: Path
) -> None:
    entry = await setup_entry()
    make_backups(config_dir)
    with (
        patch.object(SyncEngine, "restore_backup", side_effect=TimeoutError()),
        pytest.raises(HomeAssistantError) as err,
    ):
        await call(hass, "restore_backup")
    assert err.value.translation_key == "restore_failed"
    error = err.value.translation_placeholders["error"]
    assert error == entry.runtime_data.last_error
    assert "timed out" in error


async def test_restore_backup_listing_os_error_raises(hass, setup_entry) -> None:
    await setup_entry()
    with (
        patch.object(backups, "list_names", side_effect=PermissionError("denied")),
        pytest.raises(HomeAssistantError) as err,
    ):
        await call(hass, "restore_backup")
    assert err.value.translation_key == "restore_failed"
    assert err.value.translation_placeholders == {"error": "denied"}


async def test_restore_backup_path_name_is_unknown(
    hass, setup_entry, config_dir: Path
) -> None:
    await setup_entry()
    make_backups(config_dir)
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "restore_backup", {"backup": "../x"})
    assert err.value.translation_key == "unknown_backup"
    assert err.value.translation_placeholders == {"backup": "../x"}
    assert (config_dir / "automations.yaml").read_bytes() == b"- id: current\n"
