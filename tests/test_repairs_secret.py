"""Tests for the secret repair flow and the allow list."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest
from gitutil import BRANCH, remote_file, remote_tip
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from custom_components.git_sync.const import DOMAIN, Status
from custom_components.git_sync.repairs import (
    SecretRepairFlow,
    async_create_fix_flow,
    findings_text,
)
from custom_components.git_sync.secret_scan import SecretFinding

SECRET = b"api_key: abcdef123456\n"
SECRET_2 = b"token: zyxwvu987654\n"
FIXED = b"api_key: !secret api_key\ntoken: !secret token\n"


def unreachable(bare_remote: Path) -> Path:
    """Move the remote away; return where it went."""
    moved = bare_remote.with_name("moved.git")
    bare_remote.rename(moved)
    return moved


@pytest.fixture
async def blocked(hass, setup_entry, config_dir: Path):
    """An entry whose automations.yaml holds a literal secret."""
    await async_setup_component(hass, "repairs", {})
    entry = await setup_entry()
    (config_dir / "automations.yaml").write_bytes(SECRET + SECRET_2)
    await entry.runtime_data.async_sync_now()
    assert entry.runtime_data.data.status is Status.BLOCKED_SECRET
    return entry


def secret_issue(hass, entry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"secret_{entry.entry_id}")


async def start(hass, entry) -> dict:
    manager = repairs_flow_manager(hass)
    return await manager.async_init(
        DOMAIN, context={"issue_id": f"secret_{entry.entry_id}"}
    )


async def configure(hass, result: dict, user_input: dict) -> dict:
    manager = repairs_flow_manager(hass)
    return await manager.async_configure(result["flow_id"], user_input)


async def test_dispatches_secret_issue(hass) -> None:
    flow = await async_create_fix_flow(hass, "secret_abc", {"entry_id": "abc"})
    assert isinstance(flow, SecretRepairFlow)


async def test_init_menu_lists_findings(hass, blocked) -> None:
    result = await start(hass, blocked)

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "init"
    assert result["menu_options"] == ["fixed", "allow"]
    assert result["description_placeholders"]["findings"] == (
        "- `automations.yaml:1 literal_secret ab…(12)`\n"
        "- `automations.yaml:2 literal_secret zy…(12)`"
    )


def test_findings_text_is_capped() -> None:
    findings = [SecretFinding("a.yaml", i, "kind", "xx…(9)", "h") for i in range(23)]

    lines = findings_text(findings).split("\n")

    assert len(lines) == 21
    assert lines[19] == "- `a.yaml:19 kind xx…(9)`"
    assert lines[20] == "- …and 3 more"


async def test_secret_fixed_path(
    hass, blocked, config_dir: Path, bare_remote: Path
) -> None:
    entry = blocked
    result = await start(hass, entry)
    result = await configure(hass, result, {"next_step_id": "fixed"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "fixed"

    fixed = b"api_key: !secret api_key\ntoken: !secret token\n"
    (config_dir / "automations.yaml").write_bytes(fixed)
    result = await configure(hass, result, {})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == fixed
    assert entry.runtime_data.data.status is Status.IN_SYNC
    assert secret_issue(hass, entry) is None


async def test_secret_still_found_error(
    hass, blocked, config_dir: Path, bare_remote: Path
) -> None:
    entry = blocked
    before = remote_tip(bare_remote, BRANCH)
    result = await start(hass, entry)
    result = await configure(hass, result, {"next_step_id": "fixed"})

    # Only one of the two values is fixed.
    (config_dir / "automations.yaml").write_bytes(b"api_key: !secret k\n" + SECRET_2)
    result = await configure(hass, result, {})

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "fixed"
    assert result["errors"] == {"base": "still_found"}
    assert result["description_placeholders"]["findings"] == (
        "- `automations.yaml:2 literal_secret zy…(12)`"
    )
    assert remote_tip(bare_remote, BRANCH) == before
    assert secret_issue(hass, entry) is not None


async def test_secret_allow_requires_a_choice(hass, blocked) -> None:
    result = await start(hass, blocked)
    result = await configure(hass, result, {"next_step_id": "allow"})
    assert result["step_id"] == "allow"

    result = await configure(hass, result, {"findings": []})

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "none_selected"}


async def test_secret_allow_persists_across_reload(
    hass, blocked, config_dir: Path, bare_remote: Path
) -> None:
    entry = blocked
    result = await start(hass, entry)
    result = await configure(hass, result, {"next_step_id": "allow"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "allow"

    result = await configure(hass, result, {"findings": ["0", "1"]})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == SECRET + SECRET_2
    assert entry.runtime_data.data.status is Status.IN_SYNC
    assert secret_issue(hass, entry) is None

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    # The same lines elsewhere in the file are still allowed after the reload.
    content = b"# moved down\n" + SECRET_2 + SECRET
    (config_dir / "automations.yaml").write_bytes(content)
    await entry.runtime_data.async_sync_now()

    assert entry.runtime_data.data.findings == ()
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == content


async def test_secret_allow_some_keeps_the_rest_blocked(
    hass, blocked, bare_remote: Path
) -> None:
    entry = blocked
    before = remote_tip(bare_remote, BRANCH)
    result = await start(hass, entry)
    result = await configure(hass, result, {"next_step_id": "allow"})

    result = await configure(hass, result, {"findings": ["0"]})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "init"
    assert result["description_placeholders"]["findings"] == (
        "- `automations.yaml:2 literal_secret zy…(12)`"
    )
    data = entry.runtime_data.data
    assert [(f.line, f.masked) for f in data.findings] == [(2, "zy…(12)")]
    assert remote_tip(bare_remote, BRANCH) == before
    assert secret_issue(hass, entry) is not None


async def test_secret_fixed_but_remote_unreachable(
    hass, blocked, config_dir: Path, bare_remote: Path
) -> None:
    entry = blocked
    result = await start(hass, entry)
    result = await configure(hass, result, {"next_step_id": "fixed"})
    (config_dir / "automations.yaml").write_bytes(FIXED)
    moved = unreachable(bare_remote)

    result = await configure(hass, result, {})

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "fixed"
    assert result["errors"] == {"base": "sync_failed"}
    assert result["description_placeholders"]["error"]
    # The scan passed, so nothing is reported as still found.
    assert result["description_placeholders"]["findings"] == ""
    assert entry.runtime_data.data.findings == ()
    assert entry.runtime_data.data.status is Status.ERROR

    moved.rename(bare_remote)
    result = await configure(hass, result, {})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == FIXED
    assert secret_issue(hass, entry) is None


async def test_secret_fixed_but_sync_skipped_by_lock(
    hass, blocked, config_dir: Path, bare_remote: Path
) -> None:
    entry = blocked
    result = await start(hass, entry)
    result = await configure(hass, result, {"next_step_id": "fixed"})
    (config_dir / "automations.yaml").write_bytes(FIXED)
    lock = config_dir / ".git" / "index.lock"
    lock.write_bytes(b"")

    result = await configure(hass, result, {})

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "sync_failed"}
    assert result["description_placeholders"]["error"] == (
        "another git process holds the repository lock"
    )

    lock.unlink()
    result = await configure(hass, result, {})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == FIXED


async def test_secret_allow_but_remote_unreachable(
    hass, blocked, bare_remote: Path
) -> None:
    entry = blocked
    result = await start(hass, entry)
    result = await configure(hass, result, {"next_step_id": "allow"})
    unreachable(bare_remote)

    result = await configure(hass, result, {"findings": ["0", "1"]})

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "fixed"
    assert result["errors"] == {"base": "sync_failed"}
    assert result["description_placeholders"]["findings"] == ""
    assert entry.runtime_data.data.findings == ()


async def test_concurrent_allows_keep_both(hass, blocked, hass_storage) -> None:
    entry = blocked
    first, second = entry.runtime_data.data.findings
    store = entry.runtime_data._allowlist_store
    save = store.async_save

    async def slow_save(data):
        await asyncio.sleep(0)  # let the other allow run meanwhile
        await save(data)

    with patch.object(store, "async_save", slow_save):
        await asyncio.gather(
            entry.runtime_data.async_allow([first]),
            entry.runtime_data.async_allow([second]),
        )

    stored = hass_storage[f"git_sync.allowlist.{entry.entry_id}"]["data"]
    assert stored == {
        "entries": sorted(
            [[f.path, f.line_hash] for f in (first, second)],
        )
    }


async def test_remove_entry_deletes_the_allow_list(hass, blocked, hass_storage) -> None:
    entry = blocked
    await entry.runtime_data.async_allow(entry.runtime_data.data.findings)
    key = f"git_sync.allowlist.{entry.entry_id}"
    assert key in hass_storage

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert key not in hass_storage


async def test_secret_flow_aborts_when_not_loaded(hass, blocked) -> None:
    assert await hass.config_entries.async_unload(blocked.entry_id)

    result = await start(hass, blocked)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_loaded"


async def test_secret_flow_aborts_without_findings(
    hass, blocked, config_dir: Path
) -> None:
    entry = blocked
    issue = secret_issue(hass, entry)
    (config_dir / "automations.yaml").write_bytes(FIXED)
    await entry.runtime_data.async_sync_now()
    # A stale issue left behind: the flow clears it.
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"secret_{entry.entry_id}",
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="secret",
        translation_placeholders=issue.translation_placeholders,
        data={"entry_id": entry.entry_id},
    )

    result = await start(hass, entry)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_findings"
    assert secret_issue(hass, entry) is None
