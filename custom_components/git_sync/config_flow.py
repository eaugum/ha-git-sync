"""Config flow for Git Sync."""

from homeassistant.config_entries import ConfigFlow

from .const import DOMAIN


class GitSyncConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Git Sync (steps are added in later tasks)."""

    VERSION = 1
