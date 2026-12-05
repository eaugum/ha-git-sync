"""Dulwich-only helpers for building remote repositories in tests."""

from __future__ import annotations

import time
from pathlib import Path

from dulwich.object_store import commit_tree_changes, tree_lookup_path
from dulwich.objects import Blob, Commit, Tree
from dulwich.repo import Repo

_AUTHOR = b"Remote User <remote@example.com>"


def _ref(repo: Repo, name: bytes) -> bytes | None:
    try:
        return repo.refs[name]
    except KeyError:
        return None


def make_bare(path: Path) -> Path:
    """Create an empty bare repository at `path`."""
    Repo.init_bare(str(path), mkdir=True).close()
    return Path(path)


def make_remote_commit(
    bare: Path,
    branch: str,
    files: dict[str, bytes | None],
    message: str = "remote",
) -> bytes:
    """Commit `files` (None deletes) on top of the branch tip; return the sha."""
    repo = Repo(str(bare))
    try:
        ref = b"refs/heads/" + branch.encode()
        tip = _ref(repo, ref)
        base = repo[tip].tree if tip else Tree().id
        store = repo.object_store
        if tip is None:
            store.add_object(Tree())
        changes: list[tuple[bytes, int | None, bytes | None]] = []
        for path, data in files.items():
            if data is None:
                changes.append((path.encode(), None, None))
            else:
                blob = Blob.from_string(data)
                store.add_object(blob)
                changes.append((path.encode(), 0o100644, blob.id))
        commit = Commit()
        commit.tree = commit_tree_changes(store, base, changes)
        commit.parents = [tip] if tip else []
        commit.author = commit.committer = _AUTHOR
        commit.author_time = commit.commit_time = int(time.time())
        commit.author_timezone = commit.commit_timezone = 0
        commit.encoding = b"UTF-8"
        commit.message = message.encode()
        store.add_object(commit)
        repo.refs[ref] = commit.id
        return commit.id
    finally:
        repo.close()


def remote_tip(bare: Path, branch: str) -> bytes | None:
    """Return the tip sha of `branch`, or None."""
    repo = Repo(str(bare))
    try:
        return _ref(repo, b"refs/heads/" + branch.encode())
    finally:
        repo.close()


def remote_file(bare: Path, branch: str, path: str) -> bytes | None:
    """Return a file's content at the branch tip, or None if absent."""
    repo = Repo(str(bare))
    try:
        tip = _ref(repo, b"refs/heads/" + branch.encode())
        if tip is None:
            return None
        try:
            _, sha = tree_lookup_path(
                repo.object_store.__getitem__, repo[tip].tree, path.encode()
            )
        except KeyError:
            return None
        return repo[sha].data
    finally:
        repo.close()
