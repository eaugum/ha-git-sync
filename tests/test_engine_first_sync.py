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


# -- remote empty with local history: a fresh root commit -------------------


def _commit_files(repo: LocalRepo, files: dict[str, bytes | None], msg: str) -> bytes:
    """Commit `files` (None deletes) on the branch by hand, like a terminal user."""
    head = repo.head()
    sha = repo.write_commit(head, files, [head] if head else [], AUTHOR, msg)
    repo.set_ref(b"refs/heads/" + BRANCH.encode(), sha)
    return sha


def _history_with_old_secrets(config_dir: Path) -> bytes:
    """Old commit holds secrets.yaml and a literal password; a later one drops both."""
    repo = LocalRepo.init(config_dir, BRANCH)
    _commit_files(
        repo,
        {
            "secrets.yaml": b"wifi: hunter2\n",
            "configuration.yaml": b"mqtt:\n  password: s3cr3tvalue99\n",
        },
        "manual",
    )
    return _commit_files(
        repo,
        {
            "secrets.yaml": None,
            "configuration.yaml": (config_dir / "configuration.yaml").read_bytes(),
        },
        "untrack",
    )


def _reachable(bare: Path) -> tuple[list[bytes], set[str]]:
    """(commits, every path in any reachable tree) of the remote branch."""
    from dulwich.object_store import iter_tree_contents
    from dulwich.walk import Walker

    repo = Repo(str(bare))
    try:
        tip = repo.refs[b"refs/heads/" + BRANCH.encode()]
        commits, paths = [], set()
        for entry in Walker(repo.object_store, [tip]):
            commits.append(entry.commit.id)
            for e in iter_tree_contents(repo.object_store, entry.commit.tree):
                paths.add(e.path.decode())
        return commits, paths
    finally:
        repo.close()


def _in_remote(bare: Path, sha: bytes) -> bool:
    repo = Repo(str(bare))
    try:
        return sha in repo.object_store
    finally:
        repo.close()


def test_first_sync_remote_empty_pushes_fresh_root_not_history(
    config_dir: Path, bare_remote: Path
) -> None:
    old_head = _history_with_old_secrets(config_dir)
    engine = _engine(config_dir, bare_remote)

    plan = engine.plan_first_sync()
    assert plan.kind is FirstSyncKind.REMOTE_EMPTY
    result = engine.apply_first_sync(plan)

    assert result.findings == ()
    commits, paths = _reachable(bare_remote)
    assert commits == [result.pushed]
    assert _parents(bare_remote, result.pushed) == []
    assert "secrets.yaml" not in paths
    assert paths == {"automations.yaml", "configuration.yaml"}
    assert not _in_remote(bare_remote, old_head)
    assert engine.repo.get_ref(PRE_ADOPT) == old_head
    assert engine.repo.head() == result.pushed == result.committed
    assert result.files == ("automations.yaml", "configuration.yaml")
    scope = Scope.for_repo(config_dir, DEFAULT_INCLUDE, ())
    assert engine.repo.status(scope).is_clean


def test_first_sync_remote_empty_root_is_scanned(
    config_dir: Path, bare_remote: Path
) -> None:
    old_head = _history_with_old_secrets(config_dir)
    (config_dir / "automations.yaml").write_text("api_key: abcdef123456\n")
    before = _disk_hashes(config_dir)
    engine = _engine(config_dir, bare_remote)

    result = engine.apply_first_sync(engine.plan_first_sync())

    assert [f.path for f in result.findings] == ["automations.yaml"]
    assert engine.last_scan == result.findings
    assert result.pushed is None
    assert remote_tip(bare_remote, BRANCH) is None
    assert engine.repo.head() == old_head
    assert engine.repo.get_ref(PRE_ADOPT) is None
    assert _disk_hashes(config_dir) == before


def test_first_sync_remote_empty_root_keeps_modes_and_skips_out_of_scope(
    config_dir: Path, bare_remote: Path
) -> None:
    repo = LocalRepo.init(config_dir, BRANCH)
    store = repo.dulwich_repo.object_store
    from dulwich.object_store import commit_tree_changes
    from dulwich.objects import Blob, Tree

    blobs = {
        "automations.yaml": Blob.from_string(b"[]\n"),
        "configuration.yaml": Blob.from_string(b"old\n"),
        "www/x.js": Blob.from_string(b"alert(1)\n"),
    }
    for blob in blobs.values():
        store.add_object(blob)
    empty = Tree()
    store.add_object(empty)
    tree = commit_tree_changes(
        store,
        empty.id,
        [
            (b"automations.yaml", 0o100755, blobs["automations.yaml"].id),
            (b"configuration.yaml", 0o100644, blobs["configuration.yaml"].id),
            (b"www/x.js", 0o100644, blobs["www/x.js"].id),
        ],
    )
    head = repo.write_tree_commit(tree, [], AUTHOR, "manual")
    repo.set_ref(b"refs/heads/" + BRANCH.encode(), head)
    engine = _engine(config_dir, bare_remote)

    result = engine.apply_first_sync(engine.plan_first_sync())

    files = engine.repo.tree_files(result.pushed, None)
    assert set(files) == {"automations.yaml", "configuration.yaml"}
    assert files["automations.yaml"][0] == 0o100755
    assert files["configuration.yaml"][0] == 0o100644


def test_first_sync_remote_empty_without_head_unchanged(
    config_dir: Path, bare_remote: Path
) -> None:
    LocalRepo.init(config_dir, BRANCH)
    engine = _engine(config_dir, bare_remote)

    result = engine.apply_first_sync(engine.plan_first_sync())

    assert result.pushed == remote_tip(bare_remote, BRANCH)
    assert _parents(bare_remote, result.pushed) == []
    assert engine.repo.get_ref(PRE_ADOPT) is None


def test_pre_adopt_is_never_overwritten(
    config_dir: Path, bare_remote: Path, freezer
) -> None:
    freezer.move_to("2026-12-05 10:15:00")
    old_head = _history_with_old_secrets(config_dir)
    repo = LocalRepo.open(config_dir)
    earlier = repo.write_tree_commit(repo.dulwich_repo[old_head].tree, [], AUTHOR, "x")
    repo.set_ref(PRE_ADOPT, earlier)
    engine = _engine(config_dir, bare_remote)

    engine.apply_first_sync(engine.plan_first_sync())

    assert engine.repo.get_ref(PRE_ADOPT) == earlier
    assert engine.repo.get_ref(PRE_ADOPT + b"-20261205101500") == old_head


def test_pre_adopt_same_target_is_left_alone(
    config_dir: Path, bare_remote: Path
) -> None:
    old_head = _history_with_old_secrets(config_dir)
    LocalRepo.open(config_dir).set_ref(PRE_ADOPT, old_head)
    engine = _engine(config_dir, bare_remote)

    engine.apply_first_sync(engine.plan_first_sync())

    assert engine.repo.get_ref(PRE_ADOPT) == old_head
    refs = engine.repo.dulwich_repo.refs.keys(base=b"refs/git_sync/")
    assert not any(r.startswith(b"pre-adopt-") for r in refs)


def test_pre_adopt_guard_on_unrelated(
    config_dir: Path, bare_remote: Path, freezer
) -> None:
    freezer.move_to("2026-12-05 10:15:00")
    local = _commit_locally(config_dir)
    repo = LocalRepo.open(config_dir)
    other = repo.write_tree_commit(repo.dulwich_repo[local].tree, [], AUTHOR, "other")
    repo.set_ref(PRE_ADOPT, other)
    make_remote_commit(bare_remote, BRANCH, {"old.yaml": b"old: 1\n"})
    engine = _engine(config_dir, bare_remote)

    engine.apply_first_sync(engine.plan_first_sync())

    assert engine.repo.get_ref(PRE_ADOPT) == other
    assert engine.repo.get_ref(PRE_ADOPT + b"-20261205101500") == local


def test_first_sync_root_retried_after_failed_push_reuses_root(
    config_dir: Path, bare_remote: Path, monkeypatch
) -> None:
    from custom_components.git_sync import engine as engine_module
    from custom_components.git_sync.errors import RemoteUnreachable

    old_head = _history_with_old_secrets(config_dir)
    engine = _engine(config_dir, bare_remote)
    real_push = engine_module.remote.push

    def down(*_args) -> None:
        raise RemoteUnreachable("down")

    monkeypatch.setattr(engine_module.remote, "push", down)
    with pytest.raises(RemoteUnreachable):
        engine.apply_first_sync(engine.plan_first_sync())
    root = engine.repo.head()
    assert root != old_head
    monkeypatch.setattr(engine_module.remote, "push", real_push)

    result = engine.apply_first_sync(engine.plan_first_sync())

    assert result.pushed == root == engine.repo.head()
    assert _reachable(bare_remote)[0] == [root]
    assert engine.repo.get_ref(PRE_ADOPT) == old_head
    refs = engine.repo.dulwich_repo.refs.keys(base=b"refs/git_sync/")
    assert not any(r.startswith(b"pre-adopt-") for r in refs)
