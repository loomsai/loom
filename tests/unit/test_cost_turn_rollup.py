"""cost.summary grouped by `prompt_id`, `run_id` or `session_id` gives one row per
declared turn, run or session, from one events scan: its calls, the reads among them
that found nothing, its estimated response tokens, Loom time and provider waits, the
time from its first call's start to the end of its first read that returned items, and
its ten most frequent ops. Rows with no id ('' or '-'), an older build's among them, form
one undeclared group ''. A turn dimension is the only dimension, over at most 31 days.
The statement cases run on clickhouse-local against the production table definitions
and skip without the `clickhouse` binary; the rest use a fake client."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import Any, get_args

import pytest
from pydantic import ValidationError

from server.insights.api.models_cost import (
    TURN_DIMS,
    CostSummaryInput,
    CostSummaryOutput,
    GroupDim,
)
from server.insights.app import cost as h
from server.insights.store import cost as cost_store
from server.operations.registry import ALL_OPERATIONS
from tests.fixtures.ledger_rows import event_row, insert_sql, n1_event_row
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

FROM = date(2026, 9, 1)
TO = date(2026, 9, 14)
real_sql = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _input(**kw: Any) -> CostSummaryInput:
    return CostSummaryInput.model_validate(
        {"org": "acme", "namespace": "team-a", "from_date": FROM, "to_date": TO, **kw}
    )


def _group(turn_key: str, **kw: Any) -> dict[str, Any]:
    """A `turn_rows` row of one call, with `kw` over it."""
    return {
        "turn_key": turn_key,
        "start_ms": 1_000,
        "evidence_ms": 0,
        "evidence_calls": 0,
        "ops": 1,
        "calls": 1,
        "calls_empty": 0,
        "errors": 0,
        "cost_usd": 0.0,
        "tokens": 0,
        "embed_tokens": 0,
        "response_tokens": 0,
        "provider_wait_ms": 0.0,
        "loom_ms": 0.0,
        "lat_q": [1.0, 2.0, 3.0],
        "unpriced_ops": 0,
        "op_counts": (["memory.search"], [1]),
        **kw,
    }


class _CH:
    """Answers every statement with `rows` and records each one."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.calls.append((" ".join(sql.split()), dict(params or {})))
        return self.rows

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        raise AssertionError("a turn summary reads no roll-up marks")


def _summary(monkeypatch: pytest.MonkeyPatch, ch: Any, **kw: Any) -> CostSummaryOutput:
    monkeypatch.setattr(h, "get_client", lambda: ch)
    return asyncio.run(h.handle_cost_summary(_input(**kw)))


def test_a_turn_dimension_rolls_up_alone() -> None:
    with pytest.raises(ValidationError) as refused:
        _input(group_by=["prompt_id", "day"])
    assert [e["msg"] for e in refused.value.errors()] == [
        "Value error, group_by: prompt_id, run_id and session_id roll up alone; "
        "send one of them as the only dimension"
    ]
    assert _input(group_by=["session_id"]).group_by == ["session_id"]
    with pytest.raises(ValidationError) as unknown:
        _input(group_by=["turn", "nope"])
    assert len(unknown.value.errors()) == 1


def test_a_turn_dimension_covers_at_most_31_days() -> None:
    with pytest.raises(ValidationError) as refused:
        _input(group_by=["run_id"], from_date=FROM, to_date=FROM + timedelta(days=31))
    assert [e["msg"] for e in refused.value.errors()] == [
        "Value error, group_by: prompt_id, run_id and session_id cover at most 31 days; "
        "narrow from_date and to_date"
    ]
    assert _input(group_by=["run_id"], to_date=FROM + timedelta(days=30)).group_by == ["run_id"]
    wide = _input(group_by=["operation"], to_date=FROM + timedelta(days=89))
    assert wide.group_by == ["operation"]


def test_a_turn_dimension_reads_no_measures() -> None:
    with pytest.raises(ValidationError) as refused:
        _input(group_by=["prompt_id"], measures=["compute"])
    assert [e["msg"] for e in refused.value.errors()] == [
        "Value error, measures: a summary by prompt_id, run_id or session_id reads none; "
        "leave measures empty"
    ]
    assert _input(group_by=["namespace"], measures=["compute"]).measures == ["compute"]


def test_every_answer_lists_the_values_this_build_accepts(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.auth.context import OrgScopeFilter

    by_turn = _summary(monkeypatch, _CH([]), group_by=["prompt_id"])
    assert by_turn.group_by_values == list(get_args(GroupDim))
    assert set(TURN_DIMS) <= set(by_turn.group_by_values)

    async def nothing(org: str) -> OrgScopeFilter:
        return OrgScopeFilter(accessible=False, where="", params={})

    monkeypatch.setattr("server.auth.context.resolve_org_scope", nothing)
    unread = _summary(monkeypatch, _CH([]), namespace=None, group_by=["prompt_id"])
    assert unread.group_by_values == by_turn.group_by_values
    # An answer without the field (a build that lists none) offers none.
    assert (
        CostSummaryOutput.model_validate(
            {"rows": [], "total_ops": 0, "total_errors": 0, "total_cost_usd": 0.0}
        ).group_by_values
        == []
    )


@pytest.mark.parametrize("dim", TURN_DIMS)
@pytest.mark.parametrize("include_cache", [False, True])
def test_the_statement_groups_by_the_folded_id(dim: str, include_cache: bool) -> None:
    ch = _CH([])
    where = " AND namespace = {ns:String}"
    params = {"org": "acme", "from_d": FROM, "to_d": TO, "ns": "team-a"}
    asyncio.run(
        cost_store.turn_rows(
            where, params, dim=dim, include_cache=include_cache, include_marked=False, ch=ch
        )
    )
    ((sql, sent),) = ch.calls
    assert f"SELECT if({dim} IN ('', '-'), '', {dim}) AS turn_key" in sql
    assert "GROUP BY turn_key ORDER BY turn_key = '' DESC, start_ms DESC LIMIT 5000" in sql
    assert "WHERE org = {org:String} AND toDate(ts) BETWEEN {from_d:Date} AND {to_d:Date}" in sql
    assert "AND mirror_marked = 0 AND namespace = {ns:String} GROUP BY" in sql
    assert (cost_store.CACHE_SELECT in sql) is include_cache
    assert sent == {**params, "read_ops": list(cost_store.READ_OPS)}


def test_a_marked_reader_reads_marked_rows_and_no_other_dimension_is_grouped() -> None:
    ch = _CH([])
    asyncio.run(
        cost_store.turn_rows(
            "", {}, dim="session_id", include_cache=False, include_marked=True, ch=ch
        )
    )
    assert "BETWEEN {from_d:Date} AND {to_d:Date} GROUP BY turn_key" in ch.calls[0][0]
    with pytest.raises(AssertionError):
        asyncio.run(
            cost_store.turn_rows(
                "", {}, dim="namespace", include_cache=False, include_marked=False, ch=ch
            )
        )


def test_a_four_call_turn_with_one_empty_call(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _group(
        "t-1",
        start_ms=1_000,
        evidence_ms=1_450,
        evidence_calls=2,
        ops=4,
        calls=4,
        calls_empty=1,
        response_tokens=310,
        op_counts=(["memory.get", "memory.search"], [1, 3]),
    )
    out = _summary(monkeypatch, _CH([row]), group_by=["prompt_id"])
    (turn,) = out.rows
    assert (turn.prompt_id, turn.calls, turn.calls_empty) == ("t-1", 4, 1)
    assert turn.first_evidence_ms == 450
    assert turn.response_tokens == 310
    assert turn.response_tokens_basis == "estimated_bytes_by_class"
    assert (turn.run_id, turn.session_id, turn.day, turn.operation) == (None, None, None, None)


def test_the_undeclared_group_counts_and_has_no_evidence_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        _group("t-1", ops=2, calls=2, cost_usd=0.25, evidence_ms=1_200, evidence_calls=1),
        _group("", ops=5, calls=4, errors=1, cost_usd=0.5, unpriced_ops=2, evidence_calls=3),
    ]
    out = _summary(monkeypatch, _CH(rows), group_by=["session_id"])
    declared, undeclared = out.rows
    assert declared.session_id == "t-1" and declared.first_evidence_ms == 200
    assert undeclared.session_id == "" and undeclared.first_evidence_ms is None
    assert (undeclared.ops, undeclared.calls, undeclared.unpriced_ops) == (5, 4, 2)
    assert (out.total_ops, out.total_errors, out.total_unpriced_ops) == (7, 1, 2)
    assert out.total_cost_usd == 0.75


def test_a_turn_with_no_finding_read_has_no_evidence_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # minIf answers 0 when no row matches: the count, not the time, says none did.
    out = _summary(monkeypatch, _CH([_group("t-1")]), group_by=["prompt_id"])
    assert out.rows[0].first_evidence_ms is None


def test_top_ops_keeps_ten_by_count_then_name(monkeypatch: pytest.MonkeyPatch) -> None:
    ops = [f"op.{c}" for c in "abcdefghijkl"]
    counts = [1, 5, 2, 5, 3, 1, 4, 2, 9, 1, 2, 7]
    out = _summary(
        monkeypatch, _CH([_group("t-1", op_counts=(ops, counts))]), group_by=["prompt_id"]
    )
    top = [(c.op, c.n) for c in out.rows[0].top_ops or []]
    assert top == [
        ("op.i", 9),
        ("op.l", 7),
        ("op.b", 5),
        ("op.d", 5),
        ("op.g", 4),
        ("op.e", 3),
        ("op.c", 2),
        ("op.h", 2),
        ("op.k", 2),
        ("op.a", 1),
    ]


def test_times_round_and_start_in_utc(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _group("r-1", start_ms=1_789_000_000_123, loom_ms=12.6, provider_wait_ms=40.4)
    (turn,) = _summary(monkeypatch, _CH([row]), group_by=["run_id"]).rows
    assert (turn.loom_ms, turn.provider_wait_ms) == (13, 40)
    assert turn.started_at == datetime(2026, 9, 10, 0, 26, 40, 123000, tzinfo=UTC)
    assert turn.started_at.tzinfo is UTC


def test_a_turn_dimension_reads_the_turn_scan_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*_: Any, **__: Any) -> Any:
        raise AssertionError("the turn path reads no other summary")

    monkeypatch.setattr(cost_store, "summary_rows", never)
    monkeypatch.setattr(cost_store, "ask_cache_totals", never)
    ch = _CH([_group("t-1", cache_hits=2, cache_saved_usd=0.1234567)])
    out = _summary(monkeypatch, ch, group_by=["prompt_id"])
    assert len(ch.calls) == 1 and "AS turn_key" in ch.calls[0][0]
    assert (out.cache_hits, out.cache_saved_usd) == (2, 0.123457)


def test_each_read_op_is_a_registered_read_only_op() -> None:
    by_name = {op.name: op for op in ALL_OPERATIONS}
    assert [n for n in cost_store.READ_OPS if not (n in by_name and by_name[n].read_only)] == []


# The statement on clickhouse-local. One fixed instant for every row and window of these
# cases: the statement takes its window as parameters, so no case reads the wall clock.
NOW = datetime(2026, 9, 10, 12, tzinfo=UTC)
TODAY = NOW.date()


def _local(*rows: dict[str, Any]) -> LocalCH:
    inserts = [insert_sql("loom.agent_events", [row]) for row in rows]
    return LocalCH(ddl("agent_events"), ddl("agent_events_private"), *inserts)


def _call(at_ms: int, latency_ms: int, **fields: Any) -> dict[str, Any]:
    """A ledger row of a call that ended `at_ms` after `NOW` and took `latency_ms`."""
    return event_row(ts=NOW + timedelta(milliseconds=at_ms), latency_ms=latency_ms, **fields)


def _local_summary(
    monkeypatch: pytest.MonkeyPatch, ch: LocalCH, dim: str = "prompt_id"
) -> CostSummaryOutput:
    monkeypatch.setattr(h, "get_client", lambda: ch)
    inp = CostSummaryInput(
        org="acme", namespace="team-a", from_date=TODAY, to_date=TODAY, group_by=[dim]
    )
    return asyncio.run(h.handle_cost_summary(inp))


@real_sql
def test_a_turns_calls_empties_and_first_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    turn = {"prompt_id": "t-1", "operation": "memory.search"}
    ch = _local(
        # The first call starts at 100 ms and finds nothing; the second ends first with a hit.
        _call(400, 300, args={"out_hits": "0"}, **turn),
        _call(700, 200, args={"out_hits": "2", "out_provider_wait_ms": "50"}, **turn),
        _call(900, 100, args={"out_section_hits": "3"}, prompt_id="t-1", operation="search.query"),
        _call(1_000, 50, args={"out_found": "false"}, prompt_id="t-1", operation="memory.get"),
        _call(1_100, 10, args={"out_hits": "4"}, prompt_id="t-1", operation="grants.list"),
    )
    (row,) = _local_summary(monkeypatch, ch).rows
    assert row.prompt_id == "t-1"
    assert (row.ops, row.calls, row.calls_empty) == (5, 5, 2)
    assert row.first_evidence_ms == 700 - 100
    assert row.started_at == NOW + timedelta(milliseconds=100)
    assert (row.provider_wait_ms, row.loom_ms) == (50, 660 - 50)
    assert [(c.op, c.n) for c in row.top_ops or []] == [
        ("memory.search", 2),
        ("grants.list", 1),
        ("memory.get", 1),
        ("search.query", 1),
    ]


@real_sql
def test_admin_and_listing_reads_are_neither_evidence_nor_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _local(
        _call(100, 10, prompt_id="t-1", operation="grants.list", args={"out_hits": "3"}),
        _call(200, 10, prompt_id="t-1", operation="namespace.audit", args={"out_hits": "0"}),
        # A read whose answer records no outcome counts as neither.
        _call(300, 10, prompt_id="t-1", operation="knowledge.grep"),
    )
    (row,) = _local_summary(monkeypatch, ch).rows
    assert (row.calls, row.calls_empty, row.first_evidence_ms) == (3, 0, None)


@real_sql
def test_a_failed_read_and_a_worker_row_are_no_call_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _local(
        _call(
            100,
            10,
            prompt_id="t-1",
            operation="memory.get",
            args={"out_found": "true"},
            success=False,
            error_code="INTERNAL_ERROR",
        ),
        _call(200, 10, prompt_id="t-1", operation="worker.extraction_queue", kind="worker"),
    )
    (row,) = _local_summary(monkeypatch, ch).rows
    assert (row.ops, row.calls, row.errors, row.first_evidence_ms) == (2, 1, 1, None)


@real_sql
def test_loom_time_and_provider_waits_sum_the_calls_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _local(
        _call(300, 300, prompt_id="t-1", args={"out_provider_wait_ms": "100"}),
        # The extraction pass the call started: its latency spans its own model calls.
        _call(900, 500, prompt_id="t-1", operation="worker.extraction_queue", kind="worker"),
    )
    (row,) = _local_summary(monkeypatch, ch).rows
    assert (row.ops, row.calls, row.provider_wait_ms, row.loom_ms) == (2, 1, 100, 200)


@real_sql
def test_rows_with_no_id_and_an_older_builds_rows_form_one_undeclared_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _local(
        _call(100, 10, args={"out_hits": "1"}, operation="memory.search"),
        # A build that predates the turn columns stores none: they read ''.
        n1_event_row(ts=NOW + timedelta(milliseconds=200), latency_ms=10),
        _call(300, 10, prompt_id="t-1"),
        _call(400, 10, prompt_id="t-2"),
    )
    out = _local_summary(monkeypatch, ch)
    groups = {r.prompt_id: r for r in out.rows}
    assert (groups[""].ops, groups[""].calls, groups[""].first_evidence_ms) == (2, 2, None)
    # The undeclared group first though it started first, then the most recently started.
    assert [r.prompt_id for r in out.rows] == ["", "t-2", "t-1"]
    # A cap drops the declared groups that started first, never the undeclared one.
    monkeypatch.setattr(cost_store, "SUMMARY_LIMIT", 2)
    assert [r.prompt_id for r in _local_summary(monkeypatch, ch).rows] == ["", "t-2"]


@real_sql
def test_a_session_named_by_the_sentinel_is_undeclared(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _local(
        _call(100, 10, session_id="s-1"),
        _call(200, 10, session_id="-"),
        _call(300, 10, session_id=""),
    )
    out = _local_summary(monkeypatch, ch, dim="session_id")
    assert sorted((r.session_id, r.ops) for r in out.rows) == [("", 2), ("s-1", 1)]


@real_sql
def test_a_turn_sums_only_its_rows_in_the_window_and_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _local(
        _call(100, 10, prompt_id="t-1", response_tokens=40, upstream_cost_usd=0.25),
        _call(200, 10, prompt_id="t-1", namespace="team-b", upstream_cost_usd=9),
        _call(300, 10, prompt_id="t-1", org="other", upstream_cost_usd=9),
        event_row(ts=NOW - timedelta(days=2), prompt_id="t-1", upstream_cost_usd=9),
    )
    (row,) = _local_summary(monkeypatch, ch).rows
    assert (row.ops, row.response_tokens, round(row.cost_usd, 6)) == (1, 40, 0.25)
