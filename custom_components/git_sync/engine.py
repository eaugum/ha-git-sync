"""Sync engine: the synchronous git workflows run from Home Assistant's executor."""

from __future__ import annotations

import difflib
import logging
import os
import stat
import threading
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Literal

from dulwich.ignore import IgnoreFilterManager
from dulwich.index import IndexEntry, index_entry_from_stat
from dulwich.object_store import commit_tree_changes, iter_tree_contents
from dulwich.objects import Blob, Tree
from dulwich.repo import MemoryRepo
from dulwich.walk import Walker

from . import backups, remote
from .errors import (
    ConflictsOpen,
    GitSyncError,
    LocalChangesPending,
    PushRejected,
    RemoteChanged,
    SecretsFound,
)
from .gitrepo import IndexLock, LocalRepo
from .merge import Choice, Conflict, MergeResult, Relation, merge, relation, resolve
from .remote import RemoteConfig
from .scope import Scope, is_denied
from .secret_scan import SecretFinding, filter_allowed, scan_file

_LOGGER = logging.getLogger(__name__)

MERGED_REF = b"refs/git_sync/merged"
PRE_ADOPT_REF = b"refs/git_sync/pre-adopt"
REMOTE_REF_PREFIX = b"refs/git_sync/remote/"
MAX_INCOMING_COMMITS = 50
_GITLINK = 0o160000
_SYMLINK = 0o120000
_EXECUTABLE = 0o100755
_REGULAR = 0o100644
# Above this many line pairs, line counts use a linear approximation.
_EXACT_DIFF_LIMIT = 4_000_000
MERGE_MESSAGE = "Merge remote changes into Home Assistant"
# Memoised relation()/merge() results kept before the memo is cleared.
MEMO_SIZE = 8


@dataclass(frozen=True)
class SyncConfig:
    """Everything the engine needs to know about one synced repository."""

    remote: RemoteConfig
    include: tuple[str, ...]
    exclude: tuple[str, ...]
    author_name: str
    author_email: str
    secret_scan: bool = True
    allowlist: frozenset[tuple[str, str]] = frozenset()

    @property
    def author(self) -> str:
        """The git author/committer identity."""
        return f"{self.author_name} <{self.author_email}>"


@dataclass
class OutgoingResult:
    """What one outgoing sync did."""

    committed: bytes | None = None
    files: tuple[str, ...] = ()
    pushed: bytes | None = None
    remote_tip: bytes | None = None
    conflicts: tuple[Conflict, ...] = ()
    findings: tuple[SecretFinding, ...] = ()
    denied_tracked: tuple[str, ...] = ()


@dataclass(frozen=True)
class IncomingCommit:
    """One remote commit that HA has not installed yet."""

    sha: str
    author: str
    date: datetime
    message: str


@dataclass(frozen=True)
class FileChange:
    """One in-scope file that differs between HEAD and the remote tip.

    The line counts are None for binary (non-UTF-8) content.
    """

    path: str
    change: Literal["added", "modified", "deleted"]
    added_lines: int | None
    removed_lines: int | None


@dataclass(frozen=True)
class Incoming:
    """What installing the remote tip would change."""

    installed: bytes
    latest: bytes
    commits: tuple[IncomingCommit, ...]
    files: tuple[FileChange, ...]
    not_applied: tuple[str, ...]


@dataclass(frozen=True)
class InstallResult:
    """What one Install did; `outgoing` is the outgoing sync it ran first."""

    old: bytes
    new: bytes
    files: tuple[str, ...]
    backup: str | None
    outgoing: OutgoingResult = field(default_factory=OutgoingResult, compare=False)


class FirstSyncKind(Enum):
    """How the remote branch relates to the local state at first sync."""

    REMOTE_EMPTY = "remote_empty"
    SHARED_HISTORY = "shared_history"
    UNRELATED = "unrelated"


@dataclass(frozen=True)
class FirstSyncPlan:
    """What a first sync would do; nothing has been written yet.

    `will_change` is the in-scope diff from the remote tree to the working
    tree: what Home Assistant's state will overwrite on the branch.
    `denied_tracked` are deny-listed paths the first HA commit will drop.
    `local_history` is True if the local branch already has commits; with an
    empty remote, those stay local and a fresh root commit is pushed.
    """

    kind: FirstSyncKind
    remote_tip: bytes | None
    will_change: tuple[FileChange, ...]
    denied_tracked: tuple[str, ...]
    new_repo: bool
    local_history: bool = False


def _decode(data: bytes) -> str | None:
    if b"\x00" in data:
        return None
    try:
        return data.decode()
    except UnicodeDecodeError:
        return None


def _split_lines(text: str) -> list[str]:
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


def _line_counts(old: bytes, new: bytes) -> tuple[int | None, int | None]:
    old_text, new_text = _decode(old), _decode(new)
    if old_text is None or new_text is None:
        return None, None
    old_lines, new_lines = _split_lines(old_text), _split_lines(new_text)
    start = 0
    limit = min(len(old_lines), len(new_lines))
    while start < limit and old_lines[start] == new_lines[start]:
        start += 1
    end = 0
    while end < limit - start and old_lines[-1 - end] == new_lines[-1 - end]:
        end += 1
    old_mid = old_lines[start : len(old_lines) - end]
    new_mid = new_lines[start : len(new_lines) - end]
    if len(old_mid) * len(new_mid) > _EXACT_DIFF_LIMIT:
        # SequenceMatcher is quadratic in the worst case; fall back to a linear
        # multiset comparison (exact unless lines repeat or move around).
        old_count, new_count = Counter(old_mid), Counter(new_mid)
        return (
            sum((new_count - old_count).values()),
            sum((old_count - new_count).values()),
        )
    added = removed = 0
    matcher = difflib.SequenceMatcher(None, old_mid, new_mid, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            removed += i2 - i1
            added += j2 - j1
    return added, removed


def _file_change(path: str, old: bytes | None, new: bytes | None) -> FileChange:
    """Describe a change from `old` to `new` content (None means absent)."""
    added, removed = _line_counts(old or b"", new or b"")
    change = "added" if old is None else "deleted" if new is None else "modified"
    return FileChange(path, change, added, removed)


def render_release_notes(inc: Incoming) -> str:
    """Render an incoming summary as Markdown release notes."""
    sections: list[str] = []
    if inc.commits:
        lines = ["### Commits"]
        lines += [
            f"- `{c.sha[:7]}` {c.message} \u2014 {c.author}, {c.date:%Y-%m-%d}"
            for c in inc.commits
        ]
        sections.append("\n".join(lines))
    if inc.files:
        lines = ["### Files"]
        for f in inc.files:
            if f.added_lines is None or f.removed_lines is None:
                detail = "binary"
            else:
                detail = f"+{f.added_lines} \u2212{f.removed_lines}"
            lines.append(f"- `{f.path}` ({f.change}, {detail})")
        sections.append("\n".join(lines))
    if inc.not_applied:
        lines = ["### Will not be applied (outside sync scope)"]
        lines += [f"- `{p}`" for p in inc.not_applied]
        sections.append("\n".join(lines))
    return "\n\n".join(sections) + "\n" if sections else ""


class SyncEngine:
    """Runs sync workflows against the repository at `root`."""

    def __init__(self, root: Path, cfg: SyncConfig) -> None:
        self.root = Path(root)
        self.cfg = cfg
        self._local: LocalRepo | None = None
        # The findings of the last outgoing sync's scan (see outgoing_sync).
        self.last_scan: tuple[SecretFinding, ...] | None = None
        # relation() and merge() results by commit pair: commits are
        # immutable, so a result never goes stale. Guarded by a lock because
        # the repair flow reads conflicts() outside the coordinator's lock.
        self._memo: dict[tuple[str, bytes, bytes], object] = {}
        self._memo_lock = threading.Lock()

    @property
    def repo(self) -> LocalRepo:
        """The local repository."""
        return self._repo

    @property
    def _repo(self) -> LocalRepo:
        if self._local is None:
            if not LocalRepo.exists(self.root):
                raise GitSyncError(f"no git repository at {self.root}")
            self._local = LocalRepo.open(self.root)
        return self._local

    def _remember[T](self, key: tuple[str, bytes, bytes], value: T) -> T:
        with self._memo_lock:
            if len(self._memo) >= MEMO_SIZE:
                self._memo.clear()
            self._memo[key] = value
        return value

    def _recall(self, key: tuple[str, bytes, bytes]) -> object | None:
        with self._memo_lock:
            return self._memo.get(key)

    def _relation(self, local: bytes | None, tip: bytes | None) -> Relation:
        """`relation()`, memoised for a pair of commits."""
        if local is None or tip is None:
            return relation(self._repo, local, tip)
        key = ("relation", local, tip)
        if isinstance(hit := self._recall(key), Relation):
            return hit
        return self._remember(key, relation(self._repo, local, tip))

    def _merge(self, local: bytes, tip: bytes) -> MergeResult:
        """`merge()`, memoised; the merged tree is already in the object store."""
        key = ("merge", local, tip)
        if isinstance(hit := self._recall(key), MergeResult):
            return hit
        return self._remember(key, merge(self._repo, local, tip))

    def _scope(
        self,
        include: Sequence[str] | None = None,
        exclude: Sequence[str] | None = None,
    ) -> Scope:
        # Rebuilt on every call: .gitignore files may have changed.
        include = self.cfg.include if include is None else include
        exclude = self.cfg.exclude if exclude is None else exclude
        if LocalRepo.exists(self.root):
            return Scope.for_repo(self.root, include, exclude)
        # No repository yet: honour the .gitignore files on disk all the same.
        manager = IgnoreFilterManager(str(self.root), [], False)
        return Scope(include, exclude, lambda path: bool(manager.is_ignored(path)))

    def newly_in_scope(
        self, include: Sequence[str], exclude: Sequence[str]
    ) -> tuple[str, ...]:
        """Paths a scope change would newly commit as Home Assistant changes.

        These are files in the new scope but not in the current one whose
        content differs from HEAD: untracked, modified or deleted on disk.
        """
        old = self._scope()
        status = self._repo.status(self._scope(include, exclude))
        return tuple(sorted(p for p in status.changed if not old.matches(p)))

    def fetch(self) -> bytes | None:
        """Fetch the remote branch; return its tip, or None if it is absent."""
        return remote.fetch(self._repo, self.cfg.remote)

    def _record_pushed(self, sha: bytes) -> None:
        """The remote now provably equals `sha`; keep its tracking ref current."""
        self._repo.set_ref(REMOTE_REF_PREFIX + self.cfg.remote.branch.encode(), sha)

    def snapshot(self) -> dict[str, tuple[int, int]]:
        """Return in-scope path -> (mtime_ns, size), for cheap change polling."""
        snap: dict[str, tuple[int, int]] = {}
        for rel in self._scope().iter_files(self.root):
            try:
                st = os.lstat(self.root / rel)
            except FileNotFoundError:
                continue
            snap[rel] = (st.st_mtime_ns, st.st_size)
        return snap

    @staticmethod
    def _scan(
        contents: Mapping[str, tuple[os.stat_result, bytes] | None],
        allowlist: frozenset[tuple[str, str]],
    ) -> list[SecretFinding]:
        findings: list[SecretFinding] = []
        for rel, read in contents.items():
            if read is not None:
                findings.extend(scan_file(rel, read[1]))
        return filter_allowed(findings, allowlist)

    def outgoing_sync(self) -> OutgoingResult:
        """Commit in-scope changes and bring the remote up to date with HA.

        Never touches the working tree. A diverged remote is merged in the
        object store and the merge commit is pushed; local HEAD stays put.

        `last_scan` is set to the scan's findings as soon as the scan is
        done, so it is current even if fetching or pushing fails afterwards;
        it is None if the sync stopped before scanning.
        """
        cfg = self.cfg
        repo = self._repo
        self.last_scan = None
        # The index lock covers only the commit step. Fetching, merging and
        # pushing touch neither the index nor the working tree, and the
        # branch never moves after this point, so a slow remote cannot hold
        # the lock against other git users.
        with repo.lock() as lock:
            repo.ensure_branch(cfg.remote.branch)
            scope = self._scope()
            status = repo.status(scope)
            result = OutgoingResult()
            if status.changed or status.denied_tracked:
                # Read once: the bytes committed are exactly the bytes scanned.
                contents = {
                    rel: repo.read_file(rel) for rel in status.added + status.modified
                }
                if cfg.secret_scan:
                    result.findings = tuple(self._scan(contents, cfg.allowlist))
                    self.last_scan = result.findings
                    if result.findings:
                        return result
                result.committed = repo.commit_worktree(
                    scope, status, cfg.author, lock, contents=contents
                )
                if result.committed is not None:
                    result.files = tuple(
                        sorted({*status.changed, *status.denied_tracked})
                    )
                    result.denied_tracked = status.denied_tracked
            local = repo.head()

        self.last_scan = ()
        result.remote_tip = tip = remote.fetch(repo, cfg.remote)
        match self._relation(local, tip):
            case Relation.SAME | Relation.LOCAL_BEHIND:
                pass
            case Relation.REMOTE_MISSING if local is None:
                pass  # both sides empty: nothing to push
            case Relation.REMOTE_MISSING | Relation.REMOTE_BEHIND:
                remote.push(repo, cfg.remote, local)
                self._record_pushed(local)
                result.pushed = local
            case Relation.DIVERGED:
                merged = self._merge(local, tip)
                if merged.conflicts:
                    result.conflicts = merged.conflicts
                else:
                    sha = repo.write_tree_commit(
                        merged.tree, [local, tip], cfg.author, MERGE_MESSAGE
                    )
                    remote.push(repo, cfg.remote, sha)
                    self._record_pushed(sha)
                    repo.set_ref(MERGED_REF, sha)
                    result.pushed = sha
            case Relation.UNRELATED:
                raise PushRejected("remote history is unrelated")
        return result

    def _entries(self, commit: bytes) -> dict[str, tuple[int, bytes]]:
        store = self._repo.dulwich_repo.object_store
        return {
            e.path.decode(): (e.mode, e.sha)
            for e in iter_tree_contents(store, store[commit].tree)
        }

    def incoming(self) -> Incoming | None:
        """Summarise what the fetched remote tip would change; no network."""
        repo = self._repo
        head = repo.head()
        tip = repo.get_ref(REMOTE_REF_PREFIX + self.cfg.remote.branch.encode())
        if head is None or tip is None:
            return None
        if self._relation(head, tip) is not Relation.LOCAL_BEHIND:
            return None
        dul = repo.dulwich_repo
        store = dul.object_store
        scope = self._scope()
        old, new = self._entries(head), self._entries(tip)
        gitlinks = {
            path
            for entries in (old, new)
            for path, (mode, _) in entries.items()
            if mode == _GITLINK
        }
        files: list[FileChange] = []
        not_applied: list[str] = []
        for path in sorted(old.keys() | new.keys()):
            before, after = old.get(path), new.get(path)
            if before == after:
                continue
            under_link = any(path.startswith(g + "/") for g in gitlinks)
            modes = (before[0] if before else 0, after[0] if after else 0)
            special = _GITLINK in modes or _SYMLINK in modes
            if under_link or special or not scope.matches(path):
                not_applied.append(path)
                continue
            files.append(
                _file_change(
                    path,
                    store[before[1]].data if before else None,
                    store[after[1]].data if after else None,
                )
            )
        walker = Walker(store, include=[tip], exclude=[head])
        commits = []
        for entry in walker:
            c = entry.commit
            tz = timezone(timedelta(seconds=c.author_timezone))
            commits.append(
                IncomingCommit(
                    sha=c.id.decode(),
                    author=c.author.split(b" <")[0].decode(errors="replace"),
                    date=datetime.fromtimestamp(c.author_time, tz),
                    message=c.message.decode(errors="replace").split("\n", 1)[0],
                )
            )
            if len(commits) == MAX_INCOMING_COMMITS:
                break
        return Incoming(head, tip, tuple(commits), tuple(files), tuple(not_applied))

    def install(self, now: datetime) -> InstallResult:
        """Bring the in-scope working tree and the branch to the remote tip.

        Runs an outgoing sync first, backs up every file it will change, then
        writes and deletes only in-scope files and moves the branch.
        """
        out = self.outgoing_sync()
        if out.findings:
            raise SecretsFound(list(out.findings))
        if out.conflicts:
            raise ConflictsOpen(f"{len(out.conflicts)} conflicting file(s)")
        repo = self._repo
        root = self.root
        branch = self.cfg.remote.branch
        with repo.lock() as lock:
            repo.ensure_branch(branch)
            # Recomputed under the lock, so the tip cannot move under us.
            inc = self.incoming()
            if inc is None:
                raise GitSyncError("nothing to install")
            scope = self._scope()
            target = self._entries(inc.latest)
            changes = {f.path: target.get(f.path) for f in inc.files}
            # Validate every path before anything is written.
            for path in changes:
                if not scope.matches(path):
                    raise GitSyncError(f"{path!r} is outside the sync scope")
                backups.check_path(root, path)
            if dirty := self._dirty(changes, scope):
                raise GitSyncError(
                    f"local changes appeared during install: {', '.join(dirty)}"
                )
            backup = None
            if changes:
                backup = backups.create(
                    root,
                    changes,
                    inc.installed.decode(),
                    inc.latest.decode(),
                    now,
                )
            store = repo.dulwich_repo.object_store
            for path, entry in sorted(changes.items()):
                if entry is None:
                    backups.delete_file(root, path)
                else:
                    mode, sha = entry
                    backups.write_file(
                        root, path, store[sha].data, executable=mode == _EXECUTABLE
                    )
            repo.update_ref(b"refs/heads/" + branch.encode(), inc.installed, inc.latest)
            lock.entries = self._index_for(inc.latest, scope)
            lock.commit()
        try:
            backups.prune(root)
        except (OSError, GitSyncError) as err:
            # The install itself is complete; old backups are only kept longer.
            _LOGGER.warning("Could not prune old install backups: %s", err)
        return InstallResult(
            inc.installed, inc.latest, tuple(sorted(changes)), backup, outgoing=out
        )

    def _index_for(self, commit: bytes, scope: Scope) -> dict[bytes, IndexEntry]:
        """Index entries for a commit's whole tree.

        In-scope files whose disk content matches get real stat data; every
        other entry gets zeroed stat data, which makes git rehash it.
        """
        store = self._repo.dulwich_repo.object_store
        entries: dict[bytes, IndexEntry] = {}
        for e in iter_tree_contents(store, store[commit].tree):
            path = e.path.decode()
            entry = None
            if e.mode not in (_GITLINK, _SYMLINK) and scope.matches(path):
                entry = self._matching_entry(path, e.mode, e.sha)
            entries[e.path] = entry or IndexEntry(
                ctime=0,
                mtime=0,
                dev=0,
                ino=0,
                mode=e.mode,
                uid=0,
                gid=0,
                size=0,
                sha=e.sha,
            )
        return entries

    def _matching_entry(self, rel: str, mode: int, sha: bytes) -> IndexEntry | None:
        full = self.root / rel
        try:
            st = os.lstat(full)
            if not stat.S_ISREG(st.st_mode):
                return None
            data = full.read_bytes()
        except OSError:
            return None
        if Blob.from_string(data).id != sha:
            return None
        return index_entry_from_stat(st, sha, mode)

    def _dirty(self, paths: Iterable[str], scope: Scope) -> list[str]:
        """The sorted `paths` whose disk content differs from HEAD (in scope)."""
        return sorted(set(paths) & set(self._repo.status(scope).changed))

    def restore_backup(self, name: str | None) -> list[str]:
        """Restore a backup (the latest by default); return the changed paths.

        Holds the index lock while checking and writing. Refuses the whole
        backup if any of its paths is outside the sync scope, or has local
        changes that are not committed yet (they would be lost).
        """
        with self._repo.lock():
            scope = self._scope()
            paths = [rel for rel, _ in backups.manifest_files(self.root, name)]
            for rel in paths:
                if not scope.matches(rel):
                    raise GitSyncError(f"{rel!r} is outside the sync scope")
            if dirty := self._dirty(paths, scope):
                raise LocalChangesPending(
                    f"local changes not yet synced: {', '.join(dirty)}"
                )
            return backups.restore(self.root, name, scope.matches)

    # -- first sync -----------------------------------------------------------

    def plan_first_sync(self) -> FirstSyncPlan:
        """Work out what a first sync would do; never writes to the config dir.

        An existing repository gets the remote fetched into it (objects and
        the remote tracking ref only). Without one, the remote is fetched into
        memory and the local state is empty.
        """
        new_repo = not LocalRepo.exists(self.root)
        repo = LocalRepo(self.root, MemoryRepo()) if new_repo else self._repo
        tip = remote.fetch(repo, self.cfg.remote)
        head = None if new_repo else repo.head()
        if tip is None:
            kind = FirstSyncKind.REMOTE_EMPTY
        elif head is None or relation(repo, head, tip) is Relation.UNRELATED:
            kind = FirstSyncKind.UNRELATED
        else:
            kind = FirstSyncKind.SHARED_HISTORY

        # The tree the first HA commit builds on decides gitlinks and denials.
        parent = tip if kind is FirstSyncKind.UNRELATED else head
        store = repo.dulwich_repo.object_store
        gitlinks = (
            set()
            if parent is None
            else {
                e.path.decode()
                for e in iter_tree_contents(store, store[parent].tree)
                if e.mode == _GITLINK
            }
        )
        scope = self._scope()
        theirs = repo.tree_files(tip, scope)
        disk: dict[str, bytes] = {}
        for rel in scope.iter_files(self.root):
            if any(rel.startswith(g + "/") for g in gitlinks):
                continue
            read = repo.read_file(rel)
            if read is not None:
                disk[rel] = read[1]
        changes: list[FileChange] = []
        for path in sorted(theirs.keys() | disk.keys()):
            entry, data = theirs.get(path), disk.get(path)
            if entry is not None and data is not None:
                if Blob.from_string(data).id == entry[1]:
                    continue
            changes.append(
                _file_change(path, store[entry[1]].data if entry else None, data)
            )

        denied = tuple(sorted(p for p in repo.tree_files(parent, None) if is_denied(p)))
        return FirstSyncPlan(
            kind, tip, tuple(changes), denied, new_repo, local_history=head is not None
        )

    def apply_first_sync(self, plan: FirstSyncPlan) -> OutgoingResult:
        """Make Home Assistant's state the branch tip and push it.

        Never writes to the working tree. For unrelated histories the branch
        is re-pointed at the remote tip, so the first HA commit builds on it.
        For an empty remote and an existing local history, the branch is
        re-pointed at a fresh root commit of the in-scope files instead, so
        no earlier (unscanned) local commit is ever pushed. Either way the
        old local HEAD is kept as `refs/git_sync/pre-adopt` (see _keep_pre_adopt).
        """
        cfg = self.cfg
        stale = RemoteChanged("remote changed, review again")
        if remote.ls_remote(cfg.remote) != plan.remote_tip:
            raise stale
        if not LocalRepo.exists(self.root):
            self._local = LocalRepo.init(self.root, cfg.remote.branch)
        repo = self._repo
        tip = remote.fetch(repo, cfg.remote)
        if tip != plan.remote_tip:
            raise stale
        branch_ref = b"refs/heads/" + cfg.remote.branch.encode()
        if plan.kind is FirstSyncKind.UNRELATED and tip is not None:
            with repo.lock() as lock:
                repo.ensure_branch(cfg.remote.branch)
                head = repo.head()
                if head is not None:
                    if self._relation(head, tip) is not Relation.UNRELATED:
                        raise stale
                    self._keep_pre_adopt(head)
                repo.update_ref(branch_ref, head, tip)
                lock.entries = self._index_for(tip, self._scope())
                lock.commit()
        elif tip is None:
            with repo.lock() as lock:
                repo.ensure_branch(cfg.remote.branch)
                head = repo.head()
                result = None if head is None else self._adopt_root(head, lock)
            if result is not None:
                if result.pushed is None and not result.findings:
                    remote.push(repo, cfg.remote, result.committed)
                    self._record_pushed(result.committed)
                    result.pushed = result.committed
                return result
        return self.outgoing_sync()

    def _adopt_root(self, head: bytes, lock: IndexLock) -> OutgoingResult:
        """Point the branch at a new root commit of the in-scope working state.

        The tree is built like a normal commit's (scope, deny list, nothing
        under a gitlink; gitlinks and file modes are kept from `head`) and the
        bytes committed are exactly the bytes scanned. Findings leave every
        ref and the index untouched. Runs under the index lock.
        """
        cfg = self.cfg
        repo = self._repo
        store = repo.dulwich_repo.object_store
        scope = self._scope()
        old = {
            e.path.decode(): (e.mode, e.sha)
            for e in iter_tree_contents(store, store[head].tree)
        }
        gitlinks = {p for p, (mode, _) in old.items() if mode == _GITLINK}
        contents: dict[str, tuple[os.stat_result, bytes]] = {}
        for rel in scope.iter_files(self.root):
            if not any(rel.startswith(g + "/") for g in gitlinks):
                if (read := repo.read_file(rel)) is not None:
                    contents[rel] = read
        self.last_scan = None
        if cfg.secret_scan:
            findings = tuple(self._scan(contents, cfg.allowlist))
            self.last_scan = findings
            if findings:
                return OutgoingResult(findings=findings)
        self.last_scan = ()

        changes: list[tuple[bytes, int, bytes]] = [
            (path.encode(), mode, sha)
            for path, (mode, sha) in old.items()
            if path in gitlinks
        ]
        for rel, (_, data) in contents.items():
            blob = Blob.from_string(data)
            store.add_object(blob)
            mode = _EXECUTABLE if old.get(rel, (0,))[0] == _EXECUTABLE else _REGULAR
            changes.append((rel.encode(), mode, blob.id))
        empty = Tree()
        store.add_object(empty)
        tree = commit_tree_changes(store, empty.id, sorted(changes))
        files = tuple(sorted(contents))
        body = "".join(f"A {p}\n" for p in files)
        message = f"Home Assistant: {len(files)} files (first sync)\n\n{body}"
        old_head = store[head]
        if (
            not old_head.parents
            and old_head.tree == tree
            and old_head.author == cfg.author.encode()
            and old_head.message == message.encode()
        ):
            # HEAD is this very root, from a first sync whose push failed:
            # its tree is exactly what was just scanned, so push it as it is.
            return OutgoingResult(committed=head, files=files)
        root = repo.write_tree_commit(tree, [], cfg.author, message)

        self._keep_pre_adopt(head)
        repo.update_ref(b"refs/heads/" + cfg.remote.branch.encode(), head, root)
        lock.entries = self._index_for(root, scope)
        lock.commit()
        denied = tuple(sorted(p for p in old if is_denied(p)))
        return OutgoingResult(committed=root, files=files, denied_tracked=denied)

    def _keep_pre_adopt(self, head: bytes) -> None:
        """Keep the replaced local history; never overwrite an earlier one.

        If `refs/git_sync/pre-adopt` already points elsewhere, the history is
        kept as `refs/git_sync/pre-adopt-<UTC yyyymmddHHMMSS>` instead.
        """
        repo = self._repo
        current = repo.get_ref(PRE_ADOPT_REF)
        if current == head:
            return
        if current is None:
            repo.set_ref(PRE_ADOPT_REF, head)
            return
        name = PRE_ADOPT_REF + datetime.now(UTC).strftime("-%Y%m%d%H%M%S").encode()
        candidate, n = name, 1
        while (existing := repo.get_ref(candidate)) is not None and existing != head:
            n += 1
            candidate = name + b"-%d" % n
        repo.set_ref(candidate, head)

    # -- conflicts ------------------------------------------------------------

    def pending_changes(self) -> tuple[str, ...]:
        """In-scope changes, and protected tracked files, the next sync commits."""
        status = self._repo.status(self._scope())
        return tuple(sorted({*status.changed, *status.denied_tracked}))

    def conflicts(self) -> tuple[Conflict, ...]:
        """Recompute the open conflicts from HEAD and the fetched remote tip."""
        repo = self._repo
        head = repo.head()
        tip = repo.get_ref(REMOTE_REF_PREFIX + self.cfg.remote.branch.encode())
        if head is None or tip is None:
            return ()
        if self._relation(head, tip) is not Relation.DIVERGED:
            return ()
        return self._merge(head, tip).conflicts

    def resolve_conflicts(
        self, choices: Mapping[str, Choice], expected_tip: bytes | None = None
    ) -> bytes:
        """Merge the remote tip with the chosen sides and push the merge.

        HEAD and the working tree are left alone; a "theirs" choice reaches
        disk only through Install. Raises ValueError if a conflict has no
        choice, and RemoteChanged if `expected_tip` is given and the freshly
        fetched tip differs (the choices were made on other versions). If the
        branches no longer diverge, returns HEAD unchanged.
        """
        cfg = self.cfg
        repo = self._repo
        # The lock only guards reading the branch: nothing below touches the
        # index, HEAD or the working tree, so the network I/O runs without it.
        with repo.lock():
            repo.ensure_branch(cfg.remote.branch)
            head = repo.head()
        if head is None:
            raise GitSyncError("nothing to resolve: the branch has no commits")
        tip = remote.fetch(repo, cfg.remote)
        if expected_tip is not None and tip != expected_tip:
            raise RemoteChanged("the remote branch changed, review again")
        if self._relation(head, tip) is not Relation.DIVERGED:
            return head
        tree = resolve(repo, self._merge(head, tip), choices)
        sha = repo.write_tree_commit(tree, [head, tip], cfg.author, MERGE_MESSAGE)
        remote.push(repo, cfg.remote, sha)
        self._record_pushed(sha)
        repo.set_ref(MERGED_REF, sha)
        return sha
