"""Tests for the local repository wrapper."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from dulwich.index import IndexEntry
from dulwich.objects import Blob, Commit, Tree
from dulwich.repo import Repo

from custom_components.git_sync.const import DEFAULT_INCLUDE
from custom_components.git_sync.errors import BranchMismatch, LockHeld
from custom_components.git_sync.gitrepo import LocalRepo
from custom_components.git_sync.scope import Scope


def _scope() -> Scope:
    return Scope(DEFAULT_INCLUDE, [])


def _commit_files(repo: LocalRepo, files: dict[str, bytes], gitlinks=()) -> bytes:
    """Commit exactly `files` (and gitlinks) on the current branch via dulwich."""
    raw = repo._repo
    tree = Tree()
    for path, data in files.items():
        blob = Blob.from_string(data)
        raw.object_store.add_object(blob)
        tree.add(path.encode(), 0o100644, blob.id)
    for path in gitlinks:
        tree.add(path.encode(), 0o160000, b"1" * 40)
    raw.object_store.add_object(tree)
    commit = Commit()
    commit.tree = tree.id
    commit.parents = [repo.head()] if repo.head() else []
    commit.author = commit.committer = b"T <t@example.com>"
    commit.author_time = commit.commit_time = 1
    commit.author_timezone = commit.commit_timezone = 0
    commit.message = b"c"
    raw.object_store.add_object(commit)
    raw.refs[b"refs/heads/main"] = commit.id
    return commit.id


def test_init_sets_branch_without_commits(tmp_path: Path) -> None:
    assert not LocalRepo.exists(tmp_path / "r")
    repo = LocalRepo.init(tmp_path / "r", "main")
    assert LocalRepo.exists(tmp_path / "r")
    assert repo.current_branch() == "main"
    assert repo.head() is None
    assert repo.tree_files(None, None) == {}
    repo.ensure_branch("main")
    assert LocalRepo.open(tmp_path / "r").current_branch() == "main"


def test_detached_head_raises_branch_mismatch(tmp_path: Path) -> None:
    repo = LocalRepo.init(tmp_path / "r", "main")
    sha = _commit_files(repo, {"a.yaml": b"a"})
    (tmp_path / "r" / ".git" / "HEAD").write_bytes(sha + b"\n")
    assert repo.current_branch() is None
    with pytest.raises(BranchMismatch):
        repo.ensure_branch("main")


def test_other_branch_raises_branch_mismatch(tmp_path: Path) -> None:
    repo = LocalRepo.init(tmp_path / "r", "dev")
    with pytest.raises(BranchMismatch):
        repo.ensure_branch("main")


def test_lock_held_raises(tmp_path: Path) -> None:
    repo = LocalRepo.init(tmp_path / "r", "main")
    lock_file = tmp_path / "r" / ".git" / "index.lock"
    lock_file.write_bytes(b"other")
    with pytest.raises(LockHeld), repo.lock():
        pass
    assert lock_file.read_bytes() == b"other"


def test_lock_released_on_exit(tmp_path: Path) -> None:
    repo = LocalRepo.init(tmp_path / "r", "main")
    lock_file = tmp_path / "r" / ".git" / "index.lock"
    with repo.lock() as lock:
        assert lock_file.exists()
        assert lock.entries == {}
    assert not lock_file.exists()
    assert not (tmp_path / "r" / ".git" / "index").exists()
    with pytest.raises(RuntimeError), repo.lock():
        raise RuntimeError
    assert not lock_file.exists()


def test_lock_commit_round_trips_through_dulwich(tmp_path: Path) -> None:
    repo = LocalRepo.init(tmp_path / "r", "main")
    sha = Blob.from_string(b"x").id
    with repo.lock() as lock:
        lock.entries[b"a.yaml"] = IndexEntry(
            (1, 0), (1, 0), 0, 0, 0o100644, 0, 0, 1, sha
        )
        lock.commit()
    assert not (tmp_path / "r" / ".git" / "index.lock").exists()
    index = Repo(str(tmp_path / "r")).open_index()
    assert list(index) == [b"a.yaml"]
    assert index[b"a.yaml"].sha == sha
    with repo.lock() as lock:
        assert set(lock.entries) == {b"a.yaml"}


def test_status_lists_in_scope_only(tmp_path: Path, config_dir: Path) -> None:
    repo = LocalRepo.init(config_dir, "main")
    status = repo.status(_scope())
    assert status.added == ("automations.yaml", "configuration.yaml")
    assert status.modified == status.deleted == ()
    assert "secrets.yaml" not in status.added
    assert not any(p.endswith(".db") for p in status.added)
    assert not status.is_clean


def test_status_detects_modify_and_delete(config_dir: Path) -> None:
    repo = LocalRepo.init(config_dir, "main")
    _commit_files(
        repo,
        {
            "configuration.yaml": (config_dir / "configuration.yaml").read_bytes(),
            "automations.yaml": (config_dir / "automations.yaml").read_bytes(),
            "gone.yaml": b"x",
        },
    )
    (config_dir / "gone.yaml").write_text("x")
    assert repo.status(_scope()).is_clean
    (config_dir / "gone.yaml").unlink()
    (config_dir / "automations.yaml").write_text("- id: 1\n")
    (config_dir / "new.yaml").write_text("n\n")
    status = repo.status(_scope())
    assert status.added == ("new.yaml",)
    assert status.modified == ("automations.yaml",)
    assert status.deleted == ("gone.yaml",)
    assert status.changed == ("new.yaml", "automations.yaml", "gone.yaml")


def test_status_reports_denied_tracked(config_dir: Path) -> None:
    repo = LocalRepo.init(config_dir, "main")
    _commit_files(
        repo, {"secrets.yaml": b"wifi: hunter2\n", "configuration.yaml": b"c"}
    )
    status = repo.status(_scope())
    assert status.denied_tracked == ("secrets.yaml",)
    assert "secrets.yaml" not in status.deleted


def test_gitlinks_and_paths_under_them_are_skipped(config_dir: Path) -> None:
    repo = LocalRepo.init(config_dir, "main")
    (config_dir / "packages" / "sub").mkdir(parents=True)
    (config_dir / "packages" / "sub" / "x.yaml").write_text("x\n")
    commit = _commit_files(
        repo, {"configuration.yaml": b"c"}, gitlinks=["packages/sub"]
    )
    assert repo.tree_files(commit, None) == {
        "configuration.yaml": (0o100644, Blob.from_string(b"c").id)
    }
    assert "packages/sub/x.yaml" not in repo.status(_scope()).added


def test_refs_are_reread_each_call(config_dir: Path) -> None:
    repo = LocalRepo.init(config_dir, "main")
    assert repo.head() is None
    sha = _commit_files(repo, {"a.yaml": b"a"})
    assert repo.head() == sha
    repo.set_ref(b"refs/git_sync/merged", sha)
    assert repo.get_ref(b"refs/git_sync/merged") == sha
    assert repo.get_ref(b"refs/git_sync/nope") is None


def test_same_size_rewrite_is_detected_even_with_same_mtime(config_dir: Path) -> None:
    repo = LocalRepo.init(config_dir, "main")
    path = config_dir / "automations.yaml"
    path.write_text("- id: 1\n")
    _commit_files(
        repo,
        {
            "automations.yaml": b"- id: 1\n",
            "configuration.yaml": (config_dir / "configuration.yaml").read_bytes(),
        },
    )
    assert repo.status(_scope()).is_clean
    stamp = path.stat().st_mtime_ns
    path.write_text("- id: 2\n")
    os.utime(path, ns=(stamp, stamp))
    assert repo.status(_scope()).modified == ("automations.yaml",)


def test_old_files_are_served_from_cache_and_cache_is_pruned(config_dir: Path) -> None:
    repo = LocalRepo.init(config_dir, "main")
    old = time.time_ns() - 60_000_000_000
    for name in ("automations.yaml", "configuration.yaml"):
        os.utime(config_dir / name, ns=(old, old))
    repo.status(_scope())
    assert set(repo._hash_cache) == {"automations.yaml", "configuration.yaml"}
    (config_dir / "automations.yaml").unlink()
    repo.status(_scope())
    assert set(repo._hash_cache) == {"configuration.yaml"}


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
def test_unreadable_tracked_file_is_not_a_deletion(config_dir: Path) -> None:
    repo = LocalRepo.init(config_dir, "main")
    _commit_files(repo, {"automations.yaml": b"[]\n"})
    path = config_dir / "automations.yaml"
    path.chmod(0)
    try:
        with pytest.raises(PermissionError):
            repo.status(_scope())
    finally:
        path.chmod(0o644)


def test_read_file_returns_regular_files_only(config_dir: Path) -> None:
    repo = LocalRepo.init(config_dir, "main")
    (config_dir / "target.txt").write_text("api_key: abcdef123456\n")
    (config_dir / "link.yaml").symlink_to(config_dir / "target.txt")
    os.mkfifo(config_dir / "pipe.yaml")

    read = repo.read_file("automations.yaml")
    assert read is not None and read[1] == b"[]\n"
    assert repo.read_file("link.yaml") is None
    assert repo.read_file("pipe.yaml") is None  # never blocks on the FIFO
    assert repo.read_file("missing.yaml") is None


def test_file_replaced_by_symlink_after_status_is_not_committed(
    config_dir: Path,
) -> None:
    repo = LocalRepo.init(config_dir, "main")
    scope = Scope.for_repo(config_dir, DEFAULT_INCLUDE, ())
    with repo.lock() as lock:
        repo.commit_worktree(scope, repo.status(scope), "A <a@b>", lock)
    (config_dir / "automations.yaml").write_text("- id: new\n")
    status = repo.status(scope)
    (config_dir / "outside.txt").write_text("not for the repo\n")
    (config_dir / "automations.yaml").unlink()
    (config_dir / "automations.yaml").symlink_to(config_dir / "outside.txt")

    with repo.lock() as lock:
        sha = repo.commit_worktree(scope, status, "A <a@b>", lock)

    assert "automations.yaml" not in repo.tree_files(sha, None)
