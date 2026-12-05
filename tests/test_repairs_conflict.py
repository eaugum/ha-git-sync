"""Tests for the conflict repair flow."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from gitutil import BRANCH, make_remote_commit, remote_file, remote_tip
from homeassistant.components.repairs import ConfirmRepairFlow, repairs_flow_manager
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.git_sync.const import DOMAIN, Status
from custom_components.git_sync.engine import SyncEngine
from custom_components.git_sync.errors import PushRejected
from custom_components.git_sync.repairs import (
    ConflictRepairFlow,
    async_create_fix_flow,
)

UPDATE_ID = "update.git_sync_remote"
BASE = b"base: 1\n"
HA_A, REMOTE_A = b"a: ha\n", b"a: remote\n"
HA_B, REMOTE_B = b"b: ha\n", b"b: remote\n"


@pytest.fixture
async def conflicted(hass, setup_entry, config_dir: Path, bare_remote: Path):
    """An entry whose a.yaml and b.yaml conflict with the remote."""
    await async_setup_component(hass, "repairs", {})
    (config_dir / "a.yaml").write_bytes(BASE)
    (config_dir / "b.yaml").write_bytes(BASE)
    entry = await setup_entry()
    make_remote_commit(
        bare_remote,
        BRANCH,
        {"a.yaml": REMOTE_A, "b.yaml": REMOTE_B},
        message="Remote edit\n\nWith a body.",
    )
    (config_dir / "a.yaml").write_bytes(HA_A)
    (config_dir / "b.yaml").write_bytes(HA_B)
    await entry.runtime_data.async_sync_now()
    assert [c.path for c in entry.runtime_data.data.conflicts] == ["a.yaml", "b.yaml"]
    return entry


def issue_id(entry) -> str:
    return f"conflict_{entry.entry_id}"


def conflict_issue(hass, entry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id(entry))


async def start(hass, entry) -> dict:
    manager = repairs_flow_manager(hass)
    return await manager.async_init(DOMAIN, context={"issue_id": issue_id(entry)})


async def configure(hass, result: dict, user_input: dict) -> dict:
    manager = repairs_flow_manager(hass)
    return await manager.async_configure(result["flow_id"], user_input)


async def test_conflict_flow_two_files_mixed_choices(
    hass, conflicted, config_dir: Path, bare_remote: Path
) -> None:
    entry = conflicted
    events = async_capture_events(hass, "git_sync_pushed")
    head = entry.runtime_data.data.head
    tip = entry.runtime_data.data.remote_tip

    result = await start(hass, entry)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    placeholders = result["description_placeholders"]
    assert placeholders["paths"] == "- `a.yaml`\n- `b.yaml`"
    assert placeholders["ha_commit"].startswith(head[:7] + " ")
    assert placeholders["remote_commit"] == f"{tip[:7]} Remote edit"

    result = await configure(hass, result, {})
    assert result["step_id"] == "file"
    placeholders = result["description_placeholders"]
    assert placeholders["path"] == "a.yaml"
    assert placeholders["index"] == "1"
    assert placeholders["total"] == "2"
    assert placeholders["remote_commit"] == f"{tip[:7]} Remote edit"
    assert "-a: ha" in placeholders["diff"]
    assert "+a: remote" in placeholders["diff"]
    assert placeholders["diff"].startswith("```diff\n")
    assert placeholders["diff"].endswith("\n```")

    result = await configure(hass, result, {"choice": "ours"})
    assert result["step_id"] == "file"
    assert result["description_placeholders"]["path"] == "b.yaml"
    assert result["description_placeholders"]["index"] == "2"

    result = await configure(hass, result, {"choice": "theirs"})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert remote_file(bare_remote, BRANCH, "a.yaml") == HA_A
    assert remote_file(bare_remote, BRANCH, "b.yaml") == REMOTE_B
    assert (config_dir / "a.yaml").read_bytes() == HA_A
    assert (config_dir / "b.yaml").read_bytes() == HA_B
    pushed = remote_tip(bare_remote, BRANCH).decode()
    assert [e.data for e in events] == [
        {"entry_id": entry.entry_id, "sha": pushed, "files": ["a.yaml", "b.yaml"]}
    ]

    await entry.runtime_data.async_refresh()
    data = entry.runtime_data.data
    assert conflict_issue(hass, entry) is None
    assert data.status is Status.INCOMING
    assert data.last_push is not None
    assert [f.path for f in data.incoming.files] == ["b.yaml"]
    state = hass.states.get(UPDATE_ID)
    assert state.state == "on"
    assert state.attributes["latest_version"] == pushed[:7]


async def test_flow_aborts_when_conflict_gone(
    hass, conflicted, bare_remote: Path
) -> None:
    entry = conflicted
    # Upstream adopts Home Assistant's versions; a fetch ends the conflict,
    # but the issue is still there until the coordinator refreshes.
    make_remote_commit(bare_remote, BRANCH, {"a.yaml": HA_A, "b.yaml": HA_B})
    await hass.async_add_executor_job(entry.runtime_data.engine.fetch)
    assert conflict_issue(hass, entry) is not None

    result = await start(hass, entry)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_conflicts"
    assert conflict_issue(hass, entry) is None


async def test_diff_placeholder_truncated(
    hass, setup_entry, config_dir: Path, bare_remote: Path
) -> None:
    await async_setup_component(hass, "repairs", {})
    base = "".join(f"line {i}\n" for i in range(100)).encode()
    (config_dir / "a.yaml").write_bytes(base)
    entry = await setup_entry()
    make_remote_commit(
        bare_remote,
        BRANCH,
        {"a.yaml": "".join(f"remote {i}\n" for i in range(100)).encode()},
    )
    (config_dir / "a.yaml").write_bytes(
        "".join(f"ha {i}\n" for i in range(100)).encode()
    )
    await entry.runtime_data.async_sync_now()

    result = await configure(hass, await start(hass, entry), {})

    diff = result["description_placeholders"]["diff"]
    lines = diff.splitlines()
    assert lines[0] == "```diff"
    assert lines[-1] == "```"
    assert len(lines) == 2 + 40 + 1
    assert lines[-2].endswith("more lines)")


async def test_resolve_failure_shows_error(hass, conflicted, bare_remote: Path) -> None:
    entry = conflicted
    before = remote_tip(bare_remote, BRANCH)
    result = await configure(hass, await start(hass, entry), {})
    result = await configure(hass, result, {"choice": "ours"})

    with patch.object(
        SyncEngine, "resolve_conflicts", side_effect=PushRejected("protected")
    ):
        result = await configure(hass, result, {"choice": "theirs"})

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert result["errors"] == {"base": "resolve_failed"}
    assert result["description_placeholders"]["error"] == "protected"
    assert remote_tip(bare_remote, BRANCH) == before
    assert conflict_issue(hass, entry) is not None

    # The flow starts over and can still finish.
    result = await configure(hass, result, {})
    result = await configure(hass, result, {"choice": "ours"})
    result = await configure(hass, result, {"choice": "ours"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert remote_file(bare_remote, BRANCH, "a.yaml") == HA_A
    assert remote_file(bare_remote, BRANCH, "b.yaml") == HA_B


async def test_remote_changed_restarts_with_new_conflicts(
    hass, conflicted, bare_remote: Path
) -> None:
    entry = conflicted
    result = await configure(hass, await start(hass, entry), {})
    result = await configure(hass, result, {"choice": "theirs"})
    # While the user decides, the remote moves: b.yaml now matches HA,
    # a.yaml changes again.
    moved = make_remote_commit(
        bare_remote, BRANCH, {"a.yaml": b"a: newer\n", "b.yaml": HA_B}, "Newer"
    )

    result = await configure(hass, result, {"choice": "theirs"})

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert result["errors"] == {"base": "remote_changed"}
    placeholders = result["description_placeholders"]
    assert placeholders["paths"] == "- `a.yaml`"
    assert placeholders["remote_commit"] == f"{moved.decode()[:7]} Newer"
    assert remote_tip(bare_remote, BRANCH) == moved

    result = await configure(hass, result, {})
    assert "+a: newer" in result["description_placeholders"]["diff"]
    result = await configure(hass, result, {"choice": "theirs"})
    assert result["type"] is FlowResultType.CREATE_ENTRY, (
        result.get("step_id"),
        result.get("errors"),
        result.get("description_placeholders"),
    )
    assert remote_file(bare_remote, BRANCH, "a.yaml") == b"a: newer\n"


async def test_other_issues_fall_back_to_confirm_flow(hass) -> None:
    conflict = await async_create_fix_flow(hass, "conflict_x", {"entry_id": "x"})
    other = await async_create_fix_flow(hass, "auth_failed_x", {"entry_id": "x"})

    assert isinstance(conflict, ConflictRepairFlow)
    assert type(other) is ConfirmRepairFlow
