"""Tests for the restore repair flow of a failed configuration check."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from gitutil import BRANCH, make_remote_commit, remote_file
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.check_config import HomeAssistantConfig
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.git_sync import backups
from custom_components.git_sync.const import DOMAIN, Status
from custom_components.git_sync.engine import SyncEngine
from custom_components.git_sync.errors import GitSyncError, RemoteUnreachable
from custom_components.git_sync.repairs import RestoreRepairFlow, async_create_fix_flow

ORIGINAL = b"homeassistant:\n  name: Home\n"
BROKEN = b"broken: [\n"


@pytest.fixture
async def failed_install(hass, setup_entry, bare_remote: Path):
    """An entry whose last install failed the configuration check."""
    await async_setup_component(hass, "repairs", {})
    entry = await setup_entry()
    make_remote_commit(
        bare_remote,
        BRANCH,
        {"configuration.yaml": BROKEN, "packages/new.yaml": b"a: 1\n"},
        message="Remote edit",
    )
    await entry.runtime_data.async_fetch()
    failed = HomeAssistantConfig()
    failed.add_error("Invalid config for 'broken'")
    with patch(
        "homeassistant.helpers.check_config.async_check_ha_config_file",
        return_value=failed,
    ):
        await entry.runtime_data.async_install()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert config_issue(hass, entry) is not None
    return entry


def issue_id(entry) -> str:
    return f"config_check_failed_{entry.entry_id}"


def config_issue(hass, entry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id(entry))


async def start(hass, entry) -> dict:
    manager = repairs_flow_manager(hass)
    return await manager.async_init(DOMAIN, context={"issue_id": issue_id(entry)})


async def configure(hass, result: dict, user_input: dict) -> dict:
    manager = repairs_flow_manager(hass)
    return await manager.async_configure(result["flow_id"], user_input)


async def test_dispatches_config_check_issue(hass) -> None:
    flow = await async_create_fix_flow(
        hass, "config_check_failed_abc", {"entry_id": "abc", "backup": None}
    )
    assert isinstance(flow, RestoreRepairFlow)


async def test_restore_flow_restores_and_pushes(
    hass, failed_install, config_dir: Path, bare_remote: Path
) -> None:
    entry = failed_install
    backup = config_issue(hass, entry).data["backup"]
    events = async_capture_events(hass, "git_sync_pushed")
    assert (config_dir / "configuration.yaml").read_bytes() == BROKEN

    result = await start(hass, entry)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert result["description_placeholders"]["backup"] == backup
    assert result["description_placeholders"]["errors"] == (
        "- Invalid config for 'broken'"
    )
    assert result["description_placeholders"]["files"] == (
        "- `configuration.yaml`\n- `packages/new.yaml` (did not exist; will be deleted)"
    )

    result = await configure(hass, result, {})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert (config_dir / "configuration.yaml").read_bytes() == ORIGINAL
    assert not (config_dir / "packages").exists()
    assert remote_file(bare_remote, BRANCH, "configuration.yaml") == ORIGINAL
    assert remote_file(bare_remote, BRANCH, "packages/new.yaml") is None
    assert [e.data["files"] for e in events] == [
        ["configuration.yaml", "packages/new.yaml"]
    ]
    assert entry.runtime_data.data.status is Status.IN_SYNC
    assert config_issue(hass, entry) is None


async def test_restore_flow_finishes_when_sync_after_restore_fails(
    hass, failed_install, config_dir: Path
) -> None:
    """The restore succeeded: the flow finishes; the sync error is the status."""
    entry = failed_install
    result = await start(hass, entry)
    with patch.object(
        SyncEngine, "outgoing_sync", side_effect=RemoteUnreachable("down")
    ):
        result = await configure(hass, result, {})
        await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert (config_dir / "configuration.yaml").read_bytes() == ORIGINAL
    assert entry.runtime_data.data.status is Status.ERROR
    assert entry.runtime_data.data.error == "down"


async def test_restore_flow_falls_back_to_latest_backup(
    hass, failed_install, config_dir: Path
) -> None:
    entry = failed_install
    latest = backups.list_names(config_dir)[0]
    issue = config_issue(hass, entry)
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id(entry),
        is_fixable=True,
        severity=ir.IssueSeverity.ERROR,
        translation_key="config_check_failed",
        translation_placeholders=issue.translation_placeholders,
        data={"entry_id": entry.entry_id, "backup": None},
    )

    result = await start(hass, entry)

    assert result["type"] is FlowResultType.FORM
    assert result["description_placeholders"]["backup"] == latest


async def test_restore_flow_aborts_without_backups(
    hass, failed_install, config_dir: Path
) -> None:
    with patch.object(backups, "list_names", return_value=[]):
        result = await start(hass, failed_install)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_backup"


async def test_restore_flow_shows_restore_failed(
    hass, failed_install, config_dir: Path
) -> None:
    entry = failed_install
    result = await start(hass, entry)

    with patch.object(
        entry.runtime_data.engine,
        "restore_backup",
        side_effect=GitSyncError("disk full"),
    ):
        result = await configure(hass, result, {})

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "restore_failed"}
    assert result["description_placeholders"]["error"] == "disk full"
    assert (config_dir / "configuration.yaml").read_bytes() == BROKEN
    assert config_issue(hass, entry) is not None


async def test_restore_flow_aborts_when_not_loaded(hass, failed_install) -> None:
    assert await hass.config_entries.async_unload(failed_install.entry_id)

    result = await start(hass, failed_install)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_loaded"
