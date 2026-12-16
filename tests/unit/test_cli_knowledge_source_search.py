"""`loom knowledge source search`: the `knowledge.search` body it builds from its
`--source` flags, the selections it refuses before any request, and what it prints of the
answer's `live` section."""

from __future__ import annotations

import argparse
import io
import json
import sys
from typing import Any

import pytest

from server.cli import knowledge_source as cli
from tests.unit.cli_declaration_cases import HINT
from tests.unit.cli_notes import NOTED, NOTES

COMMON = ["--namespace", "docs", "--org", "acme", "--server-url", "http://x", "--token", "t"]
NO_LIVE = "This server does not search live sources by name."


class Stream(io.StringIO):
    """A text stream that answers `isatty()` as told."""

    def __init__(self, terminal: bool) -> None:
        super().__init__()
        self.terminal = terminal

    def isatty(self) -> bool:
        return self.terminal


def _streams(monkeypatch: pytest.MonkeyPatch, out: bool = True) -> tuple[Stream, Stream]:
    """Standard output and error replaced, standard output a terminal or not, and none of
    the variables a declaration reads."""
    for name in ("LOOM_SESSION_PROTECTION", "LOOM_CLIENT_ID", "LOOM_WORKLOAD_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("LOOM_WORKLOAD_TOKEN_FILE", raising=False)
    stdout, stderr = Stream(out), Stream(False)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    return stdout, stderr


class Server(list[dict[str, Any]]):
    """The op calls a command sends, each answered `status` with `answer`."""

    status = 200
    answer: dict[str, Any] = {"results": [], "live": {"results": [], "sources": [], "reason": ""}}


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> Server:
    server = Server()
    monkeypatch.setattr(cli, "connect", lambda args: (args.token, "flag"))

    def _post(
        base: str, op: str, body: dict[str, Any], token: str, timeout: float | None = None
    ) -> tuple[int, dict[str, Any]]:
        server.append({"op": op, "body": body})
        return server.status, server.answer

    monkeypatch.setattr(cli, "post_op", _post)
    return server


def _run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    cli.register_knowledge_source_cli(parser.add_subparsers())
    args = parser.parse_args(["source", "search", *argv])
    return int(args.func(args))


def _outcome(status: str, reason: str = "", hits: int = 0, name: str = "wiki") -> dict[str, Any]:
    return {"namespace": "docs", "name": name, "status": status, "hits": hits, "reason": reason}


def _live(*sources: dict[str, Any], reason: str = "", results: Any = ()) -> dict[str, Any]:
    return {"results": list(results), "sources": list(sources), "reason": reason}


def test_the_command_sends_the_selection_in_order_and_reads_each_named_namespace(
    monkeypatch: pytest.MonkeyPatch, posted: Server
) -> None:
    """Fails when a selection's namespace is missing from `namespaces`, is listed twice,
    or `--namespace` itself is listed, and when the selection changes order."""
    _streams(monkeypatch)
    sources = ["--source", "team/roadmap", "--source", "wiki", "--source", "team/notes"]
    assert _run(["retention period", *COMMON, *sources, "--top-k", "4"]) == 0
    assert posted == [
        {
            "op": "knowledge.search",
            "body": {
                "org": "acme",
                "namespace": "docs",
                "query": "retention period",
                "top_k": 4,
                "namespace_scope": "this",
                "live_sources": [
                    {"namespace": "team", "name": "roadmap"},
                    {"namespace": "docs", "name": "wiki"},
                    {"namespace": "team", "name": "notes"},
                ],
                "namespaces": ["team"],
            },
        }
    ]


def test_a_bare_name_is_a_source_of_the_namespace_flag_and_a_slash_splits_at_the_last_one(
    monkeypatch: pytest.MonkeyPatch, posted: Server
) -> None:
    """Fails when a bare name is sent without `--namespace`, when a namespace that holds a
    slash is cut at its first one, or when a search of the one namespace sends
    `namespaces` or another `top_k` than the 10 a live search returns at most."""
    _streams(monkeypatch)
    assert _run(["q", *COMMON, "--source", "wiki"]) == 0
    assert posted[0]["body"]["live_sources"] == [{"namespace": "docs", "name": "wiki"}]
    assert "namespaces" not in posted[0]["body"] and posted[0]["body"]["top_k"] == 10
    assert _run(["q", *COMMON, "--source", "agents/scout/notes", "--source", "@me/drive"]) == 0
    assert posted[1]["body"]["live_sources"] == [
        {"namespace": "agents/scout", "name": "notes"},
        {"namespace": "@me", "name": "drive"},
    ]
    assert posted[1]["body"]["namespaces"] == ["agents/scout", "@me"]


@pytest.mark.parametrize(
    ("sources", "said"),
    [
        (["a", "b", "c", "d"], "at most 3"),
        (["wiki", "team/x", "wiki"], "docs/wiki is named twice"),
        (["wiki", "docs/wiki"], "docs/wiki is named twice"),
        (["team/"], "not [<namespace>/]<name>"),
        (["/wiki"], "not [<namespace>/]<name>"),
    ],
)
def test_a_fourth_or_a_repeated_source_is_refused_before_any_request(
    monkeypatch: pytest.MonkeyPatch, posted: Server, sources: list[str], said: str
) -> None:
    """Fails when a selection the server would refuse, or one with an empty part, is
    sent, or when its refusal exits with another code than an argument error's."""
    _, err = _streams(monkeypatch)
    flags = [part for source in sources for part in ("--source", source)]
    assert _run(["q", *COMMON, *flags]) == 2
    assert said in err.getvalue() and posted == []


def test_a_search_with_no_source_is_an_argument_error(posted: Server) -> None:
    with pytest.raises(SystemExit) as stopped:
        _run(["q", *COMMON])
    assert stopped.value.code == 2 and posted == []


@pytest.mark.parametrize(
    ("outcome", "line"),
    [
        (_outcome("searched", hits=2), "docs/wiki: searched, 2 hits"),
        (_outcome("searched", hits=1), "docs/wiki: searched, 1 hit"),
        (
            _outcome("skipped", "kind"),
            "docs/wiki: skipped, 0 hits (not a connected source with its own search)",
        ),
        (
            _outcome("skipped", "owner"),
            "docs/wiki: skipped, 0 hits (another person's connected source)",
        ),
        (_outcome("skipped", "inactive"), "docs/wiki: skipped, 0 hits (not active)"),
        (
            _outcome("skipped", "limit"),
            "docs/wiki: skipped, 0 hits (over the number of sources one search asks)",
        ),
        (_outcome("unavailable"), "docs/wiki: unavailable, 0 hits"),
        (
            _outcome("cut_off", "hits"),
            "docs/wiki: cut off, 0 hits (the hit budget was spent before it)",
        ),
        (_outcome("cut_off", "time"), "docs/wiki: cut off, 0 hits (the search ran out of time)"),
        (_outcome("not_found", "kind", hits=3), "docs/wiki: not found"),
        (_outcome("paused", "quota"), "docs/wiki: paused, 0 hits (quota)"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_each_outcome_prints_one_line(
    monkeypatch: pytest.MonkeyPatch, posted: Server, outcome: dict[str, Any], line: str
) -> None:
    """Fails when a status or a reason is worded otherwise, when `not_found` carries a
    count or a reason, or when a word this command does not know is dropped or replaced."""
    posted.answer = {"results": [], "live": _live(outcome)}
    out, err = _streams(monkeypatch)
    assert _run(["q", *COMMON, "--source", "wiki"]) == 0
    assert out.getvalue().splitlines() == [line] and err.getvalue() == ""


def test_the_hits_print_before_the_outcomes_and_the_indexed_passages_do_not(
    monkeypatch: pytest.MonkeyPatch, posted: Server
) -> None:
    """Fails when a hit spans lines or loses its source or URL, when an empty excerpt
    prints a line, when a control character of a source's text reaches the terminal, or
    when a stored passage of the same answer is printed."""
    hits = [
        {
            "id": "1",
            "title": "Retention\nplan",
            "url": "https://wiki.example.test/retention",
            "provider": "notion",
            "content": "Raw events are kept\x1b[2J for 30 days.",
            "source": {"namespace": "docs", "name": "wiki"},
        },
        {
            "id": "2",
            "title": "",
            "url": "https://drive.example.test/d/2",
            "provider": "gdrive",
            "content": "",
            "source": {"namespace": "team", "name": "drive"},
        },
    ]
    outcomes = [_outcome("searched", hits=1), {**_outcome("searched", hits=1, name="drive")}]
    outcomes[1]["namespace"] = "team"
    posted.answer = {
        "results": [{"source_uri": "repo://stored.md", "content": "a stored passage"}],
        "live": _live(*outcomes, results=hits, reason="not_served"),
        "mirrored": True,
    }
    out, err = _streams(monkeypatch)
    assert _run(["q", *COMMON, "--source", "wiki", "--source", "team/drive"]) == 0
    assert out.getvalue().splitlines() == [
        "Retention\\nplan (docs/wiki) https://wiki.example.test/retention",
        "  Raw events are kept\\x1b[2J for 30 days.",
        "(no title) (team/drive) https://drive.example.test/d/2",
        "docs/wiki: searched, 1 hit",
        "team/drive: searched, 1 hit",
        "This deployment or this token serves no live search.",
    ]
    assert err.getvalue().splitlines() == ["This answer holds text from a private source."]


def test_json_prints_the_live_section(monkeypatch: pytest.MonkeyPatch, posted: Server) -> None:
    """Fails when `--json` prints the stored passages, words, or anything but the answer's
    `live` section as the server sent it."""
    live = _live(_outcome("cut_off", "time"), reason="")
    posted.answer = {"results": [{"source_uri": "repo://stored.md"}], "live": live}
    out, err = _streams(monkeypatch)
    assert _run(["q", *COMMON, "--source", "wiki", "--json"]) == 0
    assert json.loads(out.getvalue()) == live and err.getvalue() == ""


def test_a_not_declared_answer_prints_the_unavailable_lines_and_the_hint_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, posted: Server
) -> None:
    """Fails when an answer that searched nothing for want of the declaration exits
    non-zero, drops a source's line, or does not say on standard error how a host
    declares, in words or with `--json`, and when a call that declared is told its
    output is not a terminal."""
    live = _live(
        _outcome("unavailable"), _outcome("unavailable", name="notes"), reason="not_declared"
    )
    posted.answer = {"results": [], "live": live}
    lines = ["docs/wiki: unavailable, 0 hits", "docs/notes: unavailable, 0 hits"]
    command = ["q", *COMMON, "--source", "wiki", "--source", "notes"]
    out, err = _streams(monkeypatch, out=False)
    assert _run(command) == 0
    assert out.getvalue().splitlines() == lines
    assert err.getvalue().splitlines() == [HINT]
    out, err = _streams(monkeypatch, out=False)
    assert _run([*command, "--json"]) == 0
    assert json.loads(out.getvalue()) == live
    assert err.getvalue().splitlines() == [HINT]
    # At a terminal the call declared: the hint would be false.
    out, err = _streams(monkeypatch)
    assert _run(command) == 0
    assert out.getvalue().splitlines() == lines
    assert err.getvalue() == ""


def test_a_call_refused_for_session_protection_prints_the_hint_and_exits_one(
    monkeypatch: pytest.MonkeyPatch, posted: Server
) -> None:
    """Fails when a piped call the server refuses with 409 `SESSION_PROTECTION_REQUIRED`
    does not say how a host declares, when a call that declared prints the hint, or when
    another refusal does."""
    refusal = {"code": "SESSION_PROTECTION_REQUIRED", "message": "needs a protecting client"}
    posted.status, posted.answer = 409, {"detail": refusal}
    out, err = _streams(monkeypatch, out=False)
    assert _run(["q", *COMMON, "--source", "wiki"]) == 1
    assert out.getvalue() == ""
    assert err.getvalue().splitlines() == [
        "knowledge.search → HTTP 409 SESSION_PROTECTION_REQUIRED: needs a protecting client",
        HINT,
    ]
    # Any command of the group, through the same call.
    _, err = _streams(monkeypatch, out=False)
    listing = argparse.Namespace(namespace="docs", org="acme", server_url="http://x", token="t")
    assert cli._cmd_list(listing) == 1
    assert err.getvalue().splitlines()[1:] == [HINT]
    _, err = _streams(monkeypatch, out=True)
    assert _run(["q", *COMMON, "--source", "wiki"]) == 1
    assert HINT not in err.getvalue()
    posted.answer = {"detail": {"code": "IDEMPOTENCY_CONFLICT", "message": "in flight"}}
    _, err = _streams(monkeypatch, out=False)
    assert _run(["q", *COMMON, "--source", "wiki"]) == 1
    assert HINT not in err.getvalue()


def test_an_answer_without_a_live_section_says_so_and_exits_one(
    monkeypatch: pytest.MonkeyPatch, posted: Server
) -> None:
    """Fails when an answer of a server that ignored the selection reads as a search that
    found nothing: it exits 0, prints an outcome, prints no reason, or does not name the
    field."""
    posted.answer = {"results": [], "ignored_args": ["live_sources"]}
    for flags in ([], ["--json"]):
        out, err = _streams(monkeypatch)
        assert _run(["q", *COMMON, "--source", "wiki", *flags]) == 1
        assert out.getvalue() == ""
        assert err.getvalue().splitlines() == [
            NO_LIVE,
            "not applied by the server: live_sources",
        ]


def test_the_notes_follow_the_live_section_in_both_forms(
    monkeypatch: pytest.MonkeyPatch, posted: Server
) -> None:
    """Fails when a search whose answer is missing a part, such as a source's hits that
    were dropped, or names a field the server did not apply says nothing of it: the text
    prints each source's outcome, and `--json` prints the `live` section, an object that
    holds neither key."""
    live = _live(_outcome("ok", hits=1), results=[{"title": "T", "source": {"name": "wiki"}}])
    printed = ""
    for flags in ([], ["--json"]):
        posted.answer = {"results": [], "live": live}
        out, err = _streams(monkeypatch)
        assert _run(["q", *COMMON, "--source", "wiki", *flags]) == 0
        printed = out.getvalue()
        assert printed and err.getvalue() == ""
        posted.answer = {"results": [], "live": live} | NOTED
        out, err = _streams(monkeypatch)
        assert _run(["q", *COMMON, "--source", "wiki", *flags]) == 0
        assert (out.getvalue(), err.getvalue()) == (printed, NOTES)
    assert json.loads(printed) == live
