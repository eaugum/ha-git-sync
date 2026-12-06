"""Tests for commits built from the parent tree."""

from __future__ import annotations

import os
from pathlib import Path

from dulwich.index import read_index_dict
from dulwich.object_store import commit_tree_changes
from dulwich.objects import Blob, Commit, Tree

from custom_components.git_sync.const import DEFAULT_INCLUDE
from custom_components.git_sync.gitrepo import LocalRepo, WorktreeStatus
from custom_components.git_sync.scope import Scope

AUTHOR = "Home Assistant <ha@example.com>"


def _scope() -> Scope:
    return Scope(DEFAULT_INCLUDE, [])


def _seed(
    repo: LocalRepo,
    files: dict[str, tuple[bytes, int]],
    gitlinks: tuple[str, ...] = (),
) -> bytes:
    """Create a parent commit with nested trees, write files to disk, set branch."""
    store = repo._repo.object_store
    store.add_object(Tree())
    changes = []
    for path, (data, mode) in files.items():
        blob = Blob.from_string(data)
        store.add_object(blob)
        changes.append((path.encode(), mode, blob.id))
        full = repo.root / path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(data)
        os.chmod(full, mode & 0o777)
    for path in gitlinks:
        changes.append((path.encode(), 0o160000, b"1" * 40))
    commit = Commit()
    commit.tree = commit_tree_changes(store, Tree().id, changes)
    commit.parents = []
    commit.author = commit.committer = b"T <t@example.com>"
    commit.author_time = commit.commit_time = 1
    commit.author_timezone = commit.commit_timezone = 0
    commit.message = b"seed"
    store.add_object(commit)
    repo._repo.refs[b"refs/heads/main"] = commit.id
    return commit.id


def _commit(repo: LocalRepo) -> bytes | None:
    status = repo.status(_scope())
    with repo.lock() as lock:
        return repo.commit_worktree(_scope(), status, AUTHOR, lock)


def _paths(repo: LocalRepo, sha: bytes) -> dict[str, tuple[int, bytes]]:
    return repo._tree_entries(sha)[0]


def test_commit_preserves_out_of_scope_entries(tmp_path: Path) -> None:
    repo = LocalRepo.init(tmp_path / "r", "main")
    parent = _seed(
        repo,
        {
            "automations.yaml": (b"[]\n", 0o100644),
            "www/a.js": (b"js", 0o100644),
            "custom_components/x/y.py": (b"py", 0o100644),
        },
    )
    (repo.root / "automations.yaml").write_text("- id: 1\n")
    status = repo.status(_scope())
    assert status.denied_tracked == ("custom_components/x/y.py",)
    sha = _commit(repo)
    assert sha is not None
    files = _paths(repo, sha)
    assert files["www/a.js"] == _paths(repo, parent)["www/a.js"]
    assert "custom_components/x/y.py" not in files
    assert files["automations.yaml"][1] == Blob.from_string(b"- id: 1\n").id
    assert repo.head() == sha
    assert repo._repo[sha].parents == [parent]


def test_commit_message_and_body(tmp_path: Path) -> None:
    repo = LocalRepo.init(tmp_path / "r", "main")
    _seed(repo, {"automations.yaml": (b"[]\n", 0o100644)})
    (repo.root / "automations.yaml").write_text("x: 1\n")
    (repo.root / "scripts.yaml").write_text("{}\n")
    sha = _commit(repo)
    commit = repo._repo[sha]
    assert commit.message == (
        b"Home Assistant: 2 files changed\n\nM automations.yaml\nA scripts.yaml\n"
    )
    assert commit.author == commit.committer == AUTHOR.encode()


def test_denied_paths_listed_as_deleted(tmp_path: Path) -> None:
    repo = LocalRepo.init(tmp_path / "r", "main")
    _seed(repo, {"secrets.yaml": (b"a: b\n", 0o100644)})
    sha = _commit(repo)
    assert repo._repo[sha].message == (
        b"Home Assistant: 1 files changed\n\nD secrets.yaml\n"
    )


def test_commit_updates_index_for_committed_paths(tmp_path: Path) -> None:
    repo = LocalRepo.init(tmp_path / "r", "main")
    _seed(repo, {"automations.yaml": (b"[]\n", 0o100644)})
    (repo.root / "automations.yaml").write_text("- id: 1\n")
    (repo.root / "scripts.yaml").write_text("{}\n")
    assert _commit(repo) is not None
    assert repo.status(_scope()).is_clean
    with open(repo.root / ".git" / "index", "rb") as f:
        entries = read_index_dict(f)
    assert entries[b"automations.yaml"].sha == Blob.from_string(b"- id: 1\n").id
    assert b"scripts.yaml" in entries


def test_commit_removes_deleted_from_index(tmp_path: Path) -> None:
    repo = LocalRepo.init(tmp_path / "r", "main")
    _seed(repo, {"automations.yaml": (b"[]\n", 0o100644)})
    assert _commit(repo) is None
    (repo.root / "automations.yaml").unlink()
    with repo.lock() as lock:
        lock.entries[b"automations.yaml"] = object()  # type: ignore[assignment]
        assert repo.commit_worktree(_scope(), repo.status(_scope()), AUTHOR, lock)
    with open(repo.root / ".git" / "index", "rb") as f:
        assert b"automations.yaml" not in read_index_dict(f)


def test_commit_keeps_existing_file_mode(tmp_path: Path) -> None:
    repo = LocalRepo.init(tmp_path / "r", "main")
    _seed(repo, {"automations.yaml": (b"#!/bin/sh\n", 0o100755)})
    (repo.root / "automations.yaml").write_text("#!/bin/sh\necho hi\n")
    sha = _commit(repo)
    assert _paths(repo, sha)["automations.yaml"][0] == 0o100755


def test_commit_leaves_gitlink_untouched(tmp_path: Path) -> None:
    repo = LocalRepo.init(tmp_path / "r", "main")
    _seed(repo, {"automations.yaml": (b"[]\n", 0o100644)}, gitlinks=("esphome",))
    (repo.root / "esphome").mkdir()
    (repo.root / "esphome" / "node.yaml").write_text("a: 1\n")
    (repo.root / "automations.yaml").write_text("x: 1\n")
    sha = _commit(repo)
    tree = repo._repo[repo._repo[sha].tree]
    assert tree[b"esphome"] == (0o160000, b"1" * 40)
    assert "esphome/node.yaml" not in _paths(repo, sha)


def test_vanished_file_is_treated_as_deleted(tmp_path: Path) -> None:
    repo = LocalRepo.init(tmp_path / "r", "main")
    _seed(repo, {"automations.yaml": (b"[]\n", 0o100644)})
    (repo.root / "automations.yaml").write_text("x: 1\n")
    (repo.root / "scripts.yaml").write_text("{}\n")
    status = repo.status(_scope())
    (repo.root / "automations.yaml").unlink()
    (repo.root / "scripts.yaml").unlink()
    with repo.lock() as lock:
        sha = repo.commit_worktree(_scope(), status, AUTHOR, lock)
    assert repo._repo[sha].message == (
        b"Home Assistant: 1 files changed\n\nD automations.yaml\n"
    )


def test_first_commit_on_unborn_branch(tmp_path: Path) -> None:
    repo = LocalRepo.init(tmp_path / "r", "main")
    (repo.root / "automations.yaml").write_text("[]\n")
    sha = _commit(repo)
    assert repo._repo[sha].parents == []
    assert repo.head() == sha


def test_write_tree_commit_does_not_move_refs(tmp_path: Path) -> None:
    repo = LocalRepo.init(tmp_path / "r", "main")
    parent = _seed(repo, {"automations.yaml": (b"[]\n", 0o100644)})
    sha = repo.write_tree_commit(repo._repo[parent].tree, [parent], AUTHOR, "merge")
    assert repo.head() == parent
    assert repo._repo[sha].parents == [parent]


def test_nothing_to_commit_returns_none(tmp_path: Path) -> None:
    repo = LocalRepo.init(tmp_path / "r", "main")
    parent = _seed(repo, {"automations.yaml": (b"[]\n", 0o100644)})
    assert _commit(repo) is None
    assert repo.head() == parent


def test_commit_worktree_guards_gitlinks_and_scope(tmp_path: Path) -> None:
    repo = LocalRepo.init(tmp_path / "r", "main")
    _seed(repo, {"automations.yaml": (b"[]\n", 0o100644)}, gitlinks=("esphome",))
    (repo.root / "esphome").mkdir()
    (repo.root / "esphome" / "node.yaml").write_text("a: 1\n")
    (repo.root / "www").mkdir()
    (repo.root / "www" / "x.js").write_text("x")
    (repo.root / "scripts.yaml").write_text("{}\n")
    status = WorktreeStatus(
        added=("esphome/node.yaml", "www/x.js", "scripts.yaml"),
    )
    with repo.lock() as lock:
        sha = repo.commit_worktree(_scope(), status, AUTHOR, lock)
    files = _paths(repo, sha)
    assert set(files) == {"automations.yaml", "scripts.yaml"}
    assert repo._repo[repo._repo[sha].tree][b"esphome"] == (0o160000, b"1" * 40)
    assert repo._repo[sha].message.endswith(b"\n\nA scripts.yaml\n")


def test_commit_uses_provided_contents_without_rereading(tmp_path: Path) -> None:
    repo = LocalRepo.init(tmp_path / "r", "main")
    _seed(repo, {"a.yaml": (b"a: 1\n", 0o100644), "b.yaml": (b"b: 1\n", 0o100644)})
    (repo.root / "a.yaml").write_bytes(b"a: 2\n")
    (repo.root / "b.yaml").write_bytes(b"b: 2\n")
    (repo.root / "c.yaml").write_bytes(b"c: 1\n")
    status = repo.status(_scope())
    provided = repo.read_file("a.yaml")
    # Rewritten after it was read: the provided bytes must win.
    (repo.root / "a.yaml").write_bytes(b"a: 3\n")
    contents = {"a.yaml": provided, "c.yaml": None}

    with repo.lock() as lock:
        sha = repo.commit_worktree(_scope(), status, AUTHOR, lock, contents=contents)

    files = _paths(repo, sha)
    store = repo._repo.object_store
    assert store[files["a.yaml"][1]].data == b"a: 2\n"
    assert store[files["b.yaml"][1]].data == b"b: 2\n"  # not provided: read here
    assert "c.yaml" not in files  # None: treated as vanished
    with open(repo.root / ".git" / "index", "rb") as f:
        index = read_index_dict(f)
    assert index[b"a.yaml"].sha == Blob.from_string(b"a: 2\n").id


def test_commit_refuses_when_branch_moved_meanwhile(tmp_path: Path) -> None:
    """A branch moved by someone else during the commit is never overwritten."""
    import pytest

    from custom_components.git_sync.errors import GitSyncError

    repo = LocalRepo.init(tmp_path / "r", "main")
    _seed(repo, {"a.yaml": (b"a: 1\n", 0o100644)})
    (repo.root / "a.yaml").write_bytes(b"a: 2\n")
    status = repo.status(_scope())
    original_write = repo.write_commit
    moved: list[bytes] = []

    def write_then_move(*args, **kwargs):
        sha = original_write(*args, **kwargs)
        # e.g. `git reset --soft` / `git update-ref` from a terminal
        other = original_write(None, {"x.yaml": b"x\n"}, [], AUTHOR, "elsewhere")
        repo._repo.refs[b"refs/heads/main"] = other
        moved.append(other)
        return sha

    repo.write_commit = write_then_move  # type: ignore[method-assign]
    with pytest.raises(GitSyncError), repo.lock() as lock:
        repo.commit_worktree(_scope(), status, AUTHOR, lock)

    assert repo._repo.refs[b"refs/heads/main"] == moved[0]
    assert not (repo.root / ".git" / "index.lock").exists()
