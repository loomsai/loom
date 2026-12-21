"""Cost.summary reads the once-a-minute roll-up for the window plus the live
tail of agent_events the roll-up has not folded, and the ops with an unpriced
model call, which the roll-up does not keep, in one statement, so a readout is
exact at any instant. CH-free: a fake client records the statements and answers
with merged rows."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError
from server.insights.api.models_cost import CostSummaryInput
from server.insights.app import cost as h
from server.insights.store import cost as cost_store

THIS_MONTH = date(2026, 9, 1)
LAST_MONTH = date(2026, 8, 1)
T = datetime(2026, 8, 20, tzinfo=UTC)
MARK = datetime(2026, 9, 14, 12, tzinfo=UTC)


def _row(operation: str, ops: int) -> dict[str, Any]:
    return {
        "operation": operation,
        "cost_usd": 0.5 * ops,
        "tokens": 0,
        "embed_tokens": 0,
        "ops": ops,
        "errors": 0,
        "lat_q": [1.0, 2.0, 3.0],
        "unpriced_ops": 0,
    }


def _mark(month: date, mark: datetime, since: datetime = T) -> dict[str, Any]:
    return {"is_mark": True, "mark_month": month, "mark": mark, "mark_since": since, "ops": 0}


class _CH:
    """Answers the marks read with `marks` and the summary with `rows` plus the
    sentinels its scan saw (`scanned`, one list per attempt, the last repeats).
    `peak` is the most statements in flight at once."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        marks: list[tuple[date, datetime, datetime]] | None = None,
        scanned: list[list[dict[str, Any]]] | None = None,
    ) -> None:
        self.rows = [{"is_mark": False, **r} for r in rows]
        self.marks = marks if marks is not None else [(THIS_MONTH, MARK, T)]
        self.scanned = scanned or [[_mark(d, m, t) for d, m, t in self.marks]]
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.mark_reads = 0
        self.in_flight = self.peak = 0

    def rollup_calls(self) -> list[str]:
        return [sql for sql, _ in self.calls if "agent_cost_rollup_daily" in sql]

    async def query_one(self, sql, params=None):
        self.mark_reads += 1
        return {"this_month": THIS_MONTH, "marks": list(self.marks)}

    async def query_all(self, sql, params=None, *, external_data=None):
        self.calls.append((" ".join(sql.split()), dict(params or {})))
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        await asyncio.sleep(0)  # the other statements of the read start meanwhile
        self.in_flight -= 1
        if "agent_cost_rollup_daily" not in sql:
            return self.rows
        attempt = min(len(self.rollup_calls()) - 1, len(self.scanned) - 1)
        return self.scanned[attempt] + self.rows


def _run(monkeypatch, ch: _CH, **kw) -> Any:
    monkeypatch.setattr(h, "get_client", lambda: ch)
    inp = CostSummaryInput(
        org="o", namespace="n", from_date=date(2026, 9, 1), to_date=date(2026, 9, 14), **kw
    )
    return asyncio.run(h.handle_cost_summary(inp))


def test_rollup_read_unions_the_live_tail_and_merges(monkeypatch) -> None:
    ch = _CH(
        [
            {
                "operation": "memory.ask",
                "cost_usd": 1.25,
                "tokens": 100,
                "embed_tokens": 3,
                "ops": 7,
                "errors": 1,
                "lat_q": [10.0, 20.0, 30.0],
                "unpriced_ops": 2,
            },
        ]
    )
    out = _run(monkeypatch, ch)
    sql, params = ch.calls[0]
    # the roll-up's states for the window ...
    # ... and the window months' sentinels, in one scan of the table ...
    assert sql.count("FROM loom.agent_cost_rollup_daily") == 1
    assert (
        "FROM loom.agent_cost_rollup_daily WHERE (org = {org:String} AND day BETWEEN "
        "{from_d:Date} AND {to_d:Date} AND namespace = {ns:String}) OR (org = '' AND "
        "namespace = '' AND agent = '' AND operation = '' AND day BETWEEN {last_month:Date} AND {this_month:Date})"
    ) in sql
    assert cost_store.ROLLUP_STATES in sql
    # ... UNION ALL the view's aggregation over the events each month's mark
    # has not passed, after T, UNION ALL the window's ops with an unpriced call
    # (each events leg reads the ordinary/private source union) ...
    assert sql.count("UNION ALL") == 4
    assert "FROM loom.agent_events UNION ALL" in sql
    assert "AND ts > {since:DateTime64(3)}" in sql
    assert "ingested_at > {last_mark:DateTime64(3)}" in sql
    assert "ingested_at > {this_mark:DateTime64(3)}" in sql
    assert params["this_month"] == THIS_MONTH and params["last_month"] == LAST_MONTH
    assert params["this_mark"] == MARK and params["since"] == T
    assert params["last_mark"] == datetime(1970, 1, 1, tzinfo=UTC), "no mark reads from 0"
    assert "toDate(ts) BETWEEN {from_d:Date} AND {to_d:Date}" in sql
    assert cost_store.TAIL_STATES in sql and f"GROUP BY {cost_store.ROLLUP_DIMS}" in sql
    # ... merged once, grouped by the caller's dimension, the sentinels apart and
    # kept by HAVING and LIMIT
    assert sql.count("sumMerge(cost_usd_state)") == 1 and "countMerge(ops_state)" in sql
    assert sql.rstrip().endswith(
        "GROUP BY operation, is_mark, mark_month HAVING ops > 0 OR is_mark "
        "ORDER BY is_mark DESC, ops DESC LIMIT 5002"
    )
    assert "PREWHERE" not in sql
    assert params["ns"] == "n" and sql.count("namespace = {ns:String}") == 3  # every leg scoped
    assert len(out.rows) == 1, "the sentinel is not a row"
    assert out.total_ops == 7 and out.total_errors == 1 and out.total_cost_usd == 1.25
    assert out.rows[0].unpriced_ops == out.total_unpriced_ops == 2
    assert out.rows[0].latency_p95_ms == 20.0
    # The roll-up path lists the group_by values too, and its rows carry no turn fields.
    assert {"operation", "prompt_id", "run_id", "session_id"} <= set(out.group_by_values)
    assert (out.rows[0].calls, out.rows[0].top_ops, out.rows[0].prompt_id) == (None, None, None)


def test_every_filter_reaches_every_leg(monkeypatch) -> None:
    ch = _CH([])
    _run(monkeypatch, ch, agent="a", operation="memory.set", group_by=["namespace", "day"])
    sql, params = ch.calls[0]
    for pred in ("agent = {agent:String}", "operation = {op:String}"):
        assert sql.count(pred) == 3, pred
    assert params["agent"] == "a" and params["op"] == "memory.set"
    assert "GROUP BY namespace, day, is_mark, mark_month HAVING ops > 0 OR is_mark" in sql


def test_events_only_dimensions_keep_the_direct_scan(monkeypatch) -> None:
    ch = _CH([])
    _run(monkeypatch, ch, group_by=["model"])
    sql, _ = ch.calls[0]
    assert "agent_cost_rollup_daily" not in sql and sql.count("UNION ALL") == 1
    assert "FROM loom.agent_events_private)" in sql
    assert "FROM loom.agent_events" in sql


def test_process_dimensions_scan_events_and_name_the_writer(monkeypatch) -> None:
    """`instance_label` / `build_commit` group the spend
    by the PROCESS that wrote the row (the deployment against each bench
    server); they live only on agent_events, so the read is the direct scan,
    and a filter on the label reaches the WHERE."""
    ch = _CH(
        [
            {
                "instance_label": "deploy:web:blue",
                "build_commit": "f679c4076",
                "cost_usd": 0.2,
                "tokens": 10,
                "embed_tokens": 0,
                "ops": 5,
                "errors": 0,
                "lat_q": [1.0, 2.0, 3.0],
                "unpriced_ops": 0,
            },
            {
                "instance_label": "iso:w6m1:7864",
                "build_commit": "",
                "cost_usd": 40.0,
                "tokens": 900,
                "embed_tokens": 0,
                "ops": 1949,
                "errors": 0,
                "lat_q": [1.0, 2.0, 3.0],
                "unpriced_ops": 2,
            },
        ]
    )
    out = _run(monkeypatch, ch, group_by=["instance_label", "build_commit"])
    sql, _params = ch.calls[0]
    assert "agent_cost_rollup_daily" not in sql and "FROM loom.agent_events" in sql
    assert "GROUP BY instance_label, build_commit HAVING ops > 0 ORDER BY" in sql
    assert [r.instance_label for r in out.rows] == ["deploy:web:blue", "iso:w6m1:7864"]
    assert out.rows[0].build_commit == "f679c4076" and out.total_cost_usd == 40.2
    # The scan counts the unpriced ops itself: no other statement runs.
    assert len(ch.calls) == 1 and out.total_unpriced_ops == 2

    ch2 = _CH([])
    _run(monkeypatch, ch2, instance_label="deploy:web:blue")
    sql2, params2 = ch2.calls[0]
    assert "agent_cost_rollup_daily" not in sql2
    assert "instance_label = {ilabel:String}" in sql2 and params2["ilabel"] == "deploy:web:blue"


def test_marks_that_moved_between_the_reads_run_the_statement_again(monkeypatch) -> None:
    """A refresh landed between the marks read and the scan: the scan's marks
    differ from the parameters, so the statement runs again."""
    later = datetime(2026, 9, 14, 12, 1, tzinfo=UTC)
    ch = _CH(
        [_row("memory.ask", 2)],
        scanned=[[_mark(THIS_MONTH, later)], [_mark(THIS_MONTH, MARK)]],
    )
    out = _run(monkeypatch, ch)
    assert len(ch.rollup_calls()) == 2 and ch.mark_reads == 2
    assert out.total_ops == 2


def test_a_month_the_scan_saw_that_the_marks_read_did_not_runs_again(monkeypatch) -> None:
    ch = _CH(
        [], scanned=[[_mark(THIS_MONTH, MARK), _mark(LAST_MONTH, MARK)], [_mark(THIS_MONTH, MARK)]]
    )
    _run(monkeypatch, ch)
    assert len(ch.rollup_calls()) == 2


def test_marks_that_keep_moving_answer_unavailable(monkeypatch) -> None:
    ch = _CH([], scanned=[[_mark(THIS_MONTH, datetime(2026, 9, 14, 13, tzinfo=UTC))]])
    with pytest.raises(BackendUnavailableError):
        _run(monkeypatch, ch)
    assert len(ch.rollup_calls()) == cost_store.SUMMARY_ATTEMPTS == 3


def test_the_limit_counts_data_rows_only(monkeypatch) -> None:
    rows = [_row(f"op{i}", 1) for i in range(5001)]
    ch = _CH(rows, marks=[(THIS_MONTH, MARK, T), (LAST_MONTH, MARK, T)])
    out = _run(monkeypatch, ch)
    assert len(out.rows) == 5000


def test_the_rollup_statement_counts_unpriced_ops_by_the_callers_keys(monkeypatch) -> None:
    ch = _CH([{**_row("memory.ask", 4), "day": date(2026, 9, 3), "unpriced_ops": 3}])
    out = _run(monkeypatch, ch, agent="a", group_by=["day", "operation"], include_cache=False)
    ((sql, _),) = ch.calls
    # The third leg counts in the window and the caller's filters, grouped by the
    # caller's keys alone, each other key of the grain a constant set outside the
    # filter, and adds no state: the outer GROUP BY, HAVING and LIMIT take it in.
    assert (
        f"SELECT org, '' AS namespace, '' AS agent, day, operation, {cost_store._NO_STATES}, "
        "toDateTime64(0, 3) AS ingested_hwm, toDateTime64(0, 3) AS ts_hwm, unpriced FROM ( "
        "SELECT org, toDate(ts) AS day, operation, count() AS unpriced FROM "
    ) in sql
    assert (
        "toDate(ts) BETWEEN {from_d:Date} AND {to_d:Date} AND unpriced_calls > 0 "
        "AND mirror_marked = 0 AND namespace = {ns:String} AND agent = {agent:String} "
        "GROUP BY org, day, operation ) )"
    ) in sql
    assert sql.count("toUInt64(0) AS unpriced") == 2 and "sum(unpriced) AS unpriced_ops" in sql
    assert [(r.operation, r.unpriced_ops) for r in out.rows] == [("memory.ask", 3)]
    assert out.total_unpriced_ops == 3


def test_without_dimensions_the_unpriced_leg_groups_by_org_alone(monkeypatch) -> None:
    ch = _CH([])
    _run(monkeypatch, ch, group_by=[], include_cache=False)
    ((sql, _),) = ch.calls
    assert "SELECT org, '' AS namespace, '' AS agent, toDate(0) AS day, '' AS operation" in sql
    assert "SELECT org, count() AS unpriced FROM " in sql and "GROUP BY org ) )" in sql


@pytest.mark.parametrize("operator", [False, True])
def test_a_marked_request_counts_as_unpriced_for_a_platform_admin_only(
    monkeypatch, operator: bool
) -> None:
    """A namespace-day total folds a marked request's spend and ops in for every reader,
    but its model goes to a platform admin alone, and so does its unpriced count."""
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    auth = AuthInfo(
        subject="reader",
        org="o",
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN if operator else Role.VIEWER,),
        is_service_account=False,
    )
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)
    ch = _CH([{**_row("memory.ask", 4), "namespace": "n", "day": date(2026, 9, 3)}])
    _run(monkeypatch, ch, group_by=["namespace", "day"], include_cache=False)
    ((sql, _),) = ch.calls
    assert "countMerge(marked_ops_state)" in sql
    assert ("unpriced_calls > 0 AND mirror_marked = 0" in sql) is not operator


def test_the_cache_read_runs_beside_the_rollup(monkeypatch) -> None:
    ch = _CH([])
    _run(monkeypatch, ch)
    assert len(ch.calls) == ch.peak == 2
