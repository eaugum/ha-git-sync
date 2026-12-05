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
