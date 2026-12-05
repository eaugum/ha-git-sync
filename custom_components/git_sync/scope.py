"""Scope of synced files: include/exclude globs, .gitignore and the hard deny list."""

from __future__ import annotations

import glob
import os
import re
from collections.abc import Callable, Iterator, Sequence
from functools import lru_cache
from pathlib import Path

from .const import DEFAULT_INCLUDE

__all__ = ["DEFAULT_INCLUDE", "DENY_PATTERNS", "Scope", "is_denied"]

DENY_PATTERNS: tuple[str, ...] = (
    "secrets.yaml",
    "**/secrets.yaml",
    ".storage/**",
    ".cloud/**",
    ".git/**",
    "*.db",
    "*.db-*",
    "*.log*",
    "*.key",
    "*.pem",
    "id_*",
    ".ssh/**",
    "ssh/**",
    "zigbee2mqtt/**",
    "deps/**",
    "tts/**",
    ".cache/**",
    "custom_components/**",
    ".HA_VERSION",
    ".git_sync/**",
)

_WILDCARDS = frozenset("*?[")


@lru_cache(maxsize=512)
def _regex(pattern: str) -> re.Pattern[str]:
    return re.compile(glob.translate(pattern, recursive=True, include_hidden=True))


def _glob_match(pattern: str, path: str) -> bool:
    return _regex(pattern).fullmatch(path) is not None


def _tails(path: str) -> Iterator[str]:
    """Yield the path and every tail starting at a segment boundary."""
    yield path
    idx = path.find("/")
    while idx != -1:
        yield path[idx + 1 :]
        idx = path.find("/", idx + 1)


def is_denied(path: str) -> bool:
    """Return True if the path (or a tail of it) matches the hard deny list."""
    if ".git" in path.split("/"):
        # A bare `.git` file (submodule/worktree pointer) is not matched by `.git/**`.
        return True
    return any(_glob_match(p, tail) for tail in _tails(path) for p in DENY_PATTERNS)


def _dir_denied(rel_dir: str) -> bool:
    """Return True if nothing below this directory can ever be in scope."""
    return is_denied(rel_dir) or is_denied(f"{rel_dir}/_")


class Scope:
    """Decides which paths take part in syncing."""

    def __init__(
        self,
        include: Sequence[str],
        exclude: Sequence[str],
        ignored: Callable[[str], bool] | None = None,
    ) -> None:
        self.include = tuple(include)
        self.exclude = tuple(exclude)
        self._ignored = ignored

    @classmethod
    def for_repo(
        cls, root: Path, include: Sequence[str], exclude: Sequence[str]
    ) -> Scope:
        """Build a scope that also honours the repository's .gitignore files."""
        ignored: Callable[[str], bool] | None = None
        if (root / ".git").exists():
            from dulwich.ignore import IgnoreFilterManager
            from dulwich.repo import Repo

            manager = IgnoreFilterManager.from_repo(Repo(str(root)))

            def ignored(path: str) -> bool:
                return bool(manager.is_ignored(path))

        return cls(include, exclude, ignored)

    def matches(self, path: str) -> bool:
        """Return True if the file path is in scope."""
        return (
            any(_glob_match(p, path) for p in self.include)
            and not any(_glob_match(p, path) for p in self.exclude)
            and not (self._ignored is not None and self._ignored(path))
            and not is_denied(path)
        )

    def _dir_excluded(self, rel_dir: str) -> bool:
        """Return True if an exclude glob covers everything below the directory."""
        return any(
            p.endswith("/**") and _glob_match(p[:-3], rel_dir) for p in self.exclude
        )

    def iter_files(self, root: Path) -> Iterator[str]:
        """Yield sorted, in-scope regular files, walking only where needed."""
        found: set[str] = set()
        seen_walks: set[tuple[str, ...]] = set()
        for pattern in self.include:
            segments = pattern.split("/")
            prefix: list[str] = []
            for seg in segments:
                if _WILDCARDS & set(seg):
                    break
                prefix.append(seg)
            if len(prefix) == len(segments):
                # Fully static: a single file path.
                if (
                    self._is_regular(root / pattern)
                    and not self._dir_blocked(root, "/".join(segments[:-1]))
                    and self.matches(pattern)
                ):
                    found.add(pattern)
                continue
            key = (tuple(prefix), len(segments), "**" in segments)
            if key in seen_walks:
                continue
            seen_walks.add(key)
            remaining = len(segments) - len(prefix)
            deep = "**" in segments
            rel = "/".join(prefix)
            if rel and self._dir_blocked(root, rel):
                continue
            self._walk(root, rel, 1, remaining, deep, found)
        yield from sorted(found)

    def _dir_blocked(self, root: Path, rel_dir: str) -> bool:
        if not rel_dir:
            return False
        parts = rel_dir.split("/")
        for i in range(1, len(parts) + 1):
            sub = "/".join(parts[:i])
            if _dir_denied(sub) or self._dir_excluded(sub) or (root / sub).is_symlink():
                return True
        return False

    @staticmethod
    def _is_regular(path: Path) -> bool:
        return path.is_file() and not path.is_symlink()

    def _walk(
        self,
        root: Path,
        rel_dir: str,
        depth: int,
        remaining: int,
        deep: bool,
        found: set[str],
    ) -> None:
        try:
            with os.scandir(root / rel_dir if rel_dir else root) as it:
                entries = list(it)
        except OSError:
            return
        for entry in entries:
            rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if _dir_denied(rel) or self._dir_excluded(rel):
                        continue
                    if deep or depth + 1 <= remaining:
                        self._walk(root, rel, depth + 1, remaining, deep, found)
                elif entry.is_file(follow_symlinks=False) and self.matches(rel):
                    found.add(rel)
            except OSError:
                continue
