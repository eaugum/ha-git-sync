"""Exceptions raised by Git Sync."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .secret_scan import SecretFinding


PAUSED_MESSAGE = "Git Sync is paused"


class GitSyncError(Exception):
    """Base class for all Git Sync errors."""


class Paused(GitSyncError):
    """Git Sync is paused: the operation was refused and nothing was done."""

    def __init__(self, message: str = PAUSED_MESSAGE) -> None:
        super().__init__(message)


class AuthError(GitSyncError):
    """The remote rejected the credentials."""


class RemoteUnreachable(GitSyncError):
    """The remote could not be reached."""


class PushRejected(GitSyncError):
    """The remote refused the push (for example a non-fast-forward)."""


class LockHeld(GitSyncError):
    """Another process holds `.git/index.lock`."""


class RemoteChanged(GitSyncError):
    """The remote branch moved after a first-sync plan was made."""


class LocalChangesPending(GitSyncError):
    """Files an operation would overwrite have local changes not yet synced."""


class BranchMismatch(GitSyncError):
    """The local repository is not on the configured branch."""


class SecretsFound(GitSyncError):
    """The secret scan found suspected secrets in files about to be committed."""

    def __init__(self, findings: list[SecretFinding]) -> None:
        super().__init__(f"{len(findings)} suspected secret(s) found")
        self.findings = findings


class ConflictsOpen(GitSyncError):
    """Unresolved conflicts block this operation."""
