"""Tests for the engine's incoming-changes summary."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from gitutil import BRANCH, make_remote_commit

from custom_components.git_sync.const import DEFAULT_INCLUDE
from custom_components.git_sync.engine import (
    FileChange,
    Incoming,
    IncomingCommit,
    SyncEngine,
    render_release_notes,
)
from custom_components.git_sync.scope import Scope


def test_no_incoming_when_in_sync(engine: SyncEngine) -> None:
    assert engine.incoming() is None  # nothing fetched yet
    engine.fetch()
    assert engine.incoming() is None


def test_incoming_lists_commits_and_files(
    engine: SyncEngine, bare_remote: Path
) -> None:
    installed = engine.repo.head()
    make_remote_commit(
        bare_remote,
        BRANCH,
        {"automations.yaml": b"- id: one\n", "packages/new.yaml": b"a: 1\nb: 2\n"},
        message="Add automation\n\nbody text",
    )
    latest = make_remote_commit(
        bare_remote, BRANCH, {"configuration.yaml": None}, message="Drop config"
    )
    engine.fetch()

    inc = engine.incoming()

    assert inc is not None
    assert inc.installed == installed
    assert inc.latest == latest
    assert [(c.message, c.author) for c in inc.commits] == [
        ("Drop config", "Remote User"),
        ("Add automation", "Remote User"),
    ]
    assert inc.commits[0].sha == latest.decode()
    assert inc.commits[0].date.tzinfo is not None
    assert {f.path: f for f in inc.files} == {
        "automations.yaml": FileChange("automations.yaml", "modified", 1, 1),
        "configuration.yaml": FileChange("configuration.yaml", "deleted", 0, 2),
        "packages/new.yaml": FileChange("packages/new.yaml", "added", 2, 0),
    }
    assert [f.path for f in inc.files] == sorted(f.path for f in inc.files)
    assert inc.not_applied == ()


def test_incoming_marks_binary_files(engine: SyncEngine, bare_remote: Path) -> None:
    make_remote_commit(
        bare_remote,
        BRANCH,
        {"packages/a.bin": b"\x00\x01", "packages/b.txt": b"\xff\xfe"},
    )
    engine.fetch()

    inc = engine.incoming()

    assert inc is not None
    assert inc.files == (
        FileChange("packages/a.bin", "added", None, None),
        FileChange("packages/b.txt", "added", None, None),
    )


def test_out_of_scope_listed_as_not_applied(
    engine: SyncEngine, bare_remote: Path
) -> None:
    make_remote_commit(
        bare_remote,
        BRANCH,
        {
            "packages/r.yaml": b"r: 1\n",
            "secrets.yaml": b"wifi: x\n",
            "www/x.js": b"1\n",
        },
    )
    engine.fetch()

    inc = engine.incoming()

    assert inc is not None
    assert [f.path for f in inc.files] == ["packages/r.yaml"]
    assert inc.not_applied == ("secrets.yaml", "www/x.js")


def test_after_clean_merge_incoming_shows_remote_changes_only(
    engine: SyncEngine, config_dir: Path, bare_remote: Path
) -> None:
    make_remote_commit(bare_remote, BRANCH, {"packages/r.yaml": b"r: 1\n"})
    (config_dir / "automations.yaml").write_text("- id: local\n")
    result = engine.outgoing_sync()
    assert result.pushed is not None

    inc = engine.incoming()

    assert inc is not None
    assert inc.latest == result.pushed
    assert [f.path for f in inc.files] == ["packages/r.yaml"]
    assert len(inc.commits) == 2  # remote commit + merge commit


def test_commits_capped_at_50(engine: SyncEngine, bare_remote: Path) -> None:
    for i in range(55):
        make_remote_commit(bare_remote, BRANCH, {"packages/r.yaml": f"{i}\n".encode()})
    engine.fetch()

    inc = engine.incoming()

    assert inc is not None
    assert len(inc.commits) == 50
    assert inc.commits[0].sha == inc.latest.decode()


def test_none_when_local_ahead(
    engine: SyncEngine, config_dir: Path, bare_remote: Path
) -> None:
    engine.fetch()
    (config_dir / "automations.yaml").write_text("- id: local\n")
    scope = Scope.for_repo(config_dir, DEFAULT_INCLUDE, ())
    with engine.repo.lock() as lock:
        engine.repo.commit_worktree(scope, engine.repo.status(scope), "A <a@b.c>", lock)

    assert engine.incoming() is None


def test_release_notes_render() -> None:
    inc = Incoming(
        installed=b"1" * 40,
        latest=b"2" * 40,
        commits=(
            IncomingCommit(
                "abcdef1234567890" * 2 + "abcdef12",
                "Remote User",
                datetime(2026, 12, 4, 10, 30, tzinfo=UTC),
                "Add automation",
            ),
            IncomingCommit(
                "1234567" + "0" * 33,
                "Ann",
                datetime(2026, 12, 3, 9, 0, tzinfo=UTC),
                "Tweak",
            ),
        ),
        files=(
            FileChange("automations.yaml", "modified", 3, 1),
            FileChange("img/a.png", "added", None, None),
        ),
        not_applied=("secrets.yaml", "www/x.js"),
    )

    assert render_release_notes(inc) == (
        "### Commits\n"
        "- `abcdef1` Add automation — Remote User, 2026-12-04\n"
        "- `1234567` Tweak — Ann, 2026-12-03\n"
        "\n"
        "### Files\n"
        "- `automations.yaml` (modified, +3 −1)\n"
        "- `img/a.png` (added, binary)\n"
        "\n"
        "### Will not be applied (outside sync scope)\n"
        "- `secrets.yaml`\n"
        "- `www/x.js`\n"
    )


def test_release_notes_omit_empty_sections() -> None:
    inc = Incoming(
        b"1" * 40, b"2" * 40, (), (FileChange("a.yaml", "deleted", 0, 2),), ()
    )

    assert render_release_notes(inc) == "### Files\n- `a.yaml` (deleted, +0 −2)\n"


def _gitlink_remote(bare_remote: Path, changes: list) -> None:
    from dulwich.object_store import commit_tree_changes
    from dulwich.repo import Repo

    repo = Repo(str(bare_remote))
    try:
        ref = b"refs/heads/" + BRANCH.encode()
        tip = repo.refs[ref]
        commit = repo[tip]
        commit.parents = [tip]
        commit.tree = commit_tree_changes(repo.object_store, commit.tree, changes)
        commit.message = b"gitlink"
        repo.object_store.add_object(commit)
        repo.refs[ref] = commit.id
    finally:
        repo.close()


def test_gitlink_changes_are_not_applied(engine: SyncEngine, bare_remote: Path) -> None:
    link = b"\x11" * 20
    _gitlink_remote(bare_remote, [(b"packages/sub", 0o160000, link.hex().encode())])
    engine.fetch()
    inc = engine.incoming()
    assert inc is not None
    assert inc.files == ()
    assert inc.not_applied == ("packages/sub",)


def test_paths_under_gitlink_are_not_applied(
    engine: SyncEngine, bare_remote: Path
) -> None:
    first = make_remote_commit(bare_remote, BRANCH, {"packages/sub/x.yaml": b"x\n"})
    engine.fetch()
    engine.repo.set_ref(b"refs/heads/" + BRANCH.encode(), first)
    _gitlink_remote(bare_remote, [(b"packages/sub/x.yaml", None, None)])
    _gitlink_remote(
        bare_remote, [(b"packages/sub", 0o160000, (b"\x22" * 20).hex().encode())]
    )
    engine.fetch()
    inc = engine.incoming()
    assert inc is not None
    assert inc.files == ()
    assert inc.not_applied == ("packages/sub", "packages/sub/x.yaml")


def test_line_counts_large_file_is_fast(engine: SyncEngine, bare_remote: Path) -> None:
    import time

    old = "".join(f"line {i}\n" for i in range(20000))
    make_remote_commit(bare_remote, BRANCH, {"packages/big.yaml": old.encode()})
    engine.fetch()
    engine.repo.set_ref(
        b"refs/heads/" + BRANCH.encode(),
        engine.repo.get_ref(b"refs/git_sync/remote/" + BRANCH.encode()),
    )
    new = "".join(
        f"changed {i}\n" if i % 4 == 0 else f"line {i}\n" for i in range(20000)
    )
    make_remote_commit(bare_remote, BRANCH, {"packages/big.yaml": new.encode()})
    engine.fetch()

    start = time.monotonic()
    inc = engine.incoming()
    elapsed = time.monotonic() - start

    assert inc is not None
    assert inc.files == (FileChange("packages/big.yaml", "modified", 5000, 5000),)
    assert elapsed < 1


def test_line_counts_split_on_newline_only(
    engine: SyncEngine, bare_remote: Path
) -> None:
    make_remote_commit(bare_remote, BRANCH, {"packages/a.yaml": b"a\x0bb\x0cc\n"})
    engine.fetch()
    inc = engine.incoming()
    assert inc is not None
    assert inc.files == (FileChange("packages/a.yaml", "added", 1, 0),)


def test_symlink_entries_are_not_applied(engine: SyncEngine, bare_remote: Path) -> None:
    from dulwich.objects import Blob
    from dulwich.repo import Repo

    repo = Repo(str(bare_remote))
    blob = Blob.from_string(b"../secrets.yaml")
    repo.object_store.add_object(blob)
    repo.close()
    _gitlink_remote(bare_remote, [(b"packages/link", 0o120000, blob.id)])
    engine.fetch()
    inc = engine.incoming()
    assert inc is not None
    assert inc.files == ()
    assert inc.not_applied == ("packages/link",)
