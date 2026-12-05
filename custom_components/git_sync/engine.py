"""Sync engine: the synchronous git workflows run from Home Assistant's executor."""

from __future__ import annotations

import difflib
import os
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from dulwich.object_store import iter_tree_contents
from dulwich.walk import Walker

from . import remote
from .errors import PushRejected
from .gitrepo import LocalRepo
from .merge import Conflict, Relation, merge, relation
from .remote import RemoteConfig
from .scope import Scope
from .secret_scan import SecretFinding, filter_allowed, scan_file

MERGED_REF = b"refs/git_sync/merged"
REMOTE_REF_PREFIX = b"refs/git_sync/remote/"
MAX_INCOMING_COMMITS = 50
_GITLINK = 0o160000
_SYMLINK = 0o120000
# Above this many line pairs, line counts use a linear approximation.
_EXACT_DIFF_LIMIT = 4_000_000
MERGE_MESSAGE = "Merge remote changes into Home Assistant"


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
        self._repo = LocalRepo.open(self.root)

    @property
    def repo(self) -> LocalRepo:
        """The local repository."""
        return self._repo

    def _scope(self) -> Scope:
        # Rebuilt on every call: .gitignore files may have changed.
        return Scope.for_repo(self.root, self.cfg.include, self.cfg.exclude)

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

    def _scan(
        self, contents: dict[str, tuple[os.stat_result, bytes] | None]
    ) -> list[SecretFinding]:
        findings: list[SecretFinding] = []
        for rel, read in contents.items():
            if read is not None:
                findings.extend(scan_file(rel, read[1]))
        return filter_allowed(findings, self.cfg.allowlist)

    def outgoing_sync(self) -> OutgoingResult:
        """Commit in-scope changes and bring the remote up to date with HA.

        Never touches the working tree. A diverged remote is merged in the
        object store and the merge commit is pushed; local HEAD stays put.
        """
        cfg = self.cfg
        repo = self._repo
        with repo.lock() as lock:
            repo.ensure_branch(cfg.remote.branch)
            scope = self._scope()
            status = repo.status(scope)
            result = OutgoingResult(denied_tracked=status.denied_tracked)
            if status.changed or status.denied_tracked:
                # Read once: the bytes committed are exactly the bytes scanned.
                contents = {
                    rel: repo.read_file(rel) for rel in status.added + status.modified
                }
                if cfg.secret_scan:
                    findings = self._scan(contents)
                    if findings:
                        result.findings = tuple(findings)
                        return result
                result.committed = repo.commit_worktree(
                    scope, status, cfg.author, lock, contents=contents
                )
                if result.committed is not None:
                    result.files = tuple(
                        sorted({*status.changed, *status.denied_tracked})
                    )

            local = repo.head()
            result.remote_tip = tip = remote.fetch(repo, cfg.remote)
            match relation(repo, local, tip):
                case Relation.SAME | Relation.LOCAL_BEHIND:
                    pass
                case Relation.REMOTE_MISSING if local is None:
                    pass  # both sides empty: nothing to push
                case Relation.REMOTE_MISSING | Relation.REMOTE_BEHIND:
                    remote.push(repo, cfg.remote, local)
                    self._record_pushed(local)
                    result.pushed = local
                case Relation.DIVERGED:
                    merged = merge(repo, local, tip)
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
        if relation(repo, head, tip) is not Relation.LOCAL_BEHIND:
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
            old_data = store[before[1]].data if before else b""
            new_data = store[after[1]].data if after else b""
            added, removed = _line_counts(old_data, new_data)
            change = (
                "added"
                if before is None
                else "deleted"
                if after is None
                else "modified"
            )
            files.append(FileChange(path, change, added, removed))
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
