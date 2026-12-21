"""The doctor names a double Loom registration and a checkout
whose code index no credential on the machine can read.

The case pinned: Claude Code carries the plugin's mount AND a user-scope entry
for the same server (every Loom tool listed twice per session), and neither the plugin's
self-signup token nor the user-scope bearer can read the restricted code
namespace, so every loom_code_* call is refused on both connections.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import server.cli.doctor_client as dc
from tests.unit.git_repo import git


def _grades(checks: list[tuple[str, str, str]]) -> dict[str, str]:
    return {n: g for n, g, _ in checks}


def _detail(checks: list[tuple[str, str, str]], name: str) -> str:
    return next(d for n, _, d in checks if n == name)


def _plugin_and_entry(home: Path, url: str = "https://loom.test/mcp") -> None:
    (home / ".claude" / "plugins" / "data" / "loom").mkdir(parents=True)
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"loom-team": {"type": "http", "url": url}}})
    )


def test_plugin_plus_user_scope_entry_warns_registered_twice(tmp_path: Path) -> None:
    _plugin_and_entry(tmp_path)
    checks = dc.claude_code_checks(tmp_path, "https://loom.test")
    assert _grades(checks)["client:claude-code:mcp-duplicate"] == "WARN"
    d = _detail(checks, "client:claude-code:mcp-duplicate")
    assert "registered twice" in d and "`claude mcp remove loom-team -s user`" in d
    assert "toolset=core: a second roster" in d


def test_the_warning_names_the_entry_toolset(tmp_path: Path) -> None:
    _plugin_and_entry(tmp_path, "https://loom.test/mcp?toolset=all")
    d = _detail(
        dc.claude_code_checks(tmp_path, "https://loom.test"), "client:claude-code:mcp-duplicate"
    )
    assert "toolset=all: a second roster" in d


def test_entry_without_plugin_or_plugin_without_entry_is_not_a_duplicate(tmp_path: Path) -> None:
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude.json").write_text(
        json.dumps({"mcpServers": {"loom": {"type": "http", "url": "https://loom.test/mcp"}}})
    )
    assert "client:claude-code:mcp-duplicate" not in _grades(
        dc.claude_code_checks(tmp_path, "https://loom.test")
    )
    other = tmp_path / "other"
    (other / ".claude" / "plugins" / "data" / "loom").mkdir(parents=True)
    assert "client:claude-code:mcp-duplicate" not in _grades(
        dc.claude_code_checks(other, "https://loom.test")
    )


def _repos(readable_by: set[str]):
    def post(base: str, op: str, body: dict[str, Any], token: str, timeout: float):
        assert op == "code.repos" and body["repo"] == "ClickHouse/loom"
        rows = (
            [{"namespace": "code-loom", "repo": "ClickHouse/loom"}] if token in readable_by else []
        )
        return 200, {"repos": rows}

    return post


def test_code_access_names_every_blind_credential_and_the_fix() -> None:
    creds = [("plugin/hooks", "sa-tok"), ("user-scope 'loom'", "email-tok")]
    none = dc.code_access_check("ClickHouse/loom", "https://loom.test", creds, _repos(set()))
    assert none[0][:2] == ("client:code-access", "WARN")
    assert "no credential on this machine reads an index" in none[0][2]
    assert "claim-*.txt" in none[0][2] and "loom mint-token --save" in none[0][2]
    assert "request access from the dashboard's Repositories page" in none[0][2]
    one = dc.code_access_check("ClickHouse/loom", "https://loom.test", creds, _repos({"sa-tok"}))
    assert one[0][1] == "WARN" and "NOT by user-scope 'loom'" in one[0][2]
    both = dc.code_access_check(
        "ClickHouse/loom", "https://loom.test", creds, _repos({"sa-tok", "email-tok"})
    )
    assert both[0][1] == "PASS" and "code-loom" in both[0][2]


def test_code_access_is_silent_outside_a_checkout_or_offline() -> None:
    creds = [("plugin/hooks", "t")]
    assert dc.code_access_check("", "https://loom.test", creds, _repos(set())) == []
    assert dc.code_access_check("ClickHouse/loom", "https://loom.test", creds, None) == []


def _checkout(tmp_path: Path, url: str) -> Path:
    """A checkout with no commit whose origin is `url`; nothing is fetched."""
    work = tmp_path / "work"
    git(tmp_path, "init", "-b", "main", str(work))
    git(work, "remote", "add", "origin", url)
    return work


@pytest.mark.parametrize(
    ("url", "slug"),
    [
        ("https://ci:made-up@git.example/api.git", "git.example/api"),
        ("https://made-up@git.example/api.git", "git.example/api"),
        ("https://ci@corp.example:made-up@git.example/api.git", "git.example/api"),
        ("helper::https://ci:made-up@git.example/api", "git.example/api"),
        ("HTTPS://ci:made-up@Git.Example/Api.git", "git.example/api"),
        ("ssh://git@git.example/api.git", "git.example/api"),
    ],
)
def test_an_origin_with_user_info_before_a_path_of_one_part_is_named_by_its_host_and_name(
    tmp_path: Path, url: str, slug: str
) -> None:
    """Fails when the slug read from the checkout's origin, the `repo` sent to
    `code.repos` or the line of `client:code-access` holds a part of the URL's user info,
    or when an origin whose path has one part is not named by its host and its name, as
    the server lists it."""
    read = dc._checkout_slug(_checkout(tmp_path, url))
    assert read == slug
    sent: list[dict[str, Any]] = []

    def post(base: str, op: str, body: dict[str, Any], token: str, timeout: float):
        sent.append(body)
        return 200, {"repos": []}

    checks = dc.code_access_check(read, "https://loom.test", [("plugin/hooks", "tok")], post)
    assert sent == [{"org": "", "repo": slug}]
    assert checks[0][:2] == ("client:code-access", "WARN") and checks[0][2].startswith(f"{slug}:")
    shown = json.dumps([read, sent, checks])
    assert [mark for mark in ("ci:", "ci@", "made-up", "git@") if mark in shown] == []


def test_an_origin_with_a_path_of_two_parts_or_no_scheme_keeps_its_slug(tmp_path: Path) -> None:
    """Fails when the slug of an origin with an owner and a name changes with what its URL
    holds before the host, when the slug of `user@host:path` with a path of one part
    holds its login, when an owner of digits alone after the `:` of `user@host:path` is
    read as a port, when the slug of a path of more than two parts is not its last two,
    or when a checkout with no origin reads one."""
    work = _checkout(tmp_path, "https://git.example/acme/api.git")
    for url, slug in (
        ("https://git.example/acme/api.git", "acme/api"),
        ("https://ci:made-up@git.example/acme/api.git", "acme/api"),
        ("https://ci@corp.example:made-up@git.example/acme/api.git", "acme/api"),
        ("ssh://git@git.example:2222/acme/api.git", "acme/api"),
        ("helper::https://ci:made-up@git.example/acme/api", "acme/api"),
        ("git@git.example:acme/api.git", "acme/api"),
        ("ci@git.example:api.git", "git.example/api"),
        ("git@git.example:1234/api.git", "1234/api"),
        ("ci:made-up@git.example/acme/api", "acme/api"),
        ("ci@corp.example@git.example:acme/api.git", "acme/api"),
        ("https://ci:made-up@git.example/acme/platform/api.git", "platform/api"),
    ):
        git(work, "remote", "set-url", "origin", url)
        assert dc._checkout_slug(work) == slug, url
    git(work, "remote", "remove", "origin")
    assert dc._checkout_slug(work) == ""


@pytest.mark.parametrize(
    "url",
    [
        "https://git.example/acme/api.git?name=made-up",
        "https://git.example/acme/api#made-up",
        "ci:made/up@git.example/acme/api",
        "ci:made/up/more@git.example/acme/api",
        "https://made/up@git.example/acme/api.git",
        "https://git.example/acme/api@v2.git",
        "/srv/git/team@corp/api.git",
        "/srv/git/acme/api.git",
        "C:\\Users\\ci\\acme\\api",
        "https://git.example",
    ],
)
def test_an_origin_that_names_no_repository_is_not_sent_or_printed(
    tmp_path: Path, url: str
) -> None:
    """Fails when the doctor, in a checkout whose origin has no repository identity (a
    path on the machine, or an `@`, a `?`, a `#` or a `\\` in a part of its reduction)
    or names a host alone, reads a slug from it, asks `code.repos` with a credential of
    the machine, or prints a `client:code-access` line other than the fixed one, which
    holds no part of the origin."""
    read = dc._checkout_slug(_checkout(tmp_path, url))
    assert read is None
    sent: list[dict[str, Any]] = []

    def post(base: str, op: str, body: dict[str, Any], token: str, timeout: float):
        sent.append(body)
        return 200, {"repos": []}

    checks = dc.code_access_check(read, "https://loom.test", [("plugin/hooks", "tok")], post)
    assert sent == []
    assert checks == [
        (
            "client:code-access",
            "WARN",
            "the origin of this checkout names no repository, so the code index was not "
            "checked for it",
        )
    ]
