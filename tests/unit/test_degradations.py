"""Provider fallbacks are visible on the response (`degraded`), never only in
a log line: the per-request note list, the classify and rerank fallback
paths, isolation between requests, bounds, and the output-model field."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from server.clients import _http
from server.observability import degradations as D
from server.observability import provider_health
from server.settings import settings


def setup_function() -> None:
    D.begin()
    provider_health.reset()


def test_begin_note_current_round_trip_and_bounds():
    assert D.current() == []
    D.note("classify", "caller_type_kept", RuntimeError("boom"))
    D.note("rerank", "input_order_kept", "malformed payload")
    D.note("x", "y")  # no reason
    assert D.current() == [
        "classify: caller_type_kept (RuntimeError)",
        "rerank: input_order_kept (malformed payload)",
        "x: y",
    ]
    # bounded: at most 8 notes, reasons clipped, newlines flattened
    for i in range(20):
        D.note("p", f"e{i}", "line1\nline2" + "z" * 400)
    cur = D.current()
    assert len(cur) == 8 and "\n" not in "".join(cur) and len(cur[-1]) < 220
    # current() is a copy
    cur.append("nope")
    assert len(D.current()) == 8


def test_a_repeated_note_is_listed_once_and_the_cap_counts_distinct_notes():
    """Two bounded reads of one request that both time out, or the two declined-call
    reads, record the same entry: it is listed once and takes one place of the eight."""
    D.begin()
    for _ in range(10):
        D.partial("code_index", "declined_calls_uncounted", ConnectionError("x"))
    for i in range(7):
        D.partial("p", f"e{i}")
    assert D.current()[0] == "code_index: declined_calls_uncounted (ConnectionError)"
    assert len(D.current()) == 8 and len(set(D.current())) == 8
    assert D.current()[-1] == "p: e6"


def test_a_held_group_is_listed_until_its_swap_and_another_holder_keeps_its_copy():
    D.begin()
    D.partial("memory", "first")
    held = D.hold(["rerank: input_order_kept (TimeoutError)", "knowledge: spans_unnarrowed"])
    other = D.hold(["rerank: input_order_kept (TimeoutError)"])
    with D.unit():
        inner = D.hold(["llm: fallback_model_answered"])
        assert D.current() == ["llm: fallback_model_answered"]
    assert D.current() == [
        "memory: first",
        "rerank: input_order_kept (TimeoutError)",
        "knowledge: spans_unnarrowed",
        "llm: fallback_model_answered",
    ]
    held.swap([])
    inner.swap([])  # still swappable once its unit has ended
    assert D.current() == ["memory: first", "rerank: input_order_kept (TimeoutError)"]
    other.swap([])
    D.partial("memory", "first")
    assert D.current() == ["memory: first"]
    held.swap([f"x: {i}" for i in range(10)])
    assert len(D.current()) == D._MAX_NOTES


def test_a_note_a_held_group_also_lists_stays_after_the_swap():
    rerank = "rerank: input_order_kept (TimeoutError)"
    D.begin()
    held = D.hold([rerank])
    D.partial("rerank", "input_order_kept", TimeoutError())
    assert D.current() == [rerank]
    held.swap([])
    assert D.current() == [rerank]
    # A unit's notes reach the caller through restore, which counts the same way.
    D.begin()
    held = D.hold([rerank])
    with D.unit():
        D.partial("rerank", "input_order_kept", TimeoutError())
    held.swap([])
    assert D.current() == [rerank]


def test_an_unkeepable_unit_names_nothing_and_keeps_its_callers_answer_out():
    D.begin()
    with D.unit():
        assert D.keepable()
    with D.unit():
        with D.unit():  # a code.search run inside the ask that builds on it
            D.unkeepable()
            assert not D.keepable()
        assert not D.keepable() and D.current() == []
    with D.unit():
        assert D.keepable()  # an earlier unit's mark is not this one's
    assert not D.keepable() and D.on_response({}) == {}


def test_a_scoped_list_held_as_it_stands_keeps_its_groups_and_mark():
    """A step that holds its scoped list (the memory stack, a knowledge render) keeps a
    group set inside it, which a later swap still changes, and its `unkeepable` mark;
    swapping the step's own group empty takes all of them back."""
    D.begin()
    with D.unit():
        with D.scoped() as noted:
            inner = D.hold([])
            D.unkeepable()
        step = D.hold(noted)
        assert D.current() == [] and not D.keepable()  # the mark alone
        inner.swap(["knowledge: ordinary (y)"])
        assert D.current() == ["knowledge: ordinary (y)"]
        step.swap([])
        assert D.current() == [] and D.keepable()


def test_a_held_group_at_the_cap_keeps_no_note_out():
    D.begin()
    full = [f"x: {i}" for i in range(D._MAX_NOTES)]
    held = D.hold(full)
    D.partial("x", "0")  # listed by the group too
    D.partial("memory", "first")  # past the cap while the group is held
    assert D.current() == full
    held.swap([])
    assert D.current() == ["x: 0", "memory: first"]


def test_notes_feed_provider_health():
    D.note("classify", "caller_type_kept", "HTTP 502")
    st = provider_health.status()
    assert st.get("degraded") is True or any(
        k == "classify" for k in (st.get("providers") or {})
    ), st


def test_a_partial_note_leaves_provider_health_alone():
    D.partial("code_index", "lexical_leg_dropped", ConnectionError("x"))
    assert D.current() == ["code_index: lexical_leg_dropped (ConnectionError)"]
    assert "code_index" not in (provider_health.status().get("providers") or {})


def test_a_unit_reads_only_its_own_notes_and_the_request_still_names_them():
    """A cache inside a unit keeps an answer only when the unit noted nothing; a note
    the request made before it does not stop that, and the response lists both."""
    D.partial("rerank", "input_order_kept", "x")
    with D.unit():
        assert D.current() == []
        D.partial("code_index", "fan_in_dropped", "y")
        assert D.current() == ["code_index: fan_in_dropped (y)"]
    assert D.current() == ["rerank: input_order_kept (x)", "code_index: fan_in_dropped (y)"]


@pytest.mark.asyncio
async def test_a_unit_in_gathered_child_tasks_lists_its_notes_in_the_parent():
    """A task runs in a copy of the context that holds the request's list: each child's
    unit reads only its own notes, and leaves them in the request's list."""
    D.begin()
    D.partial("rerank", "input_order_kept", "x")

    async def child(name: str) -> list[str]:
        with D.unit():
            await asyncio.sleep(0)
            D.partial("code_index", f"{name}_dropped", "y")
            return D.current()

    own = await asyncio.gather(child("a"), child("b"))
    assert own == [["code_index: a_dropped (y)"], ["code_index: b_dropped (y)"]]
    assert D.current() == [
        "rerank: input_order_kept (x)",
        "code_index: a_dropped (y)",
        "code_index: b_dropped (y)",
    ]


@pytest.mark.asyncio
async def test_requests_are_isolated_by_contextvar():
    D.begin()
    D.note("a", "b")

    async def other() -> list[str]:
        D.begin()
        D.note("c", "d")
        return D.current()

    # a task runs in a COPY of the context; begin() inside it must not touch ours
    got = await asyncio.create_task(other())
    assert got == ["c: d"]
    assert D.current() == ["a: b"]


def test_note_never_raises_on_garbage():
    class Bad:
        def __str__(self):
            raise RuntimeError("no str")

    D.note("p", "e", Bad())
    assert len(D.current()) <= 1


@pytest.mark.asyncio
async def test_classify_fallbacks_note_the_degradation(monkeypatch):
    from server.memory.app import classify as C

    class _Resp:
        def __init__(self, payload, status=200):
            self._p, self.status_code = payload, status

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError("502", request=None, response=None)  # type: ignore[arg-type]

        def json(self):
            return self._p

    class _Client:
        """The model client: answers every post with `resp`."""

        def __init__(self, resp):
            self._resp = resp

        async def post(self, *a, **k):
            return self._resp

    # a model call: the classifier is at a listed gateway host
    monkeypatch.setattr(settings, "inference_gateway_hosts", "gateway.example")
    # 1. transport error → caller's type kept, noted
    monkeypatch.setattr(_http, "get_model_client", lambda: _Client(_Resp({}, 502)))
    D.begin()
    assert (
        await C.classify(
            org="acme",
            namespace="ns",
            endpoint="https://gateway.example/c",
            prompt_template="",
            value="v",
            valid_types=["fact"],
        )
        == ""
    )
    assert D.current() and D.current()[0].startswith("classify: caller_type_kept (HTTPStatusError")
    # 2. unregistered type → noted with the offending type
    monkeypatch.setattr(_http, "get_model_client", lambda: _Client(_Resp({"memory_type": "weird"})))
    D.begin()
    assert (
        await C.classify(
            org="acme",
            namespace="ns",
            endpoint="https://gateway.example/c",
            prompt_template="",
            value="v",
            valid_types=["fact"],
        )
        == ""
    )
    assert "'weird' not a registered type" in D.current()[0]
    # 3. success → nothing degraded, health records success
    monkeypatch.setattr(_http, "get_model_client", lambda: _Client(_Resp({"memory_type": "fact"})))
    D.begin()
    assert (
        await C.classify(
            org="acme",
            namespace="ns",
            endpoint="https://gateway.example/c",
            prompt_template="",
            value="v",
            valid_types=["fact"],
        )
        == "fact"
    )
    assert D.current() == []


@pytest.mark.asyncio
async def test_rerank_http_fallback_notes_the_degradation(monkeypatch):
    from server.memory.app import rerank as R

    class _Client:
        """The model client: every post times out."""

        async def post(self, *a, **k):
            raise httpx.ReadTimeout("slow reranker")

    monkeypatch.setattr(_http, "get_model_client", _Client)
    monkeypatch.setattr(R.settings, "rerank_endpoints_json", '{"slow": "http://x"}')
    cands = [
        R.RerankCandidate(
            memory_key="k", namespace="n", content_excerpt="c", memory_type="fact", similarity=0.5
        )
    ]
    D.begin()
    out = await R.rerank(endpoint="slow", prompt_template="", query="q", candidates=cands)
    assert out == cands  # fail-open order kept
    # The note reaches the op's `degraded` list: the kind, the text in the log.
    assert D.current() == ["rerank: input_order_kept (ReadTimeout)"]


def test_output_models_carry_degraded():
    from server.memory.api.models_crud import MemorySetOutput
    from server.memory.api.models_search import MemorySearchOutput

    assert MemorySetOutput(version=1).degraded == []
    assert MemorySearchOutput(results=[], embedding_model="m").degraded == []
    assert (
        MemorySetOutput(version=1, degraded=["classify: caller_type_kept"])
        .degraded[0]
        .startswith("classify")
    )


def test_on_response_puts_the_requests_notes_after_the_ops_own_each_once():
    D.begin()
    assert D.on_response({"found": True}) == {"found": True}  # nothing degraded: no key
    assert D.on_response({"found": True, "degraded": []}) == {"found": True}
    D.partial("rerank", "input_order_kept", "x")
    D.partial("code_index", "risk_unannotated", "y")
    body = {"version": 1, "degraded": ["rerank: input_order_kept (x)"]}
    assert D.on_response(body)["degraded"] == [
        "rerank: input_order_kept (x)",
        "code_index: risk_unannotated (y)",
    ]
    assert D.on_response(["a list"]) == ["a list"]  # a non-dict result passes as it is


def test_every_op_response_carries_the_requests_notes_on_both_transports():
    """An op whose output declares no `degraded` (memory.get) answers it on HTTP's body and
    on MCP's lean result; the lean pass drops a section's own copy, not the top one."""
    from server.memory.api.models_crud import MemoryGetOutput
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.arg_check import response_body
    from server.transport.lean_results import mcp_op_result

    op = OPERATIONS_BY_NAME["memory.get"]
    D.begin()
    assert "degraded" not in response_body(op, {}, MemoryGetOutput(found=False))
    assert "degraded" not in mcp_op_result("memory.get", {"found": False}, {}, None)

    D.partial("memory.webhook", "not_announced", "z")
    assert response_body(op, {}, MemoryGetOutput(found=False))["degraded"] == [
        "memory.webhook: not_announced (z)"
    ]
    nested = {"found": False, "section": {"degraded": ["inner"], "n": 1}}
    lean = mcp_op_result("memory.get", nested, {}, None)
    assert lean["degraded"] == ["memory.webhook: not_announced (z)"]
    assert lean["section"] == {"n": 1}
    # A stored answer (an idempotent replay) keeps its own top-level list; an empty one
    # is dropped.
    from server.transport.lean_results import lean_result

    stored = {"found": False, "degraded": ["rerank: input_order_kept (x)"], "section": nested}
    assert lean_result(stored, {}) == {
        "found": False,
        "degraded": ["rerank: input_order_kept (x)"],
        "section": {"found": False, "section": {"n": 1}},
    }
    assert "degraded" not in lean_result({"found": True, "degraded": []}, {})


def test_loom_search_says_degraded_in_its_text_and_its_structured_result():
    from types import SimpleNamespace

    from server.memory.api.models_loom_search import SearchInput
    from server.memory.api.models_search import MemorySearchOutput
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.mcp_outcome import _search_answer
    from server.transport.next_render import mcp_listing

    memory = MemorySearchOutput(results=[], embedding_model="m").model_dump()
    payload = {"memory": memory, "knowledge": {}, "profile": {}, "conversations": {}}
    result = SimpleNamespace(model_dump=lambda: payload)
    call = SimpleNamespace(
        op=OPERATIONS_BY_NAME["search.query"],
        input_obj=SearchInput(org="o", namespace="team", query="q"),
        arguments={"query": "q"},
        rl_ns="team",
        auth=None,
        mcp_session_id="",
        listing=lambda: mcp_listing(None, None),
        reads_by_address=lambda: True,
    )
    D.begin()
    clean = asyncio.run(_search_answer(call, result))  # type: ignore[arg-type]
    assert "degraded" not in clean["structuredContent"]
    assert "Degraded" not in clean["content"][0]["text"]

    D.partial("rerank", "input_order_kept", "ReadTimeout")
    answer = asyncio.run(_search_answer(call, result))  # type: ignore[arg-type]
    assert answer["structuredContent"]["degraded"] == ["rerank: input_order_kept (ReadTimeout)"]
    assert answer["content"][0]["text"].endswith(
        "\nDegraded: rerank: input_order_kept (ReadTimeout)."
    )
