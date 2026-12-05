"""Tests for ancestry and in-memory three-way merge."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from dulwich.object_store import commit_tree_changes, iter_tree_contents
from dulwich.objects import Blob, Commit

from custom_components.git_sync.gitrepo import LocalRepo
from custom_components.git_sync.graph import merge_bases
from custom_components.git_sync.merge import (
    Conflict,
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
    store = repo.dulwich_repo.object_store
    return {
        e.path.decode(): _blob(repo, e.sha) for e in iter_tree_contents(store, tree)
    }


def _modes(repo, tree) -> dict[str, int]:
    store = repo.dulwich_repo.object_store
    return {e.path.decode(): e.mode for e in iter_tree_contents(store, tree)}


def _set_mode(repo, commit, path, mode):
    store = repo.dulwich_repo.object_store
    sha = repo.tree_files(commit, None)[path][1]
    tree = commit_tree_changes(store, store[commit].tree, [(path.encode(), mode, sha)])
    return repo.write_tree_commit(tree, [commit], AUTHOR, "mode")


def _resolve_all(repo, result, side):
    return resolve(repo, result, {c.path: side for c in result.conflicts})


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


def _dated(repo, parent, when, data):
    store = repo.dulwich_repo.object_store
    blob = Blob.from_string(data)
    store.add_object(blob)
    tree = commit_tree_changes(
        store, store[parent].tree, [(b"a.yaml", 0o100644, blob.id)]
    )
    commit = Commit()
    commit.tree = tree
    commit.parents = [parent]
    commit.author = commit.committer = AUTHOR.encode()
    commit.author_time = commit.commit_time = when
    commit.author_timezone = commit.commit_timezone = 0
    commit.message = b"dated"
    store.add_object(commit)
    return commit.id


def test_relation_ignores_clock_skew(repo):
    """A commit dated before its parent must not hide the remote tip."""
    remote = _dated(repo, _base(repo), 53, b"a: 1\n")
    skewed = _dated(repo, remote, 2, b"a: 2\n")
    local = _dated(repo, skewed, 34, b"a: 3\n")
    assert relation(repo, local, remote) is Relation.REMOTE_BEHIND
    assert relation(repo, remote, local) is Relation.LOCAL_BEHIND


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


def test_dir_deleted_by_theirs_while_ours_edits_inside(repo):
    base = _c(repo, None, {"d/a": b"1\n", "d/b": b"b\n", "k": b"k\n"})
    ours = _c(repo, base, {"d/a": b"2\n"})
    theirs = _c(repo, base, {"d/a": None, "d/b": None})
    result = merge(repo, ours, theirs)
    assert [c.path for c in result.conflicts] == ["d/a"]
    assert "d/b" not in _tree_files(repo, result.tree)
    keep = _tree_files(repo, _resolve_all(repo, result, "ours"))
    assert keep == {"d/a": b"2\n", "k": b"k\n"}
    gone = _tree_files(repo, _resolve_all(repo, result, "theirs"))
    assert gone == {"k": b"k\n"}


def test_dir_deleted_by_ours_while_theirs_edits_and_adds_inside(repo):
    base = _c(repo, None, {"d/a": b"1\n", "d/b": b"b\n", "k": b"k\n"})
    ours = _c(repo, base, {"d/a": None, "d/b": None})
    theirs = _c(repo, base, {"d/a": b"2\n", "d/new": b"N\n"})
    result = merge(repo, ours, theirs)
    assert [c.path for c in result.conflicts] == ["d/a"]
    for side, a in (("ours", None), ("theirs", b"2\n")):
        files = _tree_files(repo, _resolve_all(repo, result, side))
        assert files.get("d/a") == a
        assert files["d/new"] == b"N\n"


def test_file_replaced_by_dir_on_theirs_while_ours_edits_file(repo):
    base = _c(repo, None, {"a": b"1\n", "k": b"k\n"})
    ours = _c(repo, base, {"a": b"2\n"})
    theirs = _c(repo, _c(repo, base, {"a": None}), {"a/x": b"X\n"})
    result = merge(repo, ours, theirs)
    assert sorted(c.path for c in result.conflicts) == ["a", "a/x"]
    assert _tree_files(repo, result.tree) == {"a": b"2\n", "k": b"k\n"}
    assert _tree_files(repo, _resolve_all(repo, result, "ours")) == {
        "a": b"2\n",
        "k": b"k\n",
    }
    assert _tree_files(repo, _resolve_all(repo, result, "theirs")) == {
        "a/x": b"X\n",
        "k": b"k\n",
    }
    with pytest.raises(ValueError, match="a"):
        resolve(repo, result, {"a": "ours", "a/x": "theirs"})


def test_file_replaced_by_dir_on_ours_while_theirs_edits_file(repo):
    base = _c(repo, None, {"a": b"1\n", "k": b"k\n"})
    theirs = _c(repo, base, {"a": b"2\n"})
    ours = _c(repo, _c(repo, base, {"a": None}), {"a/x": b"X\n"})
    result = merge(repo, ours, theirs)
    assert sorted(c.path for c in result.conflicts) == ["a", "a/x"]
    assert _tree_files(repo, _resolve_all(repo, result, "ours")) == {
        "a/x": b"X\n",
        "k": b"k\n",
    }
    assert _tree_files(repo, _resolve_all(repo, result, "theirs")) == {
        "a": b"2\n",
        "k": b"k\n",
    }


def test_criss_cross_with_two_bases_conflicts(repo):
    b = _c(repo, None, {"x": b"1\n", "y": b"1\n"})
    l1 = _c(repo, b, {"x": b"2\n"})
    r1 = _c(repo, b, {"y": b"2\n"})
    ml = _c(repo, l1, {"y": b"2\n"}, [l1, r1])
    mr = _c(repo, r1, {"x": b"1\n"}, [r1, l1])
    assert len(merge_bases(repo.dulwich_repo, ml, mr)) == 2
    result = merge(repo, ml, mr)
    assert [c.path for c in result.conflicts] == ["x"]
    assert result.conflicts[0].base is None
    assert _tree_files(repo, result.tree)["y"] == b"2\n"


def test_binary_changed_on_both_sides_conflicts(repo):
    data = b"\x00a\nb\nc\nd\ne\n\x00"
    base = _c(repo, None, {"i.png": data})
    ours = _c(repo, base, {"i.png": data.replace(b"a", b"A")})
    theirs = _c(repo, base, {"i.png": data.replace(b"e", b"E")})
    result = merge(repo, ours, theirs)
    assert [c.path for c in result.conflicts] == ["i.png"]
    assert _tree_files(repo, result.tree)["i.png"] == data.replace(b"a", b"A")


def test_text_changes_on_different_lines_merge_cleanly(repo):
    base = _c(repo, None, {"a": b"1\n2\n3\n4\n5\n6\n7\n"})
    ours = _c(repo, base, {"a": b"X\n2\n3\n4\n5\n6\n7\n"})
    theirs = _c(repo, base, {"a": b"1\n2\n3\n4\n5\n6\nY\n"})
    result = merge(repo, ours, theirs)
    assert result.conflicts == ()
    assert _tree_files(repo, result.tree)["a"] == b"X\n2\n3\n4\n5\n6\nY\n"


def test_mode_change_on_one_side_is_clean(repo):
    base = _c(repo, None, {"s": b"1\n", "k": b"k\n"})
    ours = _set_mode(repo, base, "s", 0o100755)
    theirs = _c(repo, base, {"s": b"2\n"})
    result = merge(repo, ours, theirs)
    assert result.conflicts == ()
    assert _tree_files(repo, result.tree)["s"] == b"2\n"
    assert _modes(repo, result.tree)["s"] == 0o100755
    # unchanged on theirs
    result = merge(repo, ours, _c(repo, base, {"k": b"K\n"}))
    assert result.conflicts == ()
    assert _modes(repo, result.tree)["s"] == 0o100755


def test_mode_change_on_both_sides_conflicts_with_diff(repo):
    base = _c(repo, None, {"s": b"1\n"})
    ours = _set_mode(repo, base, "s", 0o100755)
    theirs = _c(repo, base, {"s": b"2\n"})
    theirs = _set_mode(repo, theirs, "s", 0o100664)
    (c,) = merge(repo, ours, theirs).conflicts
    assert "mode 100755 \u2192 100664" in conflict_diff(repo, c)


def test_mode_only_conflict_diff(repo):
    base = _c(repo, None, {"s": b"1\n"})
    ours = _set_mode(repo, base, "s", 0o100755)
    theirs = _set_mode(repo, base, "s", 0o100644)
    # theirs equals base: clean. Force a conflict through a delete/mode change.
    theirs_del = _c(repo, base, {"s": None})
    (c,) = merge(repo, ours, theirs_del).conflicts
    assert c.theirs is None
    only = Conflict("s", c.base, c.ours, c.ours, 0o100755, 0o100644)
    assert conflict_diff(repo, only) == "mode 100755 \u2192 100644"
    assert theirs != ours


def test_add_add_without_base(repo):
    ours = _c(repo, None, {"same": b"s\n", "diff": b"o\n"})
    theirs = _c(repo, None, {"same": b"s\n", "diff": b"t\n"})
    result = merge(repo, ours, theirs)
    assert [c.path for c in result.conflicts] == ["diff"]
    assert result.conflicts[0].base is None
    assert _tree_files(repo, result.tree)["same"] == b"s\n"


_GITLINK = 0o160000
_SUB = b"1" * 40
_SUB2 = b"2" * 40


def _tc(repo, commit, changes):
    store = repo.dulwich_repo.object_store
    tree = commit_tree_changes(store, store[commit].tree, changes)
    return repo.write_tree_commit(tree, [commit], AUTHOR, "x")


def _ls(repo, tree) -> dict[str, tuple[int, bytes]]:
    store = repo.dulwich_repo.object_store
    return {e.path.decode(): (e.mode, e.sha) for e in iter_tree_contents(store, tree)}


def test_gitlink_added_on_theirs_is_kept(repo):
    base = _base(repo)
    ours = _c(repo, base, {"a.yaml": b"a: 2\\n"})
    theirs = _tc(
        repo, _c(repo, base, {"b.yaml": b"x: 2\\n"}), [(b"sub", _GITLINK, _SUB)]
    )
    result = merge(repo, ours, theirs)
    assert result.conflicts == ()
    assert _ls(repo, result.tree)["sub"] == (_GITLINK, _SUB)


def test_ours_gitlink_vs_theirs_file_conflicts(repo):
    base = _base(repo)
    ours = _tc(repo, base, [(b"sub", _GITLINK, _SUB)])
    theirs = _c(repo, base, {"sub": b"file\\n"})
    result = merge(repo, ours, theirs)
    assert [c.path for c in result.conflicts] == ["sub"]
    assert _ls(repo, result.tree)["sub"] == (_GITLINK, _SUB)
    assert _ls(repo, _resolve_all(repo, result, "ours"))["sub"] == (_GITLINK, _SUB)
    assert _ls(repo, _resolve_all(repo, result, "theirs"))["sub"][0] == 0o100644


def test_ours_gitlink_and_theirs_path_below_it_conflict(repo):
    base = _base(repo)
    ours = _tc(repo, base, [(b"sub", _GITLINK, _SUB)])
    theirs = _c(repo, base, {"sub/x": b"x\\n"})
    result = merge(repo, ours, theirs)
    assert sorted(c.path for c in result.conflicts) == ["sub", "sub/x"]
    assert "sub" in _ls(repo, _resolve_all(repo, result, "ours"))
    assert "sub/x" in _ls(repo, _resolve_all(repo, result, "theirs"))
    with pytest.raises(ValueError):
        resolve(repo, result, {"sub": "ours", "sub/x": "theirs"})


def test_gitlink_deleted_by_theirs_unchanged_in_ours(repo):
    base = _tc(repo, _base(repo), [(b"sub", _GITLINK, _SUB)])
    ours = _c(repo, base, {"a.yaml": b"a: 2\\n"})
    theirs = _tc(repo, base, [(b"sub", None, None)])
    result = merge(repo, ours, theirs)
    assert result.conflicts == ()
    assert "sub" not in _ls(repo, result.tree)


def test_gitlink_changed_on_both_sides_conflicts(repo):
    base = _tc(repo, _base(repo), [(b"sub", _GITLINK, _SUB)])
    ours = _tc(repo, base, [(b"sub", _GITLINK, _SUB2)])
    theirs = _tc(repo, base, [(b"sub", _GITLINK, b"3" * 40)])
    assert [c.path for c in merge(repo, ours, theirs).conflicts] == ["sub"]


def test_file_to_symlink_plus_content_change_conflicts(repo):
    base = _c(repo, None, {"l": b"target\\n"})
    store = repo.dulwich_repo.object_store
    link = Blob.from_string(b"other")
    store.add_object(link)
    ours = _tc(repo, base, [(b"l", 0o120000, link.id)])
    theirs = _c(repo, base, {"l": b"target\\nmore\\n"})
    result = merge(repo, ours, theirs)
    assert [c.path for c in result.conflicts] == ["l"]
    assert _ls(repo, result.tree)["l"][0] == 0o120000


def test_conflict_diff_renders_gitlink_sides(repo):
    base = _base(repo)
    ours = _tc(repo, base, [(b"sub", _GITLINK, _SUB)])
    theirs = _c(repo, base, {"sub": b"file\n"})
    (c,) = merge(repo, ours, theirs).conflicts
    out = conflict_diff(repo, c)
    assert f"-Subproject commit {_SUB.decode()}" in out
    assert "+file" in out

    base = _tc(repo, base, [(b"sub", _GITLINK, _SUB)])
    ours = _tc(repo, base, [(b"sub", _GITLINK, _SUB2)])
    theirs = _tc(repo, base, [(b"sub", _GITLINK, b"3" * 40)])
    (c,) = merge(repo, ours, theirs).conflicts
    out = conflict_diff(repo, c)
    assert f"-Subproject commit {_SUB2.decode()}" in out
    assert f"+Subproject commit {'3' * 40}" in out
