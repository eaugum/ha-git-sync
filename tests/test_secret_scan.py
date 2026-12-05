"""Tests for the secret scanner."""

import hashlib

import pytest

from custom_components.git_sync.secret_scan import (
    SecretFinding,
    filter_allowed,
    scan_file,
)


def test_github_token_found():
    f = scan_file("a.yaml", b"x: ghp_" + b"a" * 36)
    assert f[0].kind == "github_token"
    assert f[0].line == 1


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("github_pat_" + "A" * 30, "github_token"),
        ("glpat-" + "a" * 20, "gitlab_token"),
        ("AKIA" + "A" * 16, "aws_key"),
        ("xoxb-1234567890-abc", "slack_token"),
        ("-----BEGIN RSA PRIVATE KEY-----", "private_key"),
        ("-----BEGIN PRIVATE KEY-----", "private_key"),
        ("eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.abcdefghijkl", "jwt"),
    ],
)
def test_token_formats(text, kind):
    f = scan_file("notes.txt", f"a\n{text}\n".encode())
    assert [(x.kind, x.line) for x in f] == [(kind, 2)]


def test_same_token_twice_on_line_reported_once():
    tok = "ghp_" + "a" * 36
    assert len(scan_file("a.txt", f"{tok} {tok}".encode())) == 1


def test_literal_password_found():
    f = scan_file("c.yaml", b"mqtt:\n  password: hunter2\n")
    assert f[0].kind == "literal_secret"
    assert f[0].line == 2


@pytest.mark.parametrize(
    "v", ["!secret mqtt_pw", "\"{{ states('x') }}\"", "", "!input tok", "null"]
)
def test_non_literal_values_pass(v):
    assert scan_file("c.yaml", f"token: {v}\n".encode()) == []


@pytest.mark.parametrize("v", ["~", '""', "''", "!env_var X", "{% if a %}b{% endif %}"])
def test_more_non_literal_values_pass(v):
    assert scan_file("c.yaml", f"secret: {v}\n".encode()) == []


def test_comment_only_value_is_empty():
    assert scan_file("c.yaml", b"password: # set me later\n") == []


def test_trailing_comment_not_part_of_value():
    f = scan_file("c.yaml", b"password: abc # note\n")
    assert f[0].masked == "ab…(3)"


def test_list_item_and_quoted_key():
    assert scan_file("c.yaml", b"- password: x1\n")[0].kind == "literal_secret"
    assert scan_file("c.yaml", b'"password": x1\n')[0].kind == "literal_secret"


def test_key_suffix_match_and_non_match():
    assert scan_file("c.yaml", b"bot_token: abc\n")
    assert scan_file("c.yaml", b"my_api_key: abc\n")
    assert scan_file("c.yaml", b"tokens: abc\n") == []
    assert scan_file("c.yaml", b"name: abc\n") == []


def test_literal_rule_only_for_yaml():
    assert scan_file("c.txt", b"password: hunter2\n") == []
    assert scan_file("c.YML", b"password: hunter2\n")


def test_block_scalar_literal_found():
    f = scan_file("c.yaml", b"api_key: >\n  abcdef\n")
    assert f[0].line == 1
    assert f[0].kind == "literal_secret"


def test_block_scalar_template_passes():
    assert scan_file("c.yaml", b"token: |\n  {{ states('x') }}\n") == []


def test_masked_never_contains_value():
    f = scan_file("c.yaml", b"password: hunter2")
    assert "hunter2" not in f[0].masked
    assert f[0].masked == "hu…(7)"


def test_token_masked_is_short():
    f = scan_file("a.txt", b"ghp_" + b"a" * 36)
    assert f[0].masked == "gh…(40)"


def test_line_hash_is_sha256_of_stripped_line():
    f = scan_file("c.yaml", b"  password: hunter2  \r\n")
    assert f[0].line_hash == hashlib.sha256(b"password: hunter2").hexdigest()


def test_token_and_literal_on_same_line_both_reported():
    kinds = {x.kind for x in scan_file("c.yaml", b"token: ghp_" + b"a" * 36)}
    assert kinds == {"github_token", "literal_secret"}


def test_allowlist_filters_by_line_hash():
    f = scan_file("c.yaml", b"password: hunter2\n")
    allow = {(f[0].path, f[0].line_hash)}
    assert filter_allowed(f, allow) == []
    edited = scan_file("c.yaml", b"password: hunter3\n")
    assert filter_allowed(edited, allow) == edited
    other_path = scan_file("d.yaml", b"password: hunter2\n")
    assert filter_allowed(other_path, allow) == other_path


def test_scan_binary_file_does_not_crash():
    assert scan_file("themes/bg.png", bytes(range(256)) * 10) == []


def test_private_key_header_in_non_yaml():
    assert scan_file("x.txt", b"-----BEGIN OPENSSH PRIVATE KEY-----")


def test_finding_is_frozen():
    f = SecretFinding("a", 1, "jwt", "ey…(3)", "h")
    with pytest.raises(AttributeError):
        f.line = 2  # type: ignore[misc]


def test_next_line_plain_scalar_found():
    f = scan_file("c.yaml", b"password:\n  hunter2\n")
    assert [(x.kind, x.line) for x in f] == [("literal_secret", 1)]


def test_next_line_skips_blank_and_comment():
    assert scan_file("c.yaml", b"password:\n\n  # c\n  hunter2\n")


@pytest.mark.parametrize(
    "text",
    [
        b"password:\n  user: x\n",
        b"password:\n  - a\n",
        b"password:\nother: x\n",
        b"password:\n  !secret pw\n",
        b"password:\n",
    ],
)
def test_next_line_negative_cases(text):
    assert scan_file("c.yaml", text) == []


def test_bom_on_first_line():
    f = scan_file("c.yaml", b"\xef\xbb\xbfpassword: hunter2\n")
    assert f[0].line == 1 and f[0].kind == "literal_secret"


def test_two_distinct_tokens_same_kind_on_line():
    a, b = "ghp_" + "a" * 36, "ghp_" + "b" * 36
    assert len(scan_file("a.txt", f"{a} {b}".encode())) == 2


@pytest.mark.parametrize(
    "unit", [b"eyJ", b"github_pat_", b"glpat-", b"xoxb-", b"-----BEGIN A ", b"AKIA"]
)
def test_pathological_lines_are_fast(unit):
    import time

    start = time.monotonic()
    scan_file("a.txt", unit * 200_000)
    assert time.monotonic() - start < 1


def test_jwt_still_found_after_bounding():
    tok = "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.abcdefghijkl"
    assert scan_file("a.txt", f"Bearer {tok}".encode())[0].kind == "jwt"
