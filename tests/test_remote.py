"""Tests for remote operations against a local bare repository."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from dulwich.client import HTTPUnauthorized, SendPackResult
from dulwich.errors import GitProtocolError, HangupException, NotGitRepository
from dulwich.objects import Blob, Commit, Tree
from dulwich.repo import Repo
from gitutil import make_remote_commit, remote_file, remote_tip
from urllib3.exceptions import HTTPError as Urllib3Error
from urllib3.exceptions import ProxyError, ReadTimeoutError

from custom_components.git_sync import remote as remote_mod
from custom_components.git_sync.const import NETWORK_TIMEOUT
from custom_components.git_sync.errors import (
    AuthError,
    PushRejected,
    RemoteUnreachable,
)
from custom_components.git_sync.gitrepo import LocalRepo
from custom_components.git_sync.remote import (
    RemoteConfig,
    default_username,
    fetch,
    ls_remote,
    map_error,
    push,
)

REF = b"refs/git_sync/remote/main"


def _cfg(url: str | Path, token: str | None = None) -> RemoteConfig:
    return RemoteConfig(url=str(url), branch="main", username=None, token=token)


def _local_commit(
    repo: LocalRepo, data: bytes, parent: bytes | None, when: int = 1
) -> bytes:
    store = repo.dulwich_repo.object_store
    blob = Blob.from_string(data)
    tree = Tree()
    tree.add(b"f.yaml", 0o100644, blob.id)
    commit = Commit()
    commit.tree = tree.id
    commit.parents = [parent] if parent else []
    commit.author = commit.committer = b"T <t@example.com>"
    commit.author_time = commit.commit_time = when
    commit.author_timezone = commit.commit_timezone = 0
    commit.message = b"local"
    for obj in (blob, tree, commit):
        store.add_object(obj)
    repo.dulwich_repo.refs[b"refs/heads/main"] = commit.id
    return commit.id


@pytest.fixture
def repo(config_dir: Path) -> LocalRepo:
    return LocalRepo.init(config_dir, "main")


def test_ls_remote_empty_returns_none(bare_remote: Path) -> None:
    assert ls_remote(_cfg(bare_remote)) is None


def test_ls_remote_returns_tip(bare_remote: Path) -> None:
    sha = make_remote_commit(bare_remote, "main", {"a.yaml": b"a"})
    assert ls_remote(_cfg(bare_remote)) == sha


def test_ls_remote_other_branch_returns_none(bare_remote: Path) -> None:
    make_remote_commit(bare_remote, "other", {"a.yaml": b"a"})
    assert ls_remote(_cfg(bare_remote)) is None


def test_fetch_sets_git_sync_ref_and_not_origin(
    bare_remote: Path, repo: LocalRepo
) -> None:
    sha = make_remote_commit(bare_remote, "main", {"a.yaml": b"a"})
    make_remote_commit(bare_remote, "other", {"b.yaml": b"b"})
    config_path = repo.root / ".git" / "config"
    before = config_path.read_bytes()

    assert fetch(repo, _cfg(bare_remote)) == sha

    assert repo.get_ref(REF) == sha
    assert sha in repo.dulwich_repo.object_store
    assert not any(
        r.startswith(b"refs/remotes/") for r in repo.dulwich_repo.refs.allkeys()
    )
    assert b"refs/git_sync/remote/other" not in repo.dulwich_repo.refs.allkeys()
    assert config_path.read_bytes() == before


def test_fetch_absent_branch_removes_ref(bare_remote: Path, repo: LocalRepo) -> None:
    sha = make_remote_commit(bare_remote, "main", {"a.yaml": b"a"})
    fetch(repo, _cfg(bare_remote))
    assert repo.get_ref(REF) == sha
    remote = Repo(str(bare_remote))
    del remote.refs[b"refs/heads/main"]
    remote.close()
    assert fetch(repo, _cfg(bare_remote)) is None
    assert repo.get_ref(REF) is None
    # removing an already absent ref is fine too
    assert fetch(repo, _cfg(bare_remote)) is None


def test_push_server_reported_error_raises(
    monkeypatch: pytest.MonkeyPatch, repo: LocalRepo, bare_remote: Path
) -> None:
    class FakeClient:
        def send_pack(self, path, update_refs, generate_pack_data):
            update_refs({})
            return SendPackResult({}, None, {b"refs/heads/main": "hook declined"})

    monkeypatch.setattr(
        remote_mod, "get_transport_and_path", lambda *a, **k: (FakeClient(), "p")
    )
    sha = _local_commit(repo, b"1", None)
    with pytest.raises(PushRejected, match="hook declined"):
        push(repo, _cfg(bare_remote, token="tok"), sha)


def test_push_fast_forward(bare_remote: Path, repo: LocalRepo) -> None:
    first = _local_commit(repo, b"1", None)
    push(repo, _cfg(bare_remote), first)
    assert remote_tip(bare_remote, "main") == first
    second = _local_commit(repo, b"2", first)
    push(repo, _cfg(bare_remote), second)
    assert remote_tip(bare_remote, "main") == second
    assert remote_file(bare_remote, "main", "f.yaml") == b"2"
    push(repo, _cfg(bare_remote), second)  # no-op
    assert remote_tip(bare_remote, "main") == second


def test_push_fast_forward_ignores_clock_skew(
    bare_remote: Path, repo: LocalRepo
) -> None:
    """A commit dated before its parent must not hide the remote tip."""
    first = _local_commit(repo, b"1", None, when=53)
    push(repo, _cfg(bare_remote), first)
    skewed = _local_commit(repo, b"2", first, when=2)
    tip = _local_commit(repo, b"3", skewed, when=34)
    push(repo, _cfg(bare_remote), tip)
    assert remote_tip(bare_remote, "main") == tip


def test_push_non_fast_forward_raises(bare_remote: Path, repo: LocalRepo) -> None:
    other = make_remote_commit(bare_remote, "main", {"x.yaml": b"x"})
    mine = _local_commit(repo, b"1", None)
    with pytest.raises(PushRejected):
        push(repo, _cfg(bare_remote), mine)
    assert remote_tip(bare_remote, "main") == other


def test_push_only_updates_branch_ref(bare_remote: Path, repo: LocalRepo) -> None:
    make_remote_commit(bare_remote, "keep", {"x.yaml": b"x"})
    keep = remote_tip(bare_remote, "keep")
    mine = _local_commit(repo, b"1", None)
    push(repo, _cfg(bare_remote), mine)
    assert remote_tip(bare_remote, "keep") == keep


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/o/r.git", "x-access-token"),
        ("https://gitlab.com/o/r.git", "oauth2"),
        ("https://gitlab.example.org/o/r.git", "oauth2"),
        ("https://gitea.example.org/o/r.git", "git"),
    ],
)
def test_default_username(url: str, expected: str) -> None:
    assert default_username(url) == expected


def test_repr_hides_token() -> None:
    cfg = RemoteConfig("https://github.com/o/r.git", "main", "me", "s3cr3t")
    text = repr(cfg)
    assert "s3cr3t" not in text
    assert "token='***'" in text
    assert "https://github.com/o/r.git" in text
    assert "username='me'" in text
    assert "token=None" in repr(RemoteConfig("u", "main", None, None))


def test_unreachable_maps_to_error(tmp_path: Path) -> None:
    with pytest.raises(RemoteUnreachable):
        ls_remote(_cfg(tmp_path / "nope.git"))


def test_unreachable_fetch_and_push(tmp_path: Path, repo: LocalRepo) -> None:
    cfg = _cfg(tmp_path / "nope.git")
    with pytest.raises(RemoteUnreachable):
        fetch(repo, cfg)
    sha = _local_commit(repo, b"1", None)
    with pytest.raises(RemoteUnreachable):
        push(repo, cfg, sha)


def test_local_repo_unchanged_by_failed_fetch(tmp_path: Path, repo: LocalRepo) -> None:
    with pytest.raises(RemoteUnreachable):
        fetch(repo, _cfg(tmp_path / "nope.git"))
    assert repo.get_ref(REF) is None


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (HTTPUnauthorized("Basic", "https://x/"), AuthError),
        (GitProtocolError("unexpected http resp 401 for https://x/"), AuthError),
        (GitProtocolError("unexpected http resp 403 for https://x/"), AuthError),
        (
            GitProtocolError("unexpected http resp 500 for https://x/"),
            RemoteUnreachable,
        ),
        (HangupException(), RemoteUnreachable),
        (NotGitRepository("nope"), RemoteUnreachable),
        (TimeoutError("timed out"), RemoteUnreachable),
        (ConnectionRefusedError("refused"), RemoteUnreachable),
        (OSError("boom"), RemoteUnreachable),
        (ReadTimeoutError(None, "https://x/", "read timed out"), RemoteUnreachable),
        (ProxyError("proxy", OSError("x")), RemoteUnreachable),
        (Urllib3Error("generic"), RemoteUnreachable),
    ],
)
def test_map_error(exc: Exception, expected: type) -> None:
    assert isinstance(map_error(exc), expected)


def test_map_error_unknown_is_none() -> None:
    assert map_error(ValueError("x")) is None


def test_map_error_never_leaks_token() -> None:
    token = "ghp_secret"
    exc = GitProtocolError(f"bad url https://me:{token}@host/ ")
    mapped = map_error(exc, token)
    assert mapped is not None and token not in str(mapped)
    mapped = map_error(OSError(f"cannot reach {token}"), token)
    assert mapped is not None and token not in str(mapped)


def test_map_error_urllib3_redacts_token() -> None:
    mapped = map_error(Urllib3Error("failed ghp_secret"), "ghp_secret")
    assert isinstance(mapped, RemoteUnreachable) and "ghp_secret" not in str(mapped)


def _recording(monkeypatch: pytest.MonkeyPatch) -> dict:
    calls: dict = {}

    class FakeClient:
        def get_refs(self, path, **kwargs):
            return SimpleNamespace(refs={})

    def fake(url, **kwargs):
        calls["url"] = url
        calls["kwargs"] = kwargs
        return FakeClient(), "p"

    monkeypatch.setattr(remote_mod, "get_transport_and_path", fake)
    return calls


def test_credentials_and_timeout_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _recording(monkeypatch)
    url = "https://github.com/o/r.git"
    ls_remote(RemoteConfig(url, "main", "me", "tok"))
    assert calls["kwargs"] == {
        "username": "me",
        "password": "tok",
        "timeout": NETWORK_TIMEOUT,
    }


def test_default_username_used_when_none(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _recording(monkeypatch)
    ls_remote(RemoteConfig("https://github.com/o/r.git", "main", None, "tok"))
    assert calls["kwargs"]["username"] == "x-access-token"
    assert calls["kwargs"]["password"] == "tok"
    assert calls["kwargs"]["timeout"] == NETWORK_TIMEOUT


def test_no_token_sends_no_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _recording(monkeypatch)
    ls_remote(RemoteConfig("https://github.com/o/r.git", "main", "me", None))
    assert calls["kwargs"]["username"] is None
    assert calls["kwargs"]["password"] is None
    assert calls["kwargs"]["timeout"] == NETWORK_TIMEOUT
