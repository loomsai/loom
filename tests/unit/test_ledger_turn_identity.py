"""A ledger row carries the prompt and the tool call its caller declared: the
X-Loom-Prompt-Id and X-Loom-Tool-Call-Id headers over HTTP, `_meta.loom` over MCP. A
malformed id reads '' and never fails the call, a row outside a call names none, and the
worker row of a pass a request runs or starts books to that request's turn.

The ops run behind the real router and MCP dispatch with stub handlers
(`tests.unit.test_op_transport_contract`), and each row is appended to a list in place
of its delivery."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

import tests.unit.test_op_transport_contract as contract
from server.observability import cost_accumulator, invocation, ledger
from server.observability.events import AgentEvent
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit._mcp_request import handle_request

_OP = OPERATIONS_BY_NAME["memory.get"]
# Every character the declared-id rule admits.
_WELL_FORMED = "toolu_01:Ab.c-9"
_MALFORMED = ("p" * 129, "has space", "a/b", "")


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[contract._Env, list[AgentEvent]]]:
    """The router and the MCP dispatch with the transports' own row builders."""
    from server.transport import http as http_mod
    from server.transport import mcp_call, mcp_outcome

    rows: list[AgentEvent] = []
    builders = [
        (http_mod, "_emit_event", http_mod._emit_event),
        (mcp_call, "_emit_mcp_event", mcp_call._emit_mcp_event),
        (mcp_outcome, "_emit_mcp_event", mcp_outcome._emit_mcp_event),
    ]
    app = contract._patched_app(monkeypatch)
    env = next(app)
    for module, name, builder in builders:
        monkeypatch.setattr(module, name, builder)
    monkeypatch.setattr(ledger, "_dispatch_event", rows.append)
    yield env, rows
    app.close()


def _post(env: contract._Env, **declared: str) -> Any:
    headers = {"Authorization": "Bearer tok-viewer", **declared}
    return env.http.post(_OP.http_path, json=contract._body(_OP), headers=headers)


def _mcp(meta: dict[str, Any]) -> dict[str, Any] | None:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": _OP.mcp_tool_name,
            "arguments": contract._body(_OP),
            "_meta": {"loom": meta},
        },
    }
    return asyncio.run(handle_request(payload, auth=contract._principal(Role.VIEWER)))


def test_an_http_row_carries_the_ids_its_headers_declare(
    served: tuple[contract._Env, list[AgentEvent]],
) -> None:
    env, rows = served
    response = _post(env, **{"X-Loom-Prompt-Id": "prompt-1", "X-Loom-Tool-Call-Id": _WELL_FORMED})
    assert response.status_code == 200
    (row,) = rows
    assert (row.prompt_id, row.tool_call_id) == ("prompt-1", _WELL_FORMED)
    stored = row.to_row()
    assert (stored["prompt_id"], stored["tool_call_id"]) == ("prompt-1", _WELL_FORMED)


@pytest.mark.parametrize("malformed", _MALFORMED)
def test_an_http_call_with_a_malformed_id_succeeds_and_books_none(
    served: tuple[contract._Env, list[AgentEvent]], malformed: str
) -> None:
    env, rows = served
    response = _post(env, **{"X-Loom-Prompt-Id": malformed, "X-Loom-Tool-Call-Id": "call-1"})
    assert response.status_code == 200
    (row,) = rows
    assert row.success
    assert (row.prompt_id, row.tool_call_id) == ("", "call-1")


def test_an_mcp_row_carries_the_ids_its_meta_declares(
    served: tuple[contract._Env, list[AgentEvent]],
) -> None:
    _, rows = served
    answer = _mcp({"prompt_id": "prompt-2", "tool_call_id": "call-2"})
    assert answer is not None and "error" not in answer
    (row,) = rows
    assert (row.prompt_id, row.tool_call_id) == ("prompt-2", "call-2")


@pytest.mark.parametrize("malformed", [*_MALFORMED, "naïve", 12, None, ["prompt-3"]])
def test_an_mcp_call_with_a_malformed_id_succeeds_and_books_none(
    served: tuple[contract._Env, list[AgentEvent]], malformed: Any
) -> None:
    _, rows = served
    answer = _mcp({"prompt_id": malformed, "tool_call_id": "call-3"})
    assert answer is not None and "error" not in answer
    (row,) = rows
    assert row.success
    assert (row.prompt_id, row.tool_call_id) == ("", "call-3")


def test_outside_a_call_the_turn_is_undeclared() -> None:
    assert ledger.turn_identity() == ledger.TurnIdentity("", "", "", "")


_DECLARED = {"x-loom-prompt-id": "prompt-4", "x-loom-tool-call-id": "call-4"}


@pytest.fixture
def worker_rows(monkeypatch: pytest.MonkeyPatch) -> list[AgentEvent]:
    rows: list[AgentEvent] = []
    monkeypatch.setattr(
        "server.observability.events.get_emitter", lambda: SimpleNamespace(emit=rows.append)
    )
    return rows


def _ingest_pass() -> None:
    """The ingest pass with the worker identity it binds, one LLM and one embedding call."""
    from server.workers.cost_event import emit_worker_cost_event_for
    from server.workers.status import record_pass

    with record_pass("code_ingest"):
        assert invocation.declared("origin") == "worker"
        acc = cost_accumulator.begin_op()
        acc.add_llm("gpt-4o-mini", 1000, 100)
        acc.add_embed("text-embedding-3-small", 500)
        emit_worker_cost_event_for(
            org="acme",
            namespace="team-a",
            operation="worker.code_ingest",
            started=time.monotonic(),
        )


def test_a_worker_pass_inside_a_request_books_to_its_turn(worker_rows: list[AgentEvent]) -> None:
    # As `code.refresh wait=true` runs it: inside the request.
    with invocation.http_call(_DECLARED, "code.refresh"):
        _ingest_pass()
    (row,) = worker_rows
    assert (row.kind, row.prompt_id, row.tool_call_id) == ("worker", "prompt-4", "call-4")
    assert [(e.model, e.kind) for e in row.cost_by_model] == [
        ("gpt-4o-mini", "llm"),
        ("text-embedding-3-small", "embedding"),
    ]


def test_a_pass_a_request_starts_books_to_its_turn_after_it_returns(
    worker_rows: list[AgentEvent],
) -> None:
    from server.core.background import TaskSet

    async def _ingest() -> None:
        _ingest_pass()

    async def _refresh() -> None:
        # As `code.refresh` without `wait` runs it: spawned, and run once the request is done.
        with invocation.http_call(_DECLARED, "code.refresh"):
            task = TaskSet().spawn(_ingest(), name="code-refresh")
        assert not task.done()
        assert invocation.declared("prompt_id") == ""
        await task

    asyncio.run(_refresh())
    (row,) = worker_rows
    assert (row.kind, row.prompt_id, row.tool_call_id) == ("worker", "prompt-4", "call-4")
