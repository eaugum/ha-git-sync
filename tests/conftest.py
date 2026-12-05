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
