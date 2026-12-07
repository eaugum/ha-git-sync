"""Constants for Git Sync."""

from enum import StrEnum

DOMAIN = "git_sync"


class Status(StrEnum):
    """Values of the status sensor."""

    IN_SYNC = "in_sync"
    PUSHING = "pushing"
    INCOMING = "incoming"
    CONFLICT = "conflict"
    BLOCKED_SECRET = "blocked_secret"
    ERROR = "error"
    PAUSED = "paused"


CONF_URL = "url"
CONF_BRANCH = "branch"
CONF_USERNAME = "username"
CONF_TOKEN = "token"
CONF_INCLUDE = "include"
CONF_EXCLUDE = "exclude"
CONF_AUTHOR_NAME = "author_name"
CONF_AUTHOR_EMAIL = "author_email"
CONF_DEBOUNCE = "debounce"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_FETCH_INTERVAL = "fetch_interval"
CONF_SECRET_SCAN = "secret_scan"
CONF_FIRST_PUSH = "first_push"

STATE_STORE_VERSION = 1

DEFAULT_INCLUDE = (
    "*.yaml",
    "packages/**",
    "themes/**",
    "blueprints/**",
    "esphome/*.yaml",
)
DEFAULT_AUTHOR_NAME = "Home Assistant"
DEFAULT_AUTHOR_EMAIL = "git-sync@homeassistant.local"
DEFAULT_DEBOUNCE = 60
DEFAULT_SCAN_INTERVAL = 300
DEFAULT_FETCH_INTERVAL = 600
BACKUPS_KEPT = 10
NETWORK_TIMEOUT = 30
CYCLE_TIMEOUT = 300
CHANGE_POLL_SECONDS = 15
MAX_FETCH_DELAY = 3600
AUTH_FAILURES_FOR_ISSUE = 3
# A lock seen continuously for longer than this is reported as stale.
STALE_LOCK_SECONDS = 600
EVENT_PUSHED = "git_sync_pushed"
EVENT_INSTALLED = "git_sync_installed"
ALLOWED_URL_SCHEMES = ("https",)
