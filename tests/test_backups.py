"""Tests for install backups."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from custom_components.git_sync import backups
from custom_components.git_sync.errors import GitSyncError

NOW = datetime(2026, 12, 5, 13, 14, 15, tzinfo=UTC)
OLD = "a" * 40
NEW = "b" * 40


def _backup_dir(root: Path, name: str) -> Path:
    return root / ".git_sync" / "backups" / name


def test_create_and_restore_roundtrip(tmp_path: Path) -> None:
    root = tmp_path / "config"
    (root / "packages").mkdir(parents=True)
    (root / "automations.yaml").write_bytes(b"- id: old\r\n")
    (root / "packages" / "lights.yaml").write_bytes(b"\x00binary")

    name = backups.create(
        root,
        ["automations.yaml", "packages/lights.yaml", "packages/new.yaml"],
        OLD,
        NEW,
        NOW,
    )

    assert name == "20261205-131415"
    manifest = json.loads((_backup_dir(root, name) / "manifest.json").read_text())
    assert manifest == {
        "old_sha": OLD,
        "new_sha": NEW,
        "created": NOW.isoformat(),
        "files": [
            {"path": "automations.yaml", "existed": True, "mode": 0o100644},
            {"path": "packages/lights.yaml", "existed": True, "mode": 0o100644},
            {"path": "packages/new.yaml", "existed": False},
        ],
    }
    assert backups.list_names(root) == [name]

    # The install then changes, deletes and adds files.
    (root / "automations.yaml").write_bytes(b"- id: new\n")
    (root / "packages" / "lights.yaml").unlink()
    (root / "packages" / "new.yaml").write_bytes(b"added: 1\n")

    changed = backups.restore(root)

    assert changed == ["automations.yaml", "packages/lights.yaml", "packages/new.yaml"]
    assert (root / "automations.yaml").read_bytes() == b"- id: old\r\n"
    assert (root / "packages" / "lights.yaml").read_bytes() == b"\x00binary"
    assert not (root / "packages" / "new.yaml").exists()
    # Restoring again changes nothing.
    assert backups.restore(root, name) == []


def test_create_same_second_gets_suffix(tmp_path: Path) -> None:
    root = tmp_path / "config"
    root.mkdir()
    names = [backups.create(root, [], OLD, NEW, NOW) for _ in range(3)]
    assert names == ["20261205-131415", "20261205-131415-2", "20261205-131415-3"]
    assert backups.list_names(root) == list(reversed(names))


def test_prune_keeps_ten(tmp_path: Path) -> None:
    root = tmp_path / "config"
    root.mkdir()
    names = [
        backups.create(root, [], OLD, NEW, NOW + timedelta(minutes=i))
        for i in range(12)
    ]

    backups.prune(root)

    assert backups.list_names(root) == list(reversed(names[2:]))
    assert not _backup_dir(root, names[0]).exists()
    assert not _backup_dir(root, names[1]).exists()


def test_restore_rejects_traversal(tmp_path: Path) -> None:
    root = tmp_path / "config"
    root.mkdir()
    (root / "automations.yaml").write_bytes(b"current\n")
    name = backups.create(root, ["automations.yaml"], OLD, NEW, NOW)
    manifest_path = _backup_dir(root, name) / "manifest.json"
    manifest = json.loads(manifest_path.read_text())

    for bad in ("../outside.yaml", "/etc/passwd", "secrets.yaml", ".storage/x"):
        manifest["files"] = [
            {"path": "automations.yaml", "existed": False},
            {"path": bad, "existed": False},
        ]
        manifest_path.write_text(json.dumps(manifest))
        with pytest.raises(GitSyncError):
            backups.restore(root, name)
        # Validation happens before anything is touched.
        assert (root / "automations.yaml").read_bytes() == b"current\n"

    for bad_name in ("../config", "missing", f"{name}/..", ""):
        with pytest.raises(GitSyncError):
            backups.restore(root, bad_name)


def test_restore_refuses_symlinked_target(tmp_path: Path) -> None:
    root = tmp_path / "config"
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "packages").mkdir(parents=True)
    (root / "packages" / "a.yaml").write_bytes(b"old\n")
    name = backups.create(root, ["packages/a.yaml"], OLD, NEW, NOW)
    (root / "packages" / "a.yaml").unlink()
    (root / "packages").rmdir()
    os.symlink(outside, root / "packages")

    with pytest.raises(GitSyncError):
        backups.restore(root, name)
    assert list(outside.iterdir()) == []


def test_restore_without_backups_raises(tmp_path: Path) -> None:
    root = tmp_path / "config"
    root.mkdir()
    with pytest.raises(GitSyncError):
        backups.restore(root)


def test_restore_brings_back_the_file_mode(tmp_path: Path) -> None:
    root = tmp_path / "config"
    root.mkdir()
    script = root / "run.sh"
    script.write_bytes(b"#!/bin/sh\n")
    script.chmod(0o755)
    (root / "plain.yaml").write_bytes(b"a: 1\n")
    name = backups.create(root, ["run.sh", "plain.yaml"], OLD, NEW, NOW)
    manifest = json.loads((_backup_dir(root, name) / "manifest.json").read_text())
    assert [f["mode"] for f in manifest["files"]] == [0o100644, 0o100755]

    # Same content, mode flipped both ways: restoring puts the modes back.
    script.chmod(0o644)
    (root / "plain.yaml").chmod(0o755)

    assert backups.restore(root, name) == ["plain.yaml", "run.sh"]
    assert script.stat().st_mode & 0o111
    assert not (root / "plain.yaml").stat().st_mode & 0o111


def test_restore_without_recorded_mode_keeps_the_current_mode(
    tmp_path: Path,
) -> None:
    root = tmp_path / "config"
    root.mkdir()
    script = root / "run.sh"
    script.write_bytes(b"old\n")
    name = backups.create(root, ["run.sh"], OLD, NEW, NOW)
    manifest_path = _backup_dir(root, name) / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    for entry in manifest["files"]:
        del entry["mode"]  # a manifest from before modes were recorded
    manifest_path.write_text(json.dumps(manifest))
    script.write_bytes(b"new\n")
    script.chmod(0o755)

    assert backups.restore(root, name) == ["run.sh"]
    assert script.read_bytes() == b"old\n"
    assert script.stat().st_mode & 0o111


def test_restore_rejects_an_invalid_mode(tmp_path: Path) -> None:
    root = tmp_path / "config"
    root.mkdir()
    (root / "a.yaml").write_bytes(b"a\n")
    name = backups.create(root, ["a.yaml"], OLD, NEW, NOW)
    manifest_path = _backup_dir(root, name) / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][0]["mode"] = 0o120000
    manifest_path.write_text(json.dumps(manifest))

    with pytest.raises(GitSyncError, match="invalid file mode"):
        backups.restore(root, name)
