"""Tests for ancestry and in-memory three-way merge."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from dulwich.objects import Blob

from custom_components.git_sync.gitrepo import LocalRepo
from custom_components.git_sync.merge import (
    Relation,
    conflict_diff,
    merge,
    relation,
    resolve,
)

AUTHOR = "Test <t@example.com>"


@pytest.fixture
def repo(tmp_path: Path) -> LocalRepo:
    return LocalRepo.init(tmp_path / "repo", "main")


def _c(repo, parent, changes, parents=None, msg="c"):
    if parents is None:
        parents = [parent] if parent else []
    return repo.write_commit(parent, changes, parents, AUTHOR, msg)


def _blob(repo, sha) -> bytes:
    blob = repo.dulwich_repo.object_store[sha]
    assert isinstance(blob, Blob)
    return blob.data


def _tree_files(repo, tree) -> dict[str, bytes]:
    from custom_components.git_sync.merge import _entries

    return {p.decode(): _blob(repo, s) for p, (_, s) in _entries(repo, tree).items()}


def _base(repo):
    return _c(repo, None, {"a.yaml": b"a: 1\nb: 2\n", "b.yaml": b"x: 1\n"})


def test_relation_cases(repo):
    base = _base(repo)
    ahead = _c(repo, base, {"a.yaml": b"a: 9\nb: 2\n"})
    side = _c(repo, base, {"b.yaml": b"x: 2\n"})
    other_root = _c(repo, None, {"z.yaml": b"z: 1\n"})
    assert relation(repo, ahead, ahead) is Relation.SAME
    assert relation(repo, ahead, None) is Relation.REMOTE_MISSING
    assert relation(repo, None, None) is Relation.REMOTE_MISSING
    assert relation(repo, ahead, base) is Relation.REMOTE_BEHIND
    assert relation(repo, base, ahead) is Relation.LOCAL_BEHIND
    assert relation(repo, ahead, side) is Relation.DIVERGED
    assert relation(repo, ahead, other_root) is Relation.UNRELATED
    assert relation(repo, None, base) is Relation.UNRELATED


def test_clean_merge_combines_changes(repo):
    base = _base(repo)
    ours = _c(repo, base, {"a.yaml": b"a: 9\nb: 2\n"})
    theirs = _c(repo, base, {"b.yaml": b"x: 2\n"})
    result = merge(repo, ours, theirs)
    assert result.conflicts == ()
    assert _tree_files(repo, result.tree) == {
        "a.yaml": b"a: 9\nb: 2\n",
        "b.yaml": b"x: 2\n",
    }


def _conflicting(repo):
    base = _base(repo)
    ours = _c(repo, base, {"a.yaml": b"a: ours\nb: 2\n"})
    theirs = _c(repo, base, {"a.yaml": b"a: theirs\nb: 2\n"})
    return base, ours, theirs


def test_same_line_conflict_reported(repo):
    base, ours, theirs = _conflicting(repo)
    result = merge(repo, ours, theirs)
    (c,) = result.conflicts
    assert c.path == "a.yaml"
    assert _blob(repo, c.base) == b"a: 1\nb: 2\n"
    assert _blob(repo, c.ours) == b"a: ours\nb: 2\n"
    assert _blob(repo, c.theirs) == b"a: theirs\nb: 2\n"
    assert c.ours_mode == c.theirs_mode == 0o100644


def test_resolve_ours_and_theirs(repo):
    _, ours, theirs = _conflicting(repo)
    result = merge(repo, ours, theirs)
    t_ours = resolve(repo, result, {"a.yaml": "ours"})
    t_theirs = resolve(repo, result, {"a.yaml": "theirs"})
    assert _tree_files(repo, t_ours)["a.yaml"] == b"a: ours\nb: 2\n"
    assert _tree_files(repo, t_theirs)["a.yaml"] == b"a: theirs\nb: 2\n"
    assert b"<<<<<<<" not in _tree_files(repo, t_theirs)["a.yaml"]


def test_resolve_missing_choice_raises(repo):
    _, ours, theirs = _conflicting(repo)
    result = merge(repo, ours, theirs)
    with pytest.raises(ValueError):
        resolve(repo, result, {})


@pytest.mark.parametrize("deleted_side", ["ours", "theirs"])
def test_delete_modify_conflict_resolves_to_deletion(repo, deleted_side):
    base = _base(repo)
    deleted = _c(repo, base, {"a.yaml": None})
    modified = _c(repo, base, {"a.yaml": b"a: 5\nb: 2\n"})
    ours, theirs = (
        (deleted, modified) if deleted_side == "ours" else (modified, deleted)
    )
    result = merge(repo, ours, theirs)
    (c,) = result.conflicts
    assert c.path == "a.yaml"
    assert (c.ours is None) == (deleted_side == "ours")
    tree = resolve(repo, result, {"a.yaml": deleted_side})
    assert "a.yaml" not in _tree_files(repo, tree)
    assert "b.yaml" in _tree_files(repo, tree)
    kept = "theirs" if deleted_side == "ours" else "ours"
    tree = resolve(repo, result, {"a.yaml": kept})
    assert _tree_files(repo, tree)["a.yaml"] == b"a: 5\nb: 2\n"


def test_conflict_diff_truncates(repo):
    base = _c(repo, None, {"a.yaml": b"x\n"})
    ours = _c(repo, base, {"a.yaml": b"".join(b"o%d\n" % i for i in range(100))})
    theirs = _c(repo, base, {"a.yaml": b"".join(b"t%d\n" % i for i in range(100))})
    (c,) = merge(repo, ours, theirs).conflicts
    out = conflict_diff(repo, c, max_lines=10).split("\n")
    assert out[0] == "--- Home Assistant"
    assert out[1] == "+++ Remote"
    assert len(out) == 11
    assert out[-1].startswith("… (") and out[-1].endswith(" more lines)")
    full = conflict_diff(repo, c, max_lines=10000)
    assert "more lines" not in full
    assert "-o0" in full and "+t0" in full


def test_conflict_diff_binary(repo):
    base = _c(repo, None, {"a.bin": b"\x00\x01"})
    ours = _c(repo, base, {"a.bin": b"\x00\x02"})
    theirs = _c(repo, base, {"a.bin": b"\x00\x03"})
    (c,) = merge(repo, ours, theirs).conflicts
    assert conflict_diff(repo, c) == "binary file differs"


def test_merge_does_not_touch_worktree_or_index(repo):
    base, ours, theirs = _conflicting(repo)
    root = repo.root
    (root / "a.yaml").write_text("local edit\n")
    repo.dulwich_repo.get_worktree().stage(["a.yaml"])
    index = root / ".git" / "index"
    index_bytes = index.read_bytes()
    mtimes = {p: p.stat().st_mtime_ns for p in (root / "a.yaml", index)}
    merge(repo, ours, theirs)
    assert index.read_bytes() == index_bytes
    assert (root / "a.yaml").read_text() == "local edit\n"
    assert {p: p.stat().st_mtime_ns for p in mtimes} == mtimes
    assert not os.path.exists(root / "b.yaml")
