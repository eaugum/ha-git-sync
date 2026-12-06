"""Local repository access: open/init, branch state, index lock and status."""

from __future__ import annotations

import errno
import os
import stat
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from dulwich.index import (
    ConflictedIndexEntry,
    IndexEntry,
    index_entry_from_stat,
    read_index_dict,
    write_index_dict,
)
from dulwich.object_store import commit_tree_changes, iter_tree_contents
from dulwich.objects import Blob, Commit, Tree
from dulwich.repo import Repo

from .errors import BranchMismatch, GitSyncError, LockHeld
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

    @property
    def dulwich_repo(self) -> Repo:
        """The underlying dulwich repository (for the remote module)."""
        return self._repo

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

    def update_ref(self, name: bytes, old: bytes | None, new: bytes) -> None:
        """Move a ref from `old` to `new`; raise GitSyncError if it moved meanwhile."""
        if not self._repo.refs.set_if_equals(name, old, new):
            raise GitSyncError(f"{name.decode()} moved during the update")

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

    # -- commits ------------------------------------------------------------

    def write_tree_commit(
        self,
        tree: bytes,
        parents: Sequence[bytes],
        author: str,
        message: str,
    ) -> bytes:
        """Write a commit object for `tree`; never moves a ref."""
        commit = Commit()
        commit.tree = tree
        commit.parents = list(parents)
        commit.author = commit.committer = author.encode()
        commit.author_time = commit.commit_time = int(time.time())
        commit.author_timezone = commit.commit_timezone = 0
        commit.encoding = b"UTF-8"
        commit.message = message.encode()
        self._repo.object_store.add_object(commit)
        return commit.id

    def write_commit(
        self,
        parent_tree_commit: bytes | None,
        changes: Mapping[str, bytes | None],
        parents: Sequence[bytes],
        author: str,
        message: str,
    ) -> bytes:
        """Apply `changes` (None deletes) to a commit's tree and commit it.

        Entries not named in `changes` (out-of-scope files, gitlinks) are kept
        as they are. Existing file modes are preserved.
        """
        store = self._repo.object_store
        if parent_tree_commit is None:
            base = Tree()
            store.add_object(base)
            base_id = base.id
        else:
            base_id = store[parent_tree_commit].tree
        modes = {p: v[0] for p, v in self.tree_files(parent_tree_commit, None).items()}
        tree_changes: list[tuple[bytes, int | None, bytes | None]] = []
        for path, data in changes.items():
            if data is None:
                tree_changes.append((path.encode(), None, None))
                continue
            blob = Blob.from_string(data)
            store.add_object(blob)
            tree_changes.append((path.encode(), modes.get(path, 0o100644), blob.id))
        tree = commit_tree_changes(store, base_id, tree_changes)
        return self.write_tree_commit(tree, parents, author, message)

    def read_file(self, rel: str) -> tuple[os.stat_result, bytes] | None:
        """Return (stat, bytes) of a working-tree regular file, else None.

        None means the path is gone or is not a regular file (a symlink, FIFO,
        socket or device), the same as status treats symlinks. The file is
        opened without following a symlink and without blocking, and checked
        on the open descriptor, so it cannot be swapped in between.
        """
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd = os.open(self.root / rel, flags)
        except FileNotFoundError, NotADirectoryError:
            return None
        except OSError as err:
            if err.errno == errno.ELOOP:  # O_NOFOLLOW on a symlink
                return None
            raise
        with os.fdopen(fd, "rb") as f:
            # stat first: a write between stat and read then mismatches
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return None
            return st, f.read()

    def commit_worktree(
        self,
        scope: Scope,
        status: WorktreeStatus,
        author: str,
        lock: IndexLock,
        *,
        contents: Mapping[str, tuple[os.stat_result, bytes] | None] | None = None,
    ) -> bytes | None:
        """Commit in-scope changes and drop denied tracked paths.

        Moves the current branch, refreshes `lock.entries` for the committed
        paths and writes the index. Returns None if there is nothing to commit.

        `contents` supplies already-read (lstat, bytes) for paths, which are
        then committed as given and never re-read from disk; None marks a path
        that vanished. Paths absent from `contents` are read here.
        """
        contents = contents or {}
        parent = self.head()
        tracked = self.tree_files(parent, None)
        gitlinks = self._tree_entries(parent)[1]

        def eligible(rel: str) -> bool:
            return not self._under(rel, gitlinks) and scope.matches(rel)

        changes: dict[str, bytes | None] = {}
        stats: dict[str, os.stat_result] = {}
        letters: dict[str, str] = {}
        for rel in filter(eligible, status.added + status.modified):
            read = contents[rel] if rel in contents else self.read_file(rel)
            if read is None:
                if rel in tracked:
                    changes[rel] = None
                    letters[rel] = "D"
                continue
            stats[rel], changes[rel] = read
            letters[rel] = "A" if rel in status.added else "M"
        for rel in (*filter(eligible, status.deleted), *status.denied_tracked):
            changes[rel] = None
            letters[rel] = "D"
        if not changes:
            return None
        branch = self.current_branch()
        if branch is None:
            raise BranchMismatch("cannot commit on a detached HEAD")
        body = "".join(f"{letters[p]} {p}\n" for p in sorted(letters))
        message = f"Home Assistant: {len(letters)} files changed\n\n{body}"
        sha = self.write_commit(
            parent, changes, [parent] if parent else [], author, message
        )
        for rel, data in changes.items():
            key = rel.encode()
            if data is None:
                lock.entries.pop(key, None)
                continue
            mode = tracked[rel][0] if rel in tracked else 0o100644
            lock.entries[key] = index_entry_from_stat(
                stats[rel], Blob.from_string(data).id, mode
            )
        # Compare-and-swap: a branch moved meanwhile (terminal git) is never
        # overwritten; the index is then left untouched.
        self.update_ref(_HEADS + branch.encode(), parent, sha)
        lock.commit()
        return sha
