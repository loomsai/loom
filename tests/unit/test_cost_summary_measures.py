"""cost.summary reads its measures only when asked, over the summary's own scope, and
prices the read as the `measures` shape. Grouped by namespace each row holds its
namespace's storage, index memory and CPU seconds, and a namespace that holds bytes but
made no call gains a row of zero ops; the totals sum them, the CPU with each call once
whatever the grouping, from the same read. With a unit price set every row and
the total that hold a priced measure carry an estimate, and the answer says so."""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any

import pytest

from server.auth import context
from server.insights.api.models_cost import (
    CostSummaryInput,
    CostSummaryOutput,
    GroupDim,
    Measure,
)
from server.insights.app import cost as h
from server.insights.domain.usage_measures import GIB
from server.insights.store import cost as cost_store
from server.insights.store import usage_measures
from server.observability.budget_shape import current_budget_shape
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings

FROM, TO = date(2026, 3, 1), date(2026, 3, 30)


def _row(**dims: Any) -> dict[str, Any]:
    return {
        **dims,
        "ops": 2,
        "errors": 0,
        "tokens": 10,
        "embed_tokens": 0,
        "cost_usd": 0.5,
        "lat_q": [1.0, 2.0, 3.0],
        "unpriced_ops": 0,
        "primary_ops": 2,
        "primary_errors": 0,
        "primary_unpriced_ops": 0,
    }


class _Reads:
    """The store's reads, each recorded: the ledger rows, storage, CPU and its first day."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.rows = rows
        monkeypatch.setattr(h, "get_client", lambda: object())
        monkeypatch.setattr(cost_store, "summary_rows", self.summary_rows)
        monkeypatch.setattr(cost_store, "ask_cache_totals", self.cache_totals)
        monkeypatch.setattr(usage_measures, "storage_by_namespace", self.storage)
        monkeypatch.setattr(usage_measures, "compute_rows", self.compute)
        monkeypatch.setattr(usage_measures, "compute_from", self.compute_from)
        monkeypatch.setattr(h, "_index_memory", self.index)

    async def summary_rows(self, where: str, params: dict[str, Any], **kw: Any) -> list[Any]:
        self.calls.append(("rows", kw["dims"]))
        return [dict(r) for r in self.rows]

    async def cache_totals(self, where: str, params: dict[str, Any], **_: Any) -> tuple[int, float]:
        return 0, 0.0

    async def storage(self, org: str, scope_sql: str, scope_args: dict[str, Any], **_: Any) -> Any:
        self.calls.append(("storage", (scope_sql, scope_args)))
        return {"team-a": 3 * GIB}

    async def compute(
        self,
        where: str,
        params: dict[str, Any],
        *,
        dims: list[str],
        of_rows: list[dict[str, Any]],
        **_: Any,
    ) -> Any:
        self.calls.append(("compute", list(dims)))
        assert of_rows == self.rows  # the summary's own rows bound the read
        # A call in every row, counted once in the total.
        return [{**{d: r.get(d) for d in dims}, "compute_cpu_s": 6.0} for r in of_rows], 6.0

    async def compute_from(self, from_date: date, to_date: date, **_: Any) -> date:
        self.calls.append(("compute_from", (from_date, to_date)))
        return date(2026, 3, 10)

    async def index(self, org: str, namespace: str | None, scope: Any) -> dict[str, int]:
        self.calls.append(("index", namespace))
        return {"team-a": GIB // 2}


def _summary(group_by: list[GroupDim], **kw: Any) -> tuple[CostSummaryOutput, str]:
    inp = CostSummaryInput(
        org="acme", namespace="team-a", from_date=FROM, to_date=TO, group_by=group_by, **kw
    )

    async def go() -> tuple[CostSummaryOutput, str]:
        return await h.handle_cost_summary(inp), current_budget_shape()

    return asyncio.run(go())


ALL: list[Measure] = ["storage", "index_memory", "compute"]


def test_a_summary_without_measures_reads_none(monkeypatch: pytest.MonkeyPatch) -> None:
    reads = _Reads(monkeypatch, [_row(namespace="team-a")])
    out, shape = _summary(["namespace"])
    assert [c[0] for c in reads.calls] == ["rows"]
    (row,) = out.rows
    assert (row.storage_bytes, row.index_memory_bytes, row.compute_cpu_s) == (None, None, None)
    assert (out.total_storage_bytes, out.total_compute_cpu_s, out.estimated) == (None, None, False)
    assert shape == ""


def test_by_namespace_each_row_holds_its_measures_unpriced(monkeypatch: pytest.MonkeyPatch) -> None:
    reads = _Reads(monkeypatch, [_row(namespace="team-a")])
    out, shape = _summary(["namespace"], measures=ALL)
    assert shape == "measures"
    assert ("storage", (" AND namespace = {ns:String}", {"ns": "team-a"})) in reads.calls
    assert ("index", "team-a") in reads.calls
    (row,) = out.rows
    assert (row.storage_bytes, row.index_memory_bytes, row.compute_cpu_s) == (
        3 * GIB,
        GIB // 2,
        6.0,
    )
    assert row.estimated_cost_usd is None
    assert (out.total_storage_bytes, out.total_index_memory_bytes, out.total_compute_cpu_s) == (
        3 * GIB,
        GIB // 2,
        6.0,
    )
    assert (out.estimated, out.total_estimated_cost_usd) == (False, None)
    assert out.compute_from == date(2026, 3, 10)


def test_by_namespace_org_wide_a_namespace_of_bytes_and_no_call_reads_a_zero_op_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Reads(monkeypatch, [_row(namespace="team-a")])

    async def storage(org: str, scope_sql: str, scope_args: dict[str, Any], **_: Any) -> Any:
        assert scope_args == {"ns_list": ["team-a", "team-b"]}  # the caller's scope
        return {"team-a": 3 * GIB, "team-b": GIB}

    scope = context.OrgScopeFilter(
        accessible=True,
        where=" AND namespace IN {ns_list:Array(String)}",
        params={"ns_list": ["team-a", "team-b"]},
        names=("team-a", "team-b"),
    )

    async def resolve_org_scope(org: str) -> context.OrgScopeFilter:
        return scope

    monkeypatch.setattr(usage_measures, "storage_by_namespace", storage)
    monkeypatch.setattr(context, "resolve_org_scope", resolve_org_scope)
    inp = CostSummaryInput(
        org="acme", from_date=FROM, to_date=TO, group_by=["namespace"], measures=ALL
    )
    out = asyncio.run(h.handle_cost_summary(inp))
    by_ns = {
        r.namespace: (r.ops, r.unpriced_ops, r.storage_bytes, r.index_memory_bytes, r.compute_cpu_s)
        for r in out.rows
    }
    assert by_ns == {
        "team-a": (2, 0, 3 * GIB, GIB // 2, 6.0),
        "team-b": (0, 0, GIB, 0, 0.0),
    }
    assert (out.total_ops, out.total_storage_bytes) == (2, 4 * GIB)


def test_unit_prices_put_an_estimate_on_each_row_and_the_total(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "cost_unit_price_storage_gib_month", 0.25)
    monkeypatch.setattr(settings, "cost_unit_price_index_memory_gib_month", 2.0)
    monkeypatch.setattr(settings, "cost_unit_price_cpu_s", 0.01)
    _Reads(monkeypatch, [_row(namespace="team-a")])
    out, _ = _summary(["namespace"], measures=ALL)
    # 30 days is one month: 3 GiB at 0.25, half a GiB at 2.0, and 6 CPU seconds at 0.01.
    expected = 3 * 0.25 + 0.5 * 2.0 + 6 * 0.01
    (row,) = out.rows
    assert row.estimated_cost_usd == pytest.approx(expected)
    assert out.total_estimated_cost_usd == pytest.approx(expected)
    assert out.estimated is True
    # The ledger's own spend is untouched.
    assert out.total_cost_usd == 0.5


def test_rows_that_overlap_total_their_cpu_once_from_the_same_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, [_row(model="gpt-4.1-mini"), _row(model="text-embedding-3-large")])
    out, _ = _summary(["model"], measures=["compute"])
    assert [c for c in reads.calls if c[0] == "compute"] == [("compute", ["model"])]
    assert [r.compute_cpu_s for r in out.rows] == [6.0, 6.0]
    assert out.total_compute_cpu_s == 6.0
    # Asked for compute alone: no storage or index read, and no size on any row.
    assert not any(c[0] in ("storage", "index") for c in reads.calls)
    assert out.total_storage_bytes is None


def test_a_price_no_measure_of_a_row_holds_puts_no_estimate_on_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "cost_unit_price_storage_gib_month", 0.25)
    _Reads(monkeypatch, [_row(bot="triage-bot")])
    # By bot no row holds a size: only the totals hold the scope's storage.
    out, _ = _summary(["bot"], measures=["storage", "compute"])
    (row,) = out.rows
    assert (row.storage_bytes, row.compute_cpu_s, row.estimated_cost_usd) == (None, 6.0, None)
    assert out.total_estimated_cost_usd == pytest.approx(3 * 0.25)
    assert out.estimated is True
    # Compute alone, with the storage price only: nothing is priced anywhere.
    out, _ = _summary(["bot"], measures=["compute"])
    assert (out.rows[0].estimated_cost_usd, out.total_estimated_cost_usd) == (None, None)
    assert out.estimated is False


def test_the_measures_shape_has_its_own_budget() -> None:
    op = OPERATIONS_BY_NAME["cost.summary"]
    assert op.shape_budgets_p99_ms["measures"] > op.budget_p99_ms
