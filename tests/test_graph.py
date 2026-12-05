"""Tests for timestamp-independent ancestry and merge bases."""

from __future__ import annotations

from pathlib import Path

import pytest
from dulwich.objects import Commit, Tree
from dulwich.repo import Repo

from custom_components.git_sync.graph import is_ancestor, merge_bases


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    dul = Repo.init(str(tmp_path / "repo"), mkdir=True)
    dul.object_store.add_object(Tree())
    return dul


def _c(repo: Repo, parents: list[bytes], when: int, msg: str = "c") -> bytes:
    commit = Commit()
    commit.tree = Tree().id
    commit.parents = parents
    commit.author = commit.committer = b"T <t@example.com>"
    commit.author_time = commit.commit_time = when
    commit.author_timezone = commit.commit_timezone = 0
    commit.message = msg.encode()
    repo.object_store.add_object(commit)
    return commit.id


def test_commit_is_its_own_ancestor(repo):
    a = _c(repo, [], 100)
    assert is_ancestor(repo, a, a)
    assert merge_bases(repo, a, a) == [a]


# Equal timestamps make dulwich break ties by sha, so whether its walk goes
# wrong depends on the shas. The variants are fixed, so some of them
# (5, 9, 12 and 15 with dulwich 1.2.22) fail deterministically.
@pytest.mark.parametrize("variant", range(16))
def test_equal_timestamps_shortcut_merge(repo, variant):
    """a <- b <- c, and d merges c with a: all in the same second."""
    a = _c(repo, [], 1000, f"a{variant}")
    b = _c(repo, [a], 1000, f"b{variant}")
    c = _c(repo, [b], 1000, f"c{variant}")
    d = _c(repo, [c, a], 1000, f"d{variant}")
    assert is_ancestor(repo, c, d)
    assert is_ancestor(repo, a, d)
    assert not is_ancestor(repo, d, c)
    assert merge_bases(repo, c, d) == [c]


def test_linear_history_with_equal_timestamps(repo):
    shas = [_c(repo, [], 1000)]
    for i in range(10):
        shas.append(_c(repo, [shas[-1]], 1000, str(i)))
    for i, older in enumerate(shas):
        for newer in shas[i:]:
            assert is_ancestor(repo, older, newer)
            assert merge_bases(repo, older, newer) == [older]
        for newer in shas[i + 1 :]:
            assert not is_ancestor(repo, newer, older)


def test_child_older_than_parent(repo):
    """Clock skew: the middle commit claims to be older than its parent."""
    a = _c(repo, [], 53)
    b = _c(repo, [a], 2)
    c = _c(repo, [b], 34)
    assert is_ancestor(repo, a, c)
    assert not is_ancestor(repo, c, a)
    assert merge_bases(repo, a, c) == [a]


def test_diverged_with_skew_has_exact_base(repo):
    """Remote merged `base` with the root; local built on `base`.

    The exact base is `base`. With these (skewed) times a time-ordered walk
    also reports `root`, which is an ancestor of `base`.
    """
    root = _c(repo, [], 81)
    mid = _c(repo, [root], 51)
    base = _c(repo, [mid], 99)
    local = _c(repo, [base], 35)
    remote = _c(repo, [root, base], 26)
    assert not is_ancestor(repo, local, remote)
    assert not is_ancestor(repo, remote, local)
    assert merge_bases(repo, local, remote) == [base]
    assert merge_bases(repo, remote, local) == [base]


def test_criss_cross_has_two_bases(repo):
    base = _c(repo, [], 100)
    left = _c(repo, [base], 200)
    right = _c(repo, [base], 50)
    merged_left = _c(repo, [left, right], 60)
    merged_right = _c(repo, [right, left], 300)
    assert merge_bases(repo, merged_left, merged_right) == sorted([left, right])
    assert merge_bases(repo, merged_right, merged_left) == sorted([left, right])


def test_unrelated_histories_have_no_bases(repo):
    a = _c(repo, [], 100)
    a2 = _c(repo, [a], 100)
    b = _c(repo, [], 100, "other root")
    b2 = _c(repo, [b], 100, "other")
    assert merge_bases(repo, a2, b2) == []
    assert not is_ancestor(repo, a, b2)
    assert not is_ancestor(repo, b, a2)


def test_unknown_ancestor_is_not_found(repo):
    a = _c(repo, [], 100)
    assert not is_ancestor(repo, b"0" * 40, a)


def test_missing_commit_in_walk_raises(repo):
    a = _c(repo, [], 100)
    with pytest.raises(KeyError):
        merge_bases(repo, a, b"0" * 40)
