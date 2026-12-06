"""Tests for the engine's outgoing sync (HA -> remote)."""

from __future__ import annotations

from pathlib import Path

import pytest
from gitutil import (
    AUTHOR,
    BRANCH,
    engine_cfg,
    make_remote_commit,
    remote_file,
    remote_tip,
)

from custom_components.git_sync import engine as engine_module
from custom_components.git_sync.engine import OutgoingResult, SyncEngine
from custom_components.git_sync.errors import GitSyncError, LockHeld, PushRejected
from custom_components.git_sync.gitrepo import LocalRepo
from custom_components.git_sync.secret_scan import scan_file

MERGED = b"refs/git_sync/merged"
SECRET = "api_key: abcdef123456\n"


def _parents(repo: LocalRepo, sha: bytes) -> list[bytes]:
    return list(repo.dulwich_repo[sha].parents)


def test_ha_change_is_committed_and_pushed(
    engine: SyncEngine, config_dir: Path, bare_remote: Path
) -> None:
    before = engine.repo.head()
    (config_dir / "automations.yaml").write_text("- id: one\n")

    result = engine.outgoing_sync()

    assert result.committed is not None
    assert result.committed != before
    assert engine.repo.head() == result.committed
    assert result.pushed == result.committed
    assert result.files == ("automations.yaml",)
    assert result.conflicts == ()
    assert result.findings == ()
    assert remote_tip(bare_remote, BRANCH) == result.committed
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"- id: one\n"


def test_no_change_no_commit(engine: SyncEngine, bare_remote: Path) -> None:
    head = engine.repo.head()
    tip = remote_tip(bare_remote, BRANCH)

    result = engine.outgoing_sync()

    assert result.committed is None
    assert result.pushed is None
    assert result.files == ()
    assert result.remote_tip == tip
    assert engine.repo.head() == head
    assert remote_tip(bare_remote, BRANCH) == tip


def test_secret_blocks_commit_and_push(
    engine: SyncEngine, config_dir: Path, bare_remote: Path
) -> None:
    head = engine.repo.head()
    tip = remote_tip(bare_remote, BRANCH)
    (config_dir / "packages").mkdir()
    (config_dir / "packages" / "api.yaml").write_text(SECRET)

    result = engine.outgoing_sync()

    assert result.committed is None
    assert result.pushed is None
    assert result.remote_tip is None
    assert [(f.path, f.line, f.kind) for f in result.findings] == [
        ("packages/api.yaml", 1, "literal_secret")
    ]
    assert engine.repo.head() == head
    assert remote_tip(bare_remote, BRANCH) == tip


def test_allowlisted_secret_is_committed(
    engine_factory, config_dir: Path, bare_remote: Path
) -> None:
    (config_dir / "packages").mkdir()
    (config_dir / "packages" / "api.yaml").write_text(SECRET)
    (finding,) = scan_file("packages/api.yaml", SECRET.encode())
    engine = engine_factory(
        allowlist=frozenset({("packages/api.yaml", finding.line_hash)})
    )

    result = engine.outgoing_sync()

    assert result.findings == ()
    assert result.committed is not None
    assert remote_file(bare_remote, BRANCH, "packages/api.yaml") == SECRET.encode()


def test_secret_scan_disabled_commits(
    engine_factory, config_dir: Path, bare_remote: Path
) -> None:
    (config_dir / "packages").mkdir()
    (config_dir / "packages" / "api.yaml").write_text(SECRET)
    engine = engine_factory(secret_scan=False)

    result = engine.outgoing_sync()

    assert result.findings == ()
    assert result.pushed == result.committed is not None
    assert remote_file(bare_remote, BRANCH, "packages/api.yaml") == SECRET.encode()


def test_remote_ahead_is_not_merged_or_pushed(
    engine: SyncEngine, config_dir: Path, bare_remote: Path
) -> None:
    head = engine.repo.head()
    remote = make_remote_commit(bare_remote, BRANCH, {"packages/r.yaml": b"r: 1\n"})

    result = engine.outgoing_sync()

    assert result.committed is None
    assert result.pushed is None
    assert result.remote_tip == remote
    assert engine.repo.head() == head
    assert not (config_dir / "packages").exists()
    assert remote_tip(bare_remote, BRANCH) == remote
    assert engine.repo.get_ref(MERGED) is None


def test_diverged_clean_merge_pushed_worktree_untouched(
    engine: SyncEngine, config_dir: Path, bare_remote: Path
) -> None:
    remote = make_remote_commit(bare_remote, BRANCH, {"packages/r.yaml": b"r: 1\n"})
    (config_dir / "automations.yaml").write_text("- id: local\n")

    result = engine.outgoing_sync()

    local = engine.repo.head()
    assert result.committed == local
    merge_sha = remote_tip(bare_remote, BRANCH)
    assert result.pushed == merge_sha
    assert result.remote_tip == remote
    assert result.conflicts == ()
    assert _parents(engine.repo, merge_sha) == [local, remote]
    commit = engine.repo.dulwich_repo[merge_sha]
    assert commit.message == b"Merge remote changes into Home Assistant"
    assert commit.author == AUTHOR.encode()
    assert engine.repo.get_ref(MERGED) == merge_sha
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"- id: local\n"
    assert remote_file(bare_remote, BRANCH, "packages/r.yaml") == b"r: 1\n"
    assert not (config_dir / "packages").exists()
    assert (config_dir / "automations.yaml").read_text() == "- id: local\n"


def test_second_sync_after_clean_merge_does_nothing(
    engine: SyncEngine, config_dir: Path, bare_remote: Path
) -> None:
    make_remote_commit(bare_remote, BRANCH, {"packages/r.yaml": b"r: 1\n"})
    (config_dir / "automations.yaml").write_text("- id: local\n")
    engine.outgoing_sync()
    head = engine.repo.head()
    merge_sha = remote_tip(bare_remote, BRANCH)

    result = engine.outgoing_sync()

    assert result.committed is None
    assert result.pushed is None
    assert result.remote_tip == merge_sha
    assert engine.repo.head() == head
    assert remote_tip(bare_remote, BRANCH) == merge_sha


def test_diverged_conflict_not_pushed(
    engine: SyncEngine, config_dir: Path, bare_remote: Path
) -> None:
    remote = make_remote_commit(
        bare_remote,
        BRANCH,
        {"configuration.yaml": b"homeassistant:\n  name: Remote\n"},
    )
    (config_dir / "configuration.yaml").write_text("homeassistant:\n  name: Local\n")

    result = engine.outgoing_sync()

    assert result.committed == engine.repo.head()
    assert result.pushed is None
    assert result.remote_tip == remote
    assert [c.path for c in result.conflicts] == ["configuration.yaml"]
    assert remote_tip(bare_remote, BRANCH) == remote
    assert engine.repo.get_ref(MERGED) is None


def test_out_of_scope_remote_files_preserved(
    engine: SyncEngine, config_dir: Path, bare_remote: Path
) -> None:
    make_remote_commit(bare_remote, BRANCH, {"www/x.js": b"console.log(1)\n"})
    (config_dir / "automations.yaml").write_text("- id: local\n")

    result = engine.outgoing_sync()

    assert result.pushed == remote_tip(bare_remote, BRANCH)
    assert remote_file(bare_remote, BRANCH, "www/x.js") == b"console.log(1)\n"
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"- id: local\n"
    assert not (config_dir / "www").exists()


def test_denied_tracked_file_untracked_on_disk_kept(
    engine: SyncEngine, config_dir: Path, bare_remote: Path
) -> None:
    repo = engine.repo
    old = repo.head()
    tracked = repo.write_commit(
        old, {"secrets.yaml": b"wifi: hunter2\n"}, [old], AUTHOR, "track secrets"
    )
    repo.set_ref(b"refs/heads/" + BRANCH.encode(), tracked)

    result = engine.outgoing_sync()

    assert result.denied_tracked == ("secrets.yaml",)
    assert result.files == ("secrets.yaml",)
    assert result.committed is not None
    assert "secrets.yaml" not in repo.tree_files(result.committed, None)
    assert (config_dir / "secrets.yaml").read_text() == "wifi: hunter2\n"
    assert remote_tip(bare_remote, BRANCH) == result.committed
    assert remote_file(bare_remote, BRANCH, "secrets.yaml") is None


def test_lock_held_skips(
    engine: SyncEngine, config_dir: Path, bare_remote: Path
) -> None:
    head = engine.repo.head()
    tip = remote_tip(bare_remote, BRANCH)
    lock_file = config_dir / ".git" / "index.lock"
    lock_file.write_bytes(b"")
    (config_dir / "automations.yaml").write_text("- id: one\n")

    with pytest.raises(LockHeld):
        engine.outgoing_sync()

    assert lock_file.exists()
    assert engine.repo.head() == head
    assert remote_tip(bare_remote, BRANCH) == tip


def test_unrelated_remote_history_raises(
    engine: SyncEngine, config_dir: Path, tmp_path: Path
) -> None:
    from gitutil import make_bare

    other = make_bare(tmp_path / "other.git")
    make_remote_commit(other, BRANCH, {"configuration.yaml": b"x: 1\n"})
    engine = SyncEngine(config_dir, engine_cfg(other))

    with pytest.raises(PushRejected, match="unrelated"):
        engine.outgoing_sync()


def test_fetch_returns_remote_tip(engine: SyncEngine, bare_remote: Path) -> None:
    remote = make_remote_commit(bare_remote, BRANCH, {"packages/r.yaml": b"r: 1\n"})

    assert engine.fetch() == remote
    assert engine.repo.get_ref(b"refs/git_sync/remote/main") == remote


def test_snapshot_lists_in_scope_files(engine: SyncEngine, config_dir: Path) -> None:
    snap = engine.snapshot()

    assert set(snap) == {"automations.yaml", "configuration.yaml"}
    st = (config_dir / "automations.yaml").lstat()
    assert snap["automations.yaml"] == (st.st_mtime_ns, st.st_size)


def test_empty_repo_and_empty_remote_push_nothing(
    tmp_path: Path, bare_remote: Path
) -> None:
    root = tmp_path / "empty"
    LocalRepo.init(root, BRANCH)
    engine = SyncEngine(root, engine_cfg(bare_remote))

    result = engine.outgoing_sync()

    assert result == OutgoingResult()
    assert remote_tip(bare_remote, BRANCH) is None


def test_file_rewritten_after_scan_commits_scanned_bytes(
    engine: SyncEngine, config_dir: Path, bare_remote: Path, monkeypatch
) -> None:
    clean = b"- id: clean\n"
    (config_dir / "automations.yaml").write_bytes(clean)
    real_scan = engine_module.scan_file

    def scan_then_rewrite(path: str, data: bytes):
        findings = real_scan(path, data)
        # HA saves again, with a secret, after the content was read and scanned.
        (config_dir / path).write_text(SECRET)
        return findings

    monkeypatch.setattr(engine_module, "scan_file", scan_then_rewrite)

    result = engine.outgoing_sync()

    assert result.findings == ()
    store = engine.repo.dulwich_repo.object_store
    blob = engine.repo.tree_files(result.committed, None)["automations.yaml"][1]
    assert store[blob].data == clean
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == clean
    assert (config_dir / "automations.yaml").read_text() == SECRET


def test_pushes_record_remote_tracking_ref(
    engine: SyncEngine, config_dir: Path, bare_remote: Path
) -> None:
    ref = b"refs/git_sync/remote/" + BRANCH.encode()
    # Plain push: remote behind local.
    (config_dir / "automations.yaml").write_text("- id: one\n")
    result = engine.outgoing_sync()
    assert result.pushed == result.committed
    assert engine.repo.get_ref(ref) == result.pushed
    # Clean-merge push: remote diverged.
    make_remote_commit(bare_remote, BRANCH, {"packages/r.yaml": b"r: 1\n"})
    (config_dir / "automations.yaml").write_text("- id: two\n")
    result = engine.outgoing_sync()
    assert result.pushed == remote_tip(bare_remote, BRANCH)
    assert engine.repo.get_ref(ref) == result.pushed


def test_last_scan_is_kept_when_the_remote_fails(
    engine: SyncEngine, config_dir: Path, bare_remote: Path
) -> None:
    (config_dir / "automations.yaml").write_text(SECRET)
    engine.outgoing_sync()
    assert [f.path for f in engine.last_scan] == ["automations.yaml"]

    (config_dir / "automations.yaml").write_text("[]\n# fixed\n")
    bare_remote.rename(bare_remote.with_name("moved.git"))
    with pytest.raises(GitSyncError):
        engine.outgoing_sync()
    assert engine.last_scan == ()


def _watch_lock(monkeypatch, config_dir: Path) -> list[tuple[str, bool]]:
    """Record whether `.git/index.lock` exists during each network call."""
    seen: list[tuple[str, bool]] = []
    lock = config_dir / ".git" / "index.lock"
    for name in ("fetch", "push"):
        real = getattr(engine_module.remote, name)

        def spy(*args, _real=real, _name=name):
            seen.append((_name, lock.exists()))
            return _real(*args)

        monkeypatch.setattr(engine_module.remote, name, spy)
    return seen


def _commit_by_hand(engine: SyncEngine, config_dir: Path) -> bytes:
    """A terminal commit of a disk change: the next sync has nothing to commit."""
    (config_dir / "automations.yaml").write_text("- id: one\n")
    repo = engine.repo
    head = repo.head()
    sha = repo.write_commit(
        head, {"automations.yaml": b"- id: one\n"}, [head], AUTHOR, "by hand"
    )
    repo.set_ref(b"refs/heads/main", sha)
    return sha


def test_network_io_runs_outside_the_index_lock(
    engine: SyncEngine, config_dir: Path, monkeypatch
) -> None:
    sha = _commit_by_hand(engine, config_dir)
    seen = _watch_lock(monkeypatch, config_dir)

    result = engine.outgoing_sync()

    assert result.committed is None
    assert result.pushed == sha
    assert seen == [("fetch", False), ("push", False)]


def test_merge_push_runs_outside_the_index_lock(
    engine: SyncEngine, config_dir: Path, bare_remote: Path, monkeypatch
) -> None:
    make_remote_commit(bare_remote, BRANCH, {"scenes.yaml": b"[]\n"})
    _commit_by_hand(engine, config_dir)
    seen = _watch_lock(monkeypatch, config_dir)

    result = engine.outgoing_sync()

    assert result.committed is None
    assert result.pushed is not None
    assert seen == [("fetch", False), ("push", False)]


def test_denied_tracked_reported_only_when_committed(
    engine: SyncEngine, config_dir: Path
) -> None:
    repo = engine.repo
    head = repo.head()
    sha = repo.write_commit(
        head, {"secrets.yaml": b"wifi: hunter2\n"}, [head], AUTHOR, "oops"
    )
    repo.set_ref(b"refs/heads/main", sha)
    (config_dir / "automations.yaml").write_text(SECRET)

    blocked = engine.outgoing_sync()

    assert blocked.findings
    assert blocked.committed is None
    assert blocked.denied_tracked == ()

    (config_dir / "automations.yaml").write_text("[]\n")
    done = engine.outgoing_sync()

    assert done.committed is not None
    assert done.denied_tracked == ("secrets.yaml",)
