"""Tests for the dulwich-only remote helpers."""

from pathlib import Path

from gitutil import make_remote_commit, remote_file, remote_tip


def test_remote_commit_builds_on_tip_and_deletes(bare_remote: Path) -> None:
    assert remote_tip(bare_remote, "main") is None
    first = make_remote_commit(bare_remote, "main", {"a.yaml": b"1", "b.yaml": b"2"})
    second = make_remote_commit(bare_remote, "main", {"a.yaml": b"3", "b.yaml": None})
    assert remote_tip(bare_remote, "main") == second != first
    assert remote_file(bare_remote, "main", "a.yaml") == b"3"
    assert remote_file(bare_remote, "main", "b.yaml") is None
