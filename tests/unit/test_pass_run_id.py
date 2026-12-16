"""The ids of the rows the curator's worker writes, a pass's and a request's: each
shape in Python (`is_pass_run_id`, `is_request_run_id`, `is_curator_run_id`), the same
shapes in the SQL predicates that keep those rows out of the reads that count an
agent's work (`NOT_A_CURATOR_ROW`) and a request's row out of every listing
(`NOT_A_REQUEST`), and those reads run on clickhouse-local against the real
`loom.agent_runs`."""

from __future__ import annotations

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.tasks.domain.session_runs import (
    is_curator_run_id,
    is_pass_run_id,
    is_request_run_id,
    request_filed_s,
    request_run_id,
    session_run_id,
)
from server.tasks.store import runs as runs_store
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

PASS = "cur-1234567890"
REQUEST = "curq-1234567890"
# Ids that are not a request's, each one edit away from the shape.
NOT_REQUESTS = [
    "curq-123",
    "curq-12345678901",
    "CURQ-1234567890",
    "curq-123456789a",
    "curq-" + "٣" * 10,  # ten Arabic-Indic digits, which `\d` takes
    "curq_1234567890",
    "curqq-1234567890",
    "xcurq-1234567890",
    " " + REQUEST,
    REQUEST + "\n",
]
# Ids that are not a pass's, each one edit away from the shape or a server-made id.
NOT_PASSES = [
    "cur-123",
    "cur-12345678901",
    "CUR-1234567890",
    "cur-123456789",
    "cur-123456789a",
    "cur-" + "\u0663" * 10,  # ten Arabic-Indic digits, which `\d` takes
    "cur_1234567890",
    "xcur-1234567890",
    " " + PASS,
    PASS + " ",
    PASS + "\n",
    session_run_id("o", "sa:a", "s"),
    "r-of-an-agent",
    "",
]


def test_the_pass_id_shape_is_exact() -> None:
    """`cur-` and ten digits, nothing else. A looser shape would refuse an agent's own
    run id (`cur-123`), and a shape that took a session's id would refuse a caller's
    `run.complete` and `run.grade` on its MCP session's run."""
    assert is_pass_run_id(PASS)
    assert is_pass_run_id("cur-0000000000")
    assert [v for v in NOT_PASSES if is_pass_run_id(v)] == []


def test_the_request_id_shape_is_exact() -> None:
    """`curq-` and ten digits, nothing else, and no pass's shape: a looser shape would
    hide an agent's own run from `run.get`, and a request read as a pass would move
    the scheduled cadence."""
    assert is_request_run_id(REQUEST)
    assert request_run_id(1234567890) == REQUEST and request_filed_s(REQUEST) == 1234567890
    assert request_run_id(7) == "curq-0000000007"
    assert [v for v in [PASS, *NOT_REQUESTS, *NOT_PASSES] if is_request_run_id(v)] == []
    assert not is_pass_run_id(REQUEST)
    assert is_curator_run_id(REQUEST) and is_curator_run_id(PASS)
    assert [v for v in [*NOT_REQUESTS, *NOT_PASSES] if is_curator_run_id(v)] == []
    # A request's id is outside the range the pass statement reads.
    assert not (PASS <= REQUEST < "cur.") and "curq-" <= REQUEST < "curq."


def _dropped(predicate: str, values: list[str]) -> list[bool]:
    """Which of `values` the SQL `predicate` leaves out."""
    (row,) = run(
        [],
        "SELECT arrayMap(run_id -> NOT (" + predicate + "), {values:Array(String)}) AS dropped",
        {"values": values},
    )
    return [bool(d) for d in row["dropped"]]


@needs_clickhouse
def test_each_predicate_drops_the_ids_its_python_rule_accepts() -> None:
    """`NOT_A_CURATOR_ROW` and `is_curator_run_id`, and `NOT_A_REQUEST` and
    `is_request_run_id`, are one rule in two engines: an id the handlers refuse and the
    reads keep, or the reverse, is a worker's row a caller can grade or list, or an
    agent's run no report counts."""
    values = [PASS, REQUEST, *NOT_PASSES, *NOT_REQUESTS]
    curator = _dropped(runs_store.NOT_A_CURATOR_ROW, values)
    assert curator == [is_curator_run_id(v) for v in values]
    assert curator[:2] == [True, True] and not any(curator[2:])
    request = _dropped(runs_store.NOT_A_REQUEST, values)
    assert request == [is_request_run_id(v) for v in values]
    assert request[:2] == [False, True] and not any(request[2:])


def _run_row(run_id: str, started_at: str) -> str:
    return (
        "INSERT INTO loom.agent_runs (org, namespace, agent, run_id, goal, status,"
        f" started_at, version) VALUES ('o', 'n', 'a', '{run_id}', 'g', 'completed',"
        f" '{started_at}', 1)"
    )


def _ledger() -> LocalCH:
    """A namespace with an agent's closed run, a newer curator pass and a request for
    opinions newer still."""
    return LocalCH(
        ddl("agent_runs"),
        _run_row("r-of-an-agent", "2026-01-01 00:00:00.000"),
        _run_row(PASS, "2026-01-02 00:00:00.000"),
        _run_row(REQUEST, "2026-01-03 00:00:00.000"),
    )


@needs_clickhouse
@pytest.mark.asyncio
async def test_the_tally_counts_no_pass() -> None:
    """A pass or a request counted here is a run `namespace.inventory` reports that no
    agent made, dated by the worker's row."""
    count, latest = await runs_store.run_tally(_ledger(), "o", "n", scope=WHOLE_NAMESPACE)
    assert count == 1
    assert str(latest).startswith("2026-01-01")


@needs_clickhouse
@pytest.mark.asyncio
async def test_the_newest_run_heads_hold_no_pass() -> None:
    heads = await runs_store.recent_run_heads(_ledger(), "o", "n", where=[], params={}, limit=10)
    assert [h["run_id"] for h in heads] == ["r-of-an-agent"]


@needs_clickhouse
@pytest.mark.asyncio
async def test_the_ungraded_page_holds_no_pass_and_the_plain_page_serves_it() -> None:
    """The predicate of both shapes is on the ungraded filter only: `run.list` without
    it still serves a pass to whoever may read the namespace's runs. A request's row is
    in neither page, by the predicate `run.list` adds to every listing and count."""
    ch = _ledger()
    ungraded = ["grade = ''", runs_store.NOT_A_CURATOR_ROW]

    async def page(where: list[str]) -> list[str]:
        rows = await runs_store.list_runs(
            ch, "o", "n", where=where, params={}, limit=10, offset=0, order_by="started_desc"
        )
        return [str(r["run_id"]) for r in rows]

    assert await page(ungraded) == ["r-of-an-agent"]
    assert await runs_store.count_runs(ch, "o", "n", where=ungraded, params={}) == 1
    plain = [runs_store.NOT_A_REQUEST]
    assert await page(plain) == [PASS, "r-of-an-agent"]
    assert await runs_store.count_runs(ch, "o", "n", where=plain, params={}) == 2


@pytest.mark.asyncio
async def test_run_list_adds_the_request_predicate_to_every_listing_and_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A listing without the predicate serves a request's ids and hash prefixes to
    every viewer of the namespace, and a count without it disagrees with the page."""
    from server.tasks.api.models_run import RunListInput
    from server.tasks.app import run as run_app

    seen: list[list[str]] = []

    async def list_runs(ch: object, org: str, ns: str, *, where: list[str], **_: object) -> list:
        seen.append(where)
        return []

    async def count_runs(ch: object, org: str, ns: str, *, where: list[str], **_: object) -> int:
        seen.append(where)
        return 0

    monkeypatch.setattr(run_app, "get_client", lambda: None)
    monkeypatch.setattr(runs_store, "list_runs", list_runs)
    monkeypatch.setattr(runs_store, "count_runs", count_runs)
    for filters in ({}, {"grade": "ungraded"}, {"agent": "loom-curator", "q": "curq"}):
        await run_app.handle_run_list(RunListInput(org="o", namespace="n", **filters))
    assert len(seen) == 6
    assert all(runs_store.NOT_A_REQUEST in where for where in seen)
