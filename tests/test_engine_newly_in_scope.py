"""Tests for SyncEngine.newly_in_scope (scope widening in the options flow)."""

from __future__ import annotations

from pathlib import Path

from gitutil import AUTHOR

from custom_components.git_sync.const import DEFAULT_INCLUDE
from custom_components.git_sync.engine import SyncEngine
from custom_components.git_sync.gitrepo import LocalRepo
from custom_components.git_sync.scope import Scope


def _commit(config_dir: Path, *paths: str) -> None:
    repo = LocalRepo.open(config_dir)
    scope = Scope.for_repo(config_dir, paths, ())
    with repo.lock() as lock:
        repo.commit_worktree(scope, repo.status(scope), AUTHOR, lock)
    repo.dulwich_repo.close()


def test_lists_untracked_and_changed_newly_in_scope_files(
    engine: SyncEngine, config_dir: Path
) -> None:
    scripts = config_dir / "scripts"
    scripts.mkdir()
    (scripts / "same.yaml").write_text("same: 1\n")
    (scripts / "changed.yaml").write_text("old: 1\n")
    _commit(config_dir, "scripts/same.yaml", "scripts/changed.yaml")
    (scripts / "changed.yaml").write_text("new: 1\n")
    (scripts / "new.yaml").write_text("new: 1\n")
    (config_dir / "automations.yaml").write_text("- changed\n")  # already in scope

    paths = engine.newly_in_scope([*DEFAULT_INCLUDE, "scripts/**"], [])

    assert paths == ("scripts/changed.yaml", "scripts/new.yaml")


def test_excludes_and_deny_list_apply(engine: SyncEngine, config_dir: Path) -> None:
    (config_dir / "scripts").mkdir()
    (config_dir / "scripts" / "a.yaml").write_text("a: 1\n")
    (config_dir / "scripts" / "b.yaml").write_text("b: 1\n")
    (config_dir / "scripts" / "secrets.yaml").write_text("x: 1\n")

    paths = engine.newly_in_scope([*DEFAULT_INCLUDE, "scripts/**"], ["scripts/b.yaml"])

    assert paths == ("scripts/a.yaml",)


def test_narrowing_lists_nothing(engine: SyncEngine, config_dir: Path) -> None:
    (config_dir / "automations.yaml").write_text("- changed\n")

    assert engine.newly_in_scope(["configuration.yaml"], []) == ()


def test_newly_in_scope_deleted_file_is_listed(
    engine: SyncEngine, config_dir: Path
) -> None:
    (config_dir / "scripts").mkdir()
    (config_dir / "scripts" / "gone.yaml").write_text("g: 1\n")
    _commit(config_dir, "scripts/gone.yaml")
    (config_dir / "scripts" / "gone.yaml").unlink()

    paths = engine.newly_in_scope([*DEFAULT_INCLUDE, "scripts/**"], [])

    assert paths == ("scripts/gone.yaml",)
