"""The live rows a process holds stay under one bound across its requests: each run holds
its rows' bytes under a lease that gives them back when it returns, a shared upstream call
holds them under its own until it ends and each caller then counts them under its own,
and Loom's own calls of an approved operation run under the same rules."""

from __future__ import annotations

import time
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from server.clients import upstream_draw
from server.live.app import broker, engines, registrations
from server.live.domain import jsonrows
from server.live.domain.model import EngineAnswer, Leg, LegContext, LegStats, Registration, Spec
from tests.fixtures.live.clickhouse import ch_operation, clickhouse_registration
from tests.fixtures.live.registrations import reach

MIB = 1 << 20
# Cached, so identical legs share one upstream call.
OP = replace(ch_operation(columns=(("day", "Date"),)), cache_ttl_s=60)
REG = clickhouse_registration()


async def _rows(leg: Leg, ctx: LegContext, /) -> EngineAnswer:
    """One row, its bytes reserved as an engine reserves them."""
    await upstream_draw.draw()
    builder = jsonrows.TableBuilder(
        OP.columns, fields=None, max_bytes=MIB, max_rows=None, reserve=broker.reserve_result_bytes
    )
    builder.add(["2026-01-01"])
    table = builder.build(exact=True)
    return EngineAnswer(
        table=table, bytes=builder.bytes, stats=LegStats(elapsed_ms=1, upstream_calls=1)
    )


def _leg(leg_id: str) -> Leg:
    return Leg(
        id=leg_id,
        registration=REG,
        kind="op",
        runner=_rows,
        operation=OP,
        params={"service": "api"},
    )


def test_a_reservation_outside_a_lease_is_refused() -> None:
    with pytest.raises(RuntimeError):
        broker.reserve_result_bytes(MIB)


def test_a_nested_lease_joins_and_the_outer_one_gives_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(broker, "result_bytes_per_process", lambda: 2 * MIB)
    with broker.result_lease():
        assert broker.reserve_result_bytes(MIB)
        with broker.result_lease():
            assert broker.reserve_result_bytes(MIB)
            # The process holds its bound: a third MiB is refused, rows already read count.
            assert not broker.reserve_result_bytes(MIB)
            broker.hold_result_bytes(MIB)
        assert broker._RESULTS.reserved == 3 * MIB
    assert broker._RESULTS.reserved == 0


def test_the_bound_is_a_share_of_the_process_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    for share, bound in ((float("inf"), 128 * MIB), (1024 * MIB, 32 * MIB), (64 * MIB, 8 * MIB)):
        monkeypatch.setattr(broker, "memory_share", lambda share=share: share)
        broker.result_bytes_per_process.cache_clear()
        assert broker.result_bytes_per_process() == bound
    broker.result_bytes_per_process.cache_clear()


async def test_a_shared_call_holds_its_rows_for_each_caller() -> None:
    with broker.result_lease():
        results = await broker.run([_leg("a"), _leg("b")], time.monotonic() + 3, reach())
        assert [r.state for r in results] == ["searched", "searched"]
        assert sorted(r.stats.upstream_calls for r in results if r.stats) == [0, 1]
        # The shared call gave its chunk back; each caller holds the rows' bytes.
        assert broker._RESULTS.reserved == 2 * results[0].bytes
    assert broker._RESULTS.reserved == 0


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"runner": _rows, "head": REG}

    async def head(org: str, namespace: str, name: str, *, fresh: bool = False) -> Any:
        return state["head"] if (namespace, name) == (REG.namespace, REG.source_name) else None

    async def active_spec(reg: Registration) -> Spec:
        return Spec(reg.active_spec, reg.namespace, reg.source_name, {OP.id: OP})

    monkeypatch.setattr(registrations, "head", head)
    monkeypatch.setattr(registrations, "active_spec", active_spec)
    monkeypatch.setattr(engines, "adapter", lambda e: SimpleNamespace(runner=state["runner"]))
    return state


async def test_a_service_call_runs_an_approved_operation_by_name(served: dict[str, Any]) -> None:
    result = await broker.run_service(
        "acme", "team", "events", "daily", {"service": "api"}, time.monotonic() + 3
    )
    assert (result.state, result.rows, result.operation_id) == ("searched", 1, "daily")
    assert broker._RESULTS.reserved == 0


async def test_a_service_call_refuses_before_sending(served: dict[str, Any]) -> None:
    refused = await broker.run_service(
        "acme", "team", "events", "daily", {"service": 5}, time.monotonic() + 3
    )
    assert (refused.state, refused.reason) == ("refused", "param_invalid")
    served["runner"] = None
    unserved = await broker.run_service(
        "acme", "team", "events", "daily", {"service": "api"}, time.monotonic() + 3
    )
    assert (unserved.state, unserved.reason) == ("unavailable", "registration_refused")
    with pytest.raises(LookupError):
        await broker.run_service("acme", "team", "events", "weekly", {}, time.monotonic() + 3)
    with pytest.raises(LookupError):
        await broker.run_service("acme", "team", "orders", "daily", {}, time.monotonic() + 3)
