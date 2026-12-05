"""Local repository access: open/init, branch state, index lock and status."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from dulwich.index import (
    ConflictedIndexEntry,
    IndexEntry,
    read_index_dict,
    write_index_dict,
)
from dulwich.object_store import iter_tree_contents
from dulwich.objects import Blob
from dulwich.repo import Repo

from .errors import BranchMismatch, LockHeld
from .scope import Scope, is_denied

_HEADS = b"refs/heads/"
_SYMREF = b"ref: "
_GITLINK = 0o160000
_RACY_NS = 2_000_000_000


@dataclass(frozen=True)
class WorktreeStatus:
    """In-scope differences between the working tree and HEAD."""

    added: tuple[str, ...] = ()
    modified: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()
    denied_tracked: tuple[str, ...] = ()

    @property
    def changed(self) -> tuple[str, ...]:
        """All added, modified and deleted paths."""
        return self.added + self.modified + self.deleted

    @property
    def is_clean(self) -> bool:
        """True if there are no in-scope changes."""
        return not self.changed


class IndexLock:
    """Holds `.git/index.lock` and a mutable copy of the index entries."""

    def __init__(self, index_path: Path, lock_path: Path) -> None:
        self._index_path = index_path
        self._lock_path = lock_path
        self._fd: int | None = None
        self._committed = False
        self.entries: dict[bytes, IndexEntry | ConflictedIndexEntry] = {}

    def acquire(self) -> None:
        """Create the lock file exclusively and load the current index."""
        try:
            self._fd = os.open(
                self._lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644
            )
        except FileExistsError as err:
            raise LockHeld(f"{self._lock_path} exists") from err
        try:
            if self._index_path.exists():
                with open(self._index_path, "rb") as f:
                    self.entries = read_index_dict(f)
        except BaseException:
            self.release()
            raise

    def commit(self) -> None:
        """Write the entries into the lock file and rename it over the index."""
        if self._fd is None:
            raise ValueError("lock is not held")
        with os.fdopen(self._fd, "wb", closefd=False) as f:
            write_index_dict(f, self.entries)
            f.flush()
            os.fsync(self._fd)
        os.replace(self._lock_path, self._index_path)
        self._committed = True
        self._close()

    def release(self) -> None:
        """Drop the lock; remove the lock file unless it was committed."""
        self._close()
        if not self._committed:
            try:
                os.unlink(self._lock_path)
            except FileNotFoundError:
                pass

    def _close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


class LocalRepo:
    """A dulwich repository rooted at the Home Assistant config directory."""

    def __init__(self, root: Path, repo: Repo) -> None:
        self.root = root
        self._repo = repo
        self._hash_cache: dict[str, tuple[int, int, bytes]] = {}

    @staticmethod
    def exists(root: Path) -> bool:
        """Return True if `root` contains a git repository."""
        return (Path(root) / ".git").exists()

    @classmethod
    def open(cls, root: Path) -> LocalRepo:
        """Open an existing repository."""
        root = Path(root)
        return cls(root, Repo(str(root)))

    @classmethod
    def init(cls, root: Path, branch: str) -> LocalRepo:
        """Create a repository whose HEAD points at an unborn `branch`."""
        root = Path(root)
        repo = Repo.init(str(root), mkdir=not root.exists())
        repo.refs.set_symbolic_ref(b"HEAD", _HEADS + branch.encode())
        return cls(root, repo)

    # -- refs and branch state (never cached) ------------------------------

    def current_branch(self) -> str | None:
        """Return the checked-out branch name, or None when HEAD is detached."""
        target = self._repo.refs.read_ref(b"HEAD")
        if target is None or not target.startswith(_SYMREF):
            return None
        ref = target[len(_SYMREF) :].strip()
        if not ref.startswith(_HEADS):
            return None
        return ref[len(_HEADS) :].decode()

    def ensure_branch(self, branch: str) -> None:
        """Raise BranchMismatch unless HEAD is on `branch`."""
        current = self.current_branch()
        if current != branch:
            raise BranchMismatch(
                f"expected branch {branch!r}, found "
                f"{'a detached HEAD' if current is None else repr(current)}"
            )

    def head(self) -> bytes | None:
        """Return the commit HEAD points at, or None on an unborn branch."""
        try:
            return self._repo.refs[b"HEAD"]
        except KeyError:
            return None

    def get_ref(self, name: bytes) -> bytes | None:
        """Return the sha a ref points at, or None."""
        try:
            return self._repo.refs[name]
        except KeyError:
            return None

    def set_ref(self, name: bytes, sha: bytes) -> None:
        """Point a ref at `sha`."""
        self._repo.refs[name] = sha

    # -- index --------------------------------------------------------------

    @contextmanager
    def lock(self) -> Iterator[IndexLock]:
        """Hold `.git/index.lock`; raises LockHeld if it already exists."""
        git_dir = Path(self._repo.controldir())
        index_lock = IndexLock(git_dir / "index", git_dir / "index.lock")
        index_lock.acquire()
        try:
            yield index_lock
        finally:
            index_lock.release()

    # -- trees and status ---------------------------------------------------

    def _tree_entries(
        self, commit: bytes | None
    ) -> tuple[dict[str, tuple[int, bytes]], set[str]]:
        """Return (non-gitlink entries, gitlink paths) of a commit's tree."""
        files: dict[str, tuple[int, bytes]] = {}
        gitlinks: set[str] = set()
        if commit is None:
            return files, gitlinks
        store = self._repo.object_store
        for entry in iter_tree_contents(store, store[commit].tree):
            path = entry.path.decode()
            if entry.mode == _GITLINK:
                gitlinks.add(path)
            else:
                files[path] = (entry.mode, entry.sha)
        return files, gitlinks

    @staticmethod
    def _under(path: str, prefixes: set[str]) -> bool:
        return any(path.startswith(p + "/") for p in prefixes)

    def tree_files(
        self, commit: bytes | None, scope: Scope | None
    ) -> dict[str, tuple[int, bytes]]:
        """Map path to (mode, blob sha); skips gitlinks and paths under them."""
        files, gitlinks = self._tree_entries(commit)
        return {
            path: value
            for path, value in files.items()
            if not self._under(path, gitlinks)
            and (scope is None or scope.matches(path))
        }

    def _disk_sha(self, rel: str) -> bytes | None:
        """Hash a file; None only if it is gone. Other I/O errors propagate."""
        full = self.root / rel
        started = time.time_ns()
        try:
            st = os.lstat(full)
            cached = self._hash_cache.get(rel)
            if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                return cached[2]
            sha = Blob.from_string(full.read_bytes()).id
        except FileNotFoundError, NotADirectoryError:
            return None
        # Git's racy rule: a file modified within the timestamp granularity of
        # this read could be rewritten unnoticed, so only cache older mtimes.
        if st.st_mtime_ns < started - _RACY_NS:
            self._hash_cache[rel] = (st.st_mtime_ns, st.st_size, sha)
        else:
            self._hash_cache.pop(rel, None)
        return sha

    def status(self, scope: Scope) -> WorktreeStatus:
        """Compare in-scope disk files with in-scope HEAD entries."""
        head = self.head()
        all_files, gitlinks = self._tree_entries(head)
        denied = tuple(sorted(p for p in all_files if is_denied(p)))
        tracked = {
            p: v
            for p, v in all_files.items()
            if not self._under(p, gitlinks) and scope.matches(p)
        }
        added: list[str] = []
        modified: list[str] = []
        on_disk: set[str] = set()
        for rel in scope.iter_files(self.root):
            if self._under(rel, gitlinks):
                continue
            sha = self._disk_sha(rel)
            if sha is None:
                continue
            on_disk.add(rel)
            if rel not in tracked:
                added.append(rel)
            elif tracked[rel][1] != sha:
                modified.append(rel)
        deleted = [p for p in tracked if p not in on_disk]
        for rel in self._hash_cache.keys() - on_disk:
            del self._hash_cache[rel]
        return WorktreeStatus(
            tuple(sorted(added)),
            tuple(sorted(modified)),
            tuple(sorted(deleted)),
            denied,
        )
