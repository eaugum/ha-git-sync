"""Tests for the engine's outgoing sync (HA -> remote)."""

from __future__ import annotations

from pathlib import Path

import pytest
from gitutil import make_remote_commit, remote_file, remote_tip

from custom_components.git_sync import engine as engine_module
from custom_components.git_sync.const import DEFAULT_INCLUDE
from custom_components.git_sync.engine import OutgoingResult, SyncConfig, SyncEngine
from custom_components.git_sync.errors import LockHeld, PushRejected
from custom_components.git_sync.gitrepo import LocalRepo
from custom_components.git_sync.remote import RemoteConfig, push
from custom_components.git_sync.scope import Scope
from custom_components.git_sync.secret_scan import scan_file

BRANCH = "main"
AUTHOR = "Test User <test@example.com>"
MERGED = b"refs/git_sync/merged"
SECRET = "api_key: abcdef123456\n"


def _cfg(bare: Path, **kwargs) -> SyncConfig:
    return SyncConfig(
        remote=RemoteConfig(url=str(bare), branch=BRANCH, username=None, token=None),
        include=tuple(DEFAULT_INCLUDE),
        exclude=(),
        author_name="Test User",
        author_email="test@example.com",
        **kwargs,
    )


def _seed(config_dir: Path, bare_remote: Path) -> None:
    """Commit the initial in-scope state and push it to the remote."""
    repo = LocalRepo.init(config_dir, BRANCH)
    scope = Scope.for_repo(config_dir, DEFAULT_INCLUDE, ())
    with repo.lock() as lock:
        repo.commit_worktree(scope, repo.status(scope), AUTHOR, lock)
    push(repo, _cfg(bare_remote).remote, repo.head())


@pytest.fixture
def engine_factory(config_dir: Path, bare_remote: Path):
    """Build an engine on a seeded config dir; kwargs go to SyncConfig."""
    _seed(config_dir, bare_remote)

    def factory(**kwargs) -> SyncEngine:
        return SyncEngine(config_dir, _cfg(bare_remote, **kwargs))

    return factory


@pytest.fixture
def engine(engine_factory) -> SyncEngine:
    """An engine on a config dir whose initial state is already pushed."""
    return engine_factory()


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
    engine = SyncEngine(config_dir, _cfg(other))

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
    engine = SyncEngine(root, _cfg(bare_remote))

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
