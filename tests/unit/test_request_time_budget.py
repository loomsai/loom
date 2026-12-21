"""A request's budget, its ledger row's `latency_ms` and `budget.violated` count from the
outermost ASGI layer, so time spent in middleware before the handler is inside them, and
`loom.event_loop.lag_ms` reports how late the loop runs a ready callback."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

import server.transport._common as common
import server.transport.mcp_outcome as mcp_outcome
from server.core import ratelimit, request_tail, request_work
from server.observability import budgets, ledger, loop_lag, metrics_gauges
from server.settings.catalog import OP_BUDGETS_P99_MS
from server.transport import gates, mcp_call
from server.transport import http as http_mod
from server.transport import mcp as mcp_mod
from server.transport.request_scope import HTTPApplication
from tests.unit.mcp_probe import FLAT_PATH, FLAT_TOOL, _Out, serve_probe

_DELAY_S = 0.06
# The probe serves with `gates.admitted` stubbed; the gate-wait tests put it back.
_ADMITTED = gates.admitted


class _Delay:
    """A middleware that holds every request before passing it on."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            await asyncio.sleep(_DELAY_S)
        await self.app(scope, receive, send)


def _recorded(monkeypatch: pytest.MonkeyPatch, handler: Any = None) -> dict[str, Any]:
    """The probe op on both transports with a 50 ms budget, recording each ledger row's
    latency and each budget violation; `handler` in place of the probe's own."""
    probe = serve_probe(monkeypatch, handler)
    monkeypatch.setitem(OP_BUDGETS_P99_MS, "test.refusal_probe", 50)
    seen: dict[str, Any] = {"latency": [], "violations": [], "tokens": probe["tokens"]}

    def _http_row(op: Any, request_id: str, raw_body: Any, latency_ms: int, **_: Any) -> None:
        seen["latency"].append(latency_ms)

    def _mcp_row(op_name: str, arguments: Any, latency_ms: int, **_: Any) -> None:
        seen["latency"].append(latency_ms)

    async def _violation(**kw: Any) -> None:
        seen["violations"].append(kw["elapsed_ms"])

    monkeypatch.setattr(http_mod, "_emit_event", _http_row)
    monkeypatch.setattr(mcp_outcome, "_emit_mcp_event", _mcp_row)
    monkeypatch.setattr(common, "emit_budget_violation", _violation)
    return seen


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return _recorded(monkeypatch)


def _timing(header: str) -> dict[str, int]:
    metrics = (part.strip().split(";") for part in header.split(","))
    return {name: int(params[0].removeprefix("dur=")) for name, *params in metrics}


def test_a_delay_in_middleware_before_dispatch_counts_in_the_http_budget(
    rows: dict[str, Any],
) -> None:
    from fastapi.testclient import TestClient

    app = HTTPApplication()
    app.add_middleware(_Delay)
    app.include_router(http_mod.build_router())
    r = TestClient(app).post(
        FLAT_PATH, json={"org": "acme", "namespace": "n"}, headers={"Authorization": "Bearer alice"}
    )
    assert r.status_code == 200, r.text
    (latency,) = rows["latency"]
    assert latency >= _DELAY_S * 1000
    (violation,) = rows["violations"]
    assert violation == latency
    # `app` is what the budget counts; the handler's own span is a part of it.
    timing = _timing(r.headers["Server-Timing"])
    assert timing["app"] == latency and timing["app"] >= timing["handler"] + _DELAY_S * 1000


async def test_a_wait_before_an_mcp_call_counts_in_its_budget(rows: dict[str, Any]) -> None:
    params = {"name": FLAT_TOOL, "arguments": {"org": "acme", "namespace": "n"}}
    with request_work.http_owner({}):
        await asyncio.sleep(_DELAY_S)
        out = await mcp_call._call_tool(1, params, auth=rows["tokens"]["alice"])
    assert out["result"]["isError"] is False, out
    (latency,) = rows["latency"]
    assert latency >= _DELAY_S * 1000
    assert rows["violations"] == [latency]


@pytest.mark.parametrize("slow", ["audit", "registration"])
def test_the_admitted_calls_waits_do_not_count_against_the_op(
    rows: dict[str, Any], monkeypatch: pytest.MonkeyPatch, slow: str
) -> None:
    """The audit row of a restricted namespace and a namespace's first-write registration
    are waits the op's budget does not price: they count in the request's latency, and its
    budget gains them."""
    from fastapi.testclient import TestClient

    async def _waits(*_: Any, **__: Any) -> bool:
        await asyncio.sleep(_DELAY_S)
        return True

    async def _answers(*_: Any, **__: Any) -> bool:
        return False

    audit, register = (_waits, _answers) if slow == "audit" else (_answers, _waits)
    monkeypatch.setattr(gates, "admitted", _ADMITTED)
    monkeypatch.setattr("server.identity.app.restricted_access.note_restricted_access", audit)
    monkeypatch.setattr("server.identity.app.namespace_autoregister.maybe_autoregister", register)
    app = HTTPApplication()
    app.include_router(http_mod.build_router())
    r = TestClient(app).post(
        FLAT_PATH, json={"org": "acme", "namespace": "n"}, headers={"Authorization": "Bearer alice"}
    )
    assert r.status_code == 200, r.text
    (latency,) = rows["latency"]
    assert latency >= _DELAY_S * 1000
    assert rows["violations"] == []


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_the_wait_for_the_row_of_a_namespace_the_handler_admitted_does_not_count_against_the_op(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """The audit row of a restricted namespace the handler's own check admitted the caller
    on is written once the handler has answered, and is a wait the op's budget does not
    price: it counts in the request's latency, and its budget gains it."""
    from fastapi.testclient import TestClient

    async def _notes(_inp: Any) -> _Out:
        # Another pair than the one the call names, whose row is the gate's.
        request_work.note_row_namespace("acme", "held")
        return _Out()

    async def _waits(*_: Any, **__: Any) -> bool:
        await asyncio.sleep(_DELAY_S)
        return True

    seen = _recorded(monkeypatch, _notes)
    monkeypatch.setattr("server.identity.app.restricted_access.note_restricted_access", _waits)
    body = {"org": "acme", "namespace": "n"}
    if transport == "http":
        app = HTTPApplication()
        app.include_router(http_mod.build_router())
        r = TestClient(app).post(FLAT_PATH, json=body, headers={"Authorization": "Bearer alice"})
        assert r.status_code == 200, r.text
    else:

        async def _call() -> dict[str, Any]:
            params = {"name": FLAT_TOOL, "arguments": body}
            with request_work.http_owner({}):
                return await mcp_call._call_tool(1, params, auth=seen["tokens"]["alice"])

        out = asyncio.run(_call())
        assert out["result"]["isError"] is False, out
    (latency,) = seen["latency"]
    assert latency >= _DELAY_S * 1000
    assert seen["violations"] == []


async def test_a_history_policy_wait_does_not_count_against_the_op(
    rows: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _policy(*_: Any, **__: Any) -> None:
        await asyncio.sleep(_DELAY_S)

    monkeypatch.setattr("server.identity.app.policy_gate.gate", _policy)
    # The transports ask the gate in every mode but `off`.
    monkeypatch.setattr("server.settings.settings.policy_mode", "shadow")
    params = {"name": FLAT_TOOL, "arguments": {"org": "acme", "namespace": "n"}}
    with request_work.http_owner({}):
        out = await mcp_call._call_tool(1, params, auth=rows["tokens"]["alice"])
    assert out["result"]["isError"] is False, out
    (latency,) = rows["latency"]
    assert latency >= _DELAY_S * 1000
    assert rows["violations"] == []


async def test_an_mcp_rate_limit_retry_sleep_does_not_count_against_the_op(
    rows: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sleep out of the limiter's Retry-After is a wait the op's budget does not price:
    over HTTP the same refusal answers at once."""
    refused = ratelimit.CheckResult(
        allowed=False, retry_after_s=_DELAY_S, limit=1, remaining=0, reset_s=_DELAY_S
    )
    answers = iter([refused, None])
    monkeypatch.setattr(gates, "rate_limit", lambda *_a, **_k: next(answers))
    params = {"name": FLAT_TOOL, "arguments": {"org": "acme", "namespace": "n"}}
    with request_work.http_owner({}):
        out = await mcp_call._call_tool(1, params, auth=rows["tokens"]["alice"])
    assert out["result"]["isError"] is False, out
    (latency,) = rows["latency"]
    assert latency >= _DELAY_S * 1000
    assert rows["violations"] == []


@pytest.mark.parametrize("postgres", [False, True])
async def test_an_idempotency_claim_and_read_are_a_gate_wait(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """The SDK sends a key with every write: its claim and read count in the request's
    latency, and its budget gains them."""
    from server.core import idempotency, pg
    from server.operations.registry import OPERATIONS_BY_NAME

    async def _slow(*_: Any) -> idempotency.CacheResult:
        await asyncio.sleep(_DELAY_S)
        return idempotency.CacheResult(hit=None, conflict=False)

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(idempotency, "check_owned" if postgres else "check", _slow)
    request_work.begin()  # in this test's own task, so the bag goes with it
    target = gates.Target(org="acme", namespace="n", named_namespace="n", register_namespace="n")
    op = OPERATIONS_BY_NAME["memory.delete"]
    await gates.idempotency_check(op, None, target, "k", {}, transport="http")
    assert request_work.gate_wait_ms() >= _DELAY_S * 1000


async def test_the_check_of_a_stored_answers_namespace_is_a_gate_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the check of the namespace a stored answer of a call by a row's id
    records counts against the op's budget."""
    from server.auth import authz
    from server.core import idempotency, pg
    from server.operations.registry import OPERATIONS_BY_NAME

    async def _hit(*_: Any) -> idempotency.CacheResult:
        hit = idempotency.CacheHit(status_code=200, body={}, headers={}, row_namespace="n")
        return idempotency.CacheResult(hit=hit, conflict=False)

    async def _slow(*_: Any, **__: Any) -> bool:
        await asyncio.sleep(_DELAY_S)
        return True

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(idempotency, "check", _hit)
    monkeypatch.setattr(authz, "row_in_scope", _slow)
    request_work.begin()  # in this test's own task, so the bag goes with it
    target = gates.Target(org="acme", namespace=None, named_namespace=None, register_namespace=None)
    op = OPERATIONS_BY_NAME["memory.update_by_id"]
    replay = await gates.idempotency_check(op, None, target, "k", {}, transport="http")
    assert replay.hit is not None
    assert request_work.gate_wait_ms() >= _DELAY_S * 1000


async def test_the_ledger_budget_gains_the_gates_waits() -> None:
    request_work.begin()  # in this test's own task, so the bag goes with it
    budget = common.sli_columns("memory.get", "mcp")["budget_ms"]
    with request_work.gate_wait():
        await asyncio.sleep(_DELAY_S)
    assert common.sli_columns("memory.get", "mcp")["budget_ms"] >= budget + _DELAY_S * 1000
    # An override of 0 still makes every request slow, gate waits and all.
    budgets.get_overrides().set("memory.get", 0)
    try:
        assert common.sli_columns("memory.get", "mcp")["budget_ms"] == 0
    finally:
        budgets.get_overrides().clear("memory.get")


async def test_an_interrupted_call_is_timed_from_the_requests_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[int] = []
    monkeypatch.setattr(ledger, "emit_agent_event", lambda **kw: seen.append(kw["latency_ms"]))
    with request_work.http_owner({}), pytest.raises(RuntimeError):
        await asyncio.sleep(_DELAY_S)
        request_work.begin().mirror_marked = True  # owes its row
        with ledger.required_call_exit(
            op_name="knowledge.download", identity={}, request_id="r", run_id="", transport="http"
        ):
            raise RuntimeError("the client went away")
    (latency,) = seen
    assert latency >= _DELAY_S * 1000


async def _timed_calls(batch: list[dict[str, Any]], slow_id: int = -1) -> list[float]:
    """Each tool call's time from its request clock, the batch run after a wait."""
    seen: list[float] = []

    async def dispatch(req: dict[str, Any]) -> dict[str, Any] | None:
        await asyncio.sleep(0.2 if req.get("id") == slow_id else 0)
        if req["method"] == "tools/call":
            seen.append(time.perf_counter() - request_work.request_began())
        return {"jsonrpc": "2.0", "id": req["id"], "result": {}} if "id" in req else None

    with request_work.http_owner({}):
        await asyncio.sleep(_DELAY_S)
        await mcp_mod._dispatch_batch(batch, dispatch)
    return seen


async def test_a_later_tool_call_is_timed_from_the_end_of_the_one_before() -> None:
    """The first call carries the wait before the batch; a later one does not carry the
    calls before it."""
    batch = [{"jsonrpc": "2.0", "id": i, "method": "tools/call"} for i in (1, 2)]
    first, second = await _timed_calls(batch, slow_id=1)
    assert first >= 0.2 + _DELAY_S
    assert second < 0.2


async def test_a_calls_mirror_commit_is_not_timed_in_the_next_call() -> None:
    """A call ends once its required mirror work has committed, so the commit is not
    counted against the call after it."""
    seen: list[float] = []

    async def dispatch(req: dict[str, Any]) -> dict[str, Any]:
        if req["id"] == 1:
            assert request_work.mark_mirrored()
            assert request_tail.defer_required(lambda: asyncio.sleep(0.2))
        else:
            seen.append(time.perf_counter() - request_work.request_began())
        return {"jsonrpc": "2.0", "id": req["id"], "result": {}}

    batch = [{"jsonrpc": "2.0", "id": i, "method": "tools/call"} for i in (1, 2)]
    token = request_tail._tail.set(request_tail._Tail())
    try:
        with request_work.http_owner({}):
            await mcp_mod._dispatch_batch(batch, dispatch)
    finally:
        request_tail._tail.reset(token)
    (second,) = seen
    assert second < 0.2


_LIVE = {"name": "loom_op", "arguments": {"op": "knowledge.source.live", "arguments": {}}}


@pytest.mark.parametrize(
    "first",
    [
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        # No `id`: a notification whatever its method.
        {"jsonrpc": "2.0", "method": "tools/call"},
        {"jsonrpc": "2.0", "id": 0, "method": "ping"},
        {"jsonrpc": "2.0", "id": 0, "method": "tools/list"},
        # Refused for its framing: it runs nothing.
        {"jsonrpc": "2.0", "id": 0, "method": "tools/call", "params": _LIVE},
    ],
)
async def test_an_entry_that_writes_no_row_leaves_the_time_before_the_batch_to_the_call(
    first: dict[str, Any],
) -> None:
    (call,) = await _timed_calls([first, {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}])
    assert call >= _DELAY_S


def test_a_request_made_inside_another_counts_from_its_own_start() -> None:
    """The assistant calls its tools through the app in process: each tool call is a
    request of its own, not part of the answer that made it."""
    with request_work.http_owner({}):
        outer = request_work.request_began()
        with request_work.http_owner({}):
            assert request_work.request_began() > outer
        assert request_work.request_began() == outer


def test_outside_an_http_request_the_time_starts_now() -> None:
    before = time.perf_counter()
    assert request_work.request_began() >= before
    request_work.restart_request_clock()  # no HTTP request: nothing to restart
    assert request_work.request_began() >= before


def _hold_the_loop(seconds: float) -> None:
    # A busy callback, as a CPU-bound handler step is: nothing else on the loop runs.
    deadline = time.perf_counter() + seconds
    while time.perf_counter() < deadline:
        pass


async def test_the_lag_gauge_reports_a_blocked_loops_overshoot() -> None:
    gauges: dict[str, Any] = {}

    class _Meter:
        def create_observable_gauge(self, *, name: str, callbacks: list[Any], **_: Any) -> None:
            gauges[name] = callbacks

    metrics_gauges._register_process_gauges(_Meter())
    (reading,) = gauges["loom.event_loop.lag_ms"]
    reading(None)  # drops what an earlier sample left
    sampler = asyncio.create_task(loop_lag.run(interval_s=0.01))
    try:
        await asyncio.sleep(0.05)
        _hold_the_loop(0.2)
        await asyncio.sleep(0.05)
    finally:
        sampler.cancel()
    (point,) = reading(None)
    assert point.value >= 150
    # Each export reports the worst since the one before; no sample since, no point.
    assert reading(None) == []


async def test_the_sampler_runs_only_where_metrics_are_exported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.observability import otel

    def samplers() -> list[asyncio.Task[Any]]:
        return [t for t in asyncio.all_tasks() if t.get_name() == "loom-event-loop-lag"]

    monkeypatch.setattr(otel, "metrics_on", lambda: False)
    async with loop_lag.sampling():
        assert samplers() == []
    monkeypatch.setattr(otel, "metrics_on", lambda: True)
    async with loop_lag.sampling():
        (sampler,) = samplers()
        assert not sampler.done()
    assert sampler.cancelled()
