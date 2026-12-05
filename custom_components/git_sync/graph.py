"""Exact commit ancestry and merge bases, walking parent links only.

Dulwich's `can_fast_forward` and `find_merge_base` order their walk by commit
time and prune by it, so equal timestamps (several commits in one second) or
clock skew between machines can make them wrong. These helpers never look at
commit times; a full walk is fine for repositories of thousands of commits.

A commit missing from the object store raises KeyError when the walk needs
its parents.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from dulwich.repo import BaseRepo


def _walk(repo: BaseRepo, starts: Iterable[bytes], stop: set[bytes] | None = None):
    """Yield every commit reachable from `starts` (included) once.

    Commits in `stop` are yielded but their parents are not followed.
    """
    parents = repo.parents_provider()
    seen = set(starts)
    queue = deque(seen)
    while queue:
        sha = queue.popleft()
        yield sha
        if stop is not None and sha in stop:
            continue
        for parent in parents.get_parents(sha):
            if parent not in seen:
                seen.add(parent)
                queue.append(parent)


def is_ancestor(repo: BaseRepo, ancestor: bytes, descendant: bytes) -> bool:
    """Whether `ancestor` is reachable from `descendant` (or equal to it)."""
    return any(sha == ancestor for sha in _walk(repo, [descendant]))


def merge_bases(repo: BaseRepo, a: bytes, b: bytes) -> list[bytes]:
    """All lowest common ancestors of `a` and `b`, sorted; empty if unrelated.

    A common ancestor is a base unless it is a strict ancestor of another
    common ancestor.
    """
    of_a = set(_walk(repo, [a]))
    # Walking from b without passing through common commits reaches every
    # lowest common ancestor first; what lies below them is common anyway.
    frontier = {sha for sha in _walk(repo, [b], stop=of_a) if sha in of_a}
    parents = repo.parents_provider()
    below = {p for sha in frontier for p in parents.get_parents(sha)}
    strict = set(_walk(repo, below))
    return sorted(frontier - strict)
