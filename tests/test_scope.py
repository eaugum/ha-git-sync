"""Tests for scope matching and the hard deny list."""

import os
from pathlib import Path

import pytest
from dulwich.repo import Repo

from custom_components.git_sync.const import DEFAULT_INCLUDE
from custom_components.git_sync.scope import Scope, is_denied


@pytest.mark.parametrize(
    "path",
    [
        "secrets.yaml",
        "packages/secrets.yaml",
        ".storage/core.config",
        "home-assistant_v2.db",
        "home-assistant_v2.db-wal",
        "home-assistant.log.1",
        "esphome/.git/HEAD",
        "custom_components/x/__init__.py",
        ".HA_VERSION",
        ".git_sync/backups/a/x.yaml",
        "foo/id_rsa",
        "x.pem",
    ],
)
def test_denied(path):
    assert is_denied(path)


def test_not_denied():
    assert not is_denied("automations.yaml")
    assert not is_denied("packages/lights.yaml")


def test_default_include_is_root_anchored():
    s = Scope(DEFAULT_INCLUDE, [])
    assert s.matches("automations.yaml")
    assert s.matches("packages/a/b.yaml")
    assert s.matches("esphome/node.yaml")
    assert not s.matches("www/x.yaml")
    assert not s.matches("esphome/sub/x.yaml")


def test_deny_beats_include():
    assert not Scope(["**"], []).matches("secrets.yaml")


def test_exclude_beats_include():
    s = Scope(["packages/**"], ["packages/old/**"])
    assert not s.matches("packages/old/a.yaml")
    assert s.matches("packages/new/a.yaml")


def test_gitignore_respected(tmp_path):
    Repo.init(str(tmp_path))
    (tmp_path / ".gitignore").write_text("packages/private.yaml\n")
    s = Scope.for_repo(tmp_path, ["packages/**"], [])
    assert not s.matches("packages/private.yaml")
    assert s.matches("packages/public.yaml")


def test_for_repo_without_git_dir(tmp_path):
    s = Scope.for_repo(tmp_path, ["packages/**"], [])
    assert s.matches("packages/a.yaml")


def _touch(root: Path, rel: str, text: str = "x") -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def test_iter_files_walks_only_in_scope_dirs(tmp_path, monkeypatch):
    _touch(tmp_path, "automations.yaml")
    _touch(tmp_path, "www/big/a.yaml")
    _touch(tmp_path, ".storage/core.yaml")
    _touch(tmp_path, "packages/p/a.yaml")
    scanned: list[str] = []
    real = os.scandir

    def spy(path="."):
        scanned.append(str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", spy)
    files = list(Scope(DEFAULT_INCLUDE, []).iter_files(tmp_path))
    assert files == ["automations.yaml", "packages/p/a.yaml"]
    assert not any("www" in s or ".storage" in s for s in scanned)


def test_iter_files_prunes_excluded_dir(tmp_path, monkeypatch):
    _touch(tmp_path, "packages/old/a.yaml")
    _touch(tmp_path, "packages/new/a.yaml")
    scanned: list[str] = []
    real = os.scandir

    def spy(path="."):
        scanned.append(str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", spy)
    s = Scope(["packages/**"], ["packages/old/**"])
    assert list(s.iter_files(tmp_path)) == ["packages/new/a.yaml"]
    assert not any(p.endswith("old") for p in scanned)


def test_iter_files_never_enters_denied_parent(tmp_path):
    _touch(tmp_path, ".storage/a.yaml")
    _touch(tmp_path, "custom_components/x/a.yaml")
    assert list(Scope(["**"], []).iter_files(tmp_path)) == []


def test_iter_files_skips_nested_git_dir(tmp_path, monkeypatch):
    _touch(tmp_path, "esphome/.git/config")
    _touch(tmp_path, "esphome/node.yaml")
    scanned: list[str] = []
    real = os.scandir

    def spy(path="."):
        scanned.append(str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", spy)
    files = list(Scope(["esphome/**"], []).iter_files(tmp_path))
    assert files == ["esphome/node.yaml"]
    assert not any(p.endswith(".git") for p in scanned)


def test_iter_files_skips_symlinks(tmp_path):
    _touch(tmp_path, "real.yaml")
    (tmp_path / "link.yaml").symlink_to(tmp_path / "real.yaml")
    (tmp_path / "other").mkdir()
    _touch(tmp_path, "other/b.yaml")
    (tmp_path / "packages").symlink_to(tmp_path / "other")
    assert list(Scope(DEFAULT_INCLUDE, []).iter_files(tmp_path)) == ["real.yaml"]


def test_git_file_is_denied_at_any_depth(tmp_path):
    assert is_denied(".git")
    assert is_denied("esphome/.git")
    _touch(tmp_path, "esphome/.git", "gitdir: ../x")
    _touch(tmp_path, "esphome/node.yaml")
    s = Scope(["**"], [])
    assert not s.matches("esphome/.git")
    assert list(s.iter_files(tmp_path)) == ["esphome/node.yaml"]
