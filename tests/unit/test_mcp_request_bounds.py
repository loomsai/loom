"""Over MCP a message with no `id` runs nothing and gets no answer, an `Mcp-Session-Id`
header and a `clientInfo.name` name a session and a client only within their rules, and a
namespace refusal repeats the namespace only when its name can be listed.

A message that is an object with no `id` member is a notification whatever its method:
alone it answers HTTP 202 with an empty body, and in a batch it has no entry in the answer.
A session id is 1 to 1,024 visible ASCII characters (0x21 to 0x7E); a header of any other
value is read as no header. A client name is a string that is not blank and can be listed;
any other value is read as no name. A `namespace` argument that cannot be listed is refused
NAMESPACE_NOT_ACCESSIBLE on every tool but `loom_search`, which drops the argument, before
any read, as `(name not shown)`."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from server.core.ratelimit import CallerCharge
from server.operations import registry
from server.settings import settings
from server.transport import mcp, mcp_auth, mcp_identity
from server.transport.mcp_config import _TRANSPORT_ERROR_ID, INVALID_REQUEST
from server.transport.mcp_runs import CallerSession, caller_session
from tests.unit.nesting_transports import IDENT, probe, tool, wire

_PING = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
_PONG = {"jsonrpc": "2.0", "id": 2, "result": {}}
# The ids `initialize` assigns: 32 hex digits, then the client's agent slug if it has one.
_ASSIGNED = r"[0-9a-f]{32}(\.[a-z0-9-]{1,64})?"
_NOT_LISTED = "namespace (name not shown) is not in your accessible list."
# What every refusal's text ends with: its class and whether a retry can succeed.
_CLASS_LINE = "\n(auth: do not retry unchanged)"


class _In(BaseModel):
    org: str
    namespace: str
    agent: str = "-"
    text: str = ""


class _Out(BaseModel):
    ran: bool = True


def _post(client: Any, body: Any, headers: dict[str, Any] | None = None) -> Any:
    """`POST /mcp` with `body` as ASCII JSON, so a lone surrogate travels as its escape."""
    content = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=True).encode()
    sent = {"Content-Type": "application/json", **(headers or {})}
    return client.post("/mcp", content=content, headers=sent)


def _call(name: str, arguments: dict[str, Any], req_id: Any = None) -> dict[str, Any]:
    """A `tools/call`; with no `req_id` the message has no `id` member."""
    params = {"name": name, "arguments": arguments}
    frame = {"jsonrpc": "2.0", "method": "tools/call", "params": params}
    return frame if req_id is None else {**frame, "id": req_id}


def _initialize(name: Any) -> dict[str, Any]:
    params = {"protocolVersion": "2025-11-25", "clientInfo": {"name": name}}
    return {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A probe write behind `/mcp`, with what the transport ran, charged, filed, read and
    passed on: the handler's runs, the early charges, the ledger rows, the namespaces the
    gate was asked about (it admits the token's own), the methods dispatched, and the
    session each tool call and each session end was given."""
    seen: dict[str, list[Any]] = {
        name: [] for name in ("ran", "rows", "charged", "read", "dispatched", "sessions", "closed")
    }

    async def _run(inp: Any) -> _Out:
        seen["ran"].append(inp.text)
        return _Out()

    def _charge(op_name: str, _auth: Any, _args: Any) -> CallerCharge:
        seen["charged"].append(op_name)
        return CallerCharge(None, None, op_name, "", None)

    async def _no_instructions(*_a: Any, **_k: Any) -> str:
        return ""

    dispatch, call_tool = mcp._dispatch_request, mcp._call_tool

    async def _dispatched(payload: Any, *a: Any, **k: Any) -> Any:
        seen["dispatched"].append(payload.get("method") if isinstance(payload, dict) else payload)
        return await dispatch(payload, *a, **k)

    async def _called(*a: Any, **k: Any) -> Any:
        seen["sessions"].append(k["mcp_session_id"])
        return await call_tool(*a, **k)

    async def _read(_auth: Any, _org: str, ns: str) -> tuple[bool, bool]:
        seen["read"].append(ns)
        return ns == IDENT["namespace"], False

    async def _closed(session_id: Any, _org: str, _subject: str, _pinned_user: str) -> bool:
        seen["closed"].append(session_id)
        return False

    write = probe("test.bounds_write", _In, _Out, _run)
    wired = wire(monkeypatch, [write], seen["rows"])
    monkeypatch.setitem(registry.OPERATIONS_BY_NAME, write.name, write)
    monkeypatch.setattr("server.transport.gates.charge_call", _charge)
    monkeypatch.setattr(mcp, "_initialize_instructions", _no_instructions)
    monkeypatch.setattr(mcp, "_dispatch_request", _dispatched)
    monkeypatch.setattr(mcp, "_call_tool", _called)
    monkeypatch.setattr(mcp_auth, "_may_read", _read)
    monkeypatch.setattr(mcp._mcp_runs, "close_session", _closed)
    return {"client": wired.http, "write": write, "auth": wired.auth, **seen}


def _session(env: dict[str, Any], session_id: str) -> CallerSession:
    """The session `session_id` names for the harness's token."""
    return caller_session(env["auth"], session_id)


def _write(env: dict[str, Any], req_id: Any = None, **arguments: Any) -> dict[str, Any]:
    return _call(tool(env["write"]), {**IDENT, "text": "t", **arguments}, req_id)


# ---------------------------------------------------------------- a message with no id

_NO_ID: dict[str, dict[str, Any]] = {
    "ping": {"jsonrpc": "2.0", "method": "ping"},
    "tools-list": {"jsonrpc": "2.0", "method": "tools/list"},
    "initialize": {k: v for k, v in _initialize("Cursor").items() if k != "id"},
    "unknown-method": {"jsonrpc": "2.0", "method": "no/such"},
}


@pytest.mark.parametrize("kind", [*_NO_ID, "write"])
def test_a_message_with_no_id_runs_nothing_and_gets_no_answer(
    env: dict[str, Any], kind: str
) -> None:
    """No handler, listing, handshake, early charge or ledger row, and no session assigned:
    HTTP 202 with an empty body."""
    answer = _post(env["client"], _NO_ID.get(kind) or _write(env))
    assert (answer.status_code, answer.content) == (202, b"")
    assert "mcp-session-id" not in answer.headers
    assert [env[k] for k in ("ran", "rows", "charged", "dispatched")] == [[], [], [], []]


def test_a_batch_answers_only_its_entries_with_an_id(env: dict[str, Any]) -> None:
    answer = _post(env["client"], [_write(env), _PING])
    assert (answer.status_code, answer.json()) == (200, [_PONG])
    answer = _post(env["client"], [_write(env), _NO_ID["ping"]])
    assert (answer.status_code, answer.content) == (202, b"")
    assert [env[k] for k in ("ran", "rows", "charged")] == [[], [], []]


def test_a_notification_is_accepted_and_a_null_id_is_an_invalid_request(
    env: dict[str, Any],
) -> None:
    """`"id": null` is not a missing `id`: it is refused under the transport's own id."""
    sent = _post(env["client"], {"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert (sent.status_code, sent.content) == (202, b"")
    refused = _post(env["client"], {"jsonrpc": "2.0", "id": None, "method": "ping"})
    assert refused.status_code == 200
    assert (refused.json()["id"], refused.json()["error"]["code"]) == (
        _TRANSPORT_ERROR_ID,
        INVALID_REQUEST,
    )


@pytest.mark.parametrize(
    ("mode", "kind"), [("required", "tools-list"), ("discovery_only", "write")]
)
def test_a_message_with_no_id_and_no_token_is_still_refused(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, mode: str, kind: str
) -> None:
    """The bearer is checked before dispatch, whatever the message carries: a method the
    auth mode gates answers 401 and nothing runs."""
    monkeypatch.setattr(settings, "mcp_auth_mode", mode)
    monkeypatch.setattr(mcp, "_verify_bearer", AsyncMock(return_value=None))
    assert _post(env["client"], _NO_ID.get(kind) or _write(env)).status_code == 401
    assert [env[k] for k in ("ran", "rows", "charged", "dispatched")] == [[], [], [], []]


def test_a_message_with_no_id_and_a_refused_token_is_still_refused(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bearer that fails verification answers 401 before any message is read."""
    monkeypatch.setattr(mcp, "_verify_bearer", mcp_auth._verify_bearer)
    answer = _post(env["client"], _write(env), {"Authorization": "Bearer refused"})
    assert answer.status_code == 401
    assert 'error="invalid_token"' in answer.headers["www-authenticate"]
    assert [env[k] for k in ("ran", "rows", "charged", "dispatched")] == [[], [], [], []]


# ---------------------------------------------------------------- the session id header

_NO_SESSION: dict[str, Any] = {
    "past-1024": "s" * 1025,
    "space": "a b",
    "tab": "a\tb",
    "delete-0x7f": "a\x7fb",
    "high-byte": b"caf\xe9",
}
_SESSION = {
    "short": "s1",
    "uuid-hex": uuid.UUID(int=7).hex,
    "assigned": "0" * 32 + ".cursor",
    "longest": "s" * 1024,
}


@pytest.mark.parametrize("sent", _NO_SESSION.values(), ids=list(_NO_SESSION))
def test_a_session_header_outside_its_rule_names_no_session(env: dict[str, Any], sent: Any) -> None:
    """No answer repeats it, `initialize` assigns an id as for a client that sent none,
    a tool call runs in no session, and a session end closes none."""
    client, header = env["client"], {"Mcp-Session-Id": sent}
    for body in (_PING, b"{"):
        assert "mcp-session-id" not in _post(client, body, header).headers
    assigned = _post(client, _initialize("Cursor"), header).headers["mcp-session-id"]
    try:
        assert re.fullmatch(_ASSIGNED, assigned)
        assert mcp._MCP_AGENT_BY_SESSION.get(_session(env, assigned)) == "cursor"
        named = sent if isinstance(sent, str) else sent.decode("latin-1")
        assert _session(env, named) not in mcp._MCP_AGENT_BY_SESSION
    finally:
        mcp._MCP_AGENT_BY_SESSION.pop(_session(env, assigned), None)
    assert _post(client, _write(env, 1), header).json()["result"]["isError"] is False
    assert env["sessions"] == [""]
    ended = client.delete("/mcp", headers=header)
    assert ended.json() == {"session_id": "", "run_closed": False}
    assert env["closed"] == [None]


@pytest.mark.parametrize("sent", _SESSION.values(), ids=list(_SESSION))
def test_a_session_header_within_its_rule_is_kept(env: dict[str, Any], sent: str) -> None:
    client, header = env["client"], {"Mcp-Session-Id": sent}
    try:
        for body in (_PING, b"{", _initialize("Cursor")):
            assert _post(client, body, header).headers["mcp-session-id"] == sent
        assert mcp._MCP_AGENT_BY_SESSION.get(_session(env, sent)) == "cursor"
        assert _post(client, _write(env, 1), header).json()["result"]["isError"] is False
        assert env["sessions"] == [sent]
        ended = client.delete("/mcp", headers=header)
        assert ended.json() == {"session_id": sent, "run_closed": False}
        assert env["closed"] == [sent]
    finally:
        mcp._MCP_AGENT_BY_SESSION.pop(_session(env, sent), None)
    # An empty header is no header.
    assert "mcp-session-id" not in _post(client, _PING, {"Mcp-Session-Id": ""}).headers


# ---------------------------------------------------------------- the client's name

_NO_CLIENT = {"past-the-bound": "x" * 2045, "long": "x" * 200_000, "lone-surrogate": "canary\ud800"}
_CLIENT = {
    "blank": ("   ", ""),
    "longest-listed": ("x" * 2044, "." + "x" * 64),
    "words": ("Canary Client", ".canary-client"),
}


@pytest.mark.parametrize("name", _NO_CLIENT.values(), ids=list(_NO_CLIENT))
def test_a_client_name_that_cannot_be_listed_names_no_client(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """The session id carries no agent slug, and the slug is made of no such name."""
    slugged: list[int] = []
    to_agent = mcp_identity._client_name_to_agent

    def _measured(client_name: str | None) -> str:
        slugged.append(len((client_name or "").encode(errors="surrogatepass")))
        return to_agent(client_name)

    for module in (mcp, mcp_identity):
        monkeypatch.setattr(module, "_client_name_to_agent", _measured)
    assigned = _post(env["client"], _initialize(name)).headers["mcp-session-id"]
    mcp._MCP_AGENT_BY_SESSION.pop(_session(env, assigned), None)
    assert re.fullmatch(r"[0-9a-f]{32}", assigned)
    assert max(slugged) <= 2046


@pytest.mark.parametrize(("name", "suffix"), _CLIENT.values(), ids=list(_CLIENT))
def test_a_client_name_within_its_rule_names_its_agent(
    env: dict[str, Any], name: str, suffix: str
) -> None:
    assigned = _post(env["client"], _initialize(name)).headers["mcp-session-id"]
    mcp._MCP_AGENT_BY_SESSION.pop(_session(env, assigned), None)
    assert re.fullmatch(_ASSIGNED, assigned) and assigned[32:] == suffix


# ---------------------------------------------------------------- the refused namespace

_UNLISTED: dict[str, Any] = {
    "past-the-bound": "x" * 2045,
    "long": "x" * 200_000,
    "object": {"canary": "x" * 2045},
}


@pytest.mark.parametrize("via", ["tool", "loom_op", "code-tool"])
@pytest.mark.parametrize("namespace", _UNLISTED.values(), ids=list(_UNLISTED))
def test_a_namespace_that_cannot_be_listed_is_refused_without_its_name(
    env: dict[str, Any], via: str, namespace: Any
) -> None:
    """One answer for every such name on every tool, before the gate is asked, and the
    one row of a refused namespace. A string is longer than a call may send and is refused
    for its length, by two sizes; a value that is no string, whose text cannot be listed,
    by the screen's fixed words with no `namespace` field."""
    op_name, call = env["write"].name, _write(env, 1, namespace=namespace)
    if via == "loom_op":
        inner = call["params"]["arguments"]
        call = _call("loom_op", {"op": op_name, "arguments": inner}, 1)
    elif via == "code-tool":
        op_name = "code.search"
        call = _call("loom_code_search", {"query": "canary", "namespace": namespace}, 1)
    answer = _post(env["client"], call)
    assert answer.status_code == 200 and len(answer.content) < 1000
    result = answer.json()["result"]
    body = result["structuredContent"]
    assert result["isError"] is True
    if isinstance(namespace, str):
        code = "VALIDATION_FAILED"
        told = f"namespace name is {len(namespace)} characters; the maximum is 128"
        assert (body["code"], body["field"]) == (code, "namespace")
        assert body["message"] == f"`namespace`: {told}"
        assert told in result["content"][0]["text"]
    else:
        code = "NAMESPACE_NOT_ACCESSIBLE"
        assert result["content"] == [{"type": "text", "text": _NOT_LISTED + _CLASS_LINE}]
        # No `namespace` and no `next`: the error, its code and the class every refusal has.
        assert body == {"error": _NOT_LISTED, "code": code, "category": "auth", "retryable": False}
    (row,) = env["rows"]
    assert (row.operation, row.success, row.error_code) == (op_name, False, code)
    assert (row.org, row.namespace) == ("o", "-")
    assert (env["ran"], env["read"]) == ([], [])


@pytest.mark.parametrize("name", ["x" * 128, "a\nb"], ids=["longest-sent", "line-break"])
def test_a_namespace_that_can_be_listed_is_refused_by_its_name(
    env: dict[str, Any], name: str
) -> None:
    """The gate decides, and the refusal names the namespace whole, quoted in its text:
    the longest a call may send (128 characters) among them."""
    body = _post(env["client"], _write(env, 1, namespace=name)).json()["result"][
        "structuredContent"
    ]
    assert (body["code"], body["namespace"]) == ("NAMESPACE_NOT_ACCESSIBLE", name)
    assert body["error"].startswith(f"namespace {name!r} is not in your accessible list")
    assert (env["ran"], env["read"]) == ([], [name])
