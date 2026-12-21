"""Over MCP a request's id is a string or an integer within its bound, and an answer
repeats a method, tool, op, prompt, resource or version name whole, only when the name can
be listed.

An id is a string of valid UTF-8 and at most 4,096 bytes as JSON with every non-ASCII
character escaped, or an integer of at most 128 bits; a request with any other id, the
transport's own among them, answers invalid request under the transport's own id and runs
nothing, and a batch's answers keep request order. A name that is empty, no string, not
valid UTF-8 or past the bound of a listed name reads `(name not shown)` or leaves its field
out, and a `loom_op` help query past that bound is refused and matched against nothing. The
early refusal of a call to a tool no op answers to is ledgered under the call's label, and a
validation refusal carries its retry example only when the example is valid UTF-8."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import uuid
from functools import partial
from typing import Any

import pytest
from pydantic import BaseModel

from server.core.hashing import valid_unicode
from server.core.invisible_chars import json_literal
from server.core.listed_names import NAME_NOT_SHOWN, quoted_name, shown_name
from server.core.ratelimit import CallerCharge, CheckResult
from server.observability import invocation
from server.operations import registry
from server.operations.base import Operation, Role
from server.settings import settings
from server.transport import mcp, mcp_auth, mcp_call, mcp_op
from server.transport.mcp_config import (
    _TRANSPORT_ERROR_ID,
    INVALID_PARAMS,
    INVALID_REQUEST,
    MAX_BATCH_ENTRIES,
    METHOD_NOT_FOUND,
    UNSUPPORTED_PROTOCOL_VERSION,
)
from tests.unit.nesting_transports import IDENT, probe, tool, wire
from tests.unit.test_mcp_malformed_requests import _client

_LONG = "x" * 200_000
_PIECE = "x" * 40
_LONE = "canary\ud800"
# What a request can hold as its id that no answer returns.
_UNRETURNED_IDS: dict[str, Any] = {
    "lone-surrogate": _LONE,
    "long-string": _LONG,
    "array": ["canary"],
    "object": {"canary": 1},
    "null": None,
    "boolean": True,
    "fraction": 1.5,
    "whole-fraction": 1.0,
    "long-integer": 2**128,
    "long-negative-integer": -(2**128),
    # 683 three-byte characters are 2,049 bytes of UTF-8 and 4,100 bytes escaped.
    "past-three-byte": "文" * 683,
    "the-transports-own": _TRANSPORT_ERROR_ID,
}
_RETURNED_IDS: dict[str, Any] = {
    "integer": 7,
    "negative": -5,
    "widest-integer": 2**128 - 1,
    "widest-negative-integer": -(2**128 - 1),
    "string": "abc",
    "uuid": str(uuid.UUID(int=7)),
    "non-ascii": "文書📄",
    "empty": "",
    "longest-string": "x" * 4094,
    "longest-three-byte": "文" * 682,
}
# What a request can hold as a name that no answer repeats.
_UNSHOWN: dict[str, Any] = {"lone-surrogate": _LONE, "long": _LONG, "object": {"canary": _LONG}}
_PING = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
_PONG = {"jsonrpc": "2.0", "id": 2, "result": {}}
_META_VERSION = "io.modelcontextprotocol/protocolVersion"


class _In(BaseModel):
    org: str
    namespace: str
    agent: str = "-"
    text: str = ""


class _Keys(BaseModel):
    keys: list[str]


class _Nested(_In):
    target: _Keys
    value: str = ""


class _Out(BaseModel):
    ran: bool = True


def _post(client: Any, body: Any, query: str = "", **headers: str) -> Any:
    """`POST /mcp` with `body` as ASCII JSON, so a lone surrogate travels as its escape."""
    content = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=True).encode()
    sent = {"Content-Type": "application/json", **headers}
    return client.post(f"/mcp{query}", content=content, headers=sent)


def _rpc(method: Any, params: Any = None, req_id: Any = 1) -> dict[str, Any]:
    frame = {"jsonrpc": "2.0", "id": req_id, "method": method}
    return frame if params is None else {**frame, "params": params}


def _call(name: Any, arguments: Any = None, req_id: Any = 1) -> dict[str, Any]:
    return _rpc("tools/call", {"name": name, "arguments": arguments or {}}, req_id)


def _no_caller_text(response: Any, limit: int = 512) -> None:
    assert len(response.content) < limit
    assert "canary" not in response.text and _PIECE not in response.text


def _refused_id(frame: dict[str, Any]) -> None:
    assert frame["id"] == _TRANSPORT_ERROR_ID
    assert frame["error"] == {"code": INVALID_REQUEST, "message": mcp_op.REQUEST_ID_ERROR}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A probe write, a probe read with `memory.get`'s input and a probe write with a
    nested model behind `/mcp`, with the rows, the early charges and the trace names the
    transport makes."""
    ran: list[str] = []
    rows: list[Any] = []
    charged: list[str] = []
    named: list[str] = []
    refuse: list[bool] = []

    async def _run(inp: Any) -> _Out:
        ran.append(getattr(inp, "text", ""))
        return _Out()

    def _charge(op_name: str, _auth: Any, _args: Any) -> CallerCharge:
        charged.append(op_name)
        result = CheckResult(False, 3.0, 1.0, 0.0, 3.0) if refuse else None
        return CallerCharge(None, None, op_name, "", result)

    write = probe("test.protocol_write", _In, _Out, _run)
    nested = probe("test.protocol_nested", _Nested, _Out, _run)
    read = Operation(
        name="test.protocol_read",
        input_model=registry.OPERATIONS_BY_NAME["memory.get"].input_model,
        output_model=_Out,
        handler=_run,
        idempotent=True,
        required_role=Role.VIEWER,
    )
    wired = wire(monkeypatch, [write, nested, read], rows)
    for op in (write, nested, read):
        monkeypatch.setitem(registry.OPERATIONS_BY_NAME, op.name, op)
    monkeypatch.setattr("server.transport.gates.charge_call", _charge)
    monkeypatch.setattr(invocation, "name_call", named.append)
    return {
        "client": wired.http,
        "write": write,
        "nested": nested,
        "read": read,
        "ran": ran,
        "rows": rows,
        "charged": charged,
        "named": named,
        "refuse": refuse,
    }


def _write(env: dict[str, Any], text: str, req_id: Any) -> dict[str, Any]:
    return _call(tool(env["write"]), {**IDENT, "text": text}, req_id)


# ---------------------------------------------------------------- the request's id


@pytest.mark.parametrize("req_id", _UNRETURNED_IDS.values(), ids=list(_UNRETURNED_IDS))
def test_a_call_whose_id_cannot_be_returned_is_refused_and_runs_nothing(
    env: dict[str, Any], req_id: Any
) -> None:
    for request in (_write(env, "alone", req_id), _rpc("ping", req_id=req_id)):
        answer = _post(env["client"], request)
        assert answer.status_code == 200
        _refused_id(answer.json())
        _no_caller_text(answer)
    assert (env["ran"], env["charged"], env["rows"]) == ([], [], [])

    batch = [_write(env, "first", req_id), _write(env, "second", 5), _PING]
    answer = _post(env["client"], batch)
    assert answer.status_code == 200
    refused, served, pong = answer.json()
    _refused_id(refused)
    assert (served["id"], served["result"]["isError"], pong) == (5, False, _PONG)
    assert env["ran"] == ["second"] and env["charged"] == [env["write"].name]
    assert [(row.operation, row.success) for row in env["rows"]] == [(env["write"].name, True)]


@pytest.mark.parametrize(
    "written",
    [b"1.0", b"1e2", b"NaN", b"Infinity", b"-Infinity", b"1e400"],
    ids=["fraction", "exponent", "nan", "infinity", "negative-infinity", "past-a-float"],
)
def test_a_number_the_body_parser_reads_as_no_integer_is_no_id(
    env: dict[str, Any], written: bytes
) -> None:
    body = b'{"jsonrpc": "2.0", "id": ' + written + b', "method": "ping"}'
    answer = _post(env["client"], body)
    assert answer.status_code == 200
    _refused_id(answer.json())


def test_of_an_id_given_twice_the_last_one_decides(env: dict[str, Any]) -> None:
    served = b'{"jsonrpc": "2.0", "id": null, "method": "ping", "id": 7}'
    assert _post(env["client"], served).json() == {"jsonrpc": "2.0", "id": 7, "result": {}}
    refused = b'{"jsonrpc": "2.0", "id": 7, "method": "ping", "id": null}'
    _refused_id(_post(env["client"], refused).json())


def test_the_refusals_sentence_states_the_rule_it_applies() -> None:
    assert mcp_op.REQUEST_ID_ERROR == (
        "The request id must be a string of valid UTF-8 and at most 4,096 bytes of escaped "
        "JSON, other than 'loom-transport', or an integer of at most 128 bits written without "
        "a fraction or an exponent"
    )


def test_a_request_under_the_transports_own_id_shares_no_answer_with_a_refusal(
    env: dict[str, Any],
) -> None:
    reserved = _write(env, "reserved", _TRANSPORT_ERROR_ID)
    answers = _post(env["client"], [reserved, _write(env, "outside", None)]).json()
    assert len(answers) == 2
    for frame in answers:
        _refused_id(frame)
    # An entry that is no object is answered under the same id, in its place.
    refused, no_object = _post(env["client"], [reserved, 3]).json()
    _refused_id(refused)
    assert (no_object["id"], no_object["error"]["code"]) == (_TRANSPORT_ERROR_ID, INVALID_REQUEST)
    assert no_object["error"]["message"] == "Request must be a JSON object"
    assert (env["ran"], env["charged"], env["rows"]) == ([], [], [])


def test_a_batchs_refusals_sit_where_their_requests_sat(env: dict[str, Any]) -> None:
    batch = [
        _write(env, "first", None),
        _write(env, "second", 5),
        _write(env, "third", 1.5),
        _PING,
        _write(env, "fifth", _TRANSPORT_ERROR_ID),
        _write(env, "sixth", 6),
    ]
    answer = _post(env["client"], batch)
    assert answer.status_code == 200
    first, second, third, pong, fifth, sixth = answer.json()
    for refused in (first, third, fifth):
        _refused_id(refused)
    assert [(a["id"], a["result"]["isError"]) for a in (second, sixth)] == [(5, False), (6, False)]
    assert pong == _PONG and env["ran"] == ["second", "sixth"]


@pytest.mark.parametrize("req_id", _UNRETURNED_IDS.values(), ids=list(_UNRETURNED_IDS))
def test_an_answer_made_before_dispatch_carries_the_transports_id(
    monkeypatch: pytest.MonkeyPatch, req_id: Any
) -> None:
    client = _client(monkeypatch, auth=True)
    ping = _rpc("ping", req_id=req_id)
    answers = [
        (_post(client, ping), 401),
        (_post(client, ping, Authorization="Bearer refused"), 401),
        (_post(client, ping, **{"MCP-Protocol-Version": "2099-01-01"}), 400),
    ]
    for answer, status in answers:
        assert answer.status_code == status
        assert answer.json()["id"] == _TRANSPORT_ERROR_ID
        _no_caller_text(answer)
    assert mcp_auth._echo_request_id(ping) == _TRANSPORT_ERROR_ID


@pytest.mark.parametrize("first", _UNRETURNED_IDS.values(), ids=list(_UNRETURNED_IDS))
def test_a_batchs_first_id_an_answer_can_return_decides_the_id_before_dispatch(
    monkeypatch: pytest.MonkeyPatch, first: Any
) -> None:
    refused = _rpc("ping", req_id=first)
    no_id = {"jsonrpc": "2.0", "method": "ping"}
    assert mcp_auth._echo_request_id([refused, 3, no_id, _rpc("ping", req_id=7), _PING]) == 7
    assert mcp_auth._echo_request_id([refused, 3, no_id, refused]) == _TRANSPORT_ERROR_ID

    client = _client(monkeypatch, auth=True)
    returned = _post(client, [refused, _rpc("ping", req_id=7)])
    every_id_refused = _post(client, [refused, _rpc("ping", req_id=None)])
    for answer, echoed in ((returned, 7), (every_id_refused, _TRANSPORT_ERROR_ID)):
        assert answer.status_code == 401
        assert answer.json()["id"] == echoed
        _no_caller_text(answer)


@pytest.mark.parametrize("req_id", _RETURNED_IDS.values(), ids=list(_RETURNED_IDS))
def test_an_id_within_the_bound_comes_back_as_it_was_sent(env: dict[str, Any], req_id: Any) -> None:
    for request in (_rpc("ping", req_id=req_id), _rpc("tools/list", req_id=req_id)):
        answer = _post(env["client"], request).json()
        assert "result" in answer
        assert (type(answer["id"]), answer["id"]) == (type(req_id), req_id)
    answer = _post(env["client"], _write(env, "served", req_id)).json()
    assert answer["result"]["isError"] is False and env["ran"] == ["served"]
    assert (type(answer["id"]), answer["id"]) == (type(req_id), req_id)


def test_a_string_id_one_byte_past_the_bound_is_refused(env: dict[str, Any]) -> None:
    for request in (_rpc("ping", req_id="x" * 4095), _write(env, "past", "x" * 4095)):
        _refused_id(_post(env["client"], request).json())
    assert env["ran"] == []


# ---------------------------------------------------------------- the method


@pytest.mark.parametrize("method", _UNSHOWN.values(), ids=list(_UNSHOWN))
def test_a_method_that_cannot_be_listed_is_not_repeated(
    monkeypatch: pytest.MonkeyPatch, method: Any
) -> None:
    client = _client(monkeypatch, auth=False)
    unknown = _post(client, _rpc(method))
    assert unknown.status_code == 200
    assert unknown.json()["error"] == {
        "code": METHOD_NOT_FOUND,
        "message": f"Method not found: {NAME_NOT_SHOWN}",
    }
    _no_caller_text(unknown)

    listed = _post(client, [_rpc(method, [1]), _PING])
    assert listed.status_code == 200
    refused, pong = listed.json()
    assert refused["error"] == {
        "code": INVALID_PARAMS,
        "message": "The request 'params' must be an object",
    }
    assert pong == _PONG
    _no_caller_text(listed)

    unauthenticated = _post(_client(monkeypatch, auth=True), _rpc(method))
    assert unauthenticated.status_code == 401
    assert unauthenticated.json()["error"]["message"] == (
        "missing bearer token (the request requires auth in mcp_auth_mode='required')"
    )
    _no_caller_text(unauthenticated)


def test_an_empty_or_missing_method_is_not_shown_and_a_short_one_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch, auth=False)
    for request in (_rpc(""), {"jsonrpc": "2.0", "id": 1}):
        message = _post(client, request).json()["error"]["message"]
        assert message == f"Method not found: {NAME_NOT_SHOWN}"
    assert _post(client, _rpc("tools/cal")).json()["error"] == {
        "code": METHOD_NOT_FOUND,
        "message": "Method not found: 'tools/cal'",
    }
    listed = _post(client, _rpc("tools/cal", [1])).json()["error"]["message"]
    assert listed == "tools/cal 'params' must be an object"


def _batch_spans(monkeypatch: pytest.MonkeyPatch, batch: list[Any]) -> Any:
    """The spans a batch records when each entry it dispatches is answered at once."""
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", lambda name, *a, **k: provider.get_tracer(name))

    async def _dispatch(req: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req["id"], "result": {}}

    observed = partial(mcp._gate_and_observe, headers={}, dispatch=_dispatch, auth=None)
    asyncio.run(mcp._dispatch_batch(batch, observed))
    return exporter.get_finished_spans()


def test_a_batch_entrys_span_holds_a_method_only_when_it_can_be_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    methods = ["x" * 50_000, _LONE, {"canary": "x" * 9_000}, "tools/call"]
    batch = [_rpc(method, {}, i) for i, method in enumerate(methods)]
    held = {
        span.attributes["batch_index"]: span.attributes["rpc_method"]
        for span in _batch_spans(monkeypatch, batch)
        if span.name == "mcp.batch.entry"
    }
    assert held == {0: "", 1: "", 2: "", 3: "tools/call"}


def test_a_tools_call_whose_id_is_refused_records_its_entry_span_and_no_call_span(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spans = _batch_spans(monkeypatch, [_call("loom_search", req_id=None), _call("loom_search")])
    entries = sorted(s.attributes["batch_index"] for s in spans if s.name == "mcp.batch.entry")
    assert entries == [0, 1]
    assert len([s for s in spans if s.attributes.get("loom.call.root")]) == 1


# ---------------------------------------------------------------- the tool name


@pytest.mark.parametrize("query", ["", "?toolset=assistant"], ids=["default", "assistant"])
@pytest.mark.parametrize("name", [_LONE, _LONG, "x" * 2045], ids=["lone-surrogate", "long", "past"])
def test_a_tool_name_that_cannot_be_listed_is_not_repeated(
    monkeypatch: pytest.MonkeyPatch, name: str, query: str
) -> None:
    client = _client(monkeypatch, auth=False)
    where = " on the assistant toolset" if query else ""
    message = f"Tool {NAME_NOT_SHOWN} is not available{where}."
    for body in (_call(name), [_call(name), _PING]):
        answer = _post(client, body, query)
        assert answer.status_code == 200
        frames = answer.json() if isinstance(body, list) else [answer.json()]
        result = frames[0]["result"]
        assert result["isError"] is True
        assert result["content"][0]["text"].startswith(message)
        refusal = result["structuredContent"]
        assert (refusal["error"], refusal["code"]) == (message, "UNKNOWN_OP")
        assert "tool" not in refusal
        assert frames[1:] == [_PONG][: len(frames) - 1]
        _no_caller_text(answer, 1024)


@pytest.mark.parametrize("query", ["", "?toolset=assistant"], ids=["default", "assistant"])
@pytest.mark.parametrize("name", ["loom_no_such_tool", "x" * 2044], ids=["short", "longest"])
def test_a_tool_name_that_can_be_listed_is_repeated_whole(
    monkeypatch: pytest.MonkeyPatch, name: str, query: str
) -> None:
    where = " on the assistant toolset" if query else ""
    answer = _post(_client(monkeypatch, auth=False), _call(name), query).json()
    refusal = answer["result"]["structuredContent"]
    assert refusal["error"] == f"Tool {name!r} is not available{where}."
    assert (refusal["code"], refusal["tool"]) == ("UNKNOWN_OP", name)


# ---------------------------------------------------------------- the early refusal


_NO_TOOL: dict[str, Any] = {"long": "t" * 5_000, "lone-surrogate": _LONE, "object": {"t": "canary"}}


@pytest.mark.parametrize("name", _NO_TOOL.values(), ids=list(_NO_TOOL))
def test_the_early_refusal_of_a_tool_no_op_answers_to_is_filed_under_the_calls_label(
    env: dict[str, Any], name: Any
) -> None:
    answer = _post(env["client"], _call(name, {"org": _LONE}))
    assert answer.status_code == 200
    assert answer.json()["result"]["structuredContent"]["code"] == "VALIDATION_FAILED"
    assert [row.operation for row in env["rows"]] == ["tools/call"]
    for value in dataclasses.asdict(env["rows"][0]).values():
        assert not isinstance(value, str) or valid_unicode(value)
    assert set(env["named"]) == {"tools/call"}

    env["refuse"].append(True)
    limited = _post(env["client"], _call(name))
    assert limited.status_code == 200
    text = limited.json()["result"]["content"][0]["text"]
    assert text.startswith("RATE_LIMITED: tools/call rate limit exceeded")
    _no_caller_text(limited, 1024)
    assert [row.operation for row in env["rows"]] == ["tools/call"] * 2


def test_a_batch_of_such_calls_under_as_many_names_writes_one_row(env: dict[str, Any]) -> None:
    batch = [_call(f"no_such_tool_{i}", {"org": _LONE}, i) for i in range(MAX_BATCH_ENTRIES)]
    answers = _post(env["client"], batch).json()
    assert [answer["id"] for answer in answers] == list(range(MAX_BATCH_ENTRIES))
    assert [row.operation for row in env["rows"]] == ["tools/call"]


@pytest.mark.parametrize(
    "request_, label",
    [
        (_call("loom_activate", {"org": _LONE}), "loom_activate"),
        (_call("loom_op", {"op": "help", "arguments": {"org": _LONE}}), "loom_op"),
        ({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": None}, "tools/call"),
    ],
    ids=["loom_activate", "loom_op", "no-params"],
)
def test_the_early_refusal_of_a_synthetic_tool_keeps_its_label(
    env: dict[str, Any], request_: dict[str, Any], label: str
) -> None:
    env["refuse"].append(True)
    text = _post(env["client"], request_).json()["result"]["content"][0]["text"]
    assert text.startswith(f"RATE_LIMITED: {label} rate limit exceeded")
    assert [row.operation for row in env["rows"]] == [label] and set(env["named"]) == {label}


def test_the_early_refusal_of_an_op_is_filed_under_the_ops_name(env: dict[str, Any]) -> None:
    env["refuse"].append(True)
    text = _post(env["client"], _write(env, "refused", 1)).json()["result"]["content"][0]["text"]
    assert text.startswith(f"RATE_LIMITED: {env['write'].name} rate limit exceeded")
    assert [row.operation for row in env["rows"]] == [env["write"].name] and env["ran"] == []


# ---------------------------------------------------------------- loom_op's op


@pytest.mark.parametrize("op", [_LONG, {"canary": _LONG}], ids=["long", "object"])
def test_loom_op_neither_repeats_nor_searches_a_name_that_cannot_be_listed(
    monkeypatch: pytest.MonkeyPatch, op: Any
) -> None:
    def _searched(*_a: Any, **_k: Any) -> list[str]:
        raise AssertionError("the close-match search ran on a name that cannot be listed")

    monkeypatch.setattr(mcp_op.difflib, "get_close_matches", _searched)
    answer = _post(_client(monkeypatch, auth=False), _call("loom_op", {"op": op}))
    assert answer.status_code == 200
    result = answer.json()["result"]
    refusal = result["structuredContent"]
    assert result["isError"] is True and refusal["code"] == "UNKNOWN_OP"
    assert refusal["error"] == f"no op {NAME_NOT_SHOWN} reachable here"
    assert (refusal["did_you_mean"], refusal["ops"]) == ([], [])
    _no_caller_text(answer, 1024)


def test_loom_op_names_and_searches_a_name_that_can_be_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch, auth=False)
    near = _post(client, _call("loom_op", {"op": "memory.serach"})).json()["result"]
    assert near["structuredContent"]["error"] == "no op 'memory.serach' reachable here"
    assert near["structuredContent"]["did_you_mean"] and near["structuredContent"]["ops"]
    number = _post(client, _call("loom_op", {"op": 5})).json()["result"]
    assert number["structuredContent"]["error"] == "no op '5' reachable here"


# ---------------------------------------------------------------- loom_op help's query

_UNMATCHED: dict[str, Any] = {
    "many-words": "canary " * 300,
    "one-letter-words": "a " * 100_000,
    "past": "x" * 2045,
    "lone-surrogate": _LONE,
    "list": ["canary"] * 400,
}


@pytest.mark.parametrize("query", _UNMATCHED.values(), ids=list(_UNMATCHED))
def test_loom_op_help_neither_matches_nor_repeats_a_query_that_cannot_be_listed(
    monkeypatch: pytest.MonkeyPatch, query: Any
) -> None:
    def _matched(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise AssertionError("the word match ran on a query that cannot be listed")

    monkeypatch.setattr(mcp_op, "catalog", _matched)
    request = _call("loom_op", {"op": "help", "query": query})
    for body in (request, [request, _PING]):
        answer = _post(_client(monkeypatch, auth=False), body)
        assert answer.status_code == 200
        frames = answer.json() if isinstance(body, list) else [answer.json()]
        result = frames[0]["result"]
        refusal = result["structuredContent"]
        assert result["isError"] is True and refusal["code"] == "VALIDATION_FAILED"
        assert refusal["error"] == mcp_op.HELP_QUERY_ERROR
        assert "'query'" in refusal["error"] and "2,046 bytes" in refusal["error"]
        assert refusal["hint"] == 'call {"op": "help", "query": "<words>"}'
        assert "ops" not in refusal and "matched" not in refusal
        assert frames[1:] == [_PONG][: len(frames) - 1]
        _no_caller_text(answer, 1024)
        assert "a a" not in answer.text


@pytest.mark.parametrize(
    "arguments, matches",
    [
        ({"op": "help", "query": "memory set"}, True),
        ({"op": "help", "query": "x" * 2044}, False),
        ({"op": "help", "query": ""}, True),
        ({"op": "help", "query": None}, True),
        ({"op": "help"}, True),
        ({"op": "help", "query": ["memory", "set"]}, True),
    ],
    ids=["words", "longest", "empty", "null", "missing", "list"],
)
def test_loom_op_help_matches_a_query_that_can_be_listed(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any], matches: bool
) -> None:
    answer = _post(_client(monkeypatch, auth=False), _call("loom_op", arguments)).json()
    result = answer["result"]
    listed = result["structuredContent"]
    assert result["isError"] is False
    assert listed == mcp_op.catalog(str(arguments.get("query") or ""), toolset=None)
    assert result["content"] == [{"type": "text", "text": json_literal(listed)}]
    assert (listed["matched"] > 0, bool(listed["ops"])) == (matches, matches)


# ---------------------------------------------------------------- prompt, resource, skill


@pytest.mark.parametrize("name", [_LONG, {"canary": _LONG}], ids=["long", "object"])
def test_a_prompt_resource_or_skill_name_that_cannot_be_listed_is_not_repeated(
    monkeypatch: pytest.MonkeyPatch, name: Any
) -> None:
    monkeypatch.setattr(settings, "mcp_skills_enabled", True)
    monkeypatch.setattr(settings, "mcp_toolset", "core")
    monkeypatch.setattr(settings, "mcp_code_tools", False)
    client = _client(monkeypatch, auth=False)
    asked = [
        (_rpc("prompts/get", {"name": name}), "", f"Unknown prompt: {NAME_NOT_SHOWN}"),
        (_rpc("resources/read", {"uri": name}), "", f"Unknown resource: {NAME_NOT_SHOWN}"),
        (_rpc("skills/get", {"uri": name}), "?toolset=coding", "No skill is served at"),
    ]
    for request, query, message in asked:
        answer = _post(client, request, query)
        assert answer.status_code == 200
        error = answer.json()["error"]
        assert error["code"] == INVALID_PARAMS and error["message"].startswith(message)
        assert error["message"].endswith(NAME_NOT_SHOWN)
        _no_caller_text(answer)


def test_a_prompt_resource_or_skill_name_that_can_be_listed_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "mcp_skills_enabled", True)
    monkeypatch.setattr(settings, "mcp_toolset", "core")
    monkeypatch.setattr(settings, "mcp_code_tools", False)
    client = _client(monkeypatch, auth=False)
    asked = [
        (_rpc("prompts/get", {"name": "nope"}), "", "Unknown prompt: 'nope'"),
        (_rpc("resources/read", {"uri": "loom://nope"}), "", "Unknown resource: 'loom://nope'"),
        (
            _rpc("skills/get", {"uri": "skill://nope/SKILL.md"}),
            "?toolset=coding",
            "No skill is served at 'skill://nope/SKILL.md'",
        ),
    ]
    for request, query, message in asked:
        assert _post(client, request, query).json()["error"]["message"] == message


# ---------------------------------------------------------------- the protocol version


@pytest.mark.parametrize("version", [_LONE, _LONG], ids=["lone-surrogate", "long"])
def test_a_meta_version_that_cannot_be_listed_is_not_repeated(
    monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    request = _rpc("ping", {"_meta": {_META_VERSION: version}})
    answer = _post(_client(monkeypatch, auth=False), request)
    assert answer.status_code == 200
    error = answer.json()["error"]
    assert error["code"] == UNSUPPORTED_PROTOCOL_VERSION
    assert error["data"]["supported"] and "requested" not in error["data"]
    _no_caller_text(answer)


def test_a_version_header_past_the_bound_is_not_repeated_and_a_short_one_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch, auth=False)
    past = _post(client, _PING, **{"MCP-Protocol-Version": "x" * 2045})
    assert past.status_code == 400
    assert past.json()["error"]["data"]["supported"]
    assert "requested" not in past.json()["error"]["data"]
    _no_caller_text(past)
    short = _post(client, _PING, **{"MCP-Protocol-Version": "2099-01-01"})
    assert short.status_code == 400
    assert short.json()["error"]["data"]["requested"] == "2099-01-01"
    meta = _post(client, _rpc("ping", {"_meta": {_META_VERSION: "2099-01-01"}}))
    assert meta.json()["error"]["data"]["requested"] == "2099-01-01"


# ---------------------------------------------------------------- the retry example


def _defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """The server fills the caller's identity, which is when a refusal shows an example."""

    async def _filled(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return dict(IDENT)

    monkeypatch.setattr(mcp_call, "_caller_defaults", _filled)


@pytest.mark.parametrize(
    "kind, arguments",
    [
        ("read", {"key": "deploy\ud800"}),
        ("nested", {"target": {"keyss": ["a"]}, "value": "v\ud800"}),
    ],
    ids=["a-read's-near-miss", "a-write's-nested-near-miss"],
)
def test_a_validation_refusal_leaves_out_an_example_utf8_cannot_encode(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, kind: str, arguments: dict[str, Any]
) -> None:
    _defaults(monkeypatch)
    request = _call(tool(env[kind]), arguments)
    for body in (request, [request, _PING]):
        answer = _post(env["client"], body)
        assert answer.status_code == 200
        frames = answer.json() if isinstance(body, list) else [answer.json()]
        result = frames[0]["result"]
        assert result["isError"] is True
        assert result["structuredContent"]["code"] == "VALIDATION_FAILED"
        assert result["structuredContent"]["unknown"]
        assert "example" not in result["structuredContent"]
        assert "example:" not in result["content"][0]["text"]
        assert frames[1:] == [_PONG][: len(frames) - 1]
    assert env["ran"] == []


def test_a_validation_refusal_keeps_an_example_utf8_can_encode(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _defaults(monkeypatch)
    answer = _post(env["client"], _call(tool(env["read"]), {"key": "deploy_window"}))
    result = answer.json()["result"]
    assert result["structuredContent"]["example"] == {"memory_key": "deploy_window"}
    assert 'example: {"memory_key": "deploy_window"}' in result["content"][0]["text"]


# ---------------------------------------------------------------- the two helpers


@pytest.mark.parametrize(
    "name",
    ["x" * 2044, "文" * 227, "tools/cal", "a/b:c", "5"],
    ids=["longest", "longest-three-byte", "method", "uri", "digit"],
)
def test_a_name_that_can_be_listed_is_shown_whole(name: str) -> None:
    assert shown_name(name) == name
    assert quoted_name(name) == repr(name)


@pytest.mark.parametrize(
    "name",
    ["x" * 2045, "文" * 228, "/" * 700, _LONE, "", None, ["tools/call"], {"a": 1}, 5],
    ids=[
        "past",
        "past-three-byte",
        "uri",
        "lone-surrogate",
        "empty",
        "none",
        "list",
        "dict",
        "number",
    ],
)
def test_a_name_that_cannot_be_listed_is_not_shown(name: Any) -> None:
    assert shown_name(name) is None
    assert quoted_name(name) == NAME_NOT_SHOWN == "(name not shown)"
    assert shown_name("/" * 682) == "/" * 682
