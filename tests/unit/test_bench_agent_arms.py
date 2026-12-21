"""bench/agent_arms.py: the isolated arms' tools, their HTTP dispatcher and the text probes,
and the shipped arms' tool search, MCP dispatcher and hook runner.

The Loom server is an httpx.MockTransport that answers each op with a scripted reply and
keeps every body, so a test reads exactly what the harness sent for a model's call. The
shipped arms are checked against the recorded Claude Code request
(`bench/fixtures/claude_code_request.json`); the hook tests run the plugin's hooks with
node against a local server that answers with the recording's responses.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import threading
import time
from collections import defaultdict, deque
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import agent_arms
from bench.agent_arms import (
    HARNESS_FIELDS,
    HOOK_VARIABLES_LEFT_OUT,
    ISOLATED_OPS,
    RECORDING_MISS,
    SHIPPED_SYSTEM_PROMPT,
    WRITE_REFUSAL,
    HookEnv,
    HttpDispatcher,
    Listing,
    McpDispatcher,
    McpSession,
    RecordedDispatcher,
    Recording,
    RecordingError,
    SearchedDispatcher,
    SystemTool,
    anthropic_tools,
    chunk_sessions_in,
    claude_code,
    context_message,
    fetch_listing,
    forced_args,
    fresh_home,
    hit_kinds,
    hook_commands,
    hook_preview,
    hook_variables,
    listed_descriptor,
    listing_diff,
    load_recordings,
    memory_keys_in,
    normalized_args,
    op_tool,
    recording_key,
    refs_in,
    run_event,
    tool_ops,
    tool_search_result,
)
from bench.agent_loop import BUDGET_MESSAGE, TOOL_SEARCH, LoopLimits, ToolOutcome, run_loop
from bench.record_claude_code_request import PREVIEW_TEXTS, StubServer
from server.core.errors import PastTimeUnsupportedError
from server.llm import traits
from server.memory.app.past_time import instants_of
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport.lean_results import SINGLE_CHANNEL_AGENTS, keep_coverage, mcp_op_result
from server.transport.mcp_identity import _client_name_to_agent

OPS = sorted({op for ops in ISOLATED_OPS.values() for op in ops})


class _Loom:
    def __init__(self, replies: dict[str, httpx.Response | dict[str, Any]]) -> None:
        self.replies = replies
        self.sent: list[tuple[str, dict[str, Any]]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        self.sent.append((op, json.loads(request.content)))
        reply = self.replies[op]
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)


def _call(
    loom: _Loom, arm: str, name: str, args: dict[str, Any], date: str = "2023-05-30"
) -> ToolOutcome:
    async def go() -> ToolOutcome:
        async with httpx.AsyncClient(transport=httpx.MockTransport(loom.handle)) as client:
            d = HttpDispatcher(
                client,
                "http://loom.test/",
                "token",
                org="dev",
                namespace="lme-1",
                allowed=tool_ops(arm),
                observation_date=date,
                ingest_inflight=lambda: 3,
            )
            return await d.call(name, args)

    return asyncio.run(go())


@pytest.mark.parametrize("op", OPS)
def test_op_tool_hides_harness_fields(op: str) -> None:
    schema = op_tool(op)["input_schema"]
    assert not set(schema["properties"]) & HARNESS_FIELDS
    assert not set(schema["required"]) & HARNESS_FIELDS


@pytest.mark.parametrize("op", OPS)
def test_op_tool_hides_mcp_hidden_fields(op: str) -> None:
    listed = listed_descriptor(op)["inputSchema"]["properties"]
    assert "org" not in listed  # the MCP listing never shows it
    props = op_tool(op)["input_schema"]["properties"]
    assert set(props) == set(listed) - HARNESS_FIELDS - set(forced_args(op, ""))


@pytest.mark.parametrize("arm", sorted(ISOLATED_OPS))
def test_arm_tools_offer_no_forced_field(arm: str) -> None:
    # A forced value overrides the model's, so offering the field offers a control
    # that does nothing.
    for tool in agent_arms.arm_tools(arm):
        op = tool_ops(arm)[tool["name"]]
        assert not set(forced_args(op, "2023-05-30")) & set(tool["input_schema"]["properties"])


@pytest.mark.parametrize("op", OPS)
def test_op_tool_uses_mcp_name_and_description(op: str) -> None:
    tool = op_tool(op)
    assert tool["name"] == OPERATIONS_BY_NAME[op].mcp_tool_name
    assert tool["description"] == listed_descriptor(op)["description"] != ""
    assert [t["name"] for t in agent_arms.arm_tools("both")] == [
        OPERATIONS_BY_NAME[o].mcp_tool_name for o in ISOLATED_OPS["both"]
    ]


def test_http_dispatcher_refuses_other_tools() -> None:
    loom = _Loom({})
    name = OPERATIONS_BY_NAME["conversation.search"].mcp_tool_name
    out = _call(loom, "extracted", name, {"query": "tea"})
    assert out.is_error and out.text == f"Unknown tool: {name}" and out.op == ""
    assert loom.sent == []


def test_http_dispatcher_forces_search_arguments() -> None:
    loom = _Loom({"memory.search": {"results": []}})
    model_args = {
        "query": "tea",
        "org": "other",
        "namespace": "elsewhere",
        "namespace_scope": "all",
        "rerank": "llm",
        "observation_date": "yesterday",
        "top_k": 5,
    }
    out = _call(loom, "extracted", "loom_memory_search", model_args)
    assert not out.is_error and out.op == "memory.search"
    op, body = loom.sent[0]
    assert op == "memory.search"
    assert body["org"] == "dev" and body["namespace"] == "lme-1"
    assert body["agent"] == "*" and body["user_id"] == "-"
    assert body["namespace_scope"] == "this" and body["rerank"] == "none"
    assert body["legs"] == ["memory", "sessions"] and body["chunk_max_share"] == 1.0
    assert body["observation_date"] == "2023-05-30"
    assert body["query"] == "tea" and body["top_k"] == 5
    assert out.trace == {"ingest_inflight": 3}


@pytest.mark.parametrize("time_field", ["as_of", "known_as_of"])
def test_search_at_another_time_sends_no_forced_legs(time_field: str) -> None:
    """The server refuses `legs` beside a time field, and the model never sees `legs`, so
    it cannot leave it out: the harness does. The other forced fields still go."""
    loom = _Loom({"memory.search": {"results": []}})
    args = {"query": "tea", time_field: "2023-02-07T00:00:00Z"}
    out = _call(loom, "extracted", "loom_memory_search", args)
    assert not out.is_error
    _, body = loom.sent[0]
    assert "legs" not in body and body[time_field] == "2023-02-07T00:00:00Z"
    assert body["namespace_scope"] == "this" and body["chunk_max_share"] == 1.0
    # A null time field asks for no other time: the legs go.
    loom = _Loom({"memory.search": {"results": []}})
    _call(loom, "extracted", "loom_memory_search", {"query": "tea", time_field: None})
    assert loom.sent[0][1]["legs"] == ["memory", "sessions"]


def _past_time_refusal(*fields: str) -> httpx.Response:
    """The server's 422 for a time field beside arguments only today's state answers."""
    with pytest.raises(PastTimeUnsupportedError) as refused:
        instants_of(
            "memory.search",
            known_as_of=None,
            as_of=datetime(2023, 2, 7, tzinfo=UTC),
            todays=dict.fromkeys(fields, True),
        )
    return httpx.Response(422, json={"detail": refused.value.to_detail()})


@pytest.mark.parametrize(("fields", "forced"), [(("legs",), True), (("bodies", "page"), False)])
def test_past_time_refusal_names_its_fields(fields: tuple[str, ...], forced: bool) -> None:
    """A past-time refusal names its fields in its message, not in `loc`: one the harness
    forced is the harness's fault, never the model's."""
    loom = _Loom({"memory.search": _past_time_refusal(*fields)})
    out = _call(loom, "extracted", "loom_memory_search", {"query": "tea"})
    assert out.is_error and out.trace["error_code"] == "422"
    assert out.trace["refused_fields"] == list(fields)
    assert out.trace["forced_field_refused"] is forced


def test_forced_observation_date_is_iso() -> None:
    assert forced_args("memory.search", "2023-05-30")["observation_date"] == "2023-05-30"
    assert "observation_date" not in forced_args("memory.search", "")
    assert forced_args("conversation.search", "2023-05-30") == {"namespace_scope": "this"}
    assert forced_args("conversation.get", "2023-05-30") == {}


@pytest.mark.parametrize(
    ("detail", "fields", "forced"),
    [
        ({"errors": [{"loc": ["body", "rerank"], "msg": "bad"}]}, ["rerank"], True),
        ([{"loc": ["body", "top_k"], "msg": "too big"}], ["top_k"], False),
    ],
)
def test_http_dispatcher_4xx_is_error_result(detail: Any, fields: list[str], forced: bool) -> None:
    loom = _Loom({"memory.search": httpx.Response(422, json={"detail": detail})})
    out = _call(loom, "extracted", "loom_memory_search", {"query": "tea"})
    assert out.is_error and out.op == "memory.search"
    assert str(out.text).startswith("memory.search failed (422): ")
    assert out.trace["error_code"] == "422" and out.trace["refused_fields"] == fields
    assert out.trace["forced_field_refused"] is forced


def test_tool_errors_counted_with_codes() -> None:
    loom = _Loom({"conversation.get": httpx.Response(404, text="no such ref")})
    out = _call(loom, "raw_sessions", "loom_conversation_get", {"ref": "session:x#1"})
    assert out.is_error and out.trace["error_code"] == "404"
    assert out.trace["excerpt"] == "no such ref" and "refused_fields" not in out.trace

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async def go() -> ToolOutcome:
        async with httpx.AsyncClient(transport=httpx.MockTransport(down)) as client:
            d = HttpDispatcher(
                client,
                "http://loom.test",
                "t",
                org="dev",
                namespace="n",
                allowed=tool_ops("raw_sessions"),
                observation_date="",
            )
            return await d.call("loom_conversation_search", {"query": "x"})

    out = asyncio.run(go())
    assert out.is_error and out.trace["error_code"] == "transport"
    assert out.trace["search_mode"] == "default"


def test_isolated_results_are_lean() -> None:
    reply = {
        "hits": [
            {"ref": "session:s1#2", "content": "I like tea", "match": "lexical", "score": 1.0}
        ],
        "trace_id": "t1",
    }
    loom = _Loom({"conversation.search": reply})
    args = {"query": "tea"}
    out = _call(loom, "raw_sessions", "loom_conversation_search", args)
    model = OPERATIONS_BY_NAME["conversation.search"].output_model
    rendered = keep_coverage(
        model, reply, mcp_op_result("conversation.search", reply, args, None, toolset="coding")
    )
    assert out.text == json.dumps(rendered, separators=(",", ":"), ensure_ascii=False)
    assert out.matches == {"session:s1#2": "lexical"}


def test_refs_and_memory_keys_extracted() -> None:
    text = (
        'see session:abc-1#3 and "session:def#12", [memory:lme-1/fact-7] and '
        '{"memory_key": "summary:abc-1"}'
    )
    assert refs_in(text) == {"session:abc-1#3", "session:def#12"}
    assert memory_keys_in(text) == {"fact-7", "summary:abc-1"}


def test_chunk_ids_map_to_sessions() -> None:
    assert chunk_sessions_in('{"memory_key":"chunk:s1:0"} chunk:s2:14') == {"s1", "s2"}
    result = {
        "results": [
            {"memory_key": "chunk:s1:0", "source": "chunk"},
            {"memory_key": "summary:s1"},
            {"memory_key": "fact-1"},
            {"memory_key": "fact-2"},
        ]
    }
    assert hit_kinds("memory.search", result) == {"chunk": 1, "summary": 1, "fact": 2}
    assert hit_kinds("conversation.search", result) == {}


# ---------------------------------------------------------------- shipped arms

FIXTURE = claude_code()
PREFIX = FIXTURE["tool_prefix"]
MODEL = "claude-sonnet-5-5"
NODE = pytest.mark.skipif(not shutil.which("node"), reason="the plugin's hooks run with node")


def _descriptor(name: str, *, always_load: bool = False) -> dict[str, Any]:
    d: dict[str, Any] = {
        "name": name,
        "description": f"{name} finds things",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
    }
    if always_load:
        d["_meta"] = {"anthropic/alwaysLoad": True}
    return d


def _recorded_listing() -> Listing:
    """The listing the recording ran with: the loaded tool as recorded, the other Loom
    tools by name. Today's tool descriptions do not enter: a description change must not
    need a new recording."""
    loaded = FIXTURE["tool_search"]["loaded_tool"]
    deferred = next(
        s for s in FIXTURE["context_message"]["sections"] if s["kind"] == "deferred_tools"
    )
    others = [
        {**_descriptor(PREFIX + n), "defer_loading": True}
        for n in deferred["loom_tools"]
        if PREFIX + n != loaded["name"]
    ]
    return Listing([*others, loaded], FIXTURE["mcp"]["instructions"])


def test_anthropic_tools_defers_all_but_always_load() -> None:
    tools = anthropic_tools(
        [_descriptor("loom_search"), _descriptor("loom_op", always_load=True)], PREFIX
    )
    assert [t["name"] for t in tools] == [PREFIX + "loom_search", PREFIX + "loom_op"]
    assert tools[0]["defer_loading"] is True and "defer_loading" not in tools[1]
    assert tools[0]["input_schema"] == _descriptor("x")["inputSchema"]
    listing = Listing(tools)
    names = [t["name"] for t in listing.offered()]
    assert names == [TOOL_SEARCH, PREFIX + "loom_op", "DeferredToolPlaceholder"]
    assert listing.deferred_names() == [PREFIX + "loom_search"]


def test_listing_diff_names_tools() -> None:
    planned = {PREFIX + "loom_search": "a", PREFIX + "loom_op": "b", PREFIX + "loom_x": "c"}
    live = {
        PREFIX + "loom_search": "a2",
        PREFIX + "loom_op": "b",
        PREFIX + "loom_conversation_search": "d",
    }
    assert listing_diff(planned, live) == (
        "changed loom_search, added loom_conversation_search, removed loom_x"
    )
    assert listing_diff(planned, dict(planned)) == ""
    listing = Listing(anthropic_tools([_descriptor("loom_search")], PREFIX))
    listed = listing.with_tool("conversation.search")
    assert listing_diff(listing.tool_hashes, listed.tool_hashes) == "added loom_conversation_search"
    assert listed.tools[-1]["defer_loading"] is True


def test_tool_search_select_and_keywords() -> None:
    tools = anthropic_tools(
        [_descriptor("loom_search"), _descriptor("loom_memory_get"), _descriptor("loom_op")], PREFIX
    )
    out = tool_search_result({"query": f"select:loom_op,{PREFIX}loom_search"}, tools)
    assert not out.is_error and out.op == ""
    assert out.text == [
        {"type": "tool_reference", "tool_name": PREFIX + "loom_op"},
        {"type": "tool_reference", "tool_name": PREFIX + "loom_search"},
    ]
    assert [t["name"] for t in out.loads] == [PREFIX + "loom_op", PREFIX + "loom_search"]
    assert out.note == FIXTURE["tool_search"]["loaded_note"]
    assert out.trace == {
        "tool_search": "select",
        "found": 2,
        "loaded": [PREFIX + "loom_op", PREFIX + "loom_search"],
    }
    # A keyword query ranks name hits first, then description hits.
    out = tool_search_result({"query": "memory things", "max_results": 2}, tools)
    assert [r["tool_name"] for r in out.text][0] == PREFIX + "loom_memory_get"
    assert len(out.text) == 2 and out.trace["tool_search"] == "keyword"


def test_tool_search_unknown_name_answers_recorded_text() -> None:
    """Claude Code answers a name it does not know with a plain text, not an error."""
    tools = anthropic_tools([_descriptor("loom_search")], PREFIX)
    out = tool_search_result({"query": "select:loom_no_such_tool"}, tools)
    assert out.text == FIXTURE["tool_search"]["no_match_text"] and not out.is_error
    assert out.loads == []
    assert out.trace == {"tool_search": "select", "found": 0, "loaded": []}


class _Api:
    """The Messages API: answers each request with the next scripted content."""

    def __init__(self, *contents: list[dict[str, Any]]) -> None:
        self.queue = list(contents)
        self.bodies: list[dict[str, Any]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(json.loads(request.content))
        content = self.queue.pop(0)
        stop = "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn"
        usage = {"input_tokens": 100, "output_tokens": 10}
        return httpx.Response(200, json={"content": content, "stop_reason": stop, "usage": usage})


class _Mcp:
    """The plugin's MCP endpoint: a session id at `initialize`, answers as server-sent
    events, and every request kept with its headers."""

    def __init__(self, results: dict[str, dict[str, Any]] | None = None) -> None:
        self.results = results or {}
        self.requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/mcp"
        assert request.url.query.decode() == FIXTURE["mcp"]["endpoint_query"]
        headers = dict(request.headers)
        if request.method == "DELETE":
            self.requests.append(("DELETE", headers, {}))
            return httpx.Response(200)
        message = json.loads(request.content)
        self.requests.append((message["method"], headers, message.get("params") or {}))
        if "id" not in message:
            return httpx.Response(202)
        method = message["method"]
        if method == "initialize":
            result: dict[str, Any] = {"instructions": FIXTURE["mcp"]["instructions"]}
        elif method == "tools/list":
            cursor = (message.get("params") or {}).get("cursor")
            result = (
                {"tools": [_descriptor("loom_search")], "nextCursor": "p2"}
                if not cursor
                else {"tools": [_descriptor("loom_op", always_load=True)]}
            )
        else:
            name = message["params"]["name"]
            result = self.results.get(name) or {"content": [{"type": "text", "text": "ok"}]}
        answer = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        return httpx.Response(
            200,
            text=f"event: message\ndata: {json.dumps(answer)}\n\n",
            headers={"content-type": "text/event-stream", "mcp-session-id": "sid-7"},
        )


def _mcp_session(client: httpx.AsyncClient) -> McpSession:
    return McpSession(client, "http://loom.test/", "token", name="lme-bench")


def test_mcp_session_keeps_session_id_and_reads_sse() -> None:
    mcp = _Mcp()

    async def go() -> Listing:
        async with httpx.AsyncClient(transport=httpx.MockTransport(mcp.handle)) as client:
            session = _mcp_session(client)
            listing = await fetch_listing(session)
            await session.close()
            return listing

    listing = asyncio.run(go())
    assert listing.instructions == FIXTURE["mcp"]["instructions"]
    assert [t["name"] for t in listing.tools] == [PREFIX + "loom_search", PREFIX + "loom_op"]
    methods = [m for m, _, _ in mcp.requests]
    assert methods == [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/list",
        "DELETE",
    ]
    first, *later = [h for _, h, _ in mcp.requests]
    assert "mcp-session-id" not in first
    assert all(h["mcp-session-id"] == "sid-7" for h in later)
    for h in (first, *later):
        assert h["authorization"] == "Bearer token"
        assert h["accept"] == "application/json, text/event-stream"
        # The plugin's headers, as recorded: a re-recording that changes them moves these.
        assert {k: v for k, v in h.items() if k.startswith("x-loom-")} == {
            k: v for k, v in FIXTURE["mcp"]["headers"].items() if k.startswith("x-loom-")
        }
    init = mcp.requests[0][2]
    assert init["clientInfo"] == {**FIXTURE["mcp"]["initialize"]["clientInfo"], "name": "lme-bench"}
    assert init["protocolVersion"] == FIXTURE["mcp"]["initialize"]["protocolVersion"]


def test_mcp_client_name_not_single_channel() -> None:
    """The server shapes results for a single-channel client by its name; the bench's
    writer labels must not be one."""
    for label in ("lme-bench", "beam"):
        assert _client_name_to_agent(label) not in SINGLE_CHANNEL_AGENTS


def _dispatch(
    mcp: _Mcp, name: str, args: dict[str, Any], namespace: str = "lme-1"
) -> tuple[ToolOutcome, McpDispatcher]:
    async def go() -> tuple[ToolOutcome, McpDispatcher]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(mcp.handle)) as client:
            session = _mcp_session(client)
            await session.open()
            dispatcher = McpDispatcher(session, namespace=namespace)
            return await dispatcher.call(name, args), dispatcher

    return asyncio.run(go())


def _sent_calls(mcp: _Mcp) -> list[dict[str, Any]]:
    return [p for m, _, p in mcp.requests if m == "tools/call"]


def test_mcp_result_uses_structured_content() -> None:
    structured = FIXTURE["mcp"]["structured_content"]
    mcp = _Mcp(
        {
            "loom_search": {
                "content": [{"type": "text", "text": "a summary"}],
                "structuredContent": structured,
            }
        }
    )
    out, _ = _dispatch(mcp, PREFIX + "loom_search", {"query": "cache"})
    # As Claude Code writes it: compact JSON of structuredContent, JavaScript's numbers.
    assert out.text == FIXTURE["mcp"]["rendered"] and not out.is_error
    assert out.op == "search.query"
    failed = {"content": [{"type": "text", "text": "namespace is not readable"}], "isError": True}
    out, _ = _dispatch(_Mcp({"loom_search": failed}), PREFIX + "loom_search", {"query": "x"})
    assert out.is_error and out.text == "namespace is not readable"
    # A message that names a forced field is no validation refusal of it.
    assert out.trace["error_code"] == "isError" and out.trace["refused_fields"] == []
    assert out.trace["forced_field_refused"] is False


def test_mcp_dispatcher_forces_namespace_and_scope() -> None:
    mcp = _Mcp()
    out, _ = _dispatch(mcp, PREFIX + "loom_search", {"query": "tea", "namespace": "other"})
    assert _sent_calls(mcp)[0] == {
        "name": "loom_search",
        "arguments": {"query": "tea", "namespace": "lme-1", "namespace_scope": "this"},
    }
    assert out.trace == {"namespace_overridden": True}
    mcp = _Mcp()
    args = {"op": "memory.get", "arguments": {"memory_key": "k"}}
    _dispatch(mcp, PREFIX + "loom_op", args)
    sent = _sent_calls(mcp)[0]
    assert sent["name"] == "loom_op"
    assert sent["arguments"] == {
        "op": "memory.get",
        "arguments": {"memory_key": "k", "namespace": "lme-1"},
    }


def _refusal(op: str, field: str) -> dict[str, Any]:
    """The server's MCP answer to arguments that failed validation (`arg_feedback`)."""
    error = {"type": "literal_error", "loc": [field], "msg": "Input should be 'this'"}
    text = f"{op}: invalid arguments.\n{field}: Input should be 'this'\nrequired: query"
    data = {"code": "VALIDATION_FAILED", "errors": [error], "op": op}
    return {"content": [{"type": "text", "text": text}], "isError": True, "structuredContent": data}


def test_mcp_refusal_of_a_forced_field_is_named() -> None:
    mcp = _Mcp({"loom_search": _refusal("search.query", "namespace_scope")})
    out, _ = _dispatch(mcp, PREFIX + "loom_search", {"query": "tea"})
    assert out.is_error and out.trace["refused_fields"] == ["namespace_scope"]
    assert out.trace["forced_field_refused"] is True
    # A field the model chose is the model's error.
    mcp = _Mcp({"loom_search": _refusal("search.query", "top_k")})
    out, _ = _dispatch(mcp, PREFIX + "loom_search", {"query": "tea", "top_k": -1})
    assert out.trace["refused_fields"] == ["top_k"] and out.trace["forced_field_refused"] is False


def test_loom_op_arguments_not_an_object_sent_as_is() -> None:
    """A model that writes `arguments` as a JSON string gets the server's refusal, as in
    Claude Code: nothing is forced into a call the server would not run."""
    refused = {
        "content": [{"type": "text", "text": "loom_op 'arguments' must be a JSON object"}],
        "isError": True,
        "structuredContent": {"code": "VALIDATION_FAILED", "error": "must be a JSON object"},
    }
    mcp = _Mcp({"loom_op": refused})
    args = {"op": "search.query", "arguments": '{"query": "tea"}'}
    out, _ = _dispatch(mcp, PREFIX + "loom_op", args)
    assert _sent_calls(mcp) == [{"name": "loom_op", "arguments": args}]
    assert out.is_error and out.op == "search.query"
    assert out.trace["forced_field_refused"] is False
    # No `arguments` is an empty object to the server, so the namespace is still forced.
    mcp = _Mcp()
    _dispatch(mcp, PREFIX + "loom_op", {"op": "search.query"})
    sent = _sent_calls(mcp)[0]["arguments"]
    assert sent["arguments"] == {"namespace": "lme-1", "namespace_scope": "this"}


def test_mcp_dispatcher_refuses_writes() -> None:
    mcp = _Mcp()
    out, dispatcher = _dispatch(mcp, PREFIX + "loom_memory_set", {"key": "k", "value": "v"})
    assert out.is_error and out.text == WRITE_REFUSAL and out.op == "memory.set"
    assert out.trace == {"write_refused": True} and dispatcher.writes_refused == 1
    assert _sent_calls(mcp) == []


def test_loom_op_write_refused() -> None:
    mcp = _Mcp()
    args = {"op": "memory.delete", "arguments": {"memory_key": "k"}}
    out, dispatcher = _dispatch(mcp, PREFIX + "loom_op", args)
    assert out.is_error and out.text == WRITE_REFUSAL and dispatcher.writes_refused == 1
    assert _sent_calls(mcp) == []
    # help names no op: it goes through as asked
    out, _ = _dispatch(mcp, PREFIX + "loom_op", {"op": "help"})
    assert not out.is_error and _sent_calls(mcp) == [
        {"name": "loom_op", "arguments": {"op": "help"}}
    ]


def _strip(value: Any) -> Any:
    """What the comparison with the recording leaves out: cache breakpoints (where each
    client places them is its own choice) and an `is_error` that is false."""
    if isinstance(value, list):
        return [_strip(v) for v in value]
    if isinstance(value, dict):
        return {
            k: _strip(v)
            for k, v in value.items()
            if k != "cache_control" and not (k == "is_error" and v is False)
        }
    return value


def _recorded_context() -> dict[str, Any]:
    """The recorded context message with only its Loom parts, as the bench sends it."""
    recorded = FIXTURE["context_message"]
    parts = []
    for section in recorded["sections"]:
        if section["kind"] == "deferred_tools":
            names = section["joiner"].join(PREFIX + n for n in section["loom_tools"])
            parts.append(section["prefix"] + names)
        elif section["kind"] != "own":
            parts.append(section["prefix"] + section["text"])
    return {
        "role": recorded["role"],
        "content": [{"type": "text", "text": recorded["joiner"].join(parts)}],
    }


def test_shipped_emulation_matches_fixture() -> None:
    """The recorded run again: tool search for a tool that is not listed, tool search for
    `loom_search`, the search, the answer. Each request carries the recorded tools and
    messages, and the MCP result reads as Claude Code rendered it."""
    traits.reset_for_tests()
    listing = _recorded_listing()
    sections = {s["kind"]: s for s in FIXTURE["context_message"]["sections"]}
    context = context_message(
        primer=sections["session_start"]["text"],
        listing=listing,
        recall=sections["prompt_submit"]["text"],
    )
    assert context == _recorded_context()
    exchange = FIXTURE["exchange"]
    uses = [exchange[1]["messages"][0], exchange[2]["messages"][2], exchange[3]["messages"][4]]
    api = _Api(*(m["content"] for m in uses), [{"type": "text", "text": "Its bugs."}])
    structured = FIXTURE["mcp"]["structured_content"]
    mcp = _Mcp({"loom_search": {"content": [], "structuredContent": structured}})

    async def go() -> Any:
        routes = {"api.anthropic.com": api.handle, "loom.test": mcp.handle}
        transport = httpx.MockTransport(lambda r: routes[r.url.host](r))
        async with httpx.AsyncClient(transport=transport) as client:
            session = _mcp_session(client)
            await session.open()
            dispatcher = SearchedDispatcher(
                McpDispatcher(session, namespace="lme-1"), listing.deferred()
            )
            return await run_loop(
                client,
                model=MODEL,
                system=SHIPPED_SYSTEM_PROMPT,
                tools=listing.offered(),
                first_user=[{"type": "text", "text": FIXTURE["question"]}],
                dispatcher=dispatcher,
                limits=LoopLimits(),
                model_sem=asyncio.Semaphore(1),
                after_first=[context],
            )

    result = asyncio.run(go())
    assert result.answer == "Its bugs." and result.tool_search_calls == 2
    assert [c.tool for c in result.calls] == [TOOL_SEARCH, TOOL_SEARCH, PREFIX + "loom_search"]
    assert len(api.bodies) == len(exchange)
    for body, recorded in zip(api.bodies, exchange, strict=True):
        assert [t["name"] for t in body["tools"]] == recorded["tools"]
        assert _strip(body["messages"][2:]) == _strip(recorded["messages"])
        assert _strip(body["messages"][:2]) == [
            {"role": "user", "content": [{"type": "text", "text": FIXTURE["question"]}]},
            _strip(context),
        ]
        assert body["system"] == [
            {"type": "text", "text": SHIPPED_SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}
        ]
    loaded = api.bodies[-1]["tools"][-1]
    assert loaded == FIXTURE["tool_search"]["loaded_tool"]
    # Deferred tools never carry a cache breakpoint: the API refuses one.
    assert not any("cache_control" in t for body in api.bodies for t in body["tools"])
    call = _sent_calls(mcp)[0]
    assert call["name"] == FIXTURE["mcp"]["call"]["name"]
    assert call["arguments"] == {
        **FIXTURE["mcp"]["call"]["arguments"],
        "namespace": "lme-1",
        "namespace_scope": "this",
    }


def test_tool_search_not_charged_to_loom_budget() -> None:
    """Tool search has its own cap; it spends none of the Loom calls."""
    traits.reset_for_tests()
    search = {"type": "tool_use", "name": TOOL_SEARCH, "input": {"query": "select:loom_search"}}
    loom = {"type": "tool_use", "name": PREFIX + "loom_search", "input": {"query": "x"}}
    turn = [{**search, "id": f"t{i}"} for i in range(4)] + [{**loom, "id": "l1"}]
    api = _Api(turn, [{"type": "text", "text": "done"}])
    listing = Listing(anthropic_tools([_descriptor("loom_search")], PREFIX))

    class _Loom:
        calls = 0

        async def call(self, name: str, args: dict[str, Any], *, call_id: str = "") -> ToolOutcome:
            _Loom.calls += 1
            return ToolOutcome("found", is_error=False, op="search.query")

    async def go() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(api.handle)) as client:
            return await run_loop(
                client,
                model=MODEL,
                system=SHIPPED_SYSTEM_PROMPT,
                tools=listing.offered(),
                first_user=[{"type": "text", "text": "q"}],
                dispatcher=SearchedDispatcher(_Loom(), listing.deferred()),
                limits=LoopLimits(tool_calls=2, tool_search_calls=3),
                model_sem=asyncio.Semaphore(1),
            )

    result = asyncio.run(go())
    assert result.tool_search_calls == 3 and _Loom.calls == 1 and not result.limit_hit
    results = api.bodies[1]["messages"][-1]["content"]
    assert [r.get("content") == BUDGET_MESSAGE for r in results[:5]] == [
        False,
        False,
        False,
        True,
        False,
    ]


def test_shipped_arms_get_neutral_system_prompt() -> None:
    """Nothing in the shipped prompt points at Loom: whether the model reaches for it is
    what the shipped arms measure."""
    words = re.findall(r"[a-z_]+", SHIPPED_SYSTEM_PROMPT.lower())
    assert not {"loom", "tool", "tools", "search", "conversation", "conversations", "memory"} & set(
        words
    )
    assert "loom_" not in SHIPPED_SYSTEM_PROMPT


# ---------------------------------------------------------------- hook runner


def _env(home: Path, base_url: str = "http://127.0.0.1:9", session_id: str = "sess-1") -> HookEnv:
    return HookEnv(
        home=home,
        base_url=base_url,
        token="token",
        org="dev",
        namespace="lme-record-0002",
        agent="lme-bench",
        session_id=session_id,
    )


def test_hook_env_matches_fixture_keys(tmp_path: Path) -> None:
    """Every variable Claude Code gave the hooks is filled, or named as left out; a new
    recording that adds one fails here until the runner fills it."""
    for event in ("SessionStart", "UserPromptSubmit"):
        recorded = FIXTURE["hooks"][event]
        variables = hook_variables(_env(tmp_path), event)
        assert set(recorded["values"]) <= set(variables)
        assert set(recorded["names_only"]) <= HOOK_VARIABLES_LEFT_OUT
        assert not any("<" in variables[name] for name in recorded["values"])
        assert variables["CLAUDE_PLUGIN_ROOT"] == str(agent_arms.PLUGIN_ROOT)
        assert variables["CLAUDE_PROJECT_DIR"] == str(tmp_path / "work")
        assert (
            variables["LOOM_RUN_LEDGER"] == "off"
            and variables["LOOM_NAMESPACE"] == "lme-record-0002"
        )
        # what Claude Code creates before a hook starts
        assert Path(variables["CLAUDE_PLUGIN_DATA"]).is_dir()


def test_hook_env_has_no_anthropic_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    monkeypatch.setenv("LOOM_SOMETHING_ELSE", "x")
    for event in ("SessionStart", "UserPromptSubmit"):
        variables = hook_variables(_env(tmp_path), event)
        bench = {"PATH", "HOME", "TMPDIR", "LOOM_BASE_URL", "LOOM_API_KEY", "LOOM_ORG"}
        bench |= {"LOOM_NAMESPACE", "LOOM_AGENT", "LOOM_CLIENT", "LOOM_RUN_LEDGER"}
        assert set(variables) == bench | set(FIXTURE["hooks"][event]["values"])
        assert "sk-secret" not in variables.values()


def test_hook_home_fresh_per_question(tmp_path: Path) -> None:
    home = fresh_home(tmp_path, "q1-shipped-r0")
    (home / ".loom").mkdir()
    (home / "tmp" / "left.json").write_text("{}")
    again = fresh_home(tmp_path, "q1-shipped-r0")
    assert again == home and sorted(p.name for p in home.iterdir()) == ["tmp", "work"]
    assert list((home / "tmp").iterdir()) == []


def _fake_plugin(root: Path, monkeypatch: pytest.MonkeyPatch, command: str, timeout: float) -> None:
    (root / "hooks").mkdir(parents=True)
    hook = {"type": "command", "command": command, "timeout": timeout}
    (root / "hooks" / "hooks.json").write_text(
        json.dumps({"hooks": {"SessionStart": [{"hooks": [hook]}]}})
    )
    monkeypatch.setattr(agent_arms, "PLUGIN_ROOT", root)


def _session_start(home: Path) -> Any:
    payload = {"hook_event_name": "SessionStart", "source": "startup"}
    return asyncio.run(run_event(_env(home), "SessionStart", payload, asyncio.Semaphore(1)))


def test_hook_timeout_yields_empty_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_plugin(tmp_path / "plugin", monkeypatch, "echo early; sleep 5", timeout=0.3)
    out = _session_start(fresh_home(tmp_path, "h"))
    assert out.text == "" and out.timed_out and out.ms < 4000


def test_long_hook_output_previewed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Claude Code saves a hook text over 10,000 characters to a file and shows the
    recorded pointer line with a 2,000-character preview in its place."""
    _fake_plugin(
        tmp_path / "plugin", monkeypatch, "head -c 12000 /dev/zero | tr '\\0' x", timeout=10
    )
    home = fresh_home(tmp_path, "h")
    out = _session_start(home)
    assert out.previewed and not out.timed_out
    pointer, rest = out.text.split("Preview (first 2KB):\n")
    assert pointer.startswith("<persisted-output>\nOutput too large (11.7KB). Full output ")
    assert f"saved to: {home}/.claude/projects/" in pointer
    assert "-sess-1/" not in pointer and "/sess-1/tool-results/hook-" in pointer
    assert "-SessionStart-" in pointer and "<" not in pointer.removeprefix("<persisted-output>")
    assert rest == "x" * 2000 + FIXTURE["hook_preview"]["closing"]


def test_hook_preview_matches_recording(tmp_path: Path) -> None:
    """The recorder's long hook texts come out as Claude Code showed them: the kept part's
    length (a newline past half ends it) and the size in the pointer."""
    recorded = FIXTURE["hook_preview"]
    for event, text in PREVIEW_TEXTS.items():
        shown = hook_preview(text, _env(tmp_path), event)
        kept = shown.split("Preview (first 2KB):\n")[1].removesuffix(recorded["closing"])
        assert len(kept) == recorded["kept_chars"][event], event
        assert f"({recorded['size'][event]})" in shown, event
    assert hook_preview("short\n", _env(tmp_path), "SessionStart") == "short\n"


def test_hook_answer_keeps_additional_context_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = {
        "systemMessage": "for the person",
        "hookSpecificOutput": {"additionalContext": "for the model"},
    }
    _fake_plugin(tmp_path / "plugin", monkeypatch, f"echo '{json.dumps(answer)}'", timeout=10)
    assert _session_start(fresh_home(tmp_path, "h")).text == "for the model"


class _RecordedLoom:
    """Loom for the hooks: each op answered with the recording's responses in order, and
    every op it was sent kept."""

    def __init__(self) -> None:
        self.replies: dict[str, deque[Any]] = defaultdict(deque)
        for call in FIXTURE["hook_calls"]:
            self.replies[call["op"]].append(call["response"])
        self.ops: list[str] = []
        self.lock = threading.Lock()

    def answer(self, op: str) -> Any:
        with self.lock:
            self.ops.append(op)
            queue = self.replies.get(op)
            if not queue:
                return {}
            return queue.popleft() if len(queue) > 1 else queue[0]


@contextmanager
def _recorded_loom() -> Iterator[tuple[str, _RecordedLoom]]:
    loom = _RecordedLoom()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def _reply(self) -> None:
            self.rfile.read(int(self.headers.get("content-length") or 0))
            body = json.dumps(loom.answer(self.path.split("?")[0].removeprefix("/v1/"))).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _reply

    server = StubServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", loom
    finally:
        server.shutdown()
        server.server_close()


def _settled(home: Path) -> None:
    """Wait until the launcher's detached copy has picked up its job file."""
    deadline = time.monotonic() + 20
    while list((home / "tmp").glob("loom-record-*.json")) and time.monotonic() < deadline:
        time.sleep(0.1)


def _run_hooks(home: Path, base_url: str, session_id: str) -> dict[str, Any]:
    async def go() -> dict[str, Any]:
        env = _env(home, base_url, session_id)
        sem = asyncio.Semaphore(2)
        start = {"hook_event_name": "SessionStart", "source": "startup"}
        prompt = {"hook_event_name": "UserPromptSubmit", "prompt": FIXTURE["question"]}
        return {
            "SessionStart": await run_event(env, "SessionStart", start, sem),
            "UserPromptSubmit": await run_event(env, "UserPromptSubmit", prompt, sem),
        }

    return asyncio.run(go())


def _block_ids(text: str) -> str:
    """The recalled-data blocks carry a random id per run."""
    return re.sub(r'id="[0-9a-f]+"', 'id="<id>"', text)


def test_session_start_runs_every_listed_script() -> None:
    spec = json.loads((agent_arms.PLUGIN_ROOT / "hooks" / "hooks.json").read_text())["hooks"]
    for event in ("SessionStart", "UserPromptSubmit"):
        listed = [h for entry in spec[event] for h in entry["hooks"]]
        commands = hook_commands(event)
        assert len(commands) == len(listed)
        for (argv, timeout), hook in zip(commands, listed, strict=True):
            assert argv[0] == hook["command"] and "${" not in " ".join(argv)
            assert argv[1:] == [
                a.replace("${CLAUDE_PLUGIN_ROOT}", str(agent_arms.PLUGIN_ROOT))
                for a in hook["args"]
            ]
            assert timeout == hook.get("timeout", agent_arms.EVENT_TIMEOUT_S[event])
    assert hook_commands("UserPromptSubmit")[0][0][1].endswith("hooks/loom-record.mjs")


@NODE
def test_user_prompt_submit_runs_registered_launcher(tmp_path: Path) -> None:
    """The real hooks, the launcher included, against Loom: blocks come back, and every
    op they sent, the launcher's detached recorders' included, is a read."""
    home = fresh_home(tmp_path, "q1-shipped-r0")
    with _recorded_loom() as (base_url, loom):
        outs = _run_hooks(home, base_url, "sess-1")
        _settled(home)
    assert "Loom memory primer" in outs["SessionStart"].text
    assert outs["UserPromptSubmit"].text.startswith("Loom recall for this prompt:")
    assert not any(o.timed_out for o in outs.values())
    sent = [op for op in loom.ops if op != "health"]
    assert sent and all(OPERATIONS_BY_NAME[op].read_only for op in sent), sent


@NODE
def test_session_start_primer_matches_fixture(tmp_path: Path) -> None:
    """With the recording's responses, the hooks print what Claude Code put in front of
    the model (the random block ids aside)."""
    home = fresh_home(tmp_path, "q1-shipped-r0")
    with _recorded_loom() as (base_url, _):
        outs = _run_hooks(home, base_url, "sess-1")
        _settled(home)
    sections = {s["kind"]: s for s in FIXTURE["context_message"]["sections"]}
    for event, kind in (("SessionStart", "session_start"), ("UserPromptSubmit", "prompt_submit")):
        recorded = sections[kind]["text"].replace("<session_id>", "sess-1")
        assert _block_ids(outs[event].text) == _block_ids(recorded)


# ---------------------------------------------------------------- replayed arms

TICKETS = SystemTool("tickets", "read", {"name": "tickets_search", "description": "d"})
QUOTA = SystemTool("tickets", "read", {"name": "tickets_get", "description": "d"})


def test_recording_key_drops_empty_values_and_normalises_strings() -> None:
    sent = {"q": " Cafe\u0301 ", "limit": None, "team": "", "tags": ["a", None, ""], "f": {}}
    assert normalized_args(sent) == {"q": "Café", "tags": ["a"], "f": {}}
    assert recording_key("tickets_search", sent) == recording_key(
        "tickets_search", {"f": {}, "tags": ["a"], "q": "Café"}
    )
    assert recording_key("tickets_search", sent) != recording_key("wiki_search", sent)
    assert recording_key("tickets_search", {"q": "a"}) != recording_key(
        "tickets_search", {"q": "b"}
    )


def _recordings(tmp_path: Path, *rows: dict[str, Any] | str) -> Path:
    path = tmp_path / "recordings.jsonl"
    lines = [r if isinstance(r, str) else json.dumps(r) for r in rows]
    path.write_text("\n".join(lines) + "\n")
    return path


def test_load_recordings_collapses_repeats_and_refuses_two_results(tmp_path: Path) -> None:
    row = {"tool": "tickets_search", "args": {"q": "export"}, "text": "3 tickets"}
    path = _recordings(tmp_path, row, {**row, "args": {"q": " export "}})
    recordings = load_recordings(path, tools={"tickets_search"})
    assert list(recordings.values()) == [Recording("tickets_search", {"q": "export"}, "3 tickets")]
    path = _recordings(tmp_path, row, "", {**row, "text": "4 tickets"})
    with pytest.raises(RecordingError) as e:
        load_recordings(path, tools={"tickets_search"})
    assert str(e.value) == (
        "recordings: recordings.jsonl: lines 1 and 3: tool tickets_search answers one request "
        "with two results; one snapshot answers each request once"
    )


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (
            {"tool": "crm_search", "args": {}, "text": "x"},
            "tool crm_search is not one of the cohort's per-system tools",
        ),
        (
            {"tool": "tickets_search", "args": [], "text": "x"},
            "tool tickets_search: args is not an object or text not a string",
        ),
        (
            {"tool": "tickets_search", "text": "x", "error_kind": "timeout"},
            "tool tickets_search: is_error (true or false), error_kind ('', 'quota', "
            "'upstream') or latency_ms (whole ms) is malformed",
        ),
        ("[1]", "not a JSON object"),
        ("{", "not JSON"),
    ],
)
def test_load_recordings_names_the_line_of_a_bad_row(
    tmp_path: Path, row: dict[str, Any] | str, reason: str
) -> None:
    path = _recordings(tmp_path, {"tool": "tickets_search", "text": "ok"}, row)
    with pytest.raises(RecordingError) as e:
        load_recordings(path, tools={"tickets_search"})
    assert str(e.value) == f"recordings: recordings.jsonl: line 2: {reason}"


def test_recorded_dispatcher_replays_text_errors_and_latency() -> None:
    rows = [
        Recording("tickets_search", {"q": "export"}, "3 tickets", latency_ms=840),
        Recording("tickets_get", {"id": "T-1"}, "quota exceeded", True, "quota"),
    ]
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    dispatcher = RecordedDispatcher(
        {recording_key(r.tool, r.args): r for r in rows},
        tools={t.name: t for t in (TICKETS, QUOTA)},
        sleep=sleep,
    )

    async def go() -> list[ToolOutcome]:
        return [
            await dispatcher.call("tickets_search", {"q": "export ", "limit": None}),
            await dispatcher.call("tickets_get", {"id": "T-1"}),
            await dispatcher.call("tickets_search", {"q": "refunds"}),
            await dispatcher.call("wiki_search", {"q": "export"}),
        ]

    found, quota, miss, unknown = asyncio.run(go())
    assert (found.text, found.is_error) == ("3 tickets", False)
    assert found.trace == {
        "system": "tickets",
        "kind": "read",
        "recorded_latency_ms": 840,
        "error_kind": "",
    }
    assert slept == [0.84, 0.0]  # a miss answers at once
    assert quota.is_error and quota.trace["error_kind"] == "quota"
    assert (miss.text, miss.is_error) == (RECORDING_MISS, True)
    assert miss.trace == {"system": "tickets", "kind": "read", "recording_miss": True}
    assert unknown.is_error and unknown.text == "Unknown tool: wiki_search"


def test_mcp_dispatcher_declares_run_ids_and_keeps_ignored_args() -> None:
    structured = {"results": [], "ignored_args": ["since"]}
    mcp = _Mcp({"loom_search": {"content": [], "structuredContent": structured}})
    meta = {"prompt_id": "rs-1:c01:b:1", "benchmark_run_id": "rs-1"}

    async def go() -> ToolOutcome:
        async with httpx.AsyncClient(transport=httpx.MockTransport(mcp.handle)) as client:
            session = _mcp_session(client)
            await session.open()
            dispatcher = McpDispatcher(session, namespace="lme-1", meta=meta)
            return await dispatcher.call(PREFIX + "loom_search", {"query": "x"}, call_id="toolu_1")

    out = asyncio.run(go())
    assert _sent_calls(mcp)[0]["_meta"] == {"loom": {**meta, "tool_call_id": "toolu_1"}}
    assert out.trace["ignored_args"] == ["since"]


def test_searched_dispatcher_loads_from_its_deferred_tools_and_forwards_the_rest() -> None:
    seen: list[tuple[str, str]] = []

    class _Inner:
        async def call(self, name: str, args: dict[str, Any], *, call_id: str = "") -> ToolOutcome:
            seen.append((name, call_id))
            return ToolOutcome("ok", is_error=False)

    deferred = [{"name": "wiki_page", "description": "d", "defer_loading": True}]
    dispatcher = SearchedDispatcher(_Inner(), deferred)

    async def go() -> tuple[ToolOutcome, ToolOutcome]:
        found = await dispatcher.call(TOOL_SEARCH, {"query": "select:wiki_page"}, call_id="t1")
        return found, await dispatcher.call("tickets_search", {"q": "x"}, call_id="t2")

    found, forwarded = asyncio.run(go())
    assert found.trace["loaded"] == ["wiki_page"] and found.loads == deferred
    assert seen == [("tickets_search", "t2")] and forwarded.text == "ok"
