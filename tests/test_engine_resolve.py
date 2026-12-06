"""Tests for conflict listing and resolution."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from dulwich.repo import Repo
from gitutil import BRANCH, make_remote_commit, remote_file, remote_tip

from custom_components.git_sync.engine import MERGE_MESSAGE, MERGED_REF, SyncEngine
from custom_components.git_sync.errors import RemoteChanged

NOW = datetime(2026, 12, 5, 13, 14, 15, tzinfo=UTC)
HA = b"- id: ha\n"
REMOTE = b"- id: remote\n"


def _diverge(engine: SyncEngine, bare_remote: Path, config_dir: Path) -> bytes:
    """Make automations.yaml conflict; return the remote tip."""
    tip = make_remote_commit(bare_remote, BRANCH, {"automations.yaml": REMOTE})
    (config_dir / "automations.yaml").write_bytes(HA)
    result = engine.outgoing_sync()
    assert [c.path for c in result.conflicts] == ["automations.yaml"]
    return tip


def _commit(bare: Path, sha: bytes):
    repo = Repo(str(bare))
    try:
        return repo[sha]
    finally:
        repo.close()


def test_resolve_keep_ha_pushes_ha_version(
    engine: SyncEngine, bare_remote: Path, config_dir: Path
) -> None:
    tip = _diverge(engine, bare_remote, config_dir)
    head = engine.repo.head()

    sha = engine.resolve_conflicts({"automations.yaml": "ours", "extra.yaml": "ours"})

    assert remote_tip(bare_remote, BRANCH) == sha
    assert remote_file(bare_remote, BRANCH, "automations.yaml") == HA
    commit = _commit(bare_remote, sha)
    assert commit.parents == [head, tip]
    assert commit.message == MERGE_MESSAGE.encode()
    assert engine.repo.get_ref(MERGED_REF) == sha
    assert engine.repo.get_ref(b"refs/git_sync/remote/main") == sha
    assert engine.repo.head() == head
    assert (config_dir / "automations.yaml").read_bytes() == HA
    assert engine.conflicts() == ()


def test_resolve_requires_a_choice_for_every_conflict(
    engine: SyncEngine, bare_remote: Path, config_dir: Path
) -> None:
    tip = _diverge(engine, bare_remote, config_dir)

    with pytest.raises(ValueError, match="automations.yaml"):
        engine.resolve_conflicts({})

    assert remote_tip(bare_remote, BRANCH) == tip


def test_resolve_use_remote_applies_only_on_install(
    engine: SyncEngine, bare_remote: Path, config_dir: Path
) -> None:
    _diverge(engine, bare_remote, config_dir)
    head = engine.repo.head()

    sha = engine.resolve_conflicts({"automations.yaml": "theirs"})

    assert remote_file(bare_remote, BRANCH, "automations.yaml") == REMOTE
    assert (config_dir / "automations.yaml").read_bytes() == HA
    assert engine.repo.head() == head

    result = engine.install(NOW)

    assert result.new == sha
    assert (config_dir / "automations.yaml").read_bytes() == REMOTE


def test_resolve_when_no_longer_diverged_returns_head(
    engine: SyncEngine, bare_remote: Path, config_dir: Path
) -> None:
    (config_dir / "automations.yaml").write_bytes(HA)
    engine.outgoing_sync()
    head = engine.repo.head()

    assert engine.resolve_conflicts({}) == head
    assert engine.repo.get_ref(MERGED_REF) is None


def test_conflicts_recomputed_each_call(
    engine: SyncEngine, bare_remote: Path, config_dir: Path
) -> None:
    assert engine.conflicts() == ()
    _diverge(engine, bare_remote, config_dir)

    assert [c.path for c in engine.conflicts()] == ["automations.yaml"]

    # Someone upstream adopts HA's version: still offline until a fetch.
    make_remote_commit(bare_remote, BRANCH, {"automations.yaml": HA})
    assert [c.path for c in engine.conflicts()] == ["automations.yaml"]

    engine.fetch()
    assert engine.conflicts() == ()


def test_resolve_raises_remote_changed_when_tip_moved(
    engine: SyncEngine, bare_remote: Path, config_dir: Path
) -> None:
    shown = _diverge(engine, bare_remote, config_dir)
    head = engine.repo.head()
    moved = make_remote_commit(bare_remote, BRANCH, {"automations.yaml": b"- x\n"})

    with pytest.raises(RemoteChanged):
        engine.resolve_conflicts({"automations.yaml": "ours"}, expected_tip=shown)

    assert remote_tip(bare_remote, BRANCH) == moved
    assert engine.repo.get_ref(b"refs/git_sync/remote/main") == moved
    assert engine.repo.get_ref(MERGED_REF) is None
    assert engine.repo.head() == head


def test_resolve_with_current_expected_tip_pushes(
    engine: SyncEngine, bare_remote: Path, config_dir: Path
) -> None:
    shown = _diverge(engine, bare_remote, config_dir)

    sha = engine.resolve_conflicts({"automations.yaml": "ours"}, expected_tip=shown)

    assert remote_tip(bare_remote, BRANCH) == sha


def test_resolve_network_io_runs_outside_the_index_lock(
    engine: SyncEngine, bare_remote: Path, config_dir: Path, monkeypatch
) -> None:
    from custom_components.git_sync import engine as engine_module

    _diverge(engine, bare_remote, config_dir)
    seen: list[tuple[str, bool]] = []
    lock = config_dir / ".git" / "index.lock"
    for name in ("fetch", "push"):
        real = getattr(engine_module.remote, name)

        def spy(*args, _real=real, _name=name):
            seen.append((_name, lock.exists()))
            return _real(*args)

        monkeypatch.setattr(engine_module.remote, name, spy)

    engine.resolve_conflicts({"automations.yaml": "ours"})

    assert seen == [("fetch", False), ("push", False)]


def test_resolve_lock_held_raises(
    engine: SyncEngine, bare_remote: Path, config_dir: Path
) -> None:
    from custom_components.git_sync.errors import LockHeld

    _diverge(engine, bare_remote, config_dir)
    (config_dir / ".git" / "index.lock").write_bytes(b"")

    with pytest.raises(LockHeld):
        engine.resolve_conflicts({"automations.yaml": "ours"})


def test_ancestry_and_merge_are_memoised(
    engine: SyncEngine, bare_remote: Path, config_dir: Path, monkeypatch
) -> None:
    from custom_components.git_sync import engine as engine_module

    _diverge(engine, bare_remote, config_dir)
    engine = SyncEngine(config_dir, engine.cfg)  # a cold memo
    calls: list[str] = []
    for name in ("relation", "merge"):
        real = getattr(engine_module, name)

        def spy(*args, _real=real, _name=name):
            calls.append(_name)
            return _real(*args)

        monkeypatch.setattr(engine_module, name, spy)

    first = engine.conflicts()
    for _ in range(3):
        assert engine.conflicts() == first
        assert engine.incoming() is None

    assert calls == ["relation", "merge"]

    # A new remote tip is a new key: computed again.
    make_remote_commit(bare_remote, BRANCH, {"scenes.yaml": b"[]\n"})
    engine.fetch()
    engine.conflicts()
    assert calls == ["relation", "merge", "relation", "merge"]


def test_memo_stays_bounded(engine: SyncEngine) -> None:
    from custom_components.git_sync.engine import MEMO_SIZE

    for i in range(MEMO_SIZE * 3):
        engine._remember(("x", b"%d" % i), i)
    assert len(engine._memo) <= MEMO_SIZE
