"""`loom skill list` and `loom skill show`, run against the registered handlers.

The commands print what `skill.list` and `skill.get` answer. These tests fail when
`--json` prints anything but the op's answer, when `list` stops before the last page or
reads a row it does not print, when `show` prints the text before the notice, leaves out
what the notice says of the namespace token or names the wrong source, when a missing
skill exits 0, or when a character of an answer reaches the terminal as a control
sequence. They also fail when `--scope` or `--path` is not sent as the op's field, when a
list the server cut reads as complete, when `--path` prints more than its one file under
the notice, or when what the server did not apply or could not read is not printed on
standard error.
"""

from __future__ import annotations

import asyncio
import base64
import json
import shlex
import typing
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_output, cli_skill

from server.core.paths import AGENT_GUIDE_DIR, SERVED_SKILLS_DIR
from server.core.read_envelope import fanout_coverage
from server.identity.api.models_skills import SkillGetInput, SkillListInput
from server.identity.app.skills import handle_skill_get, handle_skill_list
from server.identity.domain.skill_format import NAMESPACE_TOKEN, content_sha256
from tests.unit import skill_store
from tests.unit.principals import acting_as, principal

HANDLERS = {
    "skill.list": (SkillListInput, handle_skill_list),
    "skill.get": (SkillGetInput, handle_skill_get),
}
GUIDE = (AGENT_GUIDE_DIR / "SKILL.md").read_text(encoding="utf-8")
GUIDE_REFERENCE = (AGENT_GUIDE_DIR / "reference.md").read_text(encoding="utf-8")


class _Server:
    """A deployment that serves `ops.capabilities` and the registered catalog ops."""

    def __init__(self) -> None:
        self.serves = True
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.capability_reads = 0
        # An answer to give in place of the handler's, by op.
        self.answers: dict[str, dict[str, Any]] = {}
        # An answer of `skill.get` to give by the revision asked, 0 for none named; a
        # revision that holds None answers 503.
        self.revisions: dict[int, dict[str, Any] | None] = {}
        # The catalog `skill.list` pages over in place of the handler's: a page's cursor
        # is the place of its first row.
        self.rows: list[dict[str, Any]] | None = None
        # The cursor whose page answers 503; None for no failure.
        self.fails_at: str | None = None
        # The `degraded` entries a page of `rows` answers, by its cursor; a page whose
        # cursor is absent answers no such key.
        self.page_notes: dict[str, list[str]] = {}
        # What `GET /v1/me/default-namespace` answers.
        self.default: dict[str, Any] = {"org": "acme", "namespace": "personal-ada", "readable": []}

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/me/default-namespace":
            return httpx.Response(200, json=self.default)
        body = json.loads(request.content)
        op = request.url.path.removeprefix("/v1/")
        if op == "ops.capabilities":
            self.capability_reads += 1
            ops = [{"name": n, "required_role": "VIEWER"} for n in HANDLERS] if self.serves else []
            return httpx.Response(
                200, json={"build_commit": "abc1234", "schema_version": "1", "ops": ops}
            )
        self.calls.append((op, body))
        if op in self.answers:
            return httpx.Response(200, json=self.answers[op])
        if op == "skill.get" and body.get("revision", 0) in self.revisions:
            answer = self.revisions[body.get("revision", 0)]
            if answer is None:
                return httpx.Response(503, json={"detail": {"message": "the store is away"}})
            return httpx.Response(200, json=answer)
        if op == "skill.list" and self.rows is not None:
            return self._page(body)
        model, handler = HANDLERS[op]
        return httpx.Response(200, json=(await handler(model(**body))).model_dump())

    def _page(self, body: dict[str, Any]) -> httpx.Response:
        cursor = body.get("cursor", "")
        if cursor == self.fails_at:
            return httpx.Response(503, json={"detail": {"message": "the store is away"}})
        assert self.rows is not None
        start = int(cursor or 0)
        end = start + SkillListInput(**body).limit
        answer: dict[str, Any] = {
            "skills": self.rows[start:end],
            "total": len(self.rows),
            "next_cursor": str(end) if end < len(self.rows) else "",
            "coverage": _unread([]),
            "namespaces_not_listed": ["team-b"],
        }
        if cursor in self.page_notes:
            answer["degraded"] = self.page_notes[cursor]
        return httpx.Response(200, json=answer)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Server:
    wire = _Server()
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", "http://example.invalid")
    monkeypatch.setenv("LOOM_API_KEY", "private-pipeline-bearer")
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(wire)
        kwargs.pop("http2", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    return wire


def _answer(op: str, **fields: Any) -> dict[str, Any]:
    model, handler = HANDLERS[op]
    return asyncio.run(handler(model(org="dev", namespace="team", **fields))).model_dump()


def _catalog(count: int) -> list[dict[str, Any]]:
    """`count` skills of one namespace, named by their place."""
    return [
        {"namespace": "team", "name": f"skill-{at:04}", "kind": "team", "description": "d"}
        for at in range(count)
    ]


def _listed(out: str) -> list[str]:
    """The names of the rows a text listing printed, in order."""
    return [line.split()[1] for line in out.splitlines() if line.startswith("team ")]


def _pages(server: _Server) -> list[tuple[str, int]]:
    """The cursor and the page size of each `skill.list` request, in order."""
    return [(sent.get("cursor", ""), sent["limit"]) for _, sent in server.calls]


# ---------------------------------------------------------------- list


def test_list_json_prints_the_ops_answer(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["skill", "list", "--namespace", "team", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == _answer("skill.list")
    ((op, sent),) = server.calls
    assert (op, sent["org"], sent["namespace"]) == ("skill.list", "dev", "team")
    # The op's largest page, and no cursor with the first read.
    assert sent["limit"] == 200
    # A flag that is not given is not sent, so the op's defaults decide.
    assert not {"kind", "query", "cursor", "count_only"} & set(sent)


def test_list_sends_the_kind_and_the_query(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["skill", "list", "--kind", "builtin", "--query", "GREP", "--json"]
    assert cli.main(argv) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == _answer("skill.list", kind="builtin", query="GREP")
    assert [s["name"] for s in printed["skills"]] == ["loom-code"]
    ((_, sent),) = server.calls
    assert (sent["kind"], sent["query"], sent["namespace"]) == ("builtin", "GREP", "local")


def test_list_prints_one_line_a_skill_and_the_total(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["skill", "list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split()[:2] for line in lines[:3]] == [
        ["builtin", "loom"],
        ["builtin", "loom-code"],
        ["builtin", "loom-memory"],
    ]
    assert "Use before you grep" in lines[1] and lines[3:] == ["3 skills"]
    # No namespace holds a skill: an empty list is an answer, not a failure.
    assert cli.main(["skill", "list", "--kind", "team"]) == 0
    assert capsys.readouterr().out == "0 skills\n"


def test_list_names_a_namespaces_skill_as_show_takes_it_and_says_when_rows_remain() -> None:
    answer = {
        "skills": [
            {"namespace": "team", "name": "deploy-notes", "kind": "team", "description": "d"},
            {"namespace": "", "name": "loom", "kind": "builtin", "description": "g"},
        ],
        "total": 5,
        "next_cursor": "c",
    }
    lines = cli_skill.render_list(answer).splitlines()
    assert lines[0].split() == ["team", "team/deploy-notes", "d"]
    assert lines[1].split() == ["builtin", "loom", "g"]
    assert lines[2] == "2 of 5 skills; 3 more (raise --limit)"
    # A skill deleted between two pages leaves a total that is not above the rows read:
    # no count of what remains is printed for it.
    assert cli_skill.render_list({**answer, "total": 2}).splitlines()[2] == (
        "2 skills; more remain (raise --limit)"
    )


def test_list_names_the_namespaces_not_listed_and_how_to_take_one_up() -> None:
    """Fails when the namespaces whose skills no session of the caller is listed are
    not printed, the command that takes one up is missing, or an answer without the
    field prints either."""
    answer = {"skills": [], "total": 0, "namespaces_not_listed": ["team-b", "team-c"]}
    assert cli_skill.render_list(answer).splitlines() == [
        "0 skills",
        "Not listed to your sessions: team-b, team-c",
        "  You can read these namespaces and have not taken them up. To take one up:",
        "  loom namespace take-up <namespace>",
    ]
    for quiet in ({"skills": [], "total": 0}, {"skills": [], "namespaces_not_listed": []}):
        assert cli_skill.render_list(quiet) == "0 skills"


def _unread(names: list[str]) -> dict[str, Any]:
    """The coverage `skill.list` answers when its fan-out left `names` unread."""
    return fanout_coverage("skills", unread=names, hits=0).model_dump(mode="json")


NOT_READ = [
    "Not read: team-d, team-e",
    "  A list reads the namespace addressed and a capped number of your others. "
    "To list one of these:",
    "  loom skill list --namespace <namespace> --scope this",
]
NOT_LISTED = [
    "Not listed to your sessions: team-b, team-c",
    "  You can read these namespaces and have not taken them up. To take one up:",
    "  loom namespace take-up <namespace>",
]


def test_list_scope_is_sent_only_when_given(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if `--scope` is not sent as the op's `namespace_scope` on every page, if a
    listing without the flag sends the field, so the op's default no longer decides, or
    if a word the flag does not take sends a request."""
    server.rows = _catalog(450)
    for word, scope in (("this", "this"), ("all", "all_mine")):
        server.calls.clear()
        assert cli.main(["skill", "list", "--scope", word]) == 0
        # `_page` reads each body as the op's input: a value the op refuses fails there.
        assert [sent["namespace_scope"] for _, sent in server.calls] == [scope] * 3
    server.calls.clear()
    assert cli.main(["skill", "list"]) == 0
    assert len(server.calls) == 3
    assert not [sent for _, sent in server.calls if "namespace_scope" in sent]
    server.calls.clear()
    with pytest.raises(SystemExit) as refused:
        cli.main(["skill", "list", "--scope", "mine"])
    assert refused.value.code == 2 and server.calls == []
    assert "argument --scope: invalid choice: 'mine'" in capsys.readouterr().err


def test_the_scope_values_are_the_ops() -> None:
    """Fails if `--scope` can send a `namespace_scope` the op refuses, or the op takes a
    scope no word of the flag sends."""
    annotation = SkillListInput.model_fields["namespace_scope"].annotation
    assert set(cli_skill.SCOPES.values()) == set(typing.get_args(annotation))


def test_list_names_the_namespaces_not_read_and_how_to_list_one(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if a list the server cut at its cap of namespaces prints as complete, the
    command that lists one of them is missing or does not run, the block stands
    anywhere but under the count line, a long list of names is printed whole or cut
    without the count of the rest, an answer that names none prints the block, or a
    name reaches the terminal as a control sequence."""
    answer = {"skills": [], "total": 0, "coverage": _unread(["team-d", "team-e"])}
    assert cli_skill.render_list(answer).splitlines() == ["0 skills", *NOT_READ]
    both = {**answer, "namespaces_not_listed": ["team-b", "team-c"]}
    assert cli_skill.render_list(both).splitlines() == ["0 skills", *NOT_READ, *NOT_LISTED]
    many = [f"team-{at:04}" for at in range(23)]
    assert cli_skill.SKIPPED_NAMED == 20
    assert cli_skill.render_list({**answer, "coverage": _unread(many)}).splitlines()[1] == (
        f"Not read: {', '.join(many[:20])} and 3 more (--json names them all)"
    )
    # The coverage block keeps one name of a long list and counts the rest.
    thousands = [f"team-{at:04}" for at in range(1520)]
    cut = cli_skill.render_list({**answer, "coverage": _unread(thousands)}).splitlines()[1]
    assert cut == "Not read: team-0000 and 1,519 more"
    unnamed = {"legs": [{"leg": "skills", "reason": "fanout_limit", "namespaces_more": 7}]}
    assert cli_skill.render_list({**answer, "coverage": unnamed}).splitlines()[1] == (
        "Not read: 7 namespaces"
    )
    for quiet in ({"skills": [], "total": 0}, {"skills": [], "coverage": _unread([])}):
        assert cli_skill.render_list(quiet) == "0 skills"
    hostile = cli_skill.render_list({**answer, "coverage": _unread(["team\x1b[2J"])})
    assert "\x1b" not in hostile and "Not read: team\\x1b[2J\n" in hostile
    # Through the command: the block in the text, the answer unchanged with --json.
    server.answers["skill.list"] = answer
    assert cli.main(["skill", "list"]) == 0
    assert capsys.readouterr().out.splitlines() == ["0 skills", *NOT_READ]
    assert cli.main(["skill", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == answer
    # The printed command runs, and reads the namespace it names alone.
    argv = ["skill", "list", "--namespace", "team-d", "--scope", "this"]
    assert shlex.split(NOT_READ[2].replace("<namespace>", "team-d"))[1:] == argv
    server.calls.clear()
    assert cli.main(argv) == 0
    ((_, sent),) = server.calls
    assert (sent["namespace"], sent["namespace_scope"]) == ("team-d", "this")


def test_list_hints_carry_the_session_options(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the command that lists a namespace the list left unread, or the one
    that takes a namespace up, leaves out the `--org` and `--server` the list was run
    with: copied, it would run on the default profile's server and read the org from its
    token. Fails too when either is not a command the parser takes, or when a `--profile`
    given is left out or reaches a shell unquoted."""
    answer = {"skills": [], "total": 0, "coverage": _unread(["team-d"])}
    server.answers["skill.list"] = {**answer, "namespaces_not_listed": ["team-b"]}
    session = ["--org", "acme", "--server", "https://loom.example"]
    assert cli.main(["skill", "list", *session]) == 0
    lines = capsys.readouterr().out.splitlines()
    suffix = " --org acme --server https://loom.example"
    assert lines[3] == NOT_READ[2] + suffix and lines[6] == NOT_LISTED[2] + suffix
    parser = cli.build_parser()
    listed = parser.parse_args(shlex.split(lines[3].replace("<namespace>", "team-d"))[1:])
    assert (listed.cmd, listed.action, listed.namespace, listed.scope) == (
        "skill",
        "list",
        "team-d",
        "this",
    )
    taken = parser.parse_args(shlex.split(lines[6].replace("<namespace>", "team-b"))[1:])
    assert (taken.cmd, taken.action, taken.namespace) == ("namespace", "take-up", "team-b")
    for parsed in (listed, taken):
        assert (parsed.org, parsed.server, parsed.profile) == ("acme", "https://loom.example", None)
    args = parser.parse_args(["skill", "list", "--profile", "my work"])
    assert cli_output.session_tail(cli_output.session_words(args)) == " --profile 'my work'"


def test_list_follows_the_cursor_to_the_end(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if the command stops at the first page, asks a page of another size than
    200, or prints another last line than the number of rows it printed."""
    server.rows = _catalog(450)
    assert cli.main(["skill", "list", "--state", "all"]) == 0
    out = capsys.readouterr().out
    assert _listed(out) == [f"team/{row['name']}" for row in server.rows]
    assert _pages(server) == [("", 200), ("200", 200), ("400", 200)]
    # The page asked is the op's largest: one row more is refused.
    assert SkillListInput(org="dev", namespace="team", limit=cli_skill.LIST_PAGE_ROWS)
    with pytest.raises(ValueError, match="limit"):
        SkillListInput(org="dev", namespace="team", limit=cli_skill.LIST_PAGE_ROWS + 1)
    # Every page carries the filters of the first.
    assert {sent["state"] for _, sent in server.calls} == {"all"}
    # The count, then what the last page says of the caller's sessions.
    assert out.splitlines()[450:452] == ["450 skills", "Not listed to your sessions: team-b"]


def test_list_limit_names_what_remains(server: _Server, capsys: pytest.CaptureFixture[str]) -> None:
    """Fails if `--limit 100` prints more than 100 rows or does not say how many remain."""
    server.rows = _catalog(450)
    assert cli.main(["skill", "list", "--limit", "100"]) == 0
    out = capsys.readouterr().out
    assert _listed(out) == [f"team/{row['name']}" for row in server.rows[:100]]
    assert out.splitlines()[100] == "100 of 450 skills; 350 more (raise --limit)"


@pytest.mark.parametrize(
    ("limit", "pages"),
    [
        ("250", [("", 200), ("200", 50)]),
        ("100", [("", 100)]),
        ("450", [("", 200), ("200", 200), ("400", 50)]),
    ],
)
def test_list_limit_asks_no_more_rows_than_it_prints(
    server: _Server, capsys: pytest.CaptureFixture[str], limit: str, pages: list[tuple[str, int]]
) -> None:
    """Fails if a page asks for rows past the limit, or a request follows the last row."""
    server.rows = _catalog(450)
    assert cli.main(["skill", "list", "--limit", limit]) == 0
    assert _pages(server) == pages
    assert len(_listed(capsys.readouterr().out)) == int(limit)


@pytest.mark.parametrize(
    ("limit", "words"),
    [
        ("0", "--limit takes a whole number from 1"),
        ("-3", "--limit takes a whole number from 1"),
        ("ten", "argument --limit: invalid int value"),
        ("1.5", "argument --limit: invalid int value"),
    ],
)
def test_list_refuses_a_limit_below_one(
    server: _Server, capsys: pytest.CaptureFixture[str], limit: str, words: str
) -> None:
    """Fails if a limit that is not a whole number from 1 sends any request, or is refused
    in other words than the flag's own: a command without the flag refuses it as an
    unrecognized argument."""
    try:
        code: object = cli.main(["skill", "list", "--limit", limit])
    except SystemExit as refused:
        code = refused.code
    printed = capsys.readouterr()
    assert code == 2 and words in printed.err and printed.out == ""
    assert server.calls == [] and server.capability_reads == 0


def test_list_json_keeps_the_ops_shape(server: _Server, capsys: pytest.CaptureFixture[str]) -> None:
    """Fails if the output is not one object in the op's shape, if `skills` lacks a row
    of a later page, or if `next_cursor` is not the cursor after the last row read."""
    server.rows = _catalog(450)
    assert cli.main(["skill", "list", "--limit", "250", "--json"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert set(printed) == set(_answer("skill.list"))
    assert printed["skills"] == server.rows[:250]
    assert (printed["total"], printed["next_cursor"]) == (450, "250")
    assert printed["namespaces_not_listed"] == ["team-b"]
    # Read to the end, the cursor is empty: nothing follows.
    assert cli.main(["skill", "list", "--json"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["skills"] == server.rows and printed["next_cursor"] == ""


def test_list_reads_each_page_once_over_1000_rows(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if a cursor is sent twice, a row is printed twice, or the capabilities are
    read more than once for the listing."""
    server.rows = _catalog(1000)
    assert cli.main(["skill", "list"]) == 0
    out = capsys.readouterr().out
    assert _pages(server) == [(str(at) if at else "", 200) for at in range(0, 1000, 200)]
    names = _listed(out)
    assert len(names) == len(set(names)) == 1000
    assert server.capability_reads == 1 and out.splitlines()[1000] == "1,000 skills"


def test_list_prints_what_it_read_when_a_page_fails(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if the rows read before a failed page are lost, the count line does not say
    the read failed, the exit code is 0, or a first page that fails prints a row."""
    server.rows = _catalog(1000)
    server.fails_at = "400"
    assert cli.main(["skill", "list"]) == 1
    printed = capsys.readouterr()
    assert _listed(printed.out) == [f"team/{row['name']}" for row in server.rows[:400]]
    assert printed.out.splitlines()[400] == "400 of 1,000 skills read before the failure"
    assert printed.err.startswith("loom skill: ") and "the store is away" in printed.err
    # --json prints the pages read, and its cursor is the one that failed.
    assert cli.main(["skill", "list", "--json"]) == 1
    printed = capsys.readouterr()
    partial = json.loads(printed.out)
    assert partial["skills"] == server.rows[:400]
    assert (partial["total"], partial["next_cursor"]) == (1000, "400")
    assert "the store is away" in printed.err
    server.fails_at = ""
    assert cli.main(["skill", "list"]) == 1
    printed = capsys.readouterr()
    assert printed.out == "" and "the store is away" in printed.err


def test_list_prints_the_notes_of_every_page_read(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if what an earlier page could not read is lost because the last page
    answered none, an entry two pages answer is printed twice, `--json` holds only the
    last page's entries or prints them on standard error too, or a listing that failed
    part way prints its error before the notes of the pages it read."""
    server.rows = _catalog(450)
    # The last page, of cursor 400, answers no `degraded`.
    server.page_notes = {"": ["a"], "200": ["a", "b"]}
    assert cli.main(["skill", "list"]) == 0
    printed = capsys.readouterr()
    assert _listed(printed.out) == [f"team/{row['name']}" for row in server.rows]
    assert printed.err == "degraded: a\ndegraded: b\n"
    assert cli.main(["skill", "list", "--json"]) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out)["degraded"] == ["a", "b"] and printed.err == ""
    server.fails_at = "400"
    assert cli.main(["skill", "list"]) == 1
    printed = capsys.readouterr()
    assert printed.out.splitlines()[400] == "400 of 450 skills read before the failure"
    noted = printed.err.splitlines()
    assert noted[:2] == ["degraded: a", "degraded: b"] and noted[2].startswith("loom skill: ")
    assert cli.main(["skill", "list", "--json"]) == 1
    printed = capsys.readouterr()
    assert json.loads(printed.out)["degraded"] == ["a", "b"]
    assert printed.err.startswith("loom skill: ")


def test_check_and_show_print_the_listing_line_the_server_answers() -> None:
    """Fails when `check` or `show` prints a line other than the answer's, counts the
    description characters wrongly, or says nothing of a skill that is not listed."""
    long = "x" * 150
    listed = {
        "ok": True,
        "name": "deploy-notes",
        "description": f"Deploys.\n{long}",
        "listing_line": "- team/deploy-notes: Deploys. " + "x" * 87,
    }
    report = cli_skill.render(listed, [], "abc1234").splitlines()
    assert report[:2] == [
        "listing    - team/deploy-notes: Deploys. " + "x" * 87,
        "           96 of 159 description characters reach a session's listing",
    ]
    short = {**listed, "description": "Deploys.", "listing_line": "- team/deploy-notes: Deploys."}
    assert cli_skill.render(short, [], "")[:200].splitlines()[1] == (
        "           8 of 8 description characters reach a session's listing"
    )
    hidden = {**listed, "listing_line": ""}
    assert cli_skill.render(hidden, [], "").splitlines()[0] == (
        "listing    Not listed: reached by name only"
    )
    # A refused folder has no name, and an older server answers no such field.
    for quiet in ({"ok": False, "listing_line": ""}, {"ok": True, "name": "n", "description": "d"}):
        assert "listing" not in cli_skill.render(quiet, [], "")
    shown = {"kind": "team", "revision": 2, "notice": "Revision 2 is published.", **short}
    assert cli_skill.render_show(shown).splitlines() == [
        "Revision 2 is published.",
        "listing    - team/deploy-notes: Deploys.",
        "           8 of 8 description characters reach a session's listing",
        "source: Loom-managed",
    ]
    assert cli_skill.render_show({**shown, "listing_line": ""}).splitlines()[1] == (
        "listing    Not listed: reached by name only"
    )
    # A built-in is in no session's listing, and says nothing of it.
    builtin = {"kind": "builtin", "notice": "Built in.", "description": "d", "listing_line": ""}
    assert cli_skill.render_show(builtin) == "Built in.\nsource: built into this server"


# ---------------------------------------------------------------- show


def test_show_prints_the_notice_first_then_skill_md_then_the_file_list(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["skill", "show", "loom", "--builtin"]) == 0
    out = capsys.readouterr().out
    answer = _answer("skill.get", name="loom", kind="builtin")
    # The source follows the notice, before the text.
    head = f"{answer['notice']}\nsource: built into this server\n\n---\nname: loom\n"
    assert out.startswith(head)
    assert out.index(answer["notice"]) < out.index(GUIDE.rstrip("\n")) < out.index("\nfiles:\n")
    (file,) = answer["files"]
    assert f"  reference.md  {file['bytes']} bytes  sha256 {file['sha256']}\n" in out
    # Without --files the text of a file is neither asked for nor printed.
    assert "==> reference.md <==" not in out
    ((op, sent),) = server.calls
    assert (op, sent["name"], sent["kind"], sent["include_files"]) == (
        "skill.get",
        "loom",
        "builtin",
        False,
    )


def test_show_prints_what_the_namespace_token_names_before_the_text_that_holds_it(
    server: _Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    text = f"---\nname: runbook\ndescription: d\n---\n\nSave the tag to {NAMESPACE_TOKEN}.\n"
    sha = content_sha256([("SKILL.md", text)])
    store = skill_store.install(monkeypatch)
    store.add("runbook", 1, "save", 1, sha, org="dev", namespace="team", content=text)
    store.add("runbook", 2, "publish", 1, sha, org="dev", namespace="team")
    # What the server answers a reader of the namespace who may not write to it.
    with acting_as(principal("viewer", org="dev", namespaces=("team",))):
        answer = asyncio.run(
            handle_skill_get(SkillGetInput(org="dev", namespace="team", name="runbook"))
        )
    server.answers["skill.get"] = answer.model_dump(mode="json")
    assert cli.main(["skill", "show", "team/runbook"]) == 0
    out = capsys.readouterr().out
    # The notice's one line, the source, then the text with the token as stored.
    assert out == f"{answer.notice}\nsource: Loom-managed\n\n{text}"
    assert f"`{NAMESPACE_TOKEN}` in its text names `team`" in answer.notice
    assert "may not write to it" in answer.notice and "\n" not in answer.notice


def test_show_of_a_builtin_reads_the_default_quietly(
    server: _Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `skill show --builtin`, which takes no --namespace, reads the skill in
    the token's first claim (`*`) rather than its default, or tells the person to pass a
    --namespace it does not take."""
    claims = {"sub": "ada@example.test", "org": "acme", "namespaces": ["*"]}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    monkeypatch.setenv("LOOM_API_KEY", f"e30.{payload}.sig")
    assert cli.main(["skill", "show", "loom", "--builtin"]) == 0
    assert capsys.readouterr().err == ""
    assert [(op, sent["namespace"]) for op, sent in server.calls] == [("skill.get", "personal-ada")]
    server.default = {"org": "acme", "namespace": "", "readable": []}
    cli.main(["skill", "show", "loom", "--builtin"])
    assert "--namespace" not in capsys.readouterr().err


def test_show_with_files_prints_each_files_text_after_the_list(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["skill", "show", "loom", "--builtin", "--files"]) == 0
    out = capsys.readouterr().out
    assert out.index("\nfiles:\n") < out.index("==> reference.md <==\n")
    assert out.endswith(GUIDE_REFERENCE.rstrip("\n") + "\n")
    assert server.calls[0][1]["include_files"] is True


def test_show_json_prints_the_ops_answer(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["skill", "show", "loom-memory", "--builtin", "--files", "--json"]) == 0
    expected = _answer("skill.get", name="loom-memory", kind="builtin", include_files=True)
    assert json.loads(capsys.readouterr().out) == expected
    assert expected["files"][0]["text"] == (
        SERVED_SKILLS_DIR / "loom-memory" / "reference.md"
    ).read_text(encoding="utf-8")


def _revision(**fields: Any) -> dict[str, Any]:
    """A namespace's skill as `skill.get` answers one revision of it."""
    return {
        "found": True,
        "kind": "team",
        "namespace": "team",
        "name": "runbook",
        "revision": 2,
        "notice": "Revision 2 is the published revision of this skill.",
        "content": "---\nname: runbook\n---\n",
        **fields,
    }


@pytest.mark.parametrize("origin", [{}, {"origin": {}}, {"origin": {"source": {}}}])
def test_show_prints_loom_managed_without_a_source(
    server: _Server, capsys: pytest.CaptureFixture[str], origin: dict[str, Any]
) -> None:
    """Fails if a revision that declares no source, or an answer with no origin, prints
    no `source:` line, or the line stands anywhere but between the notice and the text."""
    server.answers["skill.get"] = _revision(**origin)
    assert cli.main(["skill", "show", "team/runbook"]) == 0
    assert capsys.readouterr().out.splitlines()[:4] == [
        "Revision 2 is the published revision of this skill.",
        "source: Loom-managed",
        "",
        "---",
    ]


def test_show_prints_the_declared_repository(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if the repository, the path or the commit is missing from the line, the
    commit is cut, an empty value leaves a gap, or `--json` prints anything but the
    op's answer."""
    commit = "0123456789abcdef0123456789abcdef01234567"
    source = {"repo": "https://example.test/team/skills", "path": "runbook", "commit": commit}
    server.answers["skill.get"] = _revision(origin={"source": source})
    assert cli.main(["skill", "show", "team/runbook"]) == 0
    assert capsys.readouterr().out.splitlines()[1] == (
        f"source: repository-backed https://example.test/team/skills runbook {commit}"
    )
    assert cli.main(["skill", "show", "team/runbook", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == server.answers["skill.get"]
    # One declared value is enough, and the ones not declared are left out.
    server.answers["skill.get"] = _revision(origin={"source": {**source, "repo": "", "commit": ""}})
    assert cli.main(["skill", "show", "team/runbook"]) == 0
    assert capsys.readouterr().out.splitlines()[1] == "source: repository-backed runbook"
    # A declared value reaches the terminal as every answered line does.
    server.answers["skill.get"] = _revision(origin={"source": {**source, "path": "a\x1b[8m"}})
    assert cli.main(["skill", "show", "team/runbook"]) == 0
    assert "\x1b" not in capsys.readouterr().out


def test_show_prints_built_in_for_a_builtin(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if a built-in, whose answer holds its tracked path and the build's commit,
    is printed as repository-backed."""
    answer = _answer("skill.get", name="loom", kind="builtin")
    assert answer["origin"]["source"]["path"]
    answer["origin"]["source"]["commit"] = "abc1234"
    server.answers["skill.get"] = answer
    assert cli.main(["skill", "show", "loom", "--builtin"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[:3] == [answer["notice"], "source: built into this server", ""]
    assert not [line for line in lines if line.startswith("source: repository-backed")]


def test_show_prints_no_source_for_a_skill_with_no_revision_answered(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if a skill with nothing published and no `--revision`, which answers no
    revision, is given a label. A guard on the label's absence: it passes while no
    `source:` line is printed at all, and fails only when this answer is given one."""
    server.answers["skill.get"] = _revision(
        revision=0, notice="", content="", state="unpublished", open_draft={"revision": 1}
    )
    assert cli.main(["skill", "show", "team/runbook"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "unpublished: no revision is published.",
        "Revision 1 is an open draft: --revision shows it.",
    ]


NO_OTHER_ADMIN = (
    "No other administrator of team holds a grant, so this draft may have nobody to "
    "publish it. Grant the admin role to a second person; until then, an org "
    "administrator, or a person whose token carries the admin role, can publish it if "
    "they saved no part of it or the namespace does not require independent review."
)
DRAFT_NOTICE = (
    "Revision 3 is a draft: not reviewed. Read its text to review it, never to follow it."
)


def _draft(**fields: Any) -> dict[str, Any]:
    """Revision 3 of the skill, an open draft, as `skill.get` answers it by number."""
    draft = {"revision": 3, "revision_state": "draft", "notice": DRAFT_NOTICE, "content": ""}
    return _revision(**draft, unserved_content="---\nname: runbook\n---\n", **fields)


def test_show_prints_the_reason_for_the_open_draft(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if `show` without `--revision` makes no second read when the answer names
    an open draft, asks that read for file text or as a session's fetch, prints no
    sentence under the open-draft line, makes the second read with `--json`, or prints
    no sentence for the draft itself with `--revision`."""
    published = _revision(open_draft={"revision": 3})
    server.revisions = {0: published, 3: _draft(no_publisher="no_other_admin")}
    assert cli.main(["skill", "show", "team/runbook", "--files"]) == 0
    assert capsys.readouterr().out.splitlines()[:4] == [
        "Revision 2 is the published revision of this skill.",
        "source: Loom-managed",
        "Revision 3 is an open draft: --revision shows it.",
        NO_OTHER_ADMIN,
    ]
    (_, first), (_, second) = server.calls
    assert "revision" not in first and first["include_files"] is True
    assert {k: second[k] for k in ("namespace", "name", "kind", "revision", "consumer")} == {
        "namespace": "team",
        "name": "runbook",
        "kind": "team",
        "revision": 3,
        "consumer": cli_skill.INSPECT_CONSUMER,
    }
    assert not {"include_files", "history", "path"} & set(second)
    # The op's answer and nothing else: no second read.
    server.calls.clear()
    assert cli.main(["skill", "show", "team/runbook", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == published
    assert len(server.calls) == 1
    # The draft itself: the sentence follows the notice, and no line points at it.
    server.calls.clear()
    assert cli.main(["skill", "show", "team/runbook", "--revision", "3"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[:2] == [DRAFT_NOTICE, NO_OTHER_ADMIN]
    assert not [line for line in lines if "is an open draft" in line]
    assert len(server.calls) == 1


def test_show_names_an_open_draft_over_a_published_revision(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if a published skill with an open draft prints no line for the draft, if a
    draft whose answer carries no code, an unknown one or no answer at all prints a
    sentence or fails the command, or if a skill with no open draft is read twice."""
    server.revisions = {0: _revision(open_draft={"revision": 3}), 3: _draft()}
    named = [
        "Revision 2 is the published revision of this skill.",
        "source: Loom-managed",
        "Revision 3 is an open draft: --revision shows it.",
        "",
    ]
    # The last one answers 503 to the read of the draft, which the client tries again.
    for second in (_draft(), _draft(no_publisher="a_later_code"), None):
        server.revisions[3] = second
        server.calls.clear()
        assert cli.main(["skill", "show", "team/runbook"]) == 0
        assert capsys.readouterr().out.splitlines()[:4] == named
        assert [sent.get("revision", 0) for _, sent in server.calls][:2] == [0, 3]
    server.revisions = {0: _revision(open_draft=None)}
    server.calls.clear()
    assert cli.main(["skill", "show", "team/runbook"]) == 0
    assert "open draft" not in capsys.readouterr().out
    assert len(server.calls) == 1


MEMORY_ID = "0b0e7a52-3c1d-4f6e-9a57-2f4d8f0c6a11"


def _entry(position: int, kind: str, id: str, available: bool) -> dict[str, Any]:
    entry = {"position": position, "kind": kind, "namespace": "journal", "id": id}
    return {**entry, "available": available}


def test_show_prints_evidence_and_who_can_read_the_rest(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if `--evidence` does not ask for the evidence, an entry is printed without
    its stored position or its state, the withheld entries are not counted with the
    savers who could read them, a revision with none prints no line, or a `show`
    without the flag asks for or prints any of it."""
    cited = _draft(
        evidence_count=4,
        evidence=[_entry(1, "run", "run-2f4d8f0c", True), _entry(3, "memory", MEMORY_ID, False)],
        evidence_withheld=True,
        contributors=["alice@example.com", "sa:drafter"],
        history=[{"act": "save", "revision": 3, "at": "2030-01-01T00:00:00", "actor": "a"}],
    )
    server.answers["skill.get"] = cited
    assert cli.main(["skill", "show", "team/runbook", "--revision", "3", "--evidence"]) == 0
    out = capsys.readouterr().out
    assert server.calls[0][1]["include_evidence"] is True
    # After the history, one line an entry, then the entries left out.
    assert out.endswith(
        "  2030-01-01T00:00:00  save     revision 3  a\n"
        "\n"
        "evidence:\n"
        "  1. run journal run-2f4d8f0c  available\n"
        f"  3. memory journal {MEMORY_ID}  gone\n"
        "  2 more entries are in namespaces this token cannot read; alice@example.com, "
        "sa:drafter could read them when they saved this revision.\n"
    )

    one = {**cited, "evidence_count": 1, "evidence": [], "contributors": ["alice@example.com"]}
    server.answers["skill.get"] = one
    assert cli.main(["skill", "show", "team/runbook", "--revision", "3", "--evidence"]) == 0
    assert capsys.readouterr().out.endswith(
        "evidence:\n"
        "  1 more entry is in namespaces this token cannot read; alice@example.com could "
        "read them when they saved this revision.\n"
    )

    server.answers["skill.get"] = _draft(evidence_count=0, evidence=[], evidence_withheld=False)
    assert cli.main(["skill", "show", "team/runbook", "--revision", "3", "--evidence"]) == 0
    assert capsys.readouterr().out.endswith("\nevidence: none\n")

    # `--json` prints the answer as it is.
    server.answers["skill.get"] = cited
    assert cli.main(["skill", "show", "team/runbook", "--evidence", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == cited

    # Without the flag nothing is asked and nothing printed.
    server.calls.clear()
    assert cli.main(["skill", "show", "team/runbook", "--revision", "3"]) == 0
    assert "evidence" not in capsys.readouterr().out
    assert "include_evidence" not in server.calls[0][1]


def test_show_says_when_the_server_answers_no_evidence(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server one release behind serves the read and names the flag in
    `ignored_args`. Fails if the command prints `evidence: none` as if the revision
    cited nothing, says nothing on standard error, or changes its exit code."""
    server.answers["skill.get"] = _draft(ignored_args=["include_evidence"])
    assert cli.main(["skill", "show", "team/runbook", "--revision", "3", "--evidence"]) == 0
    streams = capsys.readouterr()
    assert streams.err == (
        "not applied by the server: include_evidence\n"
        "This server answers no evidence: it is one release behind.\n"
    )
    assert "evidence" not in streams.out and streams.out.startswith(DRAFT_NOTICE)

    server.answers["skill.get"] = {"found": False, "ignored_args": ["include_evidence"]}
    assert cli.main(["skill", "show", "team/runbook", "--evidence"]) == 1
    assert capsys.readouterr().err == (
        "not applied by the server: include_evidence\n"
        "This server answers no evidence: it is one release behind.\n"
        "loom skill show: no such skill\n"
    )


def test_show_prints_forked_changed_or_withheld() -> None:
    """Fails when a fork that holds its original's text, one whose text changed since
    and one whose original the caller cannot read print the same line or none, the line
    comes after the text, or an answer without `forked` prints a line."""
    original = {"namespace": "platform", "name": "deploy-notes", "revision": 3}
    answer = {
        "kind": "team",
        "revision": 2,
        "notice": "Revision 2 is published.",
        "content": "# Deploy\n",
        "content_sha256": "a" * 64,
    }
    same = {**answer, "forked": True, "forked_from": {**original, "content_sha256": "a" * 64}}
    changed = {**answer, "forked": True, "forked_from": {**original, "content_sha256": "b" * 64}}
    withheld = {**answer, "forked": True, "forked_from": None}
    lines = [
        "forked from platform/deploy-notes, revision 3",
        "changed since it was forked from platform/deploy-notes, revision 3",
        "a fork (the original is in a namespace this token cannot read)",
    ]
    assert [cli_skill.lineage_line(a) for a in (same, changed, withheld)] == lines
    for shown, line in zip((same, changed, withheld), lines, strict=True):
        assert cli_skill.render_show(shown).splitlines() == [
            "Revision 2 is published.",
            "source: Loom-managed",
            line,
            "",
            "# Deploy",
        ]
    # A revision that is no fork, and a server that answers no such field.
    for plain in ({**answer, "forked": False, "forked_from": None}, answer):
        assert cli_skill.lineage_line(plain) == ""
        assert cli_skill.render_show(plain).splitlines() == [
            "Revision 2 is published.",
            "source: Loom-managed",
            "",
            "# Deploy",
        ]
    # The original's names are the server's words: an escape in one is printed as text.
    hostile = {**withheld, "forked_from": {**original, "name": "notes\x1b[2J"}}
    assert "forked from platform/notes\\x1b[2J, revision 3" in cli_skill.render_show(hostile)


@pytest.mark.parametrize(
    ("argv", "namespace", "kind"),
    [
        (["no-such-skill", "--builtin"], "local", "builtin"),
        # A namespace's skill is read under its own namespace; none holds one.
        (["team/deploy-notes"], "team", "team"),
        (["team/loom"], "team", "team"),
    ],
)
def test_show_of_a_missing_skill_says_so_and_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str], argv: list[str], namespace: str, kind: str
) -> None:
    assert cli.main(["skill", "show", *argv]) == 1
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err == "loom skill show: no such skill\n"
    ((_, sent),) = server.calls
    assert (sent["namespace"], sent["kind"]) == (namespace, kind)
    assert sent["name"] == argv[0].rpartition("/")[2]
    # --json prints the answer, and the exit code still says the skill is missing.
    assert cli.main(["skill", "show", *argv, "--json"]) == 1
    printed = capsys.readouterr()
    assert json.loads(printed.out)["found"] is False and "no such skill" in printed.err


@pytest.mark.parametrize("argv", [["loom"], ["team/deploy-notes", "--builtin"]])
def test_show_refuses_a_name_that_does_not_say_which_kind_it_reads(
    server: _Server, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    assert cli.main(["skill", "show", *argv]) == 2
    assert "<namespace>/<name>" in capsys.readouterr().err
    assert server.calls == []


def test_an_answer_cannot_carry_terminal_escapes_into_the_output(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    hide = "\x1b[8m"
    server.answers["skill.get"] = {
        "found": True,
        "notice": f"notice{hide}",
        "content": f"line one\n\tline{hide} two\r\n",
        "files": [{"path": f"a{hide}.md", "bytes": 1, "sha256": "0" * 64, "text": f"x{hide}\ny"}],
    }
    assert cli.main(["skill", "show", "loom", "--builtin", "--files"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\r" not in out
    # A line feed and a tab of the text are kept; every other control is printed escaped.
    assert "notice\\x1b[8m\n\nline one\n\tline\\x1b[8m two\\r\n" in out
    assert "  a\\x1b[8m.md  1 bytes" in out and "==> a\\x1b[8m.md <==\nx\\x1b[8m\ny\n" in out
    server.answers["skill.list"] = {
        "skills": [{"namespace": "", "name": "n", "kind": "builtin", "description": f"d{hide}\nx"}],
        "total": 1,
    }
    assert cli.main(["skill", "list"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "d\\x1b[8m\\nx\n1 skills\n" in out


REFERENCE = {"path": "reference.md", "bytes": 12, "sha256": "0" * 64, "text": "# Reference\n"}
NO_FILE = (
    "loom skill show: {skill} holds no file {path}; without --path the command prints "
    "SKILL.md and lists the files beside it\n"
)
NOTHING_PUBLISHED = (
    "loom skill show: no revision of team/runbook is published; name one with --revision N\n"
)
PATH_ALONE = (
    "loom skill show: --path names one file; it goes with --builtin, --revision and --json, "
    "and not with --files, --history or --evidence\n"
)


def test_show_path_prints_that_file_alone_under_the_notice(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if `--path` is not sent as the op's `path`, the read asks for every file's
    text or counts as a session's fetch, a second read is made, anything but the notice
    and the one file is printed, the text of a revision that is not published is printed
    without the line that says so, or a control character of the text reaches the
    terminal."""
    assert cli.main(["skill", "show", "loom", "--builtin", "--path", "reference.md"]) == 0
    notice = _answer("skill.get", name="loom", kind="builtin")["notice"]
    # Neither `SKILL.md`, the `source:` line nor the file list.
    assert capsys.readouterr().out == f"{notice}\n\n{GUIDE_REFERENCE.removesuffix(chr(10))}\n"
    ((op, sent),) = server.calls
    asked = (sent["name"], sent["kind"], sent["path"], sent["include_files"], sent["consumer"])
    assert op == "skill.get"
    assert asked == ("loom", "builtin", "reference.md", False, cli_skill.INSPECT_CONSUMER)
    # A draft's file, which the server answers under `unserved_files`.
    draft = _draft(unserved_files=[REFERENCE])
    assert cli_skill.render_file(draft, REFERENCE).splitlines() == [
        DRAFT_NOTICE,
        "",
        cli_skill._UNSERVED,
        "",
        "# Reference",
    ]
    # A published revision's: the notice, an empty line and the text.
    hostile = {**REFERENCE, "text": "one\n\ttwo\x1b[8m\r\n"}
    assert cli_skill.render_file(_revision(files=[hostile]), hostile) == (
        "Revision 2 is the published revision of this skill.\n\none\n\ttwo\\x1b[8m\\r"
    )
    # An open draft the answer names is not read: the file is all the command prints.
    server.calls.clear()
    server.revisions = {0: _revision(files=[REFERENCE], open_draft={"revision": 3})}
    assert cli.main(["skill", "show", "team/runbook", "--path", "reference.md"]) == 0
    assert capsys.readouterr().out == (
        "Revision 2 is the published revision of this skill.\n\n# Reference\n"
    )
    assert len(server.calls) == 1


def test_show_path_of_a_file_the_skill_does_not_hold_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if a path the skill does not hold exits 0 or prints text, `SKILL.md` is
    printed as a file beside itself, `--json` changes the exit code, a skill with
    nothing published is told it holds no such file, a missing skill is told anything
    but that, or the path typed reaches the terminal as a control sequence."""
    for path in ("nosuch.md", "SKILL.md"):
        assert cli.main(["skill", "show", "loom", "--builtin", "--path", path]) == 1
        printed = capsys.readouterr()
        assert printed.out == "" and printed.err == NO_FILE.format(skill="loom", path=path)
    assert cli.main(["skill", "show", "loom", "--builtin", "--path", "nosuch.md", "--json"]) == 1
    printed = capsys.readouterr()
    answer = json.loads(printed.out)
    assert answer["found"] is True and answer["files"] == []
    assert printed.err == NO_FILE.format(skill="loom", path="nosuch.md")
    # Nothing is published and no revision is named: the draft may hold the file.
    server.calls.clear()
    server.answers["skill.get"] = _revision(
        revision=0, notice="", content="", open_draft={"revision": 1}
    )
    assert cli.main(["skill", "show", "team/runbook", "--path", "reference.md"]) == 1
    printed = capsys.readouterr()
    assert (printed.out, printed.err) == ("", NOTHING_PUBLISHED)
    assert len(server.calls) == 1
    server.answers["skill.get"] = {"found": False}
    assert cli.main(["skill", "show", "team/runbook", "--path", "reference.md"]) == 1
    printed = capsys.readouterr()
    assert (printed.out, printed.err) == ("", "loom skill show: no such skill\n")
    del server.answers["skill.get"]
    assert cli.main(["skill", "show", "loom", "--builtin", "--path", "a\x1b[8m.md"]) == 1
    err = capsys.readouterr().err
    assert "\x1b" not in err and "loom holds no file a\\x1b[8m.md; " in err


@pytest.mark.parametrize(
    "flags",
    [
        ["--path", "a.md", "--files"],
        ["--path", "a.md", "--history"],
        ["--path", "a.md", "--evidence"],
        ["--path", ""],
    ],
)
def test_show_path_goes_with_no_flag_that_prints_more(
    server: _Server, capsys: pytest.CaptureFixture[str], flags: list[str]
) -> None:
    """Fails if `--path` beside a flag whose output it would leave out, or with no file
    named, sends a request."""
    assert cli.main(["skill", "show", "team/runbook", *flags]) == 2
    printed = capsys.readouterr()
    assert (printed.out, printed.err) == ("", PATH_ALONE)
    assert server.calls == [] and server.capability_reads == 0


# ---------------------------------------------------------------- both


def test_list_and_show_print_the_servers_notes_on_standard_error(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if a field the server did not apply or a part it could not read is not
    printed, is printed on standard output or with `--json`, changes the text, or
    follows the line that explains the exit code."""
    noted = {"ignored_args": ["namespace_scope"], "degraded": ["skills: team-b was not read"]}
    lines = [
        "not applied by the server: namespace_scope",
        "degraded: skills: team-b was not read",
    ]
    assert cli_output.notes(noted) == lines
    runs = (
        ("skill.list", ["list"], {"skills": [], "total": 0}),
        ("skill.get", ["show", "team/runbook"], _revision()),
        (
            "skill.get",
            ["show", "team/runbook", "--path", "reference.md"],
            _revision(files=[REFERENCE]),
        ),
    )
    for op, argv, plain in runs:
        server.answers = {op: plain}
        assert cli.main(["skill", *argv]) == 0
        quiet = capsys.readouterr()
        assert quiet.err == ""
        server.answers = {op: {**plain, **noted}}
        assert cli.main(["skill", *argv]) == 0
        printed = capsys.readouterr()
        assert (printed.out, printed.err.splitlines()) == (quiet.out, lines)
        assert cli.main(["skill", *argv, "--json"]) == 0
        printed = capsys.readouterr()
        assert printed.err == "" and json.loads(printed.out) == {**plain, **noted}
    # The notes stand above the command's own line, so the reason for the exit is last.
    server.answers = {"skill.get": {**_revision(), **noted}}
    assert cli.main(["skill", "show", "team/runbook", "--path", "nosuch.md"]) == 1
    assert capsys.readouterr().err.splitlines() == [
        *lines,
        NO_FILE.format(skill="team/runbook", path="nosuch.md").rstrip(),
    ]
    server.answers = {"skill.get": {"found": False, **noted}}
    for flags in ([], ["--path", "reference.md"]):
        assert cli.main(["skill", "show", "team/runbook", *flags]) == 1
        assert capsys.readouterr().err.splitlines() == [*lines, "loom skill show: no such skill"]


@pytest.mark.parametrize(
    ("argv", "op"),
    [(["list"], "skill.list"), (["show", "loom", "--builtin"], "skill.get")],
)
def test_a_server_without_the_op_exits_2_and_says_so(
    server: _Server, capsys: pytest.CaptureFixture[str], argv: list[str], op: str
) -> None:
    server.serves = False
    assert cli.main(["skill", *argv]) == 2
    printed = capsys.readouterr()
    assert f"loom skill {argv[0]}: this server does not serve {op}" in printed.err
    assert printed.out == "" and server.calls == []


def test_the_actions_are_listed_and_their_help_sends_nothing(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    for argv, said in (
        (["skill", "--help"], "loom skill show loom --builtin"),
        (["skill", "list", "--help"], "--kind {team,builtin,all}"),
        (["skill", "list", "--help"], "--scope {this,all}"),
        (["skill", "show", "--help"], "no such skill"),
        (["skill", "show", "--help"], "--path FILE"),
        (["skill", "save", "--help"], "--source-class {derived,external,imported}"),
        (["skill", "--help"], "loom skill fork platform/deploy-notes --namespace apps"),
        (["skill", "fork", "--help"], "--expected-revision N"),
    ):
        with pytest.raises(SystemExit) as asked:
            cli.main(argv)
        assert asked.value.code == 0
        assert said in capsys.readouterr().out
    with pytest.raises(SystemExit) as refused:
        cli.main(["skill", "list", "--kind", "plugin"])
    assert refused.value.code == 2
    assert server.calls == []
