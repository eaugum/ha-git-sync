"""Sync engine: the synchronous git workflows run from Home Assistant's executor."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import remote
from .errors import PushRejected
from .gitrepo import LocalRepo
from .merge import Conflict, Relation, merge, relation
from .remote import RemoteConfig
from .scope import Scope
from .secret_scan import SecretFinding, filter_allowed, scan_file

MERGED_REF = b"refs/git_sync/merged"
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
                        repo.set_ref(MERGED_REF, sha)
                        result.pushed = sha
                case Relation.UNRELATED:
                    raise PushRejected("remote history is unrelated")
            return result
