"""The statement docs/architecture/read-receipts.md prints for a run opened over MCP, run
on clickhouse-local against the real `loom.agent_runs` and `loom.read_receipts`: which
receipts it returns for a closed run, an open run, a run opened again, a run that names no
session run and a row whose `session_run` has another form, and that it reads the parts
of the run's months only."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta

import pytest

from server.tasks.domain.session_runs import is_session_run_id
from tests.unit.clickhouse_local import CLICKHOUSE, ROOT, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

SESSION_RUN = "mcp-" + "5e" * 20
PARAMS = {"org": "o", "namespace": "n", "run": "r1"}


def statement_for_a_run_opened_over_mcp() -> str:
    """The statement as the page prints it, so the one a reader copies is the one run."""
    page = (ROOT / "docs" / "architecture" / "read-receipts.md").read_text()
    lead = "The session's reads filed under either id while a run opened over MCP was open:"
    after = page.split(lead, 1)[1]
    return re.findall(r"```sql\n(.*?)```", after, re.S)[0]


def _opened() -> datetime:
    """The whole second the test's run opens in. It is taken from the clock because an
    open run is read up to the server's own time, and a receipt expires 190 days after
    its `ts`."""
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(minutes=10)


def _at(opened: datetime, seconds: float) -> str:
    return (opened + timedelta(seconds=seconds)).isoformat(sep=" ", timespec="milliseconds")


def _run_row(
    opened: datetime, metadata: dict[str, object], *, closed: bool = True, version: int = 1
) -> str:
    """Run `r1`, opened a quarter of a second into its second and closed, if at all,
    three quarters into the fifth second after it. The row of the highest `version` is
    the run's."""
    completed = f"'{_at(opened, 5.75)}'" if closed else "NULL"
    return (
        "INSERT INTO loom.agent_runs (org, namespace, agent, run_id, goal, status,"
        " started_at, completed_at, metadata, version) VALUES ('o', 'n', 'a', 'r1', 'g',"
        f" '{'completed' if closed else 'active'}', '{_at(opened, 0.25)}', {completed},"
        f" '{json.dumps(metadata)}', {version})"
    )


def _read(opened: datetime, second: int, key: str, run_id: str) -> str:
    """A receipt of memory `key`, stamped `second` whole seconds after the run's."""
    return (
        "INSERT INTO loom.read_receipts (ts, org, namespace, kind, item_key, operation,"
        f" run_id) VALUES ('{_at(opened, second)[:19]}', 'o', 'n', 'memory', '{key}',"
        f" 'memory.get', '{run_id}')"
    )


def _keys_read(*rows: str) -> list[str]:
    setup = [ddl("agent_runs"), ddl("read_receipts"), *rows]
    return [r["item_key"] for r in run(setup, statement_for_a_run_opened_over_mcp(), PARAMS)]


def _receipt_parts(statement: str, *rows: str) -> int:
    """How many parts of `loom.read_receipts` ClickHouse selects to answer `statement`."""
    setup = [ddl("agent_runs"), ddl("read_receipts"), *rows]
    estimate = run(setup, "EXPLAIN ESTIMATE " + statement, PARAMS)
    (receipts,) = [table for table in estimate if table["table"] == "read_receipts"]
    return int(receipts["parts"])


def test_a_closed_run_is_read_by_both_ids_within_whole_seconds() -> None:
    """The answer holds the receipts under the run's own id and under its session's run,
    from the second the run opened in through the second it closed in: a receipt's `ts`
    has no fraction, so a read of either second is in, whichever side of the open or the
    close it was made on."""
    opened = _opened()
    got = _keys_read(
        _run_row(opened, {"session_run": SESSION_RUN}),
        _read(opened, -1, "the_second_before", SESSION_RUN),
        _read(opened, 0, "the_opening_second", SESSION_RUN),
        _read(opened, 2, "labelled", SESSION_RUN),
        _read(opened, 3, "named", "r1"),
        _read(opened, 3, "another_run", "r2"),
        _read(opened, 3, "no_run", "-"),
        _read(opened, 5, "the_closing_second", SESSION_RUN),
        _read(opened, 6, "the_second_after", SESSION_RUN),
    )
    assert got == ["the_opening_second", "labelled", "named", "the_closing_second"]


def test_an_open_run_is_read_up_to_now() -> None:
    opened = _opened()
    got = _keys_read(
        _run_row(opened, {"session_run": SESSION_RUN}, closed=False),
        _read(opened, -1, "the_second_before", SESSION_RUN),
        _read(opened, 2, "labelled", SESSION_RUN),
        _read(opened, 60, "a_minute_in", "r1"),
    )
    assert got == ["labelled", "a_minute_in"]


def test_a_run_opened_again_is_read_from_its_first_start() -> None:
    """A begin sent again after the close keeps the first `started_at` and clears
    `completed_at` (`_open_run` in `server/tasks/app/run.py`), so the window runs from the
    first start to now: the answer also holds what the session read while the run was
    closed."""
    opened = _opened()
    got = _keys_read(
        _run_row(opened, {"session_run": SESSION_RUN}),
        _run_row(opened, {"session_run": SESSION_RUN}, closed=False, version=2),
        _read(opened, 2, "before_the_close", SESSION_RUN),
        _read(opened, 60, "while_closed", SESSION_RUN),
        _read(opened, 120, "after_the_second_begin", SESSION_RUN),
    )
    assert got == ["before_the_close", "while_closed", "after_the_second_begin"]


def test_the_statement_reads_the_parts_of_the_runs_months_only() -> None:
    """Receipts are stored a part per month and kept for six, so the window's two `ts`
    bounds are what keeps a run's statement off the other months. A receipt of the
    session 45 days before the run is in another month's part, which the statement does
    not select; the same statement without the bounds selects both."""
    opened = _opened()
    rows = (
        _run_row(opened, {"session_run": SESSION_RUN}),
        _read(opened, 2, "labelled", SESSION_RUN),
        _read(opened, -45 * 86400, "another_month", SESSION_RUN),
    )
    statement = statement_for_a_run_opened_over_mcp()
    bounds = "  AND ts >= (SELECT opened FROM run) AND ts <= (SELECT closed FROM run)\n"
    assert statement.count(bounds) == 1
    assert _receipt_parts(statement, *rows) == 1
    assert _receipt_parts(statement.replace(bounds, ""), *rows) == 2


def test_a_run_that_names_no_session_run_is_read_by_its_own_id() -> None:
    """A run opened over HTTP: its reads carry its id, and no session's reads join it."""
    opened = _opened()
    got = _keys_read(
        _run_row(opened, {"pr": 7}),
        _read(opened, 2, "named", "r1"),
        _read(opened, 2, "a_sessions", SESSION_RUN),
        _read(opened, 2, "no_run", "-"),
    )
    assert got == ["named"]


@pytest.mark.parametrize(
    ("stored", "read_under"),
    [
        ("r2", "r2"),
        (SESSION_RUN.upper(), SESSION_RUN.upper()),
        (SESSION_RUN + "0", SESSION_RUN + "0"),
        (7, "7"),
    ],
    ids=["another_runs_id", "upper_case", "one_digit_more", "a_number"],
)
def test_a_session_run_of_another_form_adds_nothing(stored: object, read_under: str) -> None:
    """A build that does not reserve the key stores what a client sends there. Read raw,
    such a value would return the receipts of whatever run it names."""
    opened = _opened()
    got = _keys_read(
        _run_row(opened, {"session_run": stored}),
        _read(opened, 2, "named", "r1"),
        _read(opened, 2, "theirs", read_under),
    )
    assert got == ["named"]


def test_the_statement_accepts_the_session_runs_is_session_run_id_does() -> None:
    """The page's pattern and `is_session_run_id` are one rule in two engines."""
    (pattern,) = re.findall(r"'(\^mcp-[^']+)'", statement_for_a_run_opened_over_mcp())
    values = [
        SESSION_RUN,
        SESSION_RUN.upper(),
        SESSION_RUN[:-1],
        SESSION_RUN + "0",
        SESSION_RUN + "\n",
        " " + SESSION_RUN,
        "x" + SESSION_RUN,
        "mcp-" + "g" * 40,
        "r-of-another-run",
        "",
    ]
    (row,) = run(
        [],
        "SELECT arrayMap(v -> extract(v, {pattern:String}) != '', {values:Array(String)})"
        " AS accepted",
        {"pattern": pattern, "values": values},
    )
    accepted = [bool(a) for a in row["accepted"]]
    assert accepted == [is_session_run_id(v) for v in values]
    assert accepted[0] and not any(accepted[1:])
