"""Tests for the config entry diagnostics."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import dulwich
from gitutil import BRANCH
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)

from custom_components.git_sync import backups
from custom_components.git_sync.const import Status

TOKEN = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0" + "P9o8N7m6L5k4J3i2"
USERNAME = "octo-user"
AUTHOR_NAME = "Ada Lovelace"
AUTHOR_EMAIL = "ada@example.invalid"


async def test_diagnostics_redacts_token(
    hass, hass_client, setup_entry, config_dir: Path
) -> None:
    entry = await setup_entry(
        include=["*.yaml"], author_name=AUTHOR_NAME, author_email=AUTHOR_EMAIL
    )
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "token": TOKEN, "username": USERNAME}
    )
    # A committed-to-be file holding the token: the scan reports a finding.
    (config_dir / "automations.yaml").write_text(f"- id: x\n  token: {TOKEN}\n")
    await entry.runtime_data.async_sync_now()
    findings = entry.runtime_data.data.findings
    assert entry.runtime_data.data.status is Status.BLOCKED_SECRET
    assert findings

    result = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    dump = json.dumps(result)

    assert TOKEN not in dump
    assert USERNAME not in dump
    assert AUTHOR_NAME not in dump
    assert AUTHOR_EMAIL not in dump
    for finding in findings:
        assert finding.masked not in dump
        assert finding.line_hash not in dump
    assert result["entry"]["data"]["token"] == "**REDACTED**"
    assert result["entry"]["data"]["username"] == "**REDACTED**"
    assert result["entry"]["data"]["branch"] == BRANCH
    assert result["entry"]["options"] == {
        "include": ["*.yaml"],
        "author_name": "**REDACTED**",
        "author_email": "**REDACTED**",
    }
    assert result["branch"] == BRANCH
    assert result["dulwich_version"] == ".".join(map(str, dulwich.__version__))
    assert result["backups"] == []
    assert result["backups_error"] is None
    data = result["data"]
    assert data["status"] == "blocked_secret"
    assert data["head"] == entry.runtime_data.data.head
    assert data["findings"] == [{"path": f.path, "line": f.line} for f in findings]
    assert data["conflicts"] == []


async def test_diagnostics_reports_backup_listing_error(
    hass, hass_client, setup_entry
) -> None:
    entry = await setup_entry()
    with patch.object(backups, "list_names", side_effect=PermissionError("denied")):
        result = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert result["backups"] == []
    assert result["backups_error"] == "denied"


async def test_diagnostics_include_paused(hass, hass_client, setup_entry) -> None:
    entry = await setup_entry()
    result = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert result["data"]["paused"] is False
    assert result["data"]["pending"] == 0
    assert result["data"]["incoming_commits"] == 0

    await entry.runtime_data.async_set_paused(True)
    result = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert result["data"]["paused"] is True
    assert result["data"]["status"] == "paused"
    assert TOKEN not in json.dumps(result)
