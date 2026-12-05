"""Detect secrets (token formats and literal YAML values) before they are pushed."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass

_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github_token", re.compile(r"ghp_[A-Za-z0-9]{36}")),
    ("github_token", re.compile(r"github_pat_[A-Za-z0-9_]{22,}")),
    ("gitlab_token", re.compile(r"glpat-[A-Za-z0-9_-]{20,}")),
    ("aws_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("slack_token", re.compile(r"xox[abprs]-[A-Za-z0-9-]{10,}")),
    ("private_key", re.compile(r"-----BEGIN (?:[A-Z]{1,20} ){0,5}PRIVATE KEY-----")),
    (
        "jwt",
        re.compile(r"(?<![\w-])eyJ[\w-]{10,2000}\.eyJ[\w-]{10,2000}\.[\w-]{10,2000}"),
    ),
)

_SECRET_KEY = re.compile(
    r"(?i)^(.*_)?(password|passwd|api_key|apikey|token|secret|client_secret|access_token)$"
)
_KEY_LINE = re.compile(r"""^\s*(?:-\s+)*(["']?)([\w.-]+)\1\s*:(?:\s+(.*))?$""")
_BLOCK_SCALAR = re.compile(r"^[|>][+-]?\d?[+-]?$")
_TEMPLATE_MARKERS = ("{{", "{%")
_NON_LITERAL_PREFIXES = ("!secret", "!env_var", "!input")


@dataclass(frozen=True)
class SecretFinding:
    """One suspected secret. `line` is 1-based; `masked` never reveals the value."""

    path: str
    line: int
    kind: str
    masked: str
    line_hash: str


def _mask(value: str) -> str:
    return f"{value[:2]}…({len(value)})"


def _strip_comment(value: str) -> str:
    """Return the value without a trailing YAML comment."""
    value = value.strip()
    if value.startswith("#"):
        return ""
    if value[:1] in ("'", '"'):
        end = value.find(value[0], 1)
        if end != -1:
            return value[: end + 1]
    return re.split(r"\s#", value, maxsplit=1)[0].strip()


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _next_line_value(key_line: str, following: list[str]) -> str:
    """Return a plain scalar on the line after a key with no inline value, else ''."""
    indent = len(key_line) - len(key_line.lstrip())
    for text in following:
        stripped = text.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if len(text) - len(text.lstrip()) <= indent:
            return ""
        if stripped.startswith("- ") or stripped == "-" or _KEY_LINE.match(text):
            return ""
        return stripped
    return ""


def _literal_value(value: str, following: list[str]) -> str | None:
    """Return the literal secret value for a key's raw value, or None if not literal."""
    value = _strip_comment(value)
    if _BLOCK_SCALAR.match(value):
        for text in following:
            if text.strip():
                content = text.strip()
                if any(m in content for m in _TEMPLATE_MARKERS):
                    return None
                return content
        return None
    if value in ("", "null", "~"):
        return None
    if value.startswith(_NON_LITERAL_PREFIXES):
        return None
    if any(m in value for m in _TEMPLATE_MARKERS):
        return None
    value = _unquote(value)
    return value or None


def _line_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode()).hexdigest()


def scan_file(path: str, data: bytes) -> list[SecretFinding]:
    """Scan one file's content and return its findings."""
    lines = data.decode("utf-8-sig", errors="replace").split("\n")
    is_yaml = path.lower().endswith((".yaml", ".yml"))
    findings: list[SecretFinding] = []
    for idx, raw in enumerate(lines):
        if not raw.strip():
            continue
        digest = _line_hash(raw)
        seen: set[tuple[str, str]] = set()
        for kind, pattern in _TOKEN_PATTERNS:
            for match in pattern.finditer(raw):
                token = match.group(0)
                if (kind, token) in seen:
                    continue
                seen.add((kind, token))
                findings.append(
                    SecretFinding(path, idx + 1, kind, _mask(token), digest)
                )
        if not is_yaml:
            continue
        m = _KEY_LINE.match(raw.rstrip("\r"))
        if not m or not _SECRET_KEY.match(m.group(2)):
            continue
        following = lines[idx + 1 :]
        raw_value = m.group(3) or ""
        if _strip_comment(raw_value) == "":
            raw_value = _next_line_value(raw, following)
        value = _literal_value(raw_value, following)
        if value is not None:
            findings.append(
                SecretFinding(path, idx + 1, "literal_secret", _mask(value), digest)
            )
    return findings


def filter_allowed(
    findings: Iterable[SecretFinding], allowlist: Collection[tuple[str, str]]
) -> list[SecretFinding]:
    """Drop findings whose (path, line_hash) is allowlisted."""
    return [f for f in findings if (f.path, f.line_hash) not in allowlist]
