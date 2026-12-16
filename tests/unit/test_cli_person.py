"""What the person commands share: times and days as the dashboard writes them, tables cut
to a terminal's width, the not-served check, the refusal line, whether a person or an
agent's shell runs them, the consumer that tells the server which of the two answered,
and the answer words of tests/fixtures/run_words.json."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from loom import cli_person
from loom.errors import LoomError, from_response

from server.core.paths import REPO_ROOT
from server.observability import consumer

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC).timestamp()


@pytest.mark.parametrize(
    ("seconds", "said"),
    [
        (30, "just now"),
        (59, "just now"),
        (5 * 60, "5 min ago"),
        (59 * 60, "59 min ago"),
        (3 * 3600, "3 h ago"),
        (23 * 3600, "23 h ago"),
        (24 * 3600, "1 d ago"),
        (30 * 3600, "1 d ago"),
        (47 * 3600, "1 d ago"),
        (2 * 86400, "2 d ago"),
    ],
)
def test_ago_rounds_down_to_whole_units(seconds: int, said: str) -> None:
    assert cli_person.ago(NOW - seconds, now=NOW) == said


def test_ago_reads_iso_text_and_datetimes_and_dashes_what_is_no_time() -> None:
    assert cli_person.ago("2026-12-15T09:00:00Z", now=NOW) == "3 h ago"
    assert cli_person.ago("2026-12-15 11:55:00", now=NOW) == "5 min ago"
    assert cli_person.ago(datetime(2026, 12, 14, 12, 0), now=NOW) == "1 d ago"
    for unreadable in ("", "soon", None, True, object()):
        assert cli_person.ago(unreadable, now=NOW) == "-"


@pytest.mark.parametrize(
    ("day", "said"),
    [
        (date(2026, 12, 3), "Dec 3"),
        (date(2026, 1, 31), "Jan 31"),
        (date(2025, 9, 20), "Sep 20, 2025"),
    ],
)
def test_day_names_the_year_only_outside_this_one(day: date, said: str) -> None:
    assert cli_person.day(day, today=date(2026, 12, 15)) == said


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("2026-12-03T10:00:00Z", "Dec 3"),
        ("2025-09-20", "Sep 20, 2025"),
        ("", ""),
        (None, ""),
        ("soon", ""),
    ],
)
def test_day_text_says_the_day_an_iso_date_or_time_holds(
    monkeypatch: pytest.MonkeyPatch, text: object, said: str
) -> None:
    monkeypatch.setattr(cli_person, "_today", lambda: date(2026, 12, 15))
    assert cli_person.day_text(text) == said


HEADER = ("PR", "TITLE", "AUTHOR", "MERGED")
ROWS = [
    ("#812", "Fix rounding of invoice totals in every currency", "alice-the-maintainer", "Dec 3"),
    ("#9", "Docs", "bob", "Nov 30"),
]


def test_a_table_pads_each_column_to_its_widest_cell() -> None:
    lines = cli_person.table(HEADER, ROWS)
    title, author = len(ROWS[0][1]), len(ROWS[0][2])
    assert lines[0] == f"PR    {'TITLE':<{title}}  {'AUTHOR':<{author}}  MERGED"
    assert lines[2] == f"#9    {'Docs':<{title}}  {'bob':<{author}}  Nov 30"
    assert all(line == line.rstrip() for line in lines)


def test_a_table_is_cut_to_the_width_in_the_order_given_and_never_below_a_floor() -> None:
    lines = cli_person.table(HEADER, ROWS, width=60, shrink=[1, (2, 8)])
    assert max(map(len, lines)) <= 60
    title = lines[1].split("  ")[1]
    assert title.endswith("…") and len(title) >= cli_person.CELL_FLOOR
    # the title alone was cut far enough; the author kept whole
    assert "alice-the-maintainer" in lines[1]
    narrow = cli_person.table(HEADER, ROWS, width=30, shrink=[1, (2, 8)])
    assert [len(c) for c in narrow[1].split("  ")[1:3]] == [cli_person.CELL_FLOOR, 8]
    assert len(narrow[1]) > 30  # the floors do not fit: printed whole past them
    assert cli_person.table(HEADER, ROWS, width=0, shrink=[1]) == cli_person.table(HEADER, ROWS)


def test_cut_keeps_what_fits_and_ends_what_does_not_in_an_ellipsis() -> None:
    assert cli_person.cut("retry", 5) == "retry"
    assert cli_person.cut("retry policy", 6) == "retry…"


def test_a_drop_column_is_left_out_below_its_width_and_kept_at_it() -> None:
    assert "AUTHOR" not in cli_person.table(HEADER, ROWS, width=99, drop={2: 100})[0]
    assert "AUTHOR" in cli_person.table(HEADER, ROWS, width=100, drop={2: 100})[0]
    assert "AUTHOR" in cli_person.table(HEADER, ROWS, drop={2: 100})[0]  # no width: no drop


class _Agent:
    def __init__(self, ops: set[str]) -> None:
        self.ops = ops

    async def capabilities(self) -> Any:
        return SimpleNamespace(has=lambda op: op in self.ops)


async def test_an_op_the_server_does_not_serve_exits_2(capsys) -> None:
    assert await cli_person.require_op(_Agent({"code.why"}), "why", "code.why") is None
    assert await cli_person.require_op(_Agent(set()), "why", "code.why") == 2
    assert capsys.readouterr().err == "loom why: the server does not serve code.why\n"


def test_a_refusal_prints_its_message_and_reason(capsys) -> None:
    err = LoomError("forbidden")
    err.detail = {"message": "no read on code-x", "reason": "FORBIDDEN"}
    assert cli_person.refused("why", err) == 2
    assert capsys.readouterr().err == "loom why: no read on code-x (FORBIDDEN)\n"


def test_a_validation_refusal_names_its_fields_and_counts_the_rest(capsys) -> None:
    """Fails when a person command prints a validation refusal on one line that names no
    field, or leaves out how many errors the server did not list."""
    refused = {"code": "VALIDATION_FAILED", "message": "Input validation failed"}
    errors = [{"loc": ["tags", i], "msg": "Input should be a valid string"} for i in range(20)]
    err = from_response({"detail": {**refused, "errors": errors, "errors_more": 5}}, 422)
    assert cli_person.refused("why", err) == 2
    assert capsys.readouterr().err.splitlines() == [
        "loom why: Input validation failed (VALIDATION_FAILED)",
        *(f"  tags.{i}: Input should be a valid string" for i in range(20)),
        "  and 5 more not listed",
    ]
    # A refusal that lists no error is its one line; the text a caller prints itself too.
    plain = from_response({"detail": refused}, 422)
    assert cli_person.refused("why", plain) == 2
    assert capsys.readouterr().err == "loom why: Input validation failed (VALIDATION_FAILED)\n"
    assert cli_person.refusal("why", err) == "loom why: Input validation failed (VALIDATION_FAILED)"


class _Stream:
    def __init__(self, tty: bool) -> None:
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty


@pytest.mark.parametrize(
    ("env", "agent"),
    [
        ({}, False),
        ({"TERM": "xterm"}, False),
        ({"CLAUDECODE": "1"}, True),
        ({"LOOM_RUN_ID": "run-1"}, True),
        ({"CODEX_SANDBOX": "seatbelt"}, True),
        ({"CODEX_SANDBOX_NETWORK_DISABLED": "1"}, True),
        ({"CLAUDECODE": ""}, False),
        ({"LOOM_CLIENT_ID": "ci-bot"}, False),
        ({"LOOM_CLIENT_ID": "ci-bot", "LOOM_WORKLOAD_TOKEN": "t"}, True),
        ({"LOOM_CLIENT_ID": "ci-bot", "LOOM_WORKLOAD_TOKEN_FILE": "/run/t"}, True),
        ({"LOOM_WORKLOAD_TOKEN": "t"}, False),
    ],
)
def test_an_agents_shell_is_told_by_its_variables(env: dict[str, str], agent: bool) -> None:
    assert cli_person.agent_session(env) is agent


@pytest.mark.parametrize(
    ("stdout", "stdin", "need_stdin", "env", "person"),
    [
        (True, True, False, {}, True),
        (True, False, False, {}, True),
        (True, False, True, {}, False),
        (False, True, False, {}, False),
        (True, True, False, {"CLAUDECODE": "1"}, False),
    ],
)
def test_a_person_reads_at_a_terminal_outside_an_agents_shell(
    monkeypatch: pytest.MonkeyPatch,
    stdout: bool,
    stdin: bool,
    need_stdin: bool,
    env: dict[str, str],
    person: bool,
) -> None:
    monkeypatch.setattr(cli_person.sys, "stdout", _Stream(stdout))
    monkeypatch.setattr(cli_person.sys, "stdin", _Stream(stdin))
    assert cli_person.person_at_terminal(need_stdin=need_stdin, env=env) is person


def test_a_closed_stream_is_no_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Closed:
        def isatty(self) -> bool:
            raise ValueError("I/O operation on closed file")

    monkeypatch.setattr(cli_person.sys, "stdout", _Closed())
    assert cli_person.person_at_terminal(env={}) is False


RUN_WORDS = json.loads((REPO_ROOT / "tests" / "fixtures" / "run_words.json").read_text("utf-8"))


def test_the_answer_words_are_the_fixtures() -> None:
    assert cli_person.ANSWERED_VIA_WORDS == RUN_WORDS["answered_via"]
    assert cli_person.ANSWER_NOTES == RUN_WORDS["answer_notes"]


def test_the_consumers_are_the_servers() -> None:
    assert cli_person.CLI_CONSUMER == consumer.CLI_CONSUMER
    assert cli_person.CLI_AGENT_CONSUMER == consumer.CLI_AGENT_CONSUMER


@pytest.mark.parametrize(
    ("via", "maker", "said"),
    [
        ("cli", "", "answered in a terminal"),
        ("mcp", "", "answered by an agent"),
        ("mcp", "claude-code", "answered by an agent (claude-code)"),
        ("agent_http", "", "answered by an agent's shell"),
        ("telepathy", "", ""),
        ("", "", ""),
    ],
)
def test_answered_via_words_fill_or_drop_the_maker(via: str, maker: str, said: str) -> None:
    assert cli_person.answered_via_words(via, maker) == said


@pytest.mark.parametrize(
    ("addressed_to", "for_me", "lead"),
    [
        ("", None, "anyone"),
        ("", True, "anyone"),
        ("human:sam", True, "you"),
        ("human:maya", False, "other"),
        ("human:maya", None, None),
    ],
)
def test_answer_note_says_what_an_answer_does(
    addressed_to: str, for_me: bool | None, lead: str | None
) -> None:
    notes, final = RUN_WORDS["answer_notes"], RUN_WORDS["answer_notes"]["final"]
    said = notes[lead].replace("<person>", "maya") + " " + final if lead else final
    assert cli_person.answer_note(addressed_to, for_me) == said


@pytest.mark.parametrize(
    ("stdout", "stdin", "env", "consumer_label"),
    [
        (True, True, {}, "loom-cli"),
        (True, True, {"CLAUDECODE": "1"}, "loom-cli-agent"),
        (False, True, {}, "loom-cli-agent"),
        (True, False, {}, "loom-cli-agent"),
    ],
)
def test_only_a_person_at_a_terminal_answers_as_the_cli(
    monkeypatch: pytest.MonkeyPatch,
    stdout: bool,
    stdin: bool,
    env: dict[str, str],
    consumer_label: str,
) -> None:
    for name in (*cli_person.AGENT_MARKERS, "LOOM_CLIENT_ID", "LOOM_WORKLOAD_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(cli_person.sys, "stdout", _Stream(stdout))
    monkeypatch.setattr(cli_person.sys, "stdin", _Stream(stdin))
    assert cli_person.answer_consumer() == consumer_label
