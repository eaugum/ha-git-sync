"""Shared fixtures for Git Sync tests."""

from pathlib import Path

import pytest

import custom_components

# pytest-homeassistant-custom-component imports its own `custom_components`
# package first; add this repository's directory so `git_sync` is found.
_repo_components = str(Path(__file__).parent.parent / "custom_components")
if _repo_components not in custom_components.__path__:
    custom_components.__path__.append(_repo_components)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow Home Assistant to load the custom integration under test."""
    yield


@pytest.fixture
def bare_remote(tmp_path: Path) -> Path:
    """An empty bare repository to use as the remote."""
    from gitutil import make_bare

    return make_bare(tmp_path / "remote.git")


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    """A fake /config with in-scope, secret and runtime files."""
    root = tmp_path / "config"
    (root / ".storage").mkdir(parents=True)
    (root / "configuration.yaml").write_text("homeassistant:\n  name: Home\n")
    (root / "automations.yaml").write_text("[]\n")
    (root / "secrets.yaml").write_text("wifi: hunter2\n")
    (root / ".storage" / "core.config").write_text("{}\n")
    (root / "home-assistant_v2.db").write_bytes(b"\x00sqlite")
    return root


@pytest.fixture
def engine_factory(config_dir: Path, bare_remote: Path):
    """Build an engine on a seeded config dir; kwargs go to SyncConfig."""
    from gitutil import engine_cfg, seed_repo

    from custom_components.git_sync.engine import SyncEngine

    seed_repo(config_dir, bare_remote)

    def factory(**kwargs) -> SyncEngine:
        return SyncEngine(config_dir, engine_cfg(bare_remote, **kwargs))

    return factory


@pytest.fixture
def engine(engine_factory):
    """An engine on a config dir whose initial state is already pushed."""
    return engine_factory()


@pytest.fixture
def setup_entry(hass, config_dir: Path, bare_remote: Path):
    """Return an async factory that sets up a Git Sync entry on a seeded repo.

    Keyword arguments become the entry's options; `prepare` runs after the
    repository is seeded and before the entry is set up.
    """
    from gitutil import BRANCH, seed_repo
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.git_sync.const import DOMAIN

    async def _setup(*, prepare=None, **options) -> MockConfigEntry:
        seed_repo(config_dir, bare_remote)
        if prepare is not None:
            prepare()
        hass.config.config_dir = str(config_dir)
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="remote",
            data={
                "url": str(bare_remote),
                "branch": BRANCH,
                "username": None,
                "token": None,
            },
            options=options,
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        return entry

    return _setup
