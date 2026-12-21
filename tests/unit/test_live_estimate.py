"""A `query` or `search` operation's statement is estimated before it runs, with the run's
parameters: an estimate over the lower of the operation's and the source's ceiling refuses
the call and the statement never runs. Its counts are shown only when every table it
lists, and a view operation's view, is attested free of row policies. A call for its
estimate alone reads no rows, and a `get` or `status` operation sends nothing for it."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.clients import upstream_draw
from server.live.app import broker
from server.live.app.engines import clickhouse
from server.live.domain import outcomes
from server.live.domain.model import Estimate, Leg, LegResult, Limits, Operation, Param
from tests.fixtures.live.clickhouse import (
    ScriptedClient,
    ch_operation,
    clickhouse_registration,
    compact,
    serve,
    source_row,
)
from tests.fixtures.live.registrations import reach

REG = clickhouse_registration()
OP = ch_operation()
HEADER = list(OP.columns)
CEILING = 1_000


def _estimate(table: str, rows: int, *, marks: int = 1, parts: int = 1) -> dict[str, Any]:
    database, name = table.split(".")
    return {"database": database, "table": name, "parts": parts, "rows": rows, "marks": marks}


def _client(
    monkeypatch: pytest.MonkeyPatch,
    *estimate: dict[str, Any],
    attested: tuple[str, ...] = ("db.events",),
    ceiling: int = CEILING,
) -> ScriptedClient:
    """A target whose estimate lists `estimate`, on a source whose ceiling is `ceiling`
    and whose `attested` tables carry no row policy."""
    row = source_row(
        REG,
        attested_objects=list(attested),
        limits_json=json.dumps({"max_execution_s": 60.0, "estimate_max_rows": ceiling}),
    )
    held = ScriptedClient(compact(HEADER, ["2026-01-01", "3"]), estimate=list(estimate))
    return serve(monkeypatch, row, held)


def _leg(op: Operation = OP, **kw: Any) -> Leg:
    return Leg(
        id="c0",
        registration=REG,
        kind="op",
        runner=clickhouse.run_operation,
        operation=op,
        params=kw.pop("params", {"service": "api"}),
        named=True,
        **kw,
    )


async def _run(leg: Leg) -> LegResult:
    [result] = await broker.run([leg], time.monotonic() + 5, reach())
    return result


def _windowed(*, narrows: bool) -> Operation:
    return replace(
        OP,
        body={
            "sql": "SELECT day, count() AS n FROM db.events "
            "WHERE ts >= {start:DateTime} AND ts < {end:DateTime} AND service = {service:String}"
        },
        params=(
            Param("start", "datetime", required=True, pair="end", max_range_s=86_400),
            Param("end", "datetime", required=True, pair="start"),
            Param("service", "string", narrows=narrows),
        ),
    )


async def test_an_estimate_sums_its_tables_and_is_sent_with_the_runs_parameters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(
        monkeypatch,
        _estimate("db.events", 600, marks=3, parts=2),
        _estimate("db.sessions", 50),
        attested=("db.events", "db.sessions"),
    )
    result = await _run(_leg())
    assert result.state == "searched"
    assert result.estimate == Estimate(650, 4, 3, CEILING, True, False)
    [sent] = client.queries
    assert sent["sql"] == "EXPLAIN ESTIMATE " + OP.body["sql"]
    assert sent["parameters"] == {"service": "api"}
    assert sent["settings"]["query_id"].endswith("_0_estimate")
    [run] = client.calls
    assert run["settings"]["query_id"].endswith("_0_run")
    assert sent["settings"]["log_comment"] == run["settings"]["log_comment"]
    assert result.stats is not None and result.stats.upstream_calls == 2


async def test_counts_are_withheld_unless_every_table_is_attested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client(monkeypatch, _estimate("db.events", 600), _estimate("db.sessions", 50))
    result = await _run(_leg())
    assert result.state == "searched"
    assert result.estimate == Estimate(None, None, None, CEILING, True, True)
    assert broker._subject(result, private=False)["estimate"] == {
        "rows": None,
        "marks": None,
        "parts": None,
    }


async def test_a_view_operation_needs_its_view_attested_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row policy on the view itself filters what the estimate of its tables counts."""
    view = replace(OP, body={"view": "db.recent"})
    _client(monkeypatch, _estimate("db.events", 600))
    assert (await _run(_leg(view))).estimate == Estimate(None, None, None, CEILING, True, True)
    _client(monkeypatch, _estimate("db.events", 600), attested=("db.events", "db.recent"))
    assert (await _run(_leg(view))).estimate == Estimate(600, 1, 1, CEILING, True, False)


async def test_an_empty_estimate_is_not_estimable_and_the_statement_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    result = await _run(_leg())
    assert result.state == "searched"
    assert result.estimate == Estimate(None, None, None, CEILING, False, False)
    assert len(client.calls) == 1


async def test_an_estimate_over_the_ceiling_refuses_and_never_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch, _estimate("db.events", CEILING + 1))
    op = _windowed(narrows=True)
    params = {"start": datetime(2026, 12, 1, tzinfo=UTC), "end": datetime(2026, 12, 2, tzinfo=UTC)}
    result = await _run(_leg(op, params={**params, "service": "api"}))
    assert (result.state, result.reason) == ("refused", "estimate_over_budget")
    assert result.rewrite == {
        "text": outcomes.estimate_text(CEILING + 1, CEILING, ["service"]),
        "params": ["service"],
    }
    assert result.estimate is not None and result.estimate.rows == CEILING + 1
    assert client.calls == []
    assert result.stats is not None and result.stats.upstream_calls == 1
    assert broker._breaker(REG).consecutive_failures == 0


async def test_a_refusal_with_no_narrowing_parameter_names_the_time_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client(monkeypatch, _estimate("db.events", CEILING + 1))
    op = _windowed(narrows=False)
    params = {"start": datetime(2026, 12, 1, tzinfo=UTC), "end": datetime(2026, 12, 2, tzinfo=UTC)}
    result = await _run(_leg(op, params={**params, "service": "api"}))
    assert result.reason == "estimate_over_budget"
    assert result.rewrite is not None and result.rewrite["params"] == ["start", "end"]


async def test_withheld_counts_over_the_ceiling_refuse_without_a_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch, _estimate("db.sessions", 5 * CEILING))
    result = await _run(_leg())
    assert result.reason == "estimate_over_budget"
    assert result.estimate == Estimate(None, None, None, CEILING, True, True)
    assert result.rewrite is not None
    assert str(5 * CEILING) not in result.rewrite["text"]
    assert result.rewrite["text"] == outcomes.estimate_text(None, CEILING, [])
    assert client.calls == []


@pytest.mark.parametrize(
    ("own", "source", "ceiling"),
    [(None, 1_000, 1_000), (500, 1_000, 500), (5_000, 1_000, 1_000)],
)
def test_the_ceiling_is_the_lower_of_the_operations_and_the_sources(
    own: int | None, source: int, ceiling: int
) -> None:
    op = replace(OP, estimate_max_rows=own)
    assert clickhouse.estimate_ceiling(op, Limits(estimate_max_rows=source)) == ceiling


async def test_an_estimate_only_call_reads_no_rows_and_is_never_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch, _estimate("db.events", 600))
    cached = replace(OP, cache_ttl_s=60.0)
    alone = await _run(_leg(cached, estimate_only=True))
    assert (alone.state, alone.table) == ("searched", None)
    assert alone.stats is not None and alone.stats.upstream_calls == 1
    assert client.calls == []
    run = await _run(_leg(cached))
    assert run.estimate == alone.estimate
    assert run.table is not None and run.table.rows
    again = await _run(_leg(cached, estimate_only=True))
    assert not again.from_cache and again.table is None
    assert len(client.queries) == 3


@pytest.mark.parametrize("kind", ["get", "status"])
async def test_a_keyed_operation_sends_nothing_for_its_estimate(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """With nothing sent, its breaker learns nothing: a half-open breaker's probe is
    freed for the next call."""
    client = _client(monkeypatch, _estimate("db.events", 5 * CEILING))
    keyed = replace(OP, kind=kind)
    breaker = broker._breaker(REG)
    breaker.state = "HALF_OPEN"
    result = await _run(_leg(keyed, estimate_only=True))
    assert result.estimate == Estimate.unestimated(CEILING)
    assert result.stats is not None and result.stats.upstream_calls == 0
    assert client.queries == [] and client.calls == []
    assert (breaker.state, breaker.probing) == ("HALF_OPEN", False)
    run = await _run(_leg(keyed))
    assert run.state == "searched" and client.queries == []
    assert breaker.state == "CLOSED"


async def test_a_run_draw_the_budget_denies_keeps_the_estimate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The estimate and the run each draw from the upstream budget; a denied second draw
    sends no statement and answers the estimate already taken."""
    client = _client(monkeypatch, _estimate("db.events", 600))
    draws: list[str] = []

    async def second_denied(*args: Any, **_: Any) -> None:
        draws.append(args[0] if args else "")
        if len(draws) > 1:
            raise upstream_draw.BudgetDenied(7.0, datetime.now(UTC), "rate_limited")

    monkeypatch.setattr(upstream_draw, "draw", second_denied)
    result = await _run(_leg())
    assert (result.state, result.retry_after_s) == ("rate_limited", 7)
    assert result.estimate == Estimate(600, 1, 1, CEILING, True, False)
    assert result.stats is not None and result.stats.upstream_calls == 1
    assert len(draws) == 2 and client.calls == []


async def test_an_estimate_the_target_refuses_is_the_legs_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    client.estimate = DatabaseError("Code: 60. DB::Exception: Unknown table expression")
    result = await _run(_leg())
    assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert result.estimate is None
    assert result.stats is not None and result.stats.upstream_calls == 1
    assert client.calls == []
