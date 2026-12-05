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
from dulwich.merge import merge_blobs
from dulwich.object_store import commit_tree_changes, iter_tree_contents
from dulwich.objects import Blob, Tree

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
    """The merged tree and its conflicts.

    Conflicted paths hold the local entry in `tree`, never conflict markers.
    """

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


_GITLINK = 0o160000


def _entries(store, tree: bytes | None) -> dict[str, _Entry]:
    """Flatten a tree to {path: (mode, sha)}; a gitlink is an opaque entry."""
    if tree is None:
        return {}
    return {e.path.decode(): (e.mode, e.sha) for e in iter_tree_contents(store, tree)}


def _is_text(*datas: bytes) -> bool:
    return all(b"\x00" not in d for d in datas)


def _under(path: str, prefix: str) -> bool:
    return path.startswith(prefix + "/")


def _collisions(entries: Mapping[str, _Entry]) -> set[str]:
    """File paths that also act as a directory for another path."""
    dirs = set()
    for path in entries:
        parts = path.split("/")
        for i in range(1, len(parts)):
            dirs.add("/".join(parts[:i]))
    return dirs & entries.keys()


def _apply(store, tree: bytes, changes: Mapping[str, _Entry | None]) -> bytes:
    """Apply entry changes to a tree and rebuild it.

    Rebuilding from the flattened entries (gitlinks included) lets a file and
    a directory swap places, which patching subtrees in place cannot do.
    """
    entries = {e.path: (e.mode, e.sha) for e in iter_tree_contents(store, tree)}
    for path, e in changes.items():
        if e is None:
            entries.pop(path.encode(), None)
        else:
            entries[path.encode()] = e
    empty = Tree()
    store.add_object(empty)
    return commit_tree_changes(
        store, empty.id, [(p, m, s) for p, (m, s) in sorted(entries.items())]
    )


def merge(repo: LocalRepo, local: bytes, remote: bytes) -> MergeResult:
    """Three-way merge `remote` into `local` in memory, path by path.

    Dulwich's tree-level decisions are not trusted: every blob path is merged
    on its own, so no side is ever dropped silently. Conflicted paths keep the
    entry from `local` in the result tree (never conflict markers).
    """
    dul = repo.dulwich_repo
    store = dul.object_store
    bases = [
        _entries(store, store[b].tree) for b in find_merge_base(dul, [local, remote])
    ]
    if not bases:
        bases = [{}]
    ours = _entries(store, store[local].tree)
    theirs = _entries(store, store[remote].tree)

    changes: dict[str, _Entry | None] = {}
    conflicted: set[str] = set()
    paths = set(ours) | set(theirs)
    for b in bases:
        paths |= set(b)
    for path in sorted(paths):
        o, t = ours.get(path), theirs.get(path)
        if o == t:
            continue
        base_entries = [b.get(path) for b in bases]
        if all(o == be for be in base_entries):
            changes[path] = t
        elif all(t == be for be in base_entries):
            continue
        else:
            agreed = all(be == base_entries[0] for be in base_entries)
            be = base_entries[0] if agreed else None
            merged = _merge_content(store, be, o, t)
            if merged is None:
                conflicted.add(path)
            else:
                changes[path] = merged

    # A path that is a file on one side and a directory on the other cannot
    # be merged blindly: put the file and everything under it in conflict.
    def view(use_theirs: bool) -> dict[str, _Entry]:
        out = dict(ours)
        for path, e in changes.items():
            if e is None:
                out.pop(path, None)
            else:
                out[path] = e
        if use_theirs:
            for path in conflicted:
                if path in theirs:
                    out[path] = theirs[path]
                else:
                    out.pop(path, None)
        return out

    for file_path in _collisions(view(False)) | _collisions(view(True)):
        for path in paths:
            if (path == file_path or _under(path, file_path)) and ours.get(
                path
            ) != theirs.get(path):
                conflicted.add(path)
                changes.pop(path, None)

    base_for = {}
    for path in conflicted:
        base_entries = [b.get(path) for b in bases]
        agreed = all(be == base_entries[0] for be in base_entries)
        base_for[path] = base_entries[0] if agreed else None

    tree = _apply(store, store[local].tree, changes)
    conflicts = []
    for path in sorted(conflicted):
        b, o, t = base_for[path], ours.get(path), theirs.get(path)
        conflicts.append(
            Conflict(
                path=path,
                base=b[1] if b else None,
                ours=o[1] if o else None,
                theirs=t[1] if t else None,
                ours_mode=o[0] if o else None,
                theirs_mode=t[0] if t else None,
            )
        )
    return MergeResult(tree, tuple(conflicts))


def _merge_content(
    store, base: _Entry | None, ours: _Entry | None, theirs: _Entry | None
) -> _Entry | None:
    """Merge text content when both sides changed; None means conflict."""
    if base is None or ours is None or theirs is None:
        return None
    modes = (base[0], ours[0], theirs[0])
    if _GITLINK in modes or len({m & 0o170000 for m in modes}) != 1:
        return None
    # Mode and content are independent: each follows the side that changed it.
    if ours[0] == theirs[0] or theirs[0] == base[0]:
        mode = ours[0]
    elif ours[0] == base[0]:
        mode = theirs[0]
    else:
        return None
    if ours[1] == theirs[1] or theirs[1] == base[1]:
        return mode, ours[1]
    if ours[1] == base[1]:
        return mode, theirs[1]
    blobs = [store[e[1]] for e in (base, ours, theirs)]
    if not _is_text(*(b.data for b in blobs)):
        return None
    data, had_conflicts = merge_blobs(*blobs)
    if had_conflicts:
        return None
    blob = Blob.from_string(data)
    store.add_object(blob)
    return mode, blob.id


def resolve(
    repo: LocalRepo, result: MergeResult, choices: Mapping[str, Choice]
) -> bytes:
    """Return a tree where every conflicted path takes the chosen side."""
    store = repo.dulwich_repo.object_store
    present = _entries(store, result.tree)
    changes: dict[str, _Entry | None] = {}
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
        if sha is None or mode is None:
            changes[c.path] = None
        else:
            changes[c.path] = (mode, sha)
    final = dict(present)
    for path, e in changes.items():
        if e is None:
            final.pop(path, None)
        else:
            final[path] = e
    clash = sorted(_collisions(final))
    if clash:
        raise ValueError(
            f"choices make {clash[0]} both a file and a directory; "
            "choose the same side for it and the paths under it"
        )
    return _apply(store, result.tree, changes)


def _lines(repo: LocalRepo, sha: bytes | None, mode: int | None) -> list[str] | None:
    """Decoded lines of a blob; None if binary. A gitlink is one line."""
    if sha is None:
        return []
    if mode == _GITLINK:
        return [f"Subproject commit {sha.decode()}"]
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
    ours = _lines(repo, c.ours, c.ours_mode)
    theirs = _lines(repo, c.theirs, c.theirs_mode)
    head: list[str] = []
    if c.ours_mode != c.theirs_mode and c.ours_mode and c.theirs_mode:
        head = [f"mode {c.ours_mode:o} \u2192 {c.theirs_mode:o}"]
    if c.ours == c.theirs:
        body: list[str] = []
    elif ours is None or theirs is None:
        body = ["binary file differs"]
    else:
        body = list(
            difflib.unified_diff(
                ours, theirs, "Home Assistant", "Remote", lineterm="", n=3
            )
        )
    lines = head + body
    if len(lines) > max_lines:
        extra = len(lines) - max_lines
        lines = [*lines[:max_lines], f"\u2026 ({extra} more lines)"]
    return "\n".join(lines)
