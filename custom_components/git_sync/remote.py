"""Remote operations: ls-remote, fetch and a never-forcing push.

Credentials are passed explicitly to the dulwich client. The repository
configuration (including `origin`) is never read or written.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, NoReturn
from urllib.parse import urlsplit

from dulwich.client import HTTPUnauthorized, get_transport_and_path
from dulwich.errors import GitProtocolError, HangupException, NotGitRepository
from dulwich.graph import can_fast_forward
from urllib3.exceptions import HTTPError as Urllib3Error

from .const import NETWORK_TIMEOUT
from .errors import AuthError, GitSyncError, PushRejected, RemoteUnreachable

if TYPE_CHECKING:
    from dulwich.client import GitClient

    from .gitrepo import LocalRepo

_HEADS = b"refs/heads/"
_LOCAL_REMOTE = b"refs/git_sync/remote/"
_HTTP_AUTH_RE = re.compile(r"unexpected http resp (401|403)\b")


@dataclass(frozen=True)
class RemoteConfig:
    """Where and how to talk to the remote."""

    url: str
    branch: str
    username: str | None
    token: str | None

    def __repr__(self) -> str:
        """Show the configuration with the token redacted."""
        token = "'***'" if self.token else "None"
        return (
            f"RemoteConfig(url={self.url!r}, branch={self.branch!r}, "
            f"username={self.username!r}, token={token})"
        )


def default_username(url: str) -> str:
    """Return the conventional token username for the host of `url`."""
    host = (urlsplit(url).hostname or "").lower()
    if host == "github.com":
        return "x-access-token"
    if "gitlab" in host:
        return "oauth2"
    return "git"


def map_error(exc: BaseException, token: str | None = None) -> GitSyncError | None:
    """Translate a transport exception into a Git Sync error.

    Returns None for exceptions that are not recognised as transport errors.
    The token never appears in the resulting message.
    """
    if isinstance(exc, GitSyncError):
        return exc
    if isinstance(exc, HTTPUnauthorized):
        return AuthError("the remote rejected the credentials (HTTP 401)")
    if isinstance(exc, HangupException):
        return RemoteUnreachable("the remote hung up unexpectedly")
    if isinstance(exc, NotGitRepository):
        return RemoteUnreachable("the remote repository was not found")
    if isinstance(exc, GitProtocolError):
        message = str(exc)
        match = _HTTP_AUTH_RE.search(message)
        if match:
            return AuthError(f"the remote rejected the credentials (HTTP {match[1]})")
        return RemoteUnreachable(_redact(message, token))
    if isinstance(exc, Urllib3Error):
        return RemoteUnreachable(_redact(f"{type(exc).__name__}: {exc}", token))
    if isinstance(exc, OSError):  # includes TimeoutError and ConnectionError
        return RemoteUnreachable(_redact(f"{type(exc).__name__}: {exc}", token))
    return None


def _redact(text: str, token: str | None) -> str:
    return text.replace(token, "***") if token else text


def _raise_mapped(exc: Exception, cfg: RemoteConfig) -> NoReturn:
    mapped = map_error(exc, cfg.token)
    if mapped is None:
        raise exc
    raise mapped from None


def _client(cfg: RemoteConfig) -> tuple[GitClient, str]:
    # Local paths (used in tests) ignore the credentials and timeout.
    username = None
    password = None
    if cfg.token is not None:
        username = cfg.username or default_username(cfg.url)
        password = cfg.token
    return get_transport_and_path(
        cfg.url, username=username, password=password, timeout=NETWORK_TIMEOUT
    )


def _ref(cfg: RemoteConfig) -> bytes:
    return _HEADS + cfg.branch.encode()


def ls_remote(cfg: RemoteConfig) -> bytes | None:
    """Return the tip of the remote branch, or None if it does not exist."""
    ref = _ref(cfg)
    try:
        client, path = _client(cfg)
        result = client.get_refs(path, ref_prefix=[ref])
        return result.refs.get(ref)
    except Exception as exc:  # noqa: BLE001
        _raise_mapped(exc, cfg)


def fetch(repo: LocalRepo, cfg: RemoteConfig) -> bytes | None:
    """Fetch the remote branch into the object store; return its tip.

    Sets `refs/git_sync/remote/<branch>`, or removes it when the branch is
    absent on the remote.
    """
    ref = _ref(cfg)
    local_ref = _LOCAL_REMOTE + cfg.branch.encode()

    def determine_wants(refs: dict[bytes, bytes], depth: int | None = None):
        sha = refs.get(ref)
        if sha is None or sha in repo.dulwich_repo.object_store:
            return []
        return [sha]

    try:
        client, path = _client(cfg)
        result = client.fetch(
            path, repo.dulwich_repo, determine_wants, ref_prefix=[ref]
        )
        tip = result.refs.get(ref)
    except Exception as exc:  # noqa: BLE001
        _raise_mapped(exc, cfg)

    if tip is not None:
        repo.set_ref(local_ref, tip)
    else:
        old = repo.get_ref(local_ref)
        if old is not None:
            repo.dulwich_repo.refs.remove_if_equals(local_ref, old)
    return tip


def push(repo: LocalRepo, cfg: RemoteConfig, sha: bytes) -> None:
    """Fast-forward the remote branch to `sha`. Never forces."""
    ref = _ref(cfg)
    dul = repo.dulwich_repo

    def update_refs(refs: dict[bytes, bytes]) -> dict[bytes, bytes]:
        current = refs.get(ref)
        if current == sha:
            return {}
        if current is not None:
            try:
                ok = can_fast_forward(dul, current, sha)
            except KeyError:  # unknown locally: cannot be an ancestor
                ok = False
            if not ok:
                raise PushRejected(
                    f"remote branch {cfg.branch!r} is not an ancestor of the "
                    "commit being pushed"
                )
        return {ref: sha}

    try:
        client, path = _client(cfg)
        result = client.send_pack(path, update_refs, dul.generate_pack_data)
    except Exception as exc:  # noqa: BLE001
        _raise_mapped(exc, cfg)

    status = (result.ref_status or {}).get(ref)
    if status:
        raise PushRejected(_redact(str(status), cfg.token))
