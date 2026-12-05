"""Tests for the engine's first sync (Home Assistant is the source of truth)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from dulwich.repo import Repo
from gitutil import (
    AUTHOR,
    BRANCH,
    engine_cfg,
    make_remote_commit,
    remote_file,
    remote_tip,
    seed_repo,
)

from custom_components.git_sync.const import DEFAULT_INCLUDE
from custom_components.git_sync.engine import (
    FileChange,
    FirstSyncKind,
    FirstSyncPlan,
    SyncEngine,
)
from custom_components.git_sync.errors import GitSyncError
from custom_components.git_sync.gitrepo import LocalRepo
from custom_components.git_sync.scope import Scope

PRE_ADOPT = b"refs/git_sync/pre-adopt"


def _engine(config_dir: Path, bare_remote: Path) -> SyncEngine:
    return SyncEngine(config_dir, engine_cfg(bare_remote))


def _commit_locally(config_dir: Path) -> bytes:
    """Init a repo and commit the in-scope state without pushing it."""
    repo = LocalRepo.init(config_dir, BRANCH)
    scope = Scope.for_repo(config_dir, DEFAULT_INCLUDE, ())
    with repo.lock() as lock:
        return repo.commit_worktree(scope, repo.status(scope), AUTHOR, lock)


def _parents(bare: Path, sha: bytes) -> list[bytes]:
    repo = Repo(str(bare))
    try:
        return list(repo[sha].parents)
    finally:
        repo.close()


def _disk_hashes(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and ".git" not in p.relative_to(root).parts
    }


def test_first_sync_remote_empty_pushes_in_scope_files(
    config_dir: Path, bare_remote: Path
) -> None:
    engine = _engine(config_dir, bare_remote)

    plan = engine.plan_first_sync()

    assert plan == FirstSyncPlan(
        kind=FirstSyncKind.REMOTE_EMPTY,
        remote_tip=None,
        will_change=(
            FileChange("automations.yaml", "added", 1, 0),
            FileChange("configuration.yaml", "added", 2, 0),
        ),
        denied_tracked=(),
        new_repo=True,
    )

    result = engine.apply_first_sync(plan)

    assert result.pushed is not None
    assert result.pushed == remote_tip(bare_remote, BRANCH)
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"[]\n"
    assert remote_file(bare_remote, BRANCH, "secrets.yaml") is None
    assert remote_file(bare_remote, BRANCH, "home-assistant_v2.db") is None
    assert engine.repo.head() == result.pushed


def test_first_sync_new_local_repo_unrelated_remote(
    config_dir: Path, bare_remote: Path
) -> None:
    tip = make_remote_commit(
        bare_remote,
        BRANCH,
        {"old.yaml": b"old: 1\n", "automations.yaml": b"- id: remote\n"},
    )
    engine = _engine(config_dir, bare_remote)

    plan = engine.plan_first_sync()

    assert plan.kind is FirstSyncKind.UNRELATED
    assert plan.remote_tip == tip
    assert plan.new_repo is True

    result = engine.apply_first_sync(plan)

    pushed = remote_tip(bare_remote, BRANCH)
    assert result.pushed == pushed
    assert _parents(bare_remote, pushed) == [tip]
    assert remote_file(bare_remote, BRANCH, "old.yaml") is None
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"[]\n"
    assert not (config_dir / "old.yaml").exists()
    assert engine.repo.head() == pushed
    assert engine.repo.get_ref(PRE_ADOPT) is None


def test_first_sync_existing_repo_unrelated_keeps_pre_adopt_ref(
    config_dir: Path, bare_remote: Path
) -> None:
    local = _commit_locally(config_dir)
    tip = make_remote_commit(bare_remote, BRANCH, {"old.yaml": b"old: 1\n"})
    engine = _engine(config_dir, bare_remote)

    plan = engine.plan_first_sync()
    assert plan.kind is FirstSyncKind.UNRELATED
    assert plan.new_repo is False

    result = engine.apply_first_sync(plan)

    assert engine.repo.get_ref(PRE_ADOPT) == local
    pushed = remote_tip(bare_remote, BRANCH)
    assert result.pushed == pushed
    assert engine.repo.head() == pushed
    assert _parents(bare_remote, pushed) == [tip]
    assert remote_file(bare_remote, BRANCH, "old.yaml") is None
    assert (
        remote_file(bare_remote, BRANCH, "configuration.yaml")
        == (config_dir / "configuration.yaml").read_bytes()
    )
    scope = Scope.for_repo(config_dir, DEFAULT_INCLUDE, ())
    assert engine.repo.status(scope).is_clean


def test_first_sync_shared_history_commits_local_changes(
    config_dir: Path, bare_remote: Path
) -> None:
    seed_repo(config_dir, bare_remote)
    seeded = remote_tip(bare_remote, BRANCH)
    (config_dir / "automations.yaml").write_text("- id: local\n")
    engine = _engine(config_dir, bare_remote)

    plan = engine.plan_first_sync()

    assert plan.kind is FirstSyncKind.SHARED_HISTORY
    assert plan.remote_tip == seeded
    assert plan.new_repo is False
    assert plan.will_change == (FileChange("automations.yaml", "modified", 1, 1),)

    result = engine.apply_first_sync(plan)

    assert result.committed is not None
    assert result.pushed == result.committed == remote_tip(bare_remote, BRANCH)
    assert _parents(bare_remote, result.pushed) == [seeded]
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == b"- id: local\n"


def _setup_remote_empty(config_dir: Path, bare_remote: Path) -> None:
    _commit_locally(config_dir)


def _setup_shared(config_dir: Path, bare_remote: Path) -> None:
    seed_repo(config_dir, bare_remote)
    make_remote_commit(bare_remote, BRANCH, {"packages/r.yaml": b"r: 1\n"})
    (config_dir / "automations.yaml").write_text("- id: local\n")


def _setup_unrelated(config_dir: Path, bare_remote: Path) -> None:
    make_remote_commit(
        bare_remote,
        BRANCH,
        {"old.yaml": b"old: 1\n", "automations.yaml": b"- id: remote\n"},
    )


@pytest.mark.parametrize(
    ("setup", "kind"),
    [
        (_setup_remote_empty, FirstSyncKind.REMOTE_EMPTY),
        (_setup_shared, FirstSyncKind.SHARED_HISTORY),
        (_setup_unrelated, FirstSyncKind.UNRELATED),
    ],
)
def test_first_sync_changes_nothing_on_disk(
    config_dir: Path, bare_remote: Path, setup, kind: FirstSyncKind
) -> None:
    setup(config_dir, bare_remote)
    had_repo = (config_dir / ".git").exists()
    before = _disk_hashes(config_dir)
    engine = _engine(config_dir, bare_remote)

    plan = engine.plan_first_sync()

    assert plan.kind is kind
    assert _disk_hashes(config_dir) == before
    assert (config_dir / ".git").exists() == had_repo

    result = engine.apply_first_sync(plan)

    assert result.pushed is not None
    assert _disk_hashes(config_dir) == before


def test_first_sync_plan_lists_overwrites(config_dir: Path, bare_remote: Path) -> None:
    (config_dir / "packages").mkdir()
    (config_dir / "packages" / "a.yaml").write_text("a: 1\nb: 2\nc: 3\n")
    (config_dir / "packages" / "private.yaml").write_text("p: 1\n")
    (config_dir / ".gitignore").write_text("packages/private.yaml\n")
    make_remote_commit(
        bare_remote,
        BRANCH,
        {
            "automations.yaml": b"[]\n",
            "configuration.yaml": b"homeassistant:\n  name: Old\n  unit: x\n",
            "packages/a.yaml": b"a: 1\nb: 3\n",
            "packages/gone.yaml": b"g: 1\ng: 2\n",
            "secrets.yaml": b"old: secret\n",
            "www/x.js": b"alert(1)\n",
        },
    )
    engine = _engine(config_dir, bare_remote)

    plan = engine.plan_first_sync()

    assert plan.kind is FirstSyncKind.UNRELATED
    assert plan.will_change == (
        FileChange("configuration.yaml", "modified", 1, 2),
        FileChange("packages/a.yaml", "modified", 2, 1),
        FileChange("packages/gone.yaml", "deleted", 0, 2),
    )
    assert plan.denied_tracked == ("secrets.yaml",)

    result = engine.apply_first_sync(plan)

    assert result.denied_tracked == ("secrets.yaml",)
    assert remote_file(bare_remote, BRANCH, "secrets.yaml") is None
    assert remote_file(bare_remote, BRANCH, "packages/gone.yaml") is None
    assert remote_file(bare_remote, BRANCH, "packages/private.yaml") is None
    assert remote_file(bare_remote, BRANCH, "www/x.js") == b"alert(1)\n"


def test_first_sync_plan_denied_tracked_from_local_head(
    config_dir: Path, bare_remote: Path
) -> None:
    seed_repo(config_dir, bare_remote)
    repo = LocalRepo.open(config_dir)
    head = repo.head()
    sha = repo.write_commit(
        head, {"secrets.yaml": b"wifi: hunter2\n"}, [head], AUTHOR, "oops"
    )
    repo.set_ref(b"refs/heads/main", sha)
    engine = _engine(config_dir, bare_remote)

    plan = engine.plan_first_sync()

    assert plan.kind is FirstSyncKind.SHARED_HISTORY
    assert plan.denied_tracked == ("secrets.yaml",)


def test_first_sync_stale_plan_raises(config_dir: Path, bare_remote: Path) -> None:
    engine = _engine(config_dir, bare_remote)
    plan = engine.plan_first_sync()
    make_remote_commit(bare_remote, BRANCH, {"new.yaml": b"n: 1\n"})

    with pytest.raises(GitSyncError, match="remote changed, review again"):
        engine.apply_first_sync(plan)

    assert not (config_dir / ".git").exists()
