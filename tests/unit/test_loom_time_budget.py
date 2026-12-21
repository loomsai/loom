"""A request's budget judges its Loom time: its time less its waits on model providers
(embedders, LLMs, rerankers). Its ledger row and its `budget.violated` row still carry
the end-to-end time beside it."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import pytest

import server.transport._common as common
import server.transport.mcp_outcome as mcp_outcome
from server.core import request_work
from server.observability import budgets, event_args, events_stream, provider_health
from server.settings.catalog import OP_BUDGETS_P99_MS
from server.transport import http as http_mod
from server.transport import mcp_call
from server.transport.request_scope import HTTPApplication
from tests.unit.mcp_probe import FLAT_PATH, FLAT_TOOL, serve_probe

_PROVIDER_S = 0.3
_OWN_S = 0.02


def _hold(seconds: float) -> None:
    # The handler's own work: busy, so nothing else runs meanwhile.
    deadline = time.perf_counter() + seconds
    while time.perf_counter() < deadline:
        pass


async def _stub_provider(seconds: float) -> None:
    """A model call that answers after `seconds`, wrapped as every provider client wraps
    its call."""
    with provider_health.recording("stub:embeddings"):
        await asyncio.sleep(seconds)


def _timing(header: str) -> dict[str, float]:
    metrics = (part.strip().split(";") for part in header.split(","))
    return {name: float(params[0].removeprefix("dur=")) for name, *params in metrics}


def _serve(
    monkeypatch: pytest.MonkeyPatch, provider_s: float, own_s: float, budget_ms: int
) -> dict[str, Any]:
    """The probe op on both transports with a handler that waits `provider_s` on a
    provider and spends `own_s` itself, recording each ledger row's latency and each
    budget violation."""

    async def _handler(inp: Any) -> dict[str, bool]:
        await _stub_provider(provider_s)
        _hold(own_s)
        return {"ok": True}

    probe = serve_probe(monkeypatch, handler=_handler)
    monkeypatch.setitem(OP_BUDGETS_P99_MS, "test.refusal_probe", budget_ms)
    seen: dict[str, Any] = {"latency": [], "violations": [], "tokens": probe["tokens"]}

    def _http_row(op: Any, request_id: str, raw_body: Any, latency_ms: int, **_: Any) -> None:
        seen["latency"].append(latency_ms)

    def _mcp_row(op_name: str, arguments: Any, latency_ms: int, **_: Any) -> None:
        seen["latency"].append(latency_ms)

    async def _violation(**kw: Any) -> None:
        seen["violations"].append(kw)

    monkeypatch.setattr(http_mod, "_emit_event", _http_row)
    monkeypatch.setattr(mcp_outcome, "_emit_mcp_event", _mcp_row)
    monkeypatch.setattr(common, "emit_budget_violation", _violation)
    return seen


def _http_call() -> httpx.Response:
    from fastapi.testclient import TestClient

    app = HTTPApplication()
    app.include_router(http_mod.build_router())
    response: httpx.Response = TestClient(app).post(
        FLAT_PATH, json={"org": "acme", "namespace": "n"}, headers={"Authorization": "Bearer alice"}
    )
    return response


async def _mcp_call(seen: dict[str, Any]) -> None:
    params = {"name": FLAT_TOOL, "arguments": {"org": "acme", "namespace": "n"}}
    with request_work.http_owner({}):
        out = await mcp_call._call_tool(1, params, auth=seen["tokens"]["alice"])
    assert out["result"]["isError"] is False, out


def test_a_provider_wait_is_inside_the_end_to_end_time_and_outside_the_http_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """300 ms on the provider and 20 ms of its own: within a 200 ms budget, and 320 ms
    end to end."""
    seen = _serve(monkeypatch, _PROVIDER_S, _OWN_S, budget_ms=200)
    r = _http_call()
    assert r.status_code == 200, r.text
    (latency,) = seen["latency"]
    assert latency >= (_PROVIDER_S + _OWN_S) * 1000
    assert seen["violations"] == []
    timing = _timing(r.headers["Server-Timing"])
    assert timing["app"] == latency
    assert _PROVIDER_S * 1000 <= timing["provider"] < latency - _OWN_S * 1000


async def test_a_provider_wait_is_inside_the_end_to_end_time_and_outside_the_mcp_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _serve(monkeypatch, _PROVIDER_S, _OWN_S, budget_ms=200)
    await _mcp_call(seen)
    (latency,) = seen["latency"]
    assert latency >= (_PROVIDER_S + _OWN_S) * 1000
    assert seen["violations"] == []


async def test_loom_time_over_the_budget_violates_it_with_both_times_on_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _serve(monkeypatch, provider_s=0.1, own_s=0.15, budget_ms=100)
    await _mcp_call(seen)
    (latency,) = seen["latency"]
    (violation,) = seen["violations"]
    assert violation["elapsed_ms"] == latency >= 250
    assert 150 <= violation["loom_ms"] <= latency - 100
    assert violation["budget_ms"] == 100


async def test_the_budget_violated_row_carries_loom_time_and_its_overage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(events_stream, "record", lambda kind, row: rows.append(row))
    common._BUDGET_WINDOWS.clear()
    await common.emit_budget_violation(
        op_name="memory.search",
        request_id="r",
        org="o",
        namespace="n",
        agent="a",
        elapsed_ms=650,
        loom_ms=300,
        budget_ms=200,
    )
    (row,) = rows
    assert (row["elapsed_ms"], row["loom_ms"], row["budget_ms"]) == (650, 300, 200)
    assert row["overage_ratio"] == 1.5


async def test_overlapping_provider_waits_count_once() -> None:
    request_work.begin()  # in this test's own task, so the bag goes with it
    await asyncio.gather(_stub_provider(0.1), _stub_provider(0.1))
    assert 100 <= request_work.provider_wait_ms() < 190
    await _stub_provider(0.05)
    assert request_work.provider_wait_ms() >= 150


async def test_a_provider_call_that_fails_still_counts_its_wait() -> None:
    request_work.begin()
    with pytest.raises(RuntimeError), provider_health.unrecorded():
        with provider_health.recording("stub:embeddings"):
            await asyncio.sleep(0.05)
            raise RuntimeError("the provider answered 500")
    assert request_work.provider_wait_ms() >= 50


async def test_loom_time_is_the_time_less_the_provider_wait() -> None:
    assert budgets.loom_ms(400) == 400  # outside a request
    request_work.begin()
    await _stub_provider(0.05)
    wait = request_work.provider_wait_ms()
    assert budgets.loom_ms(400) == 400 - wait
    assert budgets.loom_ms(wait - 10) == 0


async def test_the_ledger_budget_gains_the_provider_wait() -> None:
    """`sli_minute` counts a row slow when its `latency_ms` passes its `budget_ms`: the
    budget gains the provider wait, so a row is slow only when its Loom time is."""
    request_work.begin()
    budget = common.sli_columns("memory.get", "mcp")["budget_ms"]
    await _stub_provider(0.05)
    assert common.sli_columns("memory.get", "mcp")["budget_ms"] == (
        budget + request_work.provider_wait_ms()
    )
    budgets.get_overrides().set("memory.get", 0)
    try:
        assert common.sli_columns("memory.get", "mcp")["budget_ms"] == 0
    finally:
        budgets.get_overrides().clear("memory.get")


async def test_the_ledger_row_carries_the_provider_wait() -> None:
    bag = request_work.begin()
    assert "out_provider_wait_ms" not in event_args.request_work_columns(bag)
    await _stub_provider(0.05)
    columns = event_args.request_work_columns(bag)
    assert float(columns["out_provider_wait_ms"]) >= 50
    # A marked row keeps it, as it keeps the request's other waits.
    assert (
        event_args.marked_request_args(columns)["out_provider_wait_ms"]
        == (columns["out_provider_wait_ms"])
    )


async def test_the_time_left_of_a_budget_leaves_out_the_provider_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(OP_BUDGETS_P99_MS, "memory.get", 200)
    request_work.begin()
    await _stub_provider(0.15)
    assert budgets.request_time_left_s("memory.get") > 0.15


async def test_the_time_left_of_a_budget_stands_still_while_a_provider_call_is_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a provider wait counts against the budget until its call ends, so a
    deadline read from the time left passes while the embedder is still answering."""
    monkeypatch.setitem(OP_BUDGETS_P99_MS, "memory.get", 1000)
    request_work.begin()
    seen: list[float] = []

    async def _read_while_waiting() -> None:
        await asyncio.sleep(0.4)
        seen.append(budgets.request_time_left_s("memory.get"))

    await asyncio.gather(_stub_provider(0.6), _read_while_waiting())
    # Counted only once the call ends, the wait would leave about 0.6 s.
    assert seen[0] > 0.8
    assert request_work.provider_wait_ms() >= 600


async def test_the_time_left_of_a_budget_leaves_out_the_gates_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the time left counts a gate's wait the op's budget does not price,
    which the budget the request is judged by leaves out."""
    monkeypatch.setitem(OP_BUDGETS_P99_MS, "memory.get", 1000)
    request_work.begin()
    with request_work.gate_wait():
        await asyncio.sleep(0.4)
    # Counted against the budget, the wait would leave about 0.6 s.
    assert budgets.request_time_left_s("memory.get") > 0.8


_WAIT_S = 0.05


def _slow_model_client(answer: dict[str, Any]) -> httpx.AsyncClient:
    async def _respond(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(_WAIT_S)
        return httpx.Response(200, json=answer)

    return httpx.AsyncClient(transport=httpx.MockTransport(_respond))


async def _compatible_embedder(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.embedding import compatible

    client = _slow_model_client({"data": [{"index": 0, "embedding": [1.0, 0.0]}]})
    monkeypatch.setattr(compatible, "get_model_client", lambda: client)
    embedder = compatible.CompatibleEmbedder(
        model="vendor/embed", dim=2, base_url="https://embedding.example/v1", api_key="k"
    )
    assert await embedder.embed_many(["a"]) == [[1.0, 0.0]]


async def _reranker(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.clients import _http
    from server.memory.app import rerank

    client = _slow_model_client({"ranked": []})
    monkeypatch.setattr(_http, "get_model_client", lambda: client)
    resp = await rerank._post("https://rerank.example/v1", {}, {})
    assert resp.json() == {"ranked": []}


async def _classifier(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import classify
    from server.settings import settings

    async def _answer(*_: Any, **__: Any) -> dict[str, str]:
        await asyncio.sleep(_WAIT_S)
        return {"memory_type": "decision"}

    monkeypatch.setattr(settings, "inference_gateway_required", False)
    monkeypatch.setattr(classify, "_post_vetted", _answer)
    label = await classify.classify(
        org="o",
        namespace="n",
        endpoint="https://classifier.example/v1",
        prompt_template="",
        value="v",
        valid_types=[],
    )
    assert label == "decision"


@pytest.mark.parametrize(
    "call",
    [_compatible_embedder, _reranker, _classifier],
    ids=lambda c: c.__name__,
)
async def test_a_model_call_outside_the_health_wrapper_counts_its_wait(
    monkeypatch: pytest.MonkeyPatch, call: Any
) -> None:
    request_work.begin()
    await call(monkeypatch)
    assert request_work.provider_wait_ms() >= _WAIT_S * 1000


async def test_the_local_embedders_inference_is_loom_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The local embedder runs in this replica's process: its inference is Loom time, for a
    batch and for two legs of one request embedding one query, where the second waits on the
    first's inference."""
    import sys
    import types

    from server.embedding import _cache, local
    from server.observability import genai
    from server.settings import settings

    inferences: list[list[str]] = []

    class _Model:
        def embed(self, texts: list[str], *, batch_size: int) -> Any:
            inferences.append(texts)
            _hold(_WAIT_S)  # inference, on its thread
            return [types.SimpleNamespace(tolist=lambda: [1.0] + [0.0] * 383) for _ in texts]

    fastembed = types.ModuleType("fastembed")
    fastembed.TextEmbedding = object  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", fastembed)
    monkeypatch.setattr(settings, "embedding_cache_shared", False)
    embedder = local.LocalEmbedder(spec="local:bge-small")
    embedder._embedder = _Model()
    # A word is one token: the size check counts without the model's files.
    embedder._tok = types.SimpleNamespace(encode=lambda t: types.SimpleNamespace(ids=t.split()))
    request_work.begin()
    (vec,) = await embedder.embed_many(["a"])
    assert vec[0] == 1.0
    _cache._cache.clear()
    genai.set_identity(org="acme", namespace="n", operation="memory.search")
    try:
        legs = await asyncio.gather(embedder.embed("one query"), embedder.embed("one query"))
    finally:
        genai._identity.set(None)
        _cache._cache.clear()
    assert [leg[0] for leg in legs] == [1.0, 1.0]
    assert inferences == [["a"], ["one query"]]
    assert request_work.provider_wait_ms() == 0


async def test_a_request_waiting_on_another_requests_embed_counts_the_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two requests of one org embed one text: the second waits on the first's provider
    call, and that wait is its own provider wait too."""
    from server.embedding import _cache
    from server.observability import genai
    from server.settings import settings

    async def _fetch(text: str) -> list[float]:
        await _stub_provider(_WAIT_S)
        return [1.0, 0.0]

    async def _request() -> int:
        request_work.begin()
        await _cache.cached_embed("stub-model", "the same query", _fetch, dim=2)
        return request_work.provider_wait_ms()

    monkeypatch.setattr(settings, "embedding_cache_shared", False)
    _cache._cache.clear()
    genai.set_identity(org="acme", namespace="n", operation="memory.search")
    try:
        owner, waiter = await asyncio.gather(_request(), _request())
    finally:
        genai._identity.set(None)
        _cache._cache.clear()
    assert owner >= _WAIT_S * 1000 and waiter >= _WAIT_S * 1000


@pytest.mark.parametrize("shared_hit", [True, False], ids=["shared_hit", "shared_miss"])
async def test_a_leg_waiting_on_another_legs_embed_counts_only_its_provider_call(
    monkeypatch: pytest.MonkeyPatch, shared_hit: bool
) -> None:
    """Two legs of one request embed one query. The owner's read of the shared tier is
    Loom's time for both legs: a hit calls no provider and waits on none, and a miss waits
    only on the provider call after it."""
    from server.embedding import _cache
    from server.observability import genai

    calls: list[str] = []

    async def _fetch(text: str) -> list[float]:
        calls.append(text)
        await _stub_provider(_WAIT_S)
        return [1.0, 0.0]

    async def _shared_get(*_: Any) -> list[float] | None:
        await asyncio.sleep(0.1)
        return [1.0, 0.0] if shared_hit else None

    monkeypatch.setattr(_cache, "_shared_get", _shared_get)
    monkeypatch.setattr(_cache, "_shared_put", lambda *_: None)
    _cache._cache.clear()
    request_work.begin()
    genai.set_identity(org="acme", namespace="n", operation="memory.search")
    try:
        legs = (_cache.cached_embed("stub-model", "one query", _fetch, dim=2) for _ in range(2))
        await asyncio.gather(*legs)
    finally:
        genai._identity.set(None)
    if shared_hit:
        assert calls == [] and request_work.provider_wait_ms() == 0
    else:
        assert len(calls) == 1
        assert _WAIT_S * 1000 <= request_work.provider_wait_ms() < 100


async def test_an_assistant_answer_counts_its_tool_calls_provider_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tool call runs as a request of its own through the MCP transport, with a bag of its
    own. Its model waits are the answer's too, so the answer's row leaves them out of its
    Loom time."""
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from server.assistant.app import routes, tools
    from server.operations.base import Role
    from server.settings import settings
    from server.transport import mcp
    from server.transport.mcp_op import TOOLS_BY_NAME

    tool_bags: list[request_work.RequestWork | None] = []

    async def _handler(inp: Any) -> dict[str, bool]:
        tool_bags.append(request_work.current())
        await _stub_provider(_WAIT_S)
        return {"ok": True}

    probe = serve_probe(monkeypatch, handler=_handler)
    principal = replace(probe["tokens"]["alice"], consumer="loom-assistant")
    op = replace(
        TOOLS_BY_NAME[FLAT_TOOL],
        name="memory.get",
        idempotent=True,
        required_role=Role.VIEWER,
    )
    monkeypatch.setitem(TOOLS_BY_NAME, "loom_memory_get", op)
    monkeypatch.setattr(settings, "mcp_auth_mode", "required")
    monkeypatch.setattr("server.auth.jwt.authenticate_token", AsyncMock(return_value=principal))

    async def _readable(*_: Any) -> tuple[bool, bool]:
        return True, False

    monkeypatch.setattr("server.transport.mcp_auth._may_read", _readable)
    app = HTTPApplication()
    mcp.attach(app)
    monkeypatch.setattr(tools, "_app", app)

    answer = request_work.begin()
    _, budget = routes._sli()
    native = tools.Tools("acme", "n", "alice", "answer")
    receipt = await native.call("loom_memory_get", {"memory_key": "k"}, origin="model_tool")
    assert receipt.result == {"ok": True}
    (tool_bag,) = tool_bags
    assert tool_bag is not None and tool_bag is not answer
    assert answer.provider_wait_ms >= _WAIT_S * 1000
    assert routes._sli()[1] == budget + request_work.provider_wait_ms()
