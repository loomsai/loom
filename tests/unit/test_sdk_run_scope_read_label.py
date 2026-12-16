"""A RunScope must LABEL every call with the X-Loom-Run-Id header, and never
scope a recall read's body (body run_id filters the read to the run's own
rows and silently empties recall; a run labels a read). Exercised on the
REAL transport (only _post_once, the HTTP boundary, is stubbed) so the header /
body split the transport applies is actually tested — and with auto_run=False,
proving run_scope alone gets it right, not just the ambient run."""

from __future__ import annotations

from typing import Any

import pytest
from loom import Agent

AMBIENT_HEADER = "X-Loom-Run-Id"


class _Capture:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []
        self.run_id = "run-1"

    async def __call__(
        self, op_path: str, payload: dict[str, Any], headers: dict[str, str], timeout_s=None
    ):
        self.calls.append((op_path, dict(payload), dict(headers)))
        if op_path == "/v1/run.begin":
            return {"run_id": self.run_id, "status": "active"}
        if op_path == "/v1/run.complete":
            return {"run_id": "run-1", "status": payload.get("status", "completed")}
        if op_path == "/v1/memory.search":
            return {"results": [], "embedding_model": "x"}
        if op_path == "/v1/memory.ask":
            return {"answer": "", "memory_keys": [], "source": "synthesized", "abstain": True}
        return {}

    def last(self, op: str) -> tuple[dict[str, Any], dict[str, str]]:
        for o, p, h in reversed(self.calls):
            if o == op:
                return p, h
        raise AssertionError(f"no call to {op}")


@pytest.fixture
def agent() -> Agent:
    a = Agent(org="o", namespace="n", agent="ag", api_key="x", auto_run=False)
    a.transport._post_once = _Capture()  # type: ignore[assignment,method-assign]
    return a


async def test_recall_read_is_labelled_not_filtered(agent: Agent) -> None:
    cap: Any = agent.transport._post_once
    async with agent.run_scope(goal="fix CI"):
        await agent.memory.search("what broke ci?")
        await agent.memory.set("k1", "CI runner image was pinned")

    # search: run id is the label header, and NOT a body filter
    sbody, sheaders = cap.last("/v1/memory.search")
    assert "run_id" not in sbody, f"recall body must not carry run_id: {sbody.get('run_id')!r}"
    assert sheaders.get(AMBIENT_HEADER) == "run-1"

    # set: run id stays in the body (provenance for the write)
    wbody, _ = cap.last("/v1/memory.set")
    assert wbody.get("run_id") == "run-1"


async def test_explicit_run_filter_on_search_is_preserved(agent: Agent) -> None:
    cap: Any = agent.transport._post_once
    async with agent.run_scope(goal="g"):
        # a caller deliberately scoping the read to ANOTHER run keeps that filter
        await agent.memory.search("q", run_id="other-run")
    sbody, sheaders = cap.last("/v1/memory.search")
    assert sbody.get("run_id") == "other-run"  # explicit filter kept in body
    assert sheaders.get(AMBIENT_HEADER) == "run-1"  # active run still labelled


async def test_search_trace_is_labelled_like_search(agent: Agent) -> None:
    # search_trace reads the same scope as search: the run labels the read, it does
    # not filter the trace to the run's rows.
    cap: Any = agent.transport._post_once
    async with agent.run_scope(goal="g"):
        await agent.memory.search_trace("q")
    body, headers = cap.last("/v1/memory.search_trace")
    assert "run_id" not in body
    assert headers.get(AMBIENT_HEADER) == "run-1"


async def test_a_call_to_an_op_with_no_run_id_field_carries_the_header(agent: Agent) -> None:
    """`memory.promote` declares no `run_id`, so the server drops the body's and reads the
    run from the header alone: without the header the call's ledger row names no run."""
    from server.memory.api.models_lifecycle import MemoryPromoteInput

    assert "run_id" not in MemoryPromoteInput.model_fields
    cap: Any = agent.transport._post_once
    async with agent.run_scope(goal="g"):
        await agent.memory.promote("k1")
        await agent.call("grants.list")
    for op in ("/v1/memory.promote", "/v1/grants.list"):
        _, headers = cap.last(op)
        assert headers.get(AMBIENT_HEADER) == "run-1", op


async def test_a_write_in_the_scope_carries_the_header_and_its_body_run_id(agent: Agent) -> None:
    """The header is added to a write, whose body `run_id` (the row's provenance) stays."""
    cap: Any = agent.transport._post_once
    async with agent.run_scope(goal="g"):
        await agent.memory.set("k1", "v")
    body, headers = cap.last("/v1/memory.set")
    assert body.get("run_id") == "run-1"
    assert headers.get(AMBIENT_HEADER) == "run-1"


@pytest.mark.parametrize("run_id", ["rün-1", "line\nbreak"])
async def test_a_run_id_a_header_cannot_carry_labels_nothing(agent: Agent, run_id: str) -> None:
    """A run id is the caller's own string. One with a non-ASCII or control character is
    not a header value: sending it raises before the request, so the write that carries it
    in the body would fail for its label. Such a call goes out unlabelled."""
    cap: Any = agent.transport._post_once
    cap.run_id = run_id
    async with agent.run_scope(goal="g", run_id=run_id):
        await agent.memory.set("k1", "v")
        await agent.memory.search("q")
    body, headers = cap.last("/v1/memory.set")
    assert body.get("run_id") == run_id and AMBIENT_HEADER not in headers
    # The read is still not filtered to the run's own rows.
    body, headers = cap.last("/v1/memory.search")
    assert "run_id" not in body and AMBIENT_HEADER not in headers


async def test_a_call_outside_a_scope_carries_no_header(agent: Agent) -> None:
    """A scope that has exited labels nothing: the calls before and after it name no run."""
    cap: Any = agent.transport._post_once
    await agent.memory.promote("before")
    async with agent.run_scope(goal="g"):
        pass
    await agent.memory.promote("after")
    await agent.memory.search("q")
    sent = [h for op, _, h in cap.calls if op in ("/v1/memory.promote", "/v1/memory.search")]
    assert len(sent) == 3
    assert all(AMBIENT_HEADER not in h for h in sent)
    # The scope's own begin and complete are sent outside it.
    for op in ("/v1/run.begin", "/v1/run.complete"):
        assert AMBIENT_HEADER not in cap.last(op)[1], op
