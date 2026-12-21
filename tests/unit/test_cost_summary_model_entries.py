"""cost.summary grouped by `model` books each model an op called its own spend and
tokens, an embedder's under its own name, from the row's `cost_by_model`. A row written
without one (no model call, or a build that does not write the column) keeps its whole
booking under `model`. An op of two models counts in both rows' `ops` and once in
`total_ops`. Scan rows sum the estimated `response_tokens`, an op's once, under its
costliest model; roll-up rows carry none. The statements run on clickhouse-local
against the production table definitions."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.insights.api.models_cost import CostSummaryInput, CostSummaryOutput
from server.insights.app import cost as h
from server.insights.store import cost as cost_store
from server.observability.cost_accumulator import _Accumulator
from tests.fixtures.ledger_rows import event_row, insert_sql, n1_event_row
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# One instant for every row and window of the module, so a run across midnight UTC reads
# the day its rows were written on.
NOW = datetime.now(UTC)
TODAY = NOW.date()


def _escalated() -> _Accumulator:
    # A memory.ask that embeds the query, answers on a cheap model and escalates.
    acc = _Accumulator()
    acc.add_embed("text-embedding-3-large", 20000)
    acc.add_llm("gpt-4.1-mini", 4000, 300)
    acc.add_llm("gpt-4.1", 9000, 800)
    return acc


def _spent(acc: _Accumulator, **fields: Any) -> dict[str, Any]:
    """The row the ledger writes for an op that ran up `acc`, at `NOW` unless `fields`
    name its `ts`."""
    fields.setdefault("ts", NOW)
    return event_row(
        upstream_cost_usd=acc.cost_usd,
        input_tokens=acc.llm_input_tokens,
        output_tokens=acc.llm_output_tokens,
        embedding_tokens=acc.embed_tokens,
        model=acc.dominant_model(),
        llm_calls=acc.llm_calls,
        unpriced_calls=acc.unpriced_calls,
        cost_by_model=acc.breakdown(),
        **fields,
    )


def _client(*rows: dict[str, Any]) -> LocalCH:
    """Both ledger tables holding `rows`, one insert per key set."""
    inserts = [insert_sql("loom.agent_events", [row]) for row in rows]
    return LocalCH(ddl("agent_events"), ddl("agent_events_private"), *inserts)


def _summary(
    monkeypatch: pytest.MonkeyPatch, ch: LocalCH, *, group_by: list[str], **kw: Any
) -> CostSummaryOutput:
    monkeypatch.setattr(h, "get_client", lambda: ch)
    inp = CostSummaryInput.model_validate(
        {
            "org": "acme",
            "namespace": "team-a",
            "from_date": TODAY,
            "to_date": TODAY,
            "group_by": group_by,
            **kw,
        }
    )
    return asyncio.run(h.handle_cost_summary(inp))


def _by_model(out: CostSummaryOutput) -> dict[str, Any]:
    return {row.model: row for row in out.rows}


def test_each_model_of_an_op_keeps_its_own_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    acc = _escalated()
    out = _summary(monkeypatch, _client(_spent(acc)), group_by=["model"])
    rows = _by_model(out)
    assert {model: round(row.cost_usd, 6) for model, row in rows.items()} == {
        "gpt-4.1": 0.0244,
        "text-embedding-3-large": 0.0026,
        "gpt-4.1-mini": 0.00208,
    }
    # The entries add up to the op's stored spend, to the micro-dollar.
    assert round(out.total_cost_usd, 6) == round(acc.cost_usd, 6)
    assert (rows["gpt-4.1"].tokens, rows["gpt-4.1"].embed_tokens) == (9800, 0)
    assert (rows["gpt-4.1-mini"].tokens, rows["gpt-4.1-mini"].embed_tokens) == (4300, 0)
    embedder = rows["text-embedding-3-large"]
    assert (embedder.tokens, embedder.embed_tokens) == (0, 20000)
    # The op counts in each model's row, and once in the totals.
    assert [row.ops for row in out.rows] == [1, 1, 1]
    assert (out.total_ops, out.total_errors) == (1, 0)


def test_a_failed_op_of_two_models_is_one_error(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _summary(
        monkeypatch,
        _client(_spent(_escalated(), success=False, error_code="INTERNAL_ERROR")),
        group_by=["model"],
    )
    assert [row.errors for row in out.rows] == [1, 1, 1]
    assert (out.total_ops, out.total_errors) == (1, 1)


def test_a_row_without_entries_keeps_its_booking_under_its_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    older = n1_event_row(
        ts=NOW,
        model="gpt-4.1",
        llm_calls=1,
        input_tokens=1000,
        output_tokens=100,
        embedding_tokens=300,
        upstream_cost_usd=0.01,
    )
    no_model = event_row(ts=NOW, operation="memory.get")
    out = _summary(monkeypatch, _client(_spent(_escalated()), older, no_model), group_by=["model"])
    rows = _by_model(out)
    assert round(rows["gpt-4.1"].cost_usd, 6) == round(0.0244 + 0.01, 6)
    assert rows["gpt-4.1"].ops == 2
    assert rows["gpt-4.1"].tokens == 9800 + 1100
    # Its embedding tokens stay in its one row, as before.
    assert rows["gpt-4.1"].embed_tokens == 300
    assert (rows[""].ops, rows[""].cost_usd, rows[""].tokens) == (1, 0.0, 0)
    assert out.total_ops == 3


def test_by_day_and_model_each_day_splits_alike(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _summary(monkeypatch, _client(_spent(_escalated())), group_by=["day", "model"])
    assert {(row.day, row.model) for row in out.rows} == {
        (TODAY, "gpt-4.1"),
        (TODAY, "text-embedding-3-large"),
        (TODAY, "gpt-4.1-mini"),
    }
    assert out.total_ops == 1


def test_another_org_namespace_or_day_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    acc = _escalated()
    long_ago = NOW - timedelta(days=40)
    ch = _client(
        _spent(acc, org="rival"),
        _spent(acc, namespace="team-b"),
        _spent(acc, ts=long_ago),
        _spent(acc, agent="agent-b"),
    )
    out = _summary(monkeypatch, ch, group_by=["model"])
    assert [row.ops for row in out.rows] == [1, 1, 1]
    assert out.total_ops == 1
    assert round(out.total_cost_usd, 6) == round(acc.cost_usd, 6)
    assert _summary(monkeypatch, ch, group_by=["model"], agent="agent-c").rows == []


def test_marked_spend_needs_include_marked() -> None:
    # A marked row is kept in the private table.
    marked = insert_sql("loom.agent_events_private", [_spent(_escalated(), mirror_marked=True)])
    ch = LocalCH(ddl("agent_events"), ddl("agent_events_private"), marked)
    scope_where, scope_params = cost_store.namespace_scope("team-a")
    where, params = cost_store.summary_where(
        "acme", TODAY, TODAY, scope_where=scope_where, scope_params=scope_params, filters={}
    )

    def rows(include_marked: bool) -> list[Any]:
        return asyncio.run(
            cost_store.summary_rows(
                where,
                params,
                dims=["model"],
                scan=True,
                include_cache=False,
                include_marked=include_marked,
                unpriced_marked=include_marked,
                groups=None,
                ch=ch,
            )
        )

    assert rows(False) == []
    assert sorted(row["model"] for row in rows(True)) == [
        "gpt-4.1",
        "gpt-4.1-mini",
        "text-embedding-3-large",
    ]


def test_cache_hits_count_once_per_op(monkeypatch: pytest.MonkeyPatch) -> None:
    hit = _spent(_escalated(), args={"out_llm_cache_hits": "2", "out_llm_cache_saved_usd": "0.5"})
    out = _summary(monkeypatch, _client(hit), group_by=["model"])
    rows = _by_model(out)
    assert (rows["gpt-4.1"].cache_hits, rows["gpt-4.1"].cache_saved_usd) == (2, 0.5)
    assert rows["gpt-4.1-mini"].cache_hits == rows["text-embedding-3-large"].cache_hits == 0
    assert (out.cache_hits, out.cache_saved_usd) == (2, 0.5)


def test_scan_rows_sum_response_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _client(
        event_row(ts=NOW, operation="memory.search", response_tokens=300),
        event_row(ts=NOW, operation="memory.search", response_tokens=200),
        event_row(ts=NOW, operation="memory.get", response_tokens=0xFFFFFFFF),
        event_row(ts=NOW, operation="memory.get", response_tokens=0xFFFFFFFF),
    )
    out = _summary(monkeypatch, ch, group_by=["operation", "build_commit"])
    by_op = {row.operation: row for row in out.rows}
    assert by_op["memory.search"].response_tokens == 500
    # Summed as UInt64: two rows at the column's bound do not wrap.
    assert by_op["memory.get"].response_tokens == 2 * 0xFFFFFFFF
    assert {row.response_tokens_basis for row in out.rows} == {"estimated_bytes_by_class"}


def test_by_model_an_op_of_two_models_counts_its_response_tokens_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _summary(
        monkeypatch, _client(_spent(_escalated(), response_tokens=640)), group_by=["model"]
    )
    rows = _by_model(out)
    # Under its costliest model, where its cache hits count too.
    assert rows["gpt-4.1"].response_tokens == 640
    assert rows["gpt-4.1-mini"].response_tokens == rows["text-embedding-3-large"].response_tokens
    assert rows["gpt-4.1-mini"].response_tokens == 0
    assert sum(row.response_tokens or 0 for row in out.rows) == 640


def test_roll_up_rows_carry_no_response_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    async def rolled_up(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [
            {
                "operation": "memory.search",
                "cost_usd": 0.0,
                "tokens": 0,
                "embed_tokens": 0,
                "ops": 3,
                "errors": 0,
                "lat_q": [1.0, 2.0, 3.0],
                "unpriced_ops": 0,
            }
        ]

    monkeypatch.setattr(cost_store, "_rollup_summary_rows", rolled_up)
    out = _summary(monkeypatch, _client(), group_by=["operation"], include_cache=False)
    assert [(row.response_tokens, row.response_tokens_basis) for row in out.rows] == [
        (None, "estimated_bytes_by_class")
    ]


def _unpriced() -> _Accumulator:
    # An op that embeds on a priced model and answers on two the table has no price for.
    acc = _Accumulator()
    acc.add_embed("text-embedding-3-large", 2000)
    acc.add_llm("unpriced-model-x", 4000, 300)
    acc.add_llm("unpriced-model-y", 100, 10)
    return acc


def _scan(ch: LocalCH, *, dims: list[str]) -> list[dict[str, Any]]:
    scope_where, scope_params = cost_store.namespace_scope("team-a")
    where, params = cost_store.summary_where(
        "acme", TODAY, TODAY, scope_where=scope_where, scope_params=scope_params, filters={}
    )
    return asyncio.run(
        cost_store.summary_rows(
            where,
            params,
            dims=dims,
            scan=True,
            include_cache=False,
            include_marked=False,
            unpriced_marked=False,
            groups=None,
            ch=ch,
        )
    )


def test_the_operation_scan_counts_the_ops_with_an_unpriced_call() -> None:
    older = n1_event_row(ts=NOW, operation="memory.search", model="unpriced-model-x", llm_calls=1)
    ch = _client(_spent(_unpriced()), _spent(_escalated()), older)
    rows = {r["operation"]: r for r in _scan(ch, dims=["operation"])}
    assert (rows["memory.ask"]["ops"], rows["memory.ask"]["unpriced_ops"]) == (2, 1)
    # A row written by a build that does not count unpriced calls reads 0.
    assert (rows["memory.search"]["ops"], rows["memory.search"]["unpriced_ops"]) == (1, 0)


def test_by_model_an_op_counts_unpriced_only_under_its_unpriced_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _summary(
        monkeypatch, _client(_spent(_unpriced()), _spent(_escalated())), group_by=["model"]
    )
    assert {model: row.unpriced_ops for model, row in _by_model(out).items()} == {
        "unpriced-model-x": 1,
        "unpriced-model-y": 1,
        "text-embedding-3-large": 0,
        "gpt-4.1": 0,
        "gpt-4.1-mini": 0,
    }
    # The op of two unpriced models is one unpriced op in the totals.
    assert (out.total_ops, out.total_unpriced_ops) == (2, 1)
