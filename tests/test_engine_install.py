"""Tests for the engine's Install and backup restore."""

from __future__ import annotations

import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from dulwich import porcelain
from dulwich.index import read_index_dict
from dulwich.objects import Blob
from gitutil import BRANCH, make_remote_commit, remote_file, remote_tip

from custom_components.git_sync import backups
from custom_components.git_sync.const import DEFAULT_INCLUDE
from custom_components.git_sync.engine import InstallResult, OutgoingResult, SyncEngine
from custom_components.git_sync.errors import (
    ConflictsOpen,
    GitSyncError,
    LocalChangesPending,
    LockHeld,
    SecretsFound,
)
from custom_components.git_sync.scope import Scope

NOW = datetime(2026, 12, 5, 13, 14, 15, tzinfo=UTC)


def _status(engine: SyncEngine):
    return engine.repo.status(Scope.for_repo(engine.root, DEFAULT_INCLUDE, ()))


def _index(engine: SyncEngine) -> dict:
    with open(engine.root / ".git" / "index", "rb") as f:
        return read_index_dict(f)


def test_install_writes_in_scope_only(
    engine: SyncEngine, bare_remote: Path, config_dir: Path
) -> None:
    make_remote_commit(
        bare_remote,
        BRANCH,
        {"automations.yaml": b"- id: remote\n", "www/x.js": b"alert(1)\n"},
    )

    result = engine.install(NOW)

    assert result.files == ("automations.yaml",)
    assert (config_dir / "automations.yaml").read_bytes() == b"- id: remote\n"
    assert not (config_dir / "www").exists()


def test_install_moves_head_and_status_clean(
    engine: SyncEngine, bare_remote: Path, config_dir: Path
) -> None:
    old = engine.repo.head()
    tip = make_remote_commit(
        bare_remote,
        BRANCH,
        {
            "automations.yaml": b"- id: remote\n",
            "packages/deep/new.yaml": b"a: 1\n",
            "www/x.js": b"alert(1)\n",
        },
    )

    result = engine.install(NOW)

    assert result == InstallResult(
        old=old,
        new=tip,
        files=("automations.yaml", "packages/deep/new.yaml"),
        backup="20261205-131415",
    )
    assert engine.repo.head() == tip
    assert engine.repo.get_ref(b"refs/heads/main") == tip
    assert _status(engine).is_clean
    assert engine.incoming() is None
    # The index covers the whole new tree, out-of-scope paths included.
    index = _index(engine)
    assert set(index) == {
        b"automations.yaml",
        b"configuration.yaml",
        b"packages/deep/new.yaml",
        b"www/x.js",
    }
    assert index[b"automations.yaml"].size == len(b"- id: remote\n")
    assert index[b"www/x.js"].size == 0  # zeroed stat: git rehashes it
    git_status = porcelain.status(str(config_dir))
    assert git_status.staged == {"add": [], "delete": [], "modify": []}
    # Truthful: the out-of-scope file is in HEAD but was never written.
    assert git_status.unstaged == [b"www/x.js"]
    # A following outgoing sync has nothing to do.
    out = engine.outgoing_sync()
    assert out.committed is None and out.pushed is None


def test_install_backs_up_changed_files(
    engine: SyncEngine, bare_remote: Path, config_dir: Path
) -> None:
    old = engine.repo.head()
    tip = make_remote_commit(
        bare_remote,
        BRANCH,
        {
            "automations.yaml": b"- id: remote\n",
            "configuration.yaml": None,
            "packages/new.yaml": b"a: 1\n",
        },
    )

    result = engine.install(NOW)

    assert result.backup == "20261205-131415"
    assert not (config_dir / "configuration.yaml").exists()
    manifest = json.loads(
        (
            config_dir / ".git_sync" / "backups" / result.backup / "manifest.json"
        ).read_text()
    )
    assert manifest["old_sha"] == old.decode()
    assert manifest["new_sha"] == tip.decode()
    assert manifest["files"] == [
        {"path": "automations.yaml", "existed": True, "mode": 0o100644},
        {"path": "configuration.yaml", "existed": True, "mode": 0o100644},
        {"path": "packages/new.yaml", "existed": False},
    ]

    changed = engine.restore_backup(None)

    assert changed == ["automations.yaml", "configuration.yaml", "packages/new.yaml"]
    assert (config_dir / "automations.yaml").read_bytes() == b"[]\n"
    assert (config_dir / "configuration.yaml").read_bytes() == (
        b"homeassistant:\n  name: Home\n"
    )
    assert not (config_dir / "packages").exists()


def test_install_prunes_backups(engine: SyncEngine, bare_remote: Path) -> None:
    for i in range(12):
        make_remote_commit(bare_remote, BRANCH, {"automations.yaml": f"{i}\n".encode()})
        engine.install(NOW + timedelta(minutes=i))
    assert len(backups.list_names(engine.root)) == 10


def test_install_survives_prune_failure(
    engine: SyncEngine, bare_remote: Path, config_dir: Path, caplog
) -> None:
    tip = make_remote_commit(bare_remote, BRANCH, {"automations.yaml": b"x: 1\n"})

    with patch.object(backups, "prune", side_effect=OSError("disk full")):
        result = engine.install(NOW)

    assert result.new == tip
    assert engine.repo.head() == tip
    assert (config_dir / "automations.yaml").read_bytes() == b"x: 1\n"
    assert "Could not prune old install backups: disk full" in caplog.text


def test_install_runs_outgoing_first(
    engine: SyncEngine, bare_remote: Path, config_dir: Path
) -> None:
    (config_dir / "packages").mkdir()
    (config_dir / "packages" / "local.yaml").write_bytes(b"local: 1\n")
    make_remote_commit(bare_remote, BRANCH, {"automations.yaml": b"- id: remote\n"})

    result = engine.install(NOW)

    assert (config_dir / "packages" / "local.yaml").read_bytes() == b"local: 1\n"
    assert (config_dir / "automations.yaml").read_bytes() == b"- id: remote\n"
    assert result.files == ("automations.yaml",)
    assert engine.repo.head() == remote_tip(bare_remote, BRANCH)
    assert remote_file(bare_remote, BRANCH, "packages/local.yaml") == b"local: 1\n"
    assert _status(engine).is_clean


def test_install_blocked_by_conflict_raises(
    engine: SyncEngine, bare_remote: Path, config_dir: Path
) -> None:
    (config_dir / "automations.yaml").write_bytes(b"- id: local\n")
    make_remote_commit(bare_remote, BRANCH, {"automations.yaml": b"- id: remote\n"})

    with pytest.raises(ConflictsOpen):
        engine.install(NOW)

    assert (config_dir / "automations.yaml").read_bytes() == b"- id: local\n"
    assert backups.list_names(config_dir) == []


def test_install_blocked_by_secret_raises(
    engine: SyncEngine, bare_remote: Path, config_dir: Path
) -> None:
    (config_dir / "configuration.yaml").write_bytes(b"api_key: abcdef123456\n")
    make_remote_commit(bare_remote, BRANCH, {"automations.yaml": b"- id: remote\n"})

    with pytest.raises(SecretsFound):
        engine.install(NOW)

    assert (config_dir / "automations.yaml").read_bytes() == b"[]\n"


def test_install_nothing_to_install(engine: SyncEngine) -> None:
    with pytest.raises(GitSyncError, match="nothing to install"):
        engine.install(NOW)


def test_install_never_touches_secrets_or_storage(
    engine: SyncEngine, bare_remote: Path, config_dir: Path
) -> None:
    tip = make_remote_commit(
        bare_remote,
        BRANCH,
        {"secrets.yaml": b"wifi: stolen\n", ".storage/x": b"{}\n"},
    )

    result = engine.install(NOW)

    assert result.files == ()
    assert result.backup is None
    assert (config_dir / "secrets.yaml").read_bytes() == b"wifi: hunter2\n"
    assert not (config_dir / ".storage" / "x").exists()
    assert engine.repo.head() == tip
    assert backups.list_names(config_dir) == []


def test_install_sets_exec_bit_from_tree_mode(
    engine: SyncEngine, bare_remote: Path, config_dir: Path
) -> None:
    from dulwich.object_store import commit_tree_changes
    from dulwich.objects import Commit
    from dulwich.repo import Repo

    repo = Repo(str(bare_remote))
    try:
        tip = repo.refs[b"refs/heads/main"]
        blob = Blob.from_string(b"#!/bin/sh\n")
        repo.object_store.add_object(blob)
        commit = Commit()
        commit.tree = commit_tree_changes(
            repo.object_store,
            repo[tip].tree,
            [(b"packages/run.sh", 0o100755, blob.id)],
        )
        commit.parents = [tip]
        commit.author = commit.committer = b"R <r@example.com>"
        commit.author_time = commit.commit_time = 0
        commit.author_timezone = commit.commit_timezone = 0
        commit.message = b"exec"
        repo.object_store.add_object(commit)
        repo.refs[b"refs/heads/main"] = commit.id
    finally:
        repo.close()

    engine.install(NOW)

    mode = os.stat(config_dir / "packages" / "run.sh").st_mode
    assert mode & stat.S_IXUSR
    assert _index(engine)[b"packages/run.sh"].mode == 0o100755
    assert not os.stat(config_dir / "automations.yaml").st_mode & stat.S_IXUSR


def test_install_deletes_and_prunes_empty_dirs(
    engine: SyncEngine, bare_remote: Path, config_dir: Path
) -> None:
    make_remote_commit(bare_remote, BRANCH, {"packages/a/b/c.yaml": b"x: 1\n"})
    engine.install(NOW)
    (config_dir / "packages" / "keep.txt").write_bytes(b"not in a tree\n")
    make_remote_commit(bare_remote, BRANCH, {"packages/a/b/c.yaml": None})

    result = engine.install(NOW + timedelta(minutes=1))

    assert result.files == ("packages/a/b/c.yaml",)
    assert not (config_dir / "packages" / "a").exists()
    assert (config_dir / "packages" / "keep.txt").exists()


def test_install_refuses_symlinked_directory(
    engine: SyncEngine, bare_remote: Path, config_dir: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, config_dir / "packages")
    old = engine.repo.head()
    make_remote_commit(
        bare_remote,
        BRANCH,
        {"automations.yaml": b"- id: remote\n", "packages/evil.yaml": b"x: 1\n"},
    )

    with pytest.raises(GitSyncError):
        engine.install(NOW)

    assert list(outside.iterdir()) == []
    assert (config_dir / "automations.yaml").read_bytes() == b"[]\n"
    assert engine.repo.head() == old
    assert backups.list_names(config_dir) == []


def test_install_refuses_symlinked_file(
    engine: SyncEngine, bare_remote: Path, config_dir: Path, tmp_path: Path
) -> None:
    target = tmp_path / "outside.yaml"
    target.write_bytes(b"outside\n")
    (config_dir / "packages").mkdir()
    os.symlink(target, config_dir / "packages" / "link.yaml")
    make_remote_commit(bare_remote, BRANCH, {"packages/link.yaml": b"x: 1\n"})

    with pytest.raises(GitSyncError):
        engine.install(NOW)

    assert target.read_bytes() == b"outside\n"
    assert (config_dir / "packages" / "link.yaml").is_symlink()


def test_interrupted_install_recovers_cleanly(
    engine: SyncEngine,
    bare_remote: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = engine.repo.head()
    make_remote_commit(
        bare_remote,
        BRANCH,
        {"automations.yaml": b"- id: remote\n", "www/x.js": b"alert(1)\n"},
    )

    def crash(*args, **kwargs):
        raise OSError("power cut")

    with monkeypatch.context() as m:
        m.setattr(engine.repo, "update_ref", crash)
        with pytest.raises(OSError, match="power cut"):
            engine.install(NOW)

    # Files were written, but the branch did not move.
    assert (config_dir / "automations.yaml").read_bytes() == b"- id: remote\n"
    assert engine.repo.head() == old
    assert not (config_dir / ".git" / "index.lock").exists()

    out = engine.outgoing_sync()

    assert out.conflicts == () and out.findings == ()
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"- id: remote\n"
    assert remote_file(bare_remote, BRANCH, "www/x.js") == b"alert(1)\n"
    assert _status(engine).is_clean

    result = engine.install(NOW + timedelta(minutes=1))

    assert engine.repo.head() == remote_tip(bare_remote, BRANCH)
    assert (config_dir / "automations.yaml").read_bytes() == b"- id: remote\n"
    assert result.files == ()
    assert _status(engine).is_clean


def test_install_refuses_to_overwrite_late_local_edit(
    engine: SyncEngine,
    bare_remote: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_remote_commit(bare_remote, BRANCH, {"automations.yaml": b"- id: remote\n"})

    def outgoing_then_edit() -> OutgoingResult:
        engine.fetch()
        # The user saves a file between the outgoing sync and the write phase.
        (config_dir / "automations.yaml").write_bytes(b"- id: late\n")
        return OutgoingResult()

    monkeypatch.setattr(engine, "outgoing_sync", outgoing_then_edit)

    with pytest.raises(GitSyncError, match="local changes"):
        engine.install(NOW)

    assert (config_dir / "automations.yaml").read_bytes() == b"- id: late\n"
    assert backups.list_names(config_dir) == []


def test_restore_refuses_out_of_scope_path(
    engine: SyncEngine, config_dir: Path
) -> None:
    (config_dir / "notes.txt").write_bytes(b"current\n")
    (config_dir / "automations.yaml").write_bytes(b"- id: new\n")
    name = backups.create(
        config_dir, ["automations.yaml", "notes.txt"], "a" * 40, "b" * 40, NOW
    )
    (config_dir / "notes.txt").write_bytes(b"changed\n")
    (config_dir / "automations.yaml").write_bytes(b"- id: newer\n")

    with pytest.raises(GitSyncError, match="outside the sync scope"):
        engine.restore_backup(name)

    # Validated before any write: the in-scope file is untouched as well.
    assert (config_dir / "automations.yaml").read_bytes() == b"- id: newer\n"
    assert (config_dir / "notes.txt").read_bytes() == b"changed\n"


def test_restore_takes_the_index_lock(engine: SyncEngine, config_dir: Path) -> None:
    name = backups.create(config_dir, ["automations.yaml"], "a" * 40, "b" * 40, NOW)
    (config_dir / "automations.yaml").write_bytes(b"- id: changed\n")
    engine.outgoing_sync()
    lock = config_dir / ".git" / "index.lock"
    lock.write_bytes(b"")

    with pytest.raises(LockHeld):
        engine.restore_backup(name)
    assert (config_dir / "automations.yaml").read_bytes() == b"- id: changed\n"

    lock.unlink()
    assert engine.restore_backup(name) == ["automations.yaml"]
    assert (config_dir / "automations.yaml").read_bytes() == b"[]\n"
    assert not lock.exists()


def test_restore_refuses_to_overwrite_unsynced_local_edit(
    engine: SyncEngine, config_dir: Path, bare_remote: Path
) -> None:
    make_remote_commit(bare_remote, BRANCH, {"automations.yaml": b"- id: remote\n"})
    engine.fetch()
    engine.install(NOW)
    (config_dir / "automations.yaml").write_bytes(b"- id: user edit\n")

    with pytest.raises(LocalChangesPending) as err:
        engine.restore_backup(None)

    assert str(err.value) == "local changes not yet synced: automations.yaml"
    assert (config_dir / "automations.yaml").read_bytes() == b"- id: user edit\n"
    assert not (config_dir / ".git" / "index.lock").exists()

    engine.outgoing_sync()
    assert engine.restore_backup(None) == ["automations.yaml"]
    assert (config_dir / "automations.yaml").read_bytes() == b"[]\n"


def test_restore_ignores_unsynced_edits_outside_the_backup(
    engine: SyncEngine, config_dir: Path, bare_remote: Path
) -> None:
    make_remote_commit(bare_remote, BRANCH, {"automations.yaml": b"- id: remote\n"})
    engine.fetch()
    engine.install(NOW)
    (config_dir / "configuration.yaml").write_bytes(b"homeassistant: {}\n")

    assert engine.restore_backup(None) == ["automations.yaml"]
