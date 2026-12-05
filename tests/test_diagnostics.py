"""Tests for the config entry diagnostics."""

from __future__ import annotations

import json
from pathlib import Path

import dulwich
from gitutil import BRANCH
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)

from custom_components.git_sync.const import Status

TOKEN = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0" + "P9o8N7m6L5k4J3i2"
USERNAME = "octo-user"


async def test_diagnostics_redacts_token(
    hass, hass_client, setup_entry, config_dir: Path
) -> None:
    entry = await setup_entry(include=["*.yaml"])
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
    for finding in findings:
        assert finding.masked not in dump
        assert finding.line_hash not in dump
    assert result["entry"]["data"]["token"] == "**REDACTED**"
    assert result["entry"]["data"]["username"] == "**REDACTED**"
    assert result["entry"]["data"]["branch"] == BRANCH
    assert result["entry"]["options"] == {"include": ["*.yaml"]}
    assert result["branch"] == BRANCH
    assert result["dulwich_version"] == ".".join(map(str, dulwich.__version__))
    assert result["backups"] == []
    data = result["data"]
    assert data["status"] == "blocked_secret"
    assert data["head"] == entry.runtime_data.data.head
    assert data["findings"] == [{"path": f.path, "line": f.line} for f in findings]
    assert data["conflicts"] == []
