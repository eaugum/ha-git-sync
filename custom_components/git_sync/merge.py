"""Ancestry relation and in-memory three-way merge.

Nothing here touches the working tree or the index; trees and blobs are only
written to the object store.
"""

from __future__ import annotations

import difflib
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Literal

from dulwich.graph import can_fast_forward, find_merge_base
from dulwich.merge import Merger, three_way_merge
from dulwich.object_store import commit_tree_changes, iter_tree_contents
from dulwich.objects import Blob

from .gitrepo import LocalRepo

Choice = Literal["ours", "theirs"]
_Entry = tuple[int, bytes]


class Relation(Enum):
    """How the local branch tip relates to the remote branch tip."""

    SAME = "same"
    REMOTE_MISSING = "remote_missing"
    REMOTE_BEHIND = "remote_behind"
    LOCAL_BEHIND = "local_behind"
    DIVERGED = "diverged"
    UNRELATED = "unrelated"


@dataclass(frozen=True)
class Conflict:
    """A conflicted path; shas are blob shas, None means the side is absent."""

    path: str
    base: bytes | None
    ours: bytes | None
    theirs: bytes | None
    ours_mode: int | None
    theirs_mode: int | None


@dataclass(frozen=True)
class MergeResult:
    """The merged tree (may hold conflict markers) and its conflicts."""

    tree: bytes
    conflicts: tuple[Conflict, ...]


def relation(repo: LocalRepo, local: bytes | None, remote: bytes | None) -> Relation:
    """Classify the local tip against the remote tip."""
    if remote is None:
        return Relation.REMOTE_MISSING
    if local is None:
        return Relation.UNRELATED
    if local == remote:
        return Relation.SAME
    dul = repo.dulwich_repo
    if not find_merge_base(dul, [local, remote]):
        return Relation.UNRELATED
    if can_fast_forward(dul, remote, local):
        return Relation.REMOTE_BEHIND
    if can_fast_forward(dul, local, remote):
        return Relation.LOCAL_BEHIND
    return Relation.DIVERGED


def _entries(repo: LocalRepo, tree: bytes | None) -> dict[bytes, _Entry]:
    if tree is None:
        return {}
    store = repo.dulwich_repo.object_store
    return {e.path: (e.mode, e.sha) for e in iter_tree_contents(store, tree)}


def merge(repo: LocalRepo, local: bytes, remote: bytes) -> MergeResult:
    """Three-way merge `remote` into `local` in memory."""
    dul = repo.dulwich_repo
    store = dul.object_store
    bases = find_merge_base(dul, [local, remote])
    base_commit = store[bases[0]] if bases else None
    merger = Merger(store)
    tree, conflicted = three_way_merge(
        store, base_commit, store[local], store[remote], merger=merger
    )
    store.add_object(tree)

    base = _entries(repo, base_commit.tree if base_commit else None)
    ours = _entries(repo, store[local].tree)
    theirs = _entries(repo, store[remote].tree)

    paths = set(conflicted)
    # Delete/modify: never let a merge silently pick a side.
    for path in base.keys() | ours.keys() | theirs.keys():
        b, o, t = base.get(path), ours.get(path), theirs.get(path)
        if b is not None and (
            (o is None and t is not None and t != b)
            or (t is None and o is not None and o != b)
        ):
            paths.add(path)

    conflicts = []
    for path in sorted(paths):
        b, o, t = base.get(path), ours.get(path), theirs.get(path)
        conflicts.append(
            Conflict(
                path=path.decode(),
                base=b[1] if b else None,
                ours=o[1] if o else None,
                theirs=t[1] if t else None,
                ours_mode=o[0] if o else None,
                theirs_mode=t[0] if t else None,
            )
        )
    return MergeResult(tree.id, tuple(conflicts))


def resolve(
    repo: LocalRepo, result: MergeResult, choices: Mapping[str, Choice]
) -> bytes:
    """Return a tree where every conflicted path takes the chosen side."""
    present = _entries(repo, result.tree)
    changes: list[tuple[bytes, int | None, bytes | None]] = []
    for c in result.conflicts:
        if c.path not in choices:
            raise ValueError(f"no choice for conflict at {c.path}")
        choice = choices[c.path]
        if choice == "ours":
            mode, sha = c.ours_mode, c.ours
        elif choice == "theirs":
            mode, sha = c.theirs_mode, c.theirs
        else:
            raise ValueError(f"invalid choice for {c.path}: {choice!r}")
        if sha is None:
            # The merge may already have dropped the path.
            if c.path.encode() in present:
                changes.append((c.path.encode(), None, None))
        else:
            changes.append((c.path.encode(), mode, sha))
    store = repo.dulwich_repo.object_store
    return commit_tree_changes(store, result.tree, changes)


def _lines(repo: LocalRepo, sha: bytes | None) -> list[str] | None:
    """Decoded lines of a blob; None if binary."""
    if sha is None:
        return []
    blob = repo.dulwich_repo.object_store[sha]
    assert isinstance(blob, Blob)
    data = blob.data
    if b"\x00" in data:
        return None
    try:
        return data.decode().splitlines()
    except UnicodeDecodeError:
        return None


def conflict_diff(repo: LocalRepo, c: Conflict, max_lines: int = 40) -> str:
    """Unified diff from ours (Home Assistant) to theirs (Remote)."""
    ours = _lines(repo, c.ours)
    theirs = _lines(repo, c.theirs)
    if ours is None or theirs is None:
        return "binary file differs"
    lines = list(
        difflib.unified_diff(ours, theirs, "Home Assistant", "Remote", lineterm="", n=3)
    )
    if len(lines) > max_lines:
        extra = len(lines) - max_lines
        lines = [*lines[:max_lines], f"… ({extra} more lines)"]
    return "\n".join(lines)
