"""`loom knowledge source worker-resources`: the body it sends, the line it prints a
resource, what it says on standard error about the rest of the list, and its exit code."""

from __future__ import annotations

import json

import pytest

from tests.unit.test_cli_knowledge_source_worker import (
    COMMON,
    CONNECTION,
    DIGEST,
    PROFILE,
    WORKER,
    Server,
    _run,
)
from tests.unit.test_cli_knowledge_source_worker import posted as posted  # the fixture

OP = "knowledge.source.worker_resources"
ARGV = ["worker-resources", *COMMON, *PROFILE, "--connection-id", CONNECTION]
ACCOUNT = {
    "org": "acme",
    "namespace": "docs",
    "worker_id": WORKER,
    "profile_digest": DIGEST,
    "connection_id": CONNECTION,
}
PAGE = {
    "status": "ok",
    "items": [{"id": "doc:one", "title": "Tide tables"}, {"id": "doc:two", "title": "Lamp room"}],
    "next_cursor": None,
    "complete": True,
}


def test_one_line_per_resource(posted: Server, capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when a resource is not one line of its id, a tab and its title, or when a
    complete last page says anything on standard error."""
    posted.answer = PAGE
    assert _run(ARGV) == 0
    assert posted == [{"op": OP, "body": ACCOUNT, "timeout": None}]
    out, err = capsys.readouterr()
    assert out == "doc:one\tTide tables\ndoc:two\tLamp room\n"
    assert err == ""


def test_a_control_character_in_a_title_is_printed_as_a_space(
    posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a title can break its line, move the cursor or start an escape
    sequence: a newline, a carriage return, an escape, a tab, a C1 control or a Unicode
    line or paragraph separator printed raw."""
    title = "Tide\ntables\r\x1b[2Jlamp\troom\x9bK\u2028log\u2029book"
    posted.answer = PAGE | {"items": [{"id": "doc:one", "title": title}]}
    assert _run(ARGV) == 0
    assert capsys.readouterr().out == "doc:one\tTide tables  [2Jlamp room K log book\n"


def test_a_line_separator_in_an_id_is_printed_as_a_space(
    posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an id splits its row for a reader that breaks lines on a Unicode line
    or paragraph separator, which the id rule lets through."""
    posted.answer = PAGE | {"items": [{"id": "doc\u2028one\u2029a", "title": "Tide tables"}]}
    assert _run(ARGV) == 0
    out = capsys.readouterr().out
    assert out == "doc one a\tTide tables\n" and out.splitlines() == [out[:-1]]


def test_the_query_and_the_cursor_are_sent(posted: Server) -> None:
    posted.answer = PAGE
    assert _run([*ARGV, "--query", "tide tables", "--cursor", "page-2"]) == 0
    assert posted[0]["body"] == ACCOUNT | {"query": "tide tables", "cursor": "page-2"}


def test_a_next_cursor_is_printed_on_standard_error(
    posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the cursor of the next page is missing, lands among the resource lines,
    or is printed in a form a shell would split."""
    posted.answer = PAGE | {"next_cursor": "page-2", "complete": False}
    assert _run(ARGV) == 0
    out, err = capsys.readouterr()
    assert out.count("\n") == 2 and "page-2" not in out
    assert err.splitlines() == ["more: --cursor page-2"]
    posted.answer = PAGE | {"next_cursor": "page 2;x", "complete": False}
    assert _run(ARGV) == 0
    assert capsys.readouterr().err.splitlines() == ["more: --cursor 'page 2;x'"]


def test_an_incomplete_last_page_says_so(
    posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a last page that may have left rows out reads as the whole list, or
    when an empty page prints nothing at all."""
    posted.answer = PAGE | {"complete": False}
    assert _run(ARGV) == 0
    assert capsys.readouterr().err.splitlines() == ["This list may not be everything."]
    posted.answer = PAGE | {"items": []}
    assert _run([*ARGV, "--query", "no such thing"]) == 0
    out, err = capsys.readouterr()
    assert out == "" and err.splitlines() == ["No resource matches."]


def test_json_prints_the_answer(posted: Server, capsys: pytest.CaptureFixture[str]) -> None:
    posted.answer = PAGE | {"mirrored": True}
    assert _run([*ARGV, "--json"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out) == posted.answer and err == ""


@pytest.mark.parametrize(
    "status", ["denied", "reconnect", "unsupported", "overloaded", "timeout", "unavailable"]
)
def test_a_status_that_is_not_ok_exits_1(
    posted: Server, capsys: pytest.CaptureFixture[str], status: str
) -> None:
    """Fails when a refusal exits 0, prints a resource line, or says the list is short."""
    posted.answer = {"status": status, "items": [], "next_cursor": None, "complete": False}
    assert _run(ARGV) == 1
    out, err = capsys.readouterr()
    assert out == "" and err.splitlines() == [f"{OP} → {status}"]


def test_a_marked_answer_says_it_holds_private_text(
    posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    posted.answer = PAGE | {"mirrored": True}
    assert _run(ARGV) == 0
    assert capsys.readouterr().err.splitlines() == ["This answer holds text from a private source."]
