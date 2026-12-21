"""`loom catch-up` (the Python SDK's command): how it reads SCOPE, what it sends from a
checkout and from outside one, when it remembers the position, how it prints the
answer, and when it exits 2.

The server is an `httpx.MockTransport` that answers `ops.capabilities` and records each
`code.catch_up` body."""

from __future__ import annotations

import base64
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import _checkout, cli, cli_catch_up, cli_person
from loom.cli_person import AGENT_MARKERS, TEXT

from server.cli.login import SDK_COMMANDS
from tests.unit.git_repo import git
from tests.unit.test_checkout import NOT_SENT, SENT, reads_alike
from tests.unit.test_cli_curator import _wired

RUN = {
    "run_id": "run-1",
    "namespace": "team-a",
    "pr_number": 812,
    "client": "claude-code",
    "started_by": "human:bob",
    "started_at": "2026-12-02T10:00:00.000Z",
    "outcome": "completed",
    "link_source": "trailer",
    "goal": "Fix the rounding of totals",
}
LISTED = {
    "since_resolved": "receipt",
    "since_at": "2026-12-01T08:00:00Z",
    "until_at": "2026-12-15T09:00:00Z",
    "coverage": {"pr_history": "on", "indexed": True, "pr_history_from": "", "receipts": "on"},
    "groups": [
        {
            "module": "src/billing/",
            "prs": [
                {
                    "pr_number": 812,
                    "title": "Fix rounding",
                    "author": "alice",
                    "merged_at": "2026-12-03T10:00:00Z",
                    "url": "https://github.com/acme/api/pull/812",
                    "headline": "2 functions changed in 1 file",
                    "brief_stored": True,
                    "callers_changed": [],
                    "runs": [RUN],
                    "decisions": [
                        {
                            "memory_key": "c1",
                            "namespace": "code-acme",
                            "kind": "constraint",
                            "line": "Money is Decimal",
                        }
                    ],
                    "checks": {"passed": 1, "failed": 1, "names": ["pytest", "lint"]},
                }
            ],
        },
        {
            "module": "src/db/",
            "prs": [
                {
                    "pr_number": 820,
                    "title": "Index invoices",
                    "author": "carol",
                    "merged_at": "2026-12-04T10:00:00Z",
                    "runs": [],
                    "decisions": [],
                    "checks": {"passed": 0, "failed": 0, "names": []},
                }
            ],
        },
    ],
    "truncated": False,
    "next_since": "",
    "remembered": False,
    "remember_cause": "not_requested",
    "causes": [],
    "repo": "acme/api",
    "namespace": "code-acme",
}
EMPTY = {**LISTED, "groups": [], "since_resolved": "default"}
# An origin whose path has three parts, with user info no request may carry.
NESTED_ORIGIN = "https://ci:made-up@git.example/acme/1234/api.git"


class _Server:
    """Serves `ops` and answers each `code.catch_up` with `reply` (a body, a
    `(status, body)` pair, or a function of the request body giving either), keeping the
    bodies."""

    def __init__(self, reply: Any, ops: tuple[str, ...] = ("code.catch_up",)) -> None:
        self.reply, self.ops = reply, ops
        self.sent: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/ops.capabilities":
            return httpx.Response(200, json={"ops": [{"name": op} for op in self.ops]})
        assert request.url.path == "/v1/code.catch_up"
        body = json.loads(request.content)
        self.sent.append(body)
        reply = self.reply(body) if callable(self.reply) else self.reply
        status, answer = reply if isinstance(reply, tuple) else (200, reply)
        return httpx.Response(status, json=answer)


@pytest.fixture(autouse=True)
def today(monkeypatch: pytest.MonkeyPatch) -> None:
    """The answers' days fall in this year, whichever year runs the tests: a day prints
    without its year."""
    monkeypatch.setattr(cli_person, "_today", lambda: date(2026, 12, 15))


@pytest.fixture(autouse=True)
def piped(monkeypatch: pytest.MonkeyPatch) -> None:
    """No agent's shell around the command, whatever runs the tests. Its output is
    captured (`capsys`), so no terminal; a test that wants one says so (`_at_terminal`)."""
    for name in (*AGENT_MARKERS, "LOOM_CLIENT_ID", "LOOM_WORKLOAD_TOKEN"):
        monkeypatch.delenv(name, raising=False)


def _at_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """The captured standard output answers as a terminal."""
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)


@pytest.fixture
def outside(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A working directory that is no checkout."""
    work = tmp_path / "plain"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    return work


@pytest.fixture
def checkout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A checkout of acme/api with the current directory its `src`: its root."""
    work = tmp_path / "work"
    git(tmp_path, "init", "-b", "main", str(work))
    (work / "src" / "billing").mkdir(parents=True)
    (work / "src" / "a.py").write_text("one\n")
    git(work, "add", ".")
    git(work, "commit", "-m", "first")
    git(work, "remote", "add", "origin", "https://user:tok@github.com/Acme/Api.git")
    monkeypatch.chdir(work / "src")
    return work


def _catch_up(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(["catch-up", *argv])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_the_command_is_registered() -> None:
    assert "catch-up" in cli.COMMANDS and "catch-up" in SDK_COMMANDS


def test_outside_a_checkout_the_repository_must_be_named(
    monkeypatch, tmp_path, outside, capsys
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server(LISTED))
    code, _, err = _catch_up(capsys, "src/")
    assert code == 2 and "pass --repo" in err and not server.sent


@pytest.mark.parametrize(
    "repo",
    [
        "https://ci:made-up@git.example/acme",
        "https://git.example/acme/api.git?name=made-up",
        "https://git.example/acme/api#made-up",
        "https://git.example/acme/api@v2",
    ],
)
def test_a_repo_url_that_names_no_repository_is_refused_unsent(
    monkeypatch, tmp_path, outside, capsys, repo: str
) -> None:
    """Fails when a URL that is none of the forms the refusal offers is sent: one of a
    host and a name alone, or of a host, an owner and a name with a `?`, a `#` or an
    `@` after the host; or when the refusal holds a part of it."""
    server = _wired(monkeypatch, tmp_path, _Server(LISTED))
    code, out, err = _catch_up(capsys, "src/", "--repo", repo)
    assert (code, out) == (2, "") and not server.sent
    assert err == (
        "loom catch-up: --repo names no repository: pass repo:<id>, a code namespace, an "
        "owner/name or host/owner/name with no @, ? or #, or a URL of a host, an owner and "
        "a name with no @, ? or # after the host\n"
    )


@pytest.mark.parametrize(
    ("named", "sent_as"),
    [
        ("repo:884bf4d01f", "repo:884bf4d01f"),
        ("code-team", "code-team"),
        ("acme/api", "acme/api"),
        ("git.example/acme/api", "git.example/acme/api"),
        ("https://git.example/acme/api.git", "git.example/acme/api"),
    ],
)
def test_each_form_the_refusal_of_a_repo_offers_is_taken(
    monkeypatch, tmp_path, outside, capsys, named: str, sent_as: str
) -> None:
    """Fails when `--repo` with a form the refusal offers is refused, when a name is
    sent as another text than the one given, or when a URL that names a host, an owner
    and a name is sent otherwise than as that `host/owner/name`."""
    server = _wired(monkeypatch, tmp_path, _Server(LISTED))
    code, _, err = _catch_up(capsys, "src/", "--repo", named)
    assert (code, err) == (0, "")
    assert [sent["repo"] for sent in server.sent] == [sent_as]


def test_a_repo_url_whose_user_name_holds_an_at_sign_is_sent_as_its_host_owner_and_name(
    monkeypatch, tmp_path, outside, capsys
) -> None:
    """Fails when the `repo` sent for a URL holds a part of its user info."""
    server = _wired(monkeypatch, tmp_path, _Server(LISTED))
    url = "https://sam@corp.example:s3cret@github.com/Acme/Other.git"
    code, _, err = _catch_up(capsys, "src/", "--repo", url)
    assert (code, err) == (0, "")
    assert [sent["repo"] for sent in server.sent] == ["github.com/acme/other"]


@pytest.mark.parametrize(("typed", "sent"), SENT)
def test_a_repo_goes_as_a_text_both_builds_read_as_the_typed_repository(
    monkeypatch, tmp_path, outside, capsys, typed: str, sent: str | None
) -> None:
    """Fails when `--repo` sends the host and path of a value written `host:path` whose
    path holds a `:`, a text the two builds that serve during an upgrade read as two
    repositories, so a position kept with `--remember` is kept under the repository
    each reads in the value: such a value goes as read, and one that holds an `@` ends
    the command with the line that holds none of it."""
    kept = {**LISTED, "remembered": True, "remember_cause": ""}
    server = _wired(monkeypatch, tmp_path, _Server(kept))
    code, out, err = _catch_up(capsys, "src/", "--repo", typed, "--remember")
    if sent is None:
        assert (code, out, err) == (2, "", f"loom catch-up: {NOT_SENT}\n") and not server.sent
        return
    assert (code, err) == (0, "")
    assert [(body["repo"], body["remember"]) for body in server.sent] == [(sent, True)]
    assert reads_alike(typed, sent)


@pytest.mark.parametrize(("origin", "sent"), SENT)
def test_the_checkout_goes_as_a_text_both_builds_read_as_its_origin(
    monkeypatch, tmp_path, checkout, capsys, origin: str, sent: str | None
) -> None:
    """Fails when the command names the checkout it reads, with no `--repo` or with one
    that names it, by the host and path of an origin written `host:path` whose path
    holds a `:`: the origin goes as read, and one that holds an `@` ends the command
    with the line that offers `repo:<id>` and a code namespace and holds none of it."""
    git(checkout, "remote", "set-url", "origin", origin)
    server = _wired(monkeypatch, tmp_path, _Server(LISTED))
    # A `--repo` that reads as the checkout: the origin's host and path with the `.git`
    # the reduction cuts, so a name that ends in `.git` keeps it.
    named = _checkout.host_and_path(origin) + ".git"
    for argv in (["a.py"], ["a.py", "--repo", named]):
        code, out, err = _catch_up(capsys, *argv)
        if sent is None:
            assert (code, out, err) == (2, "", f"loom catch-up: {_checkout.ORIGIN_NOT_SENT}\n")
            continue
        assert (code, err) == (0, "")
        assert server.sent[-1] == {"path": "src/a.py", "limit": 100, "repo": sent}
        assert reads_alike(origin, sent)
    assert len(server.sent) == (0 if sent is None else 2)


def test_a_server_without_the_op_exits_2(monkeypatch, tmp_path, outside, capsys) -> None:
    server = _wired(monkeypatch, tmp_path, _Server(LISTED, ops=()))
    code, _, err = _catch_up(capsys, "src/", "--repo", "acme/api")
    assert code == 2 and err == "loom catch-up: the server does not serve code.catch_up\n"
    assert not server.sent


def test_a_signed_in_token_asks_no_default_namespace(
    monkeypatch, tmp_path, outside, capsys
) -> None:
    """Fails when catch-up asks the server for the token's default namespace (the fake
    serves no such route) or prints one: the read names the namespace it asks."""
    server = _wired(monkeypatch, tmp_path, _Server(LISTED))
    claims = {"sub": "ada@example.test", "org": "acme", "namespaces": ["*"]}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    monkeypatch.setenv("LOOM_API_KEY", f"e30.{payload}.sig")
    code, _, err = _catch_up(capsys, "src/", "--repo", "acme/api")
    assert (code, err) == (0, "")
    assert "namespace" not in server.sent[0]


def test_a_star_token_reads_the_code_planes_org(monkeypatch, tmp_path, outside, capsys) -> None:
    """Fails when a `*` token's catch-up asks the default route (the fake serves none) or
    names org `*`: `code.catch_up` acts in the code plane's org, which the server takes
    when the call names none."""
    server = _wired(monkeypatch, tmp_path, _Server(LISTED))
    claims = {"sub": "ada@example.test", "org": "*", "namespaces": ["*"]}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    monkeypatch.setenv("LOOM_API_KEY", f"e30.{payload}.sig")
    code, _, err = _catch_up(capsys, "src/", "--repo", "acme/api")
    assert (code, err) == (0, "")
    assert server.sent[0].get("org", "") == ""


def test_a_refusal_exits_2(monkeypatch, tmp_path, outside, capsys) -> None:
    refusal = {"detail": {"code": "VALIDATION_FAILED", "message": "code.catch_up: pass a date"}}
    _wired(monkeypatch, tmp_path, _Server((422, refusal)))
    code, out, err = _catch_up(capsys, "src/", "--repo", "acme/api", "--since", "abc1234")
    assert (code, out) == (2, "")
    assert err == "loom catch-up: code.catch_up: pass a date (VALIDATION_FAILED)\n"


@pytest.mark.parametrize(
    ("argv", "scope"),
    [
        (["src/"], {"prefix": "src/"}),
        (["/"], {"prefix": "/"}),
        (["src/a.py"], {"path": "src/a.py"}),
        (["Invoice.total"], {"symbol": "Invoice.total"}),
        (["src", "--kind", "prefix"], {"prefix": "src"}),
        (["lib/x.py", "--kind", "symbol"], {"symbol": "lib/x.py"}),
    ],
)
def test_outside_a_checkout_scope_is_sent_as_given_in_the_kind_guessed(
    monkeypatch, tmp_path, outside, capsys, argv: list[str], scope: dict[str, str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server(LISTED))
    code, _, _ = _catch_up(capsys, *argv, "--repo", "acme/api")
    assert code == 0
    assert server.sent == [{**scope, "limit": 100, "repo": "acme/api"}]


def test_every_bound_is_sent_as_named(monkeypatch, tmp_path, outside, capsys) -> None:
    server = _wired(monkeypatch, tmp_path, _Server(LISTED))
    argv = ["src/", "--namespace", "code-acme-26-3", "--since", "2026-11-01"]
    code, _, _ = _catch_up(capsys, *argv, "--until", "2026-11-30", "--limit", "20")
    assert code == 0
    assert server.sent == [
        {
            "prefix": "src/",
            "limit": 20,
            "until": "2026-11-30",
            "namespace": "code-acme-26-3",
            "since": "2026-11-01",
        }
    ]


def test_in_a_checkout_a_path_is_read_from_the_current_directory(
    monkeypatch, tmp_path, checkout, capsys
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server(LISTED))
    for argv, scope in (
        (["a.py"], {"path": "src/a.py"}),
        (["billing"], {"prefix": "src/billing/"}),
        (["."], {"prefix": "src/"}),
        ([".."], {"prefix": "/"}),
        (["/"], {"prefix": "/"}),
        (["Invoice.total"], {"symbol": "Invoice.total"}),
    ):
        code, _, err = _catch_up(capsys, *argv)
        assert (code, err) == (0, "")
        assert server.sent[-1] == {**scope, "limit": 100, "repo": "github.com/acme/api"}
    assert "tok" not in json.dumps(server.sent)


def test_a_checkout_of_a_nested_repository_is_sent_by_every_part_of_its_path(
    monkeypatch, tmp_path, checkout, capsys
) -> None:
    """Fails when the repository sent for a checkout whose origin's path has more than
    two parts leaves a part out, so the server matches its name by other parts than it
    does for a `--repo` of the same URL; or when `--repo` given as the last two parts,
    the checkout's `owner/name`, is not read as the checkout."""
    git(checkout, "remote", "set-url", "origin", NESTED_ORIGIN)
    server = _wired(monkeypatch, tmp_path, _Server(LISTED))
    for argv in (["a.py"], ["a.py", "--repo", "1234/api"]):
        code, _, err = _catch_up(capsys, *argv)
        assert (code, err) == (0, "")
        assert server.sent[-1] == {
            "path": "src/a.py",
            "limit": 100,
            "repo": "git.example/acme/1234/api",
        }
    assert "made-up" not in json.dumps(server.sent)


@pytest.mark.parametrize(
    ("named", "path", "sent"),
    [
        # A repository beside the origin's under the same first two parts of the path.
        ("https://ci:made-up@git.example/acme/1234/team.git", "a.py", "git.example/acme/1234/team"),
        # Parts after the origin's, and the origin's first three parts alone.
        (
            "https://git.example/acme/1234/api/tree/main",
            "a.py",
            "git.example/acme/1234/api/tree/main",
        ),
        ("https://git.example/acme/1234", "a.py", "git.example/acme/1234"),
        # The origin's URL is the checkout.
        (NESTED_ORIGIN, "src/a.py", "git.example/acme/1234/api"),
    ],
)
def test_a_repo_reads_a_nested_checkout_by_the_origins_host_and_every_part_of_its_path(
    monkeypatch, tmp_path, checkout, capsys, named: str, path: str, sent: str
) -> None:
    """Fails when a `--repo` that names a host is read as the checkout though its host
    and path are not the origin's, part for part and in the same number: such a value
    is sent as its own host and path with the scope as typed. The origin's URL is the
    checkout."""
    git(checkout, "remote", "set-url", "origin", NESTED_ORIGIN)
    server = _wired(monkeypatch, tmp_path, _Server(LISTED))
    code, _, err = _catch_up(capsys, "a.py", "--repo", named)
    assert (code, err) == (0, "")
    assert server.sent == [{"path": path, "limit": 100, "repo": sent}]


@pytest.mark.parametrize("repo", ["git@corp:api.git", "https://corp/api", "acme@corp/api"])
def test_a_repo_that_names_no_repository_is_refused_unsent_inside_a_checkout(
    monkeypatch, tmp_path, checkout, capsys, repo: str
) -> None:
    """Fails when a `--repo` the command refuses outside a checkout is read as the
    checkout whose origin's owner and name are its two parts: the command ends with the
    refusal, which holds no part of the value, and sends nothing."""
    git(checkout, "remote", "set-url", "origin", "https://git.example/corp/api.git")
    server = _wired(monkeypatch, tmp_path, _Server(LISTED))
    code, out, err = _catch_up(capsys, "a.py", "--repo", repo)
    assert (code, out) == (2, "") and not server.sent
    assert err == (
        "loom catch-up: --repo names no repository: pass repo:<id>, a code namespace, an "
        "owner/name or host/owner/name with no @, ? or #, or a URL of a host, an owner and "
        "a name with no @, ? or # after the host\n"
    )


def test_a_path_outside_the_checkout_exits_2(monkeypatch, tmp_path, checkout, capsys) -> None:
    server = _wired(monkeypatch, tmp_path, _Server(LISTED))
    code, out, err = _catch_up(capsys, "../../elsewhere.py")
    assert (code, out) == (2, "") and err.startswith("loom catch-up: ") and not server.sent


# ------------------------------------------------------------------- remembering


def test_at_a_persons_terminal_the_position_is_remembered(
    monkeypatch, tmp_path, outside, capsys
) -> None:
    _at_terminal(monkeypatch)
    answer = {**LISTED, "remembered": True, "remember_cause": ""}
    server = _wired(monkeypatch, tmp_path, _Server(answer))
    code, out, _ = _catch_up(capsys, "src/", "--repo", "acme/api")
    assert code == 0 and server.sent[-1]["remember"] is True
    assert out.splitlines()[-1] == "Marked as caught up to PR #820."
    _catch_up(capsys, "src/", "--repo", "acme/api", "--no-remember")
    assert "remember" not in server.sent[-1]


@pytest.mark.parametrize(
    "env",
    [
        {"CLAUDECODE": "1"},
        {"LOOM_RUN_ID": "run-1"},
        {"CODEX_SANDBOX": "seatbelt"},
        {"LOOM_CLIENT_ID": "bot", "LOOM_WORKLOAD_TOKEN": "t"},
    ],
)
def test_in_an_agents_shell_nothing_is_remembered(
    monkeypatch, tmp_path, outside, capsys, env: dict[str, str]
) -> None:
    _at_terminal(monkeypatch)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    server = _wired(monkeypatch, tmp_path, _Server(LISTED))
    code, _, err = _catch_up(capsys, "src/", "--repo", "acme/api")
    assert (code, err) == (0, "") and "remember" not in server.sent[-1]
    _catch_up(capsys, "src/", "--repo", "acme/api", "--remember")
    assert server.sent[-1]["remember"] is True


def test_piped_output_remembers_nothing_unless_asked(
    monkeypatch, tmp_path, outside, capsys
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server(LISTED))
    _catch_up(capsys, "src/", "--repo", "acme/api")
    assert "remember" not in server.sent[-1]
    _catch_up(capsys, "src/", "--repo", "acme/api", "--remember")
    assert server.sent[-1]["remember"] is True


@pytest.mark.parametrize("cause", sorted(cli_catch_up.NOT_REMEMBERED))
def test_a_position_not_kept_is_said_on_standard_error(
    monkeypatch, tmp_path, outside, capsys, cause: str
) -> None:
    answer = {**LISTED, "remembered": False, "remember_cause": cause}
    _wired(monkeypatch, tmp_path, _Server(answer))
    code, out, err = _catch_up(capsys, "src/", "--repo", "acme/api", "--remember")
    assert code == 0 and err == cli_catch_up.NOT_REMEMBERED[cause] + "\n"
    assert "Marked as caught up" not in out
    # a run that did not ask says nothing of it
    _catch_up(capsys, "src/", "--repo", "acme/api")
    assert capsys.readouterr().err == ""


# ------------------------------------------------------------------- the lines


def test_the_list_prints_each_module_and_its_prs_with_their_runs(
    monkeypatch, tmp_path, outside, capsys
) -> None:
    _wired(monkeypatch, tmp_path, _Server(LISTED))
    code, out, err = _catch_up(capsys, "src/", "--repo", "acme/api")
    assert (code, err) == (0, "")
    lines = out.splitlines()
    assert lines[0] == "Since Dec 1 (your last catch-up), folder src/"
    assert lines[1] == "src/billing/"
    assert lines[2] == "  #812 Fix rounding (alice, merged Dec 3)"
    assert lines[3:5] == [
        "    https://github.com/acme/api/pull/812",
        "    2 functions changed in 1 file",
    ]
    assert lines[5].startswith("    run run-1 by human:bob (claude-code), started ")
    assert lines[6:9] == [
        "      goal: Fix the rounding of totals",
        "    constraint: Money is Decimal",
        "    checks: 1 passed, 1 failed (pytest, lint)",
    ]
    assert lines[9:] == [
        "src/db/",
        "  #820 Index invoices (carol, merged Dec 4)",
        f"    {TEXT['no_readable_run']}",
    ]


@pytest.mark.parametrize(
    ("answer", "argv", "first"),
    [
        ({"since_resolved": "date"}, [], "Since Dec 1, folder src/"),
        (
            {"since_resolved": "commit"},
            ["--since", "abcdef0123"],
            "Since commit abcdef0 (Dec 1), folder src/",
        ),
        (
            {"since_resolved": "default"},
            [],
            "Since Dec 1, the last 30 days (no catch-up of yours is still saved here), folder src/",
        ),
        (
            {
                "since_resolved": "default",
                "coverage": {**LISTED["coverage"], "receipts": "off"},
            },
            [],
            "Since Dec 1, the last 30 days (catch-up positions are not saved on this "
            "deployment), folder src/",
        ),
    ],
)
def test_the_first_line_says_where_the_list_starts(
    monkeypatch, tmp_path, outside, capsys, answer: dict[str, Any], argv: list[str], first: str
) -> None:
    _wired(monkeypatch, tmp_path, _Server({**LISTED, **answer}))
    code, out, _ = _catch_up(capsys, "src/", "--repo", "acme/api", *argv)
    assert code == 0 and out.splitlines()[0] == first


def test_a_long_list_says_how_to_read_the_rest(monkeypatch, tmp_path, outside, capsys) -> None:
    token = "2026-12-04T10:00:00Z#820"
    _wired(monkeypatch, tmp_path, _Server({**LISTED, "truncated": True, "next_since": token}))
    code, out, _ = _catch_up(capsys, "src/", "--repo", "acme/api", "--limit", "2")
    assert code == 0
    assert out.splitlines()[-1] == (
        f"Showing the oldest 2 PRs: run again with --since {token} for the rest"
    )


def test_an_empty_list_says_since_when_and_how_a_guessed_file_reads_as_a_folder(
    monkeypatch, tmp_path, outside, capsys
) -> None:
    _wired(monkeypatch, tmp_path, _Server(EMPTY))
    code, out, _ = _catch_up(capsys, "src/billing", "--repo", "acme/api")
    assert code == 0
    assert out.splitlines()[1:] == [
        "Nothing merged here since Dec 1",
        "Read as the file src/billing; pass --kind prefix for a folder.",
    ]
    code, out, _ = _catch_up(capsys, "src/", "--repo", "acme/api")
    assert out.splitlines()[1:] == ["Nothing merged here since Dec 1"]


@pytest.mark.parametrize(
    ("coverage", "said"),
    [
        ({"indexed": False}, TEXT["repo_not_indexed"]),
        ({"indexed": True, "pr_history": "off"}, TEXT["pr_history_off"]),
    ],
)
def test_a_repository_not_read_prints_one_sentence(
    monkeypatch, tmp_path, outside, capsys, coverage: dict[str, Any], said: str
) -> None:
    _wired(monkeypatch, tmp_path, _Server({**EMPTY, "coverage": coverage}))
    code, out, _ = _catch_up(capsys, "src/", "--repo", "acme/api")
    assert (code, out) == (0, said + "\n")


def test_unread_runs_never_say_no_readable_run_is_linked(
    monkeypatch, tmp_path, outside, capsys
) -> None:
    _wired(monkeypatch, tmp_path, _Server({**LISTED, "causes": ["runs_unread"]}))
    code, out, err = _catch_up(capsys, "src/", "--repo", "acme/api")
    assert code == 0 and err == "degraded: runs_unread\n"
    assert TEXT["no_readable_run"] not in out
    assert out.splitlines()[-2:] == ["src/db/", "  #820 Index invoices (carol, merged Dec 4)"]


def test_runs_the_bounds_leave_out_are_counted_at_their_pr_alone(
    monkeypatch, tmp_path, outside, capsys
) -> None:
    # #812 lists one run of three; #820 has no run linked; the bound in all left #830 none.
    billing, db = LISTED["groups"]
    cut = {**billing["prs"][0], "runs_left_out": 2}
    emptied = {**db["prs"][0], "pr_number": 830, "title": "Shard invoices", "runs_left_out": 1}
    answer = {**LISTED, "groups": [{**billing, "prs": [cut]}, {**db, "prs": [*db["prs"], emptied]}]}
    _wired(monkeypatch, tmp_path, _Server(answer))
    code, out, err = _catch_up(capsys, "src/", "--repo", "acme/api")
    assert (code, err) == (0, "")
    lines = out.splitlines()
    assert lines[5].startswith("    run run-1 by human:bob")
    assert lines[7] == "    2 more linked runs are not listed"
    assert lines[10:] == [
        "src/db/",
        "  #820 Index invoices (carol, merged Dec 4)",
        f"    {TEXT['no_readable_run']}",
        "  #830 Shard invoices (carol, merged Dec 4)",
        "    1 more linked run is not listed",
    ]


def test_a_part_not_read_is_named_on_standard_error(monkeypatch, tmp_path, outside, capsys) -> None:
    _wired(monkeypatch, tmp_path, _Server({**LISTED, "causes": ["briefs_unread"]}))
    code, _, err = _catch_up(capsys, "src/", "--repo", "acme/api")
    assert code == 0 and err == "degraded: briefs_unread\n"


def test_json_prints_the_answer_as_served(monkeypatch, tmp_path, outside, capsys) -> None:
    _wired(monkeypatch, tmp_path, _Server(LISTED))
    code, out, _ = _catch_up(capsys, "src/", "--repo", "acme/api", "--json")
    assert code == 0 and json.loads(out) == LISTED
