"""Tests for integration scaffolding."""

from homeassistant.loader import async_get_integration


async def test_manifest_loads(hass):
    integration = await async_get_integration(hass, "git_sync")
    assert integration.domain == "git_sync"
    assert integration.requirements == ["dulwich==1.2.22", "merge3==1.0.0"]
    assert integration.config_flow is True
