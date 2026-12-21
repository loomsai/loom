"""The ledger row of a call that did not succeed takes an identity field and a memory key
only as the string the call sent, and only up to the field's bound: a list, an object, a
number, a boolean or a longer string in one of them leaves the column unset, on both
transports, and the call is answered as before. Such a row, when it does not take an
identity field the call sent, holds no memory key and no argument of the call. An agent, a
user or a session the op's input has no field for is bounded the same way on every row, and
a served row keeps its memory key and its other arguments beside one it does not take. The
row of a call the gate admitted names the org and namespace it was admitted in; before
admission a row names no org the token may not act in, and a row under no org holds no
label and no argument of the call."""

from __future__ import annotations

import asyncio
import contextvars
import json
from collections.abc import Callable
from typing import Any

import pytest
from fastapi import Request, Response
from pydantic import BaseModel

from server.auth import org_host
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import request_work
from server.core.cell import ORG_MAX_BYTES
from server.core.errors import register_exception_handler
from server.core.naming import NAMESPACE_MAX_LEN
from server.observability import events
from server.operations import registry
from server.operations.base import Role
from server.settings import settings
from server.transport import http, mcp_call
from server.transport._common import (
    ROW_NAME_CHARS,
    ledger_arguments,
    ledger_identity,
)
from server.transport.mcp_ledger import one_refusal_row_each
from tests.unit.nesting_transports import IDENT, probe, tool, wire

_NOT_A_STRING: dict[str, Any] = {
    "list": ["text-canary"],
    "object": {"text-canary": 1},
    "number": 7,
    "boolean": True,
}
# The text each of them has, which no column of a row may hold.
_AS_TEXT = ("7", "True")
# Strings a row takes as they are: none is past a bound.
_TAKEN: dict[str, str] = {"plain": "u", "empty": "", "padded": " u ", "nul": "u\x00u"}
# What a call sends in `user_id` or `session_id` that its row does not take.
_UNTAKEN: dict[str, Any] = {
    "list": ["text-canary"],
    "number": 7,
    "past-the-bound": "u" * (ROW_NAME_CHARS + 1),
}
_COLUMNS = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
_LONG = "x" * 100_000
_FILED = {"org": "o", "namespace": "n", "agent": "a", "user_id": "-", "session_id": "-"}
_CODE = {
    "refused": "VALIDATION_FAILED",
    "failed": "INTERNAL_ERROR",
    "interrupted": "REQUEST_INTERRUPTED",
}
# An op whose input declares the five identity fields, and one whose input has none and
# that is not addressed by a row's id, so its row keeps a text-class argument.
_DECLARES_ALL, _DECLARES_NONE = "memory.set", "org.get"
_LABELS = ("agent", "user_id", "session_id")
_UNSET = dict.fromkeys(("org", "namespace", *_LABELS), "-")


def _token(org: str = "o", **claims: Any) -> AuthInfo:
    return AuthInfo(
        subject="caller",
        org=org,
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=True,
        **claims,
    )


def _as(auth: AuthInfo | None, check: Callable[[], None], *, host: str = "") -> None:
    """Run `check` as a request of `auth` (None: one with no token) that no gate has
    admitted, on the org host `host`."""

    def request() -> None:
        set_current_auth(auth)
        org_host.bind(host)
        request_work.begin()
        check()

    contextvars.copy_context().run(request)


class _Keyed(BaseModel):
    org: str
    namespace: str
    agent: str = "-"
    user_id: str = "-"
    session_id: str = "-"
    memory_key: str = ""
    run_id: str = ""


class _Needs(_Keyed):
    text: str


class _Tenant(BaseModel):
    org: str
    namespace: str
    run_id: str = ""


class _Bare(BaseModel):
    """An input with no identity field."""

    note: str = ""


class _BareNeeds(_Bare):
    text: str


class _Out(BaseModel):
    ran: bool = True


class _Stopped(BaseException):
    """Ends a call with no answer, as a cancelled request does."""


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    ran: list[str] = []
    rows: list[Any] = []

    async def _run(_inp: Any) -> _Out:
        ran.append("ran")
        return _Out()

    async def _fail(_inp: Any) -> _Out:
        raise RuntimeError("the handler failed")

    async def _stop(_inp: Any) -> _Out:
        assert request_work.mark_mirrored()
        raise _Stopped

    op = probe("test.row_identity", _Keyed, _Out, _run)
    needs = probe("test.row_identity_needs", _Needs, _Out, _run)
    fails = probe("test.row_identity_fails", _Tenant, _Out, _fail)
    stops = probe("test.row_identity_stops", _Tenant, _Out, _stop)
    bare = {
        "bare_op": probe("test.row_bare", _Bare, _Out, _run),
        "bare_needs": probe("test.row_bare_needs", _BareNeeds, _Out, _run),
        "bare_fails": probe("test.row_bare_fails", _Bare, _Out, _fail),
        "bare_stops": probe("test.row_bare_stops", _Bare, _Out, _stop),
    }
    wired = wire(monkeypatch, [op, needs, fails, stops, *bare.values()], rows)
    register_exception_handler(wired.app)
    for served in (op, needs, fails, stops, *bare.values()):
        monkeypatch.setitem(registry.OPERATIONS_BY_NAME, served.name, served)
    return {
        "op": op,
        "needs": needs,
        "fails": fails,
        "stops": stops,
        **bare,
        "ran": ran,
        "rows": rows,
        "wired": wired,
    }


def _columns(row: Any) -> dict[str, str]:
    return {column: getattr(row, column) for column in _COLUMNS}


def _of_the_call(row: Any, body: dict[str, Any]) -> list[str]:
    """The entries of a row's `args` that come from `body`: its digest and its keys."""
    return sorted(key for key in row.args if key == "_sha256" or key in body)


@pytest.mark.parametrize("shape", sorted(_NOT_A_STRING))
@pytest.mark.parametrize("field", ["namespace", "agent", "user_id", "session_id", "memory_key"])
def test_the_row_of_a_refusal_over_http_holds_no_text_of_a_field_that_is_no_string(
    env: dict[str, Any], field: str, shape: str
) -> None:
    """Fails when the row of a validation refusal stores the text of a list, an object, a
    number or a boolean sent as an identity field or as `memory_key`: that column is
    unset, `args` has no `memory_key` entry, and the answer is the 422 that names the
    field. A row that does not take an identity field holds nothing else of the call."""
    op, wired, rows = env["op"], env["wired"], env["rows"]
    body = {**IDENT, "memory_key": "k", "note": "n", field: _NOT_A_STRING[shape]}
    refused = wired.post(op, body)
    assert refused.status_code == 422
    detail = refused.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED"
    assert [error["loc"] for error in detail["errors"]] == [[field]]
    (row,) = rows
    assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
    if field == "memory_key":
        # The row takes every identity field, so it keeps the digest of the call's
        # other arguments.
        assert _columns(row) == {**_FILED, "memory_key": ""}
        assert _of_the_call(row, body) == ["_sha256"]
    else:
        assert _columns(row) == {**_FILED, "memory_key": "", field: "-"}
        assert _of_the_call(row, body) == []
    assert env["ran"] == []


@pytest.mark.parametrize("shape", sorted(_NOT_A_STRING))
@pytest.mark.parametrize("field", ["agent", "user_id", "session_id", "memory_key"])
def test_the_row_of_a_refusal_over_mcp_holds_no_text_of_a_field_that_is_no_string(
    env: dict[str, Any], field: str, shape: str
) -> None:
    """Fails when the row of a validation refusal over MCP stores the text of a list, an
    object, a number or a boolean sent as an identity field or as `memory_key`: that
    column is unset, `args` has no `memory_key` entry, and the answer is the tool error
    that names the field."""
    op, wired, rows = env["op"], env["wired"], env["rows"]
    body = {**IDENT, "memory_key": "k", "note": "n", field: _NOT_A_STRING[shape]}
    refused = wired.call(op, body)
    assert refused["isError"] is True
    told = refused["structuredContent"]
    assert told["code"] == "VALIDATION_FAILED"
    assert [error["loc"] for error in told["errors"]] == [[field]]
    (row,) = rows
    assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
    # MCP files no `memory_key` column.
    if field == "memory_key":
        assert _columns(row) == {**_FILED, "memory_key": ""}
        assert _of_the_call(row, body) == ["_sha256"]
    else:
        assert _columns(row) == {**_FILED, "memory_key": "", field: "-"}
        assert _of_the_call(row, body) == []
    assert env["ran"] == []


@pytest.mark.parametrize("transport", ["http", "mcp"])
@pytest.mark.parametrize("field", ["agent", "user_id", "session_id"])
def test_a_null_identity_field_is_one_the_call_did_not_send(
    env: dict[str, Any], field: str, transport: str
) -> None:
    """Fails when a null in an identity field is read as a value the row does not take:
    the call sent no such field, so its column is unset and the row keeps the call's
    `memory_key` and arguments."""
    op, wired, rows = env["op"], env["wired"], env["rows"]
    body = {**IDENT, "memory_key": "k", field: None}
    if transport == "http":
        assert wired.post(op, body).status_code == 422
    else:
        assert wired.call(op, body)["structuredContent"]["code"] == "VALIDATION_FAILED"
    (row,) = rows
    assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
    # MCP files no `memory_key` column.
    column = "k" if transport == "http" else ""
    assert _columns(row) == {**_FILED, "memory_key": column, field: "-"}
    assert _of_the_call(row, body) == ["_sha256", "memory_key"]
    assert row.args["memory_key"] == "k"
    assert env["ran"] == []


@pytest.mark.parametrize("shape", sorted(_NOT_A_STRING))
@pytest.mark.parametrize(
    ("field", "code"), [("org", "ORG_MISMATCH"), ("namespace", "NAMESPACE_NOT_ACCESSIBLE")]
)
def test_a_tenant_field_that_is_no_string_is_refused_before_validation_over_mcp(
    env: dict[str, Any], field: str, code: str, shape: str
) -> None:
    """Fails when an `org` or a `namespace` that is no string passes the MCP screen, or
    when its row holds the value's text: the row is filed under the token's org with
    no namespace."""
    op, wired, rows = env["op"], env["wired"], env["rows"]
    response = wired.frames(op, {**IDENT, field: _NOT_A_STRING[shape]}, batch=False)
    assert response.status_code == 200, response.text
    assert response.json()["result"]["isError"] is True
    (row,) = rows
    assert (row.success, row.error_code) == (False, code)
    assert (row.org, row.namespace) == ("o", "-")
    held = _columns(row).values()
    assert not [text for text in held if "canary" in text or text in _AS_TEXT]
    assert env["ran"] == []


@pytest.mark.parametrize("shape", sorted(_NOT_A_STRING))
def test_an_org_that_is_no_string_is_refused_by_validation_over_http(
    env: dict[str, Any], shape: str
) -> None:
    """Fails when an `org` that is no string is answered otherwise than the 422 that
    names it, or when its row is filed outside the token's org."""
    op, wired, rows = env["op"], env["wired"], env["rows"]
    refused = wired.post(op, {**IDENT, "org": _NOT_A_STRING[shape]})
    assert refused.status_code == 422
    assert [error["loc"] for error in refused.json()["detail"]["errors"]] == [["org"]]
    (row,) = rows
    assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
    assert (row.org, row.namespace) == ("o", "-")
    assert env["ran"] == []


def test_a_call_whose_fields_are_strings_is_served_and_filed_as_sent(
    env: dict[str, Any],
) -> None:
    """Fails when the identity an authorized call is judged by, or the row it leaves,
    changes for a call whose identity fields and `memory_key` are strings."""
    op, wired, rows = env["op"], env["wired"], env["rows"]
    call = {**IDENT, "user_id": "u", "session_id": "s", "memory_key": "k"}
    assert ledger_identity(op.name, call) == {**IDENT, "user_id": "u", "session_id": "s"}
    assert wired.post(op, call).status_code == 200
    assert wired.call(op, call)["isError"] is False
    over_http, over_mcp = rows
    assert _columns(over_http) == {**call}
    # MCP files no `memory_key` column.
    assert _columns(over_mcp) == {**call, "memory_key": ""}
    assert [row.args["memory_key"] for row in rows] == ["k", "k"]
    assert env["ran"] == ["ran", "ran"]


def test_only_the_row_of_a_call_that_did_not_succeed_leaves_a_field_unset() -> None:
    """Fails when the identity a served call is published under stops giving the text of
    a field the op's input declares, or a long string whole: only the row of a call
    that did not succeed leaves such a field unset."""
    body = {**IDENT, "agent": ["a"], "user_id": 7, "session_id": None}
    as_text = {**IDENT, "agent": "['a']", "user_id": "7", "session_id": "-"}
    assert ledger_identity(_DECLARES_ALL, body) == as_text
    assert ledger_identity(_DECLARES_ALL, body, failed=True) == {
        **IDENT,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
    }
    long = {**IDENT, "agent": _LONG, "user_id": _LONG, "session_id": _LONG}
    assert ledger_identity(_DECLARES_ALL, long) == long
    assert ledger_identity(_DECLARES_ALL, long, failed=True) == {
        **IDENT,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
    }


@pytest.mark.parametrize("field", ["namespace", "agent", "user_id", "session_id", "memory_key"])
def test_the_row_of_a_refusal_over_http_holds_no_string_past_the_field_bound(
    env: dict[str, Any], field: str
) -> None:
    """Fails when the row of a validation refusal stores an identity field or a
    `memory_key` of 100,000 characters: that column is unset, `args` has no `memory_key`
    entry, and the answer is the 422 that names the field the call left out. A row that
    does not take an identity field holds nothing else of the call. A `namespace` of that
    length is refused for the length before the model reads the call: its row is filed
    under the token's org and holds no other identity field."""
    op, wired, rows = env["needs"], env["wired"], env["rows"]
    body = {**IDENT, "memory_key": "k", "note": "n", field: _LONG}
    refused = wired.post(op, body)
    assert refused.status_code == 422
    detail = refused.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED"
    (row,) = rows
    assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
    if field == "namespace":
        assert detail["field"] == "namespace" and "errors" not in detail
        assert _columns(row) == {**_UNSET, "org": "o", "memory_key": ""}
        assert _of_the_call(row, body) == []
        assert env["ran"] == []
        return
    assert [error["loc"] for error in detail["errors"]] == [["text"]]
    if field == "memory_key":
        assert _columns(row) == {**_FILED, "memory_key": ""}
        assert _of_the_call(row, body) == ["_sha256"]
    else:
        assert _columns(row) == {**_FILED, "memory_key": "", field: "-"}
        assert _of_the_call(row, body) == []
    assert env["ran"] == []


@pytest.mark.parametrize(
    "field", ["org", "namespace", "agent", "user_id", "session_id", "memory_key"]
)
def test_the_row_of_a_refusal_over_mcp_holds_no_string_past_the_field_bound(
    env: dict[str, Any], field: str
) -> None:
    """Fails when the row of a validation refusal over MCP stores an identity field or a
    `memory_key` of 100,000 characters: that column is unset, an unset org is the
    token's and the namespace sent with it is unset too, and `args` has no `memory_key`
    entry."""
    op, wired, rows = env["needs"], env["wired"], env["rows"]
    body = {**IDENT, "memory_key": "k", "note": "n", field: _LONG}
    refused = wired.call(op, body)
    assert refused["isError"] is True
    told = refused["structuredContent"]
    assert told["code"] == "VALIDATION_FAILED"
    assert [error["loc"] for error in told["errors"]] == [["text"]]
    (row,) = rows
    assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
    # MCP files no `memory_key` column.
    if field == "memory_key":
        assert _columns(row) == {**_FILED, "memory_key": ""}
        assert _of_the_call(row, body) == ["_sha256"]
    else:
        unset = {"namespace": "-"} if field == "org" else {field: "-"}
        assert _columns(row) == {**_FILED, "memory_key": "", **unset}
        assert _of_the_call(row, body) == []
    assert env["ran"] == []


@pytest.mark.parametrize("field", ["org", "namespace"])
def test_a_tenant_field_past_its_bound_is_refused_before_validation_over_mcp(
    env: dict[str, Any], field: str
) -> None:
    """Fails when an `org` or a `namespace` of 100,000 characters reaches the MCP screen,
    or when its row holds it: the call is refused for the length, by the field's name, and
    the row is filed under the token's org with no namespace."""
    op, wired, rows = env["needs"], env["wired"], env["rows"]
    response = wired.frames(op, {**IDENT, field: _LONG}, batch=False)
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["isError"] is True and result["structuredContent"]["field"] == field
    (row,) = rows
    assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
    assert (row.org, row.namespace) == ("o", "-")
    assert _LONG not in _columns(row).values()
    assert env["ran"] == []


def test_an_org_past_its_bound_is_filed_under_the_token_org_over_http(
    env: dict[str, Any],
) -> None:
    """Fails when the row of a validation refusal that names an `org` of 100,000
    characters holds it: the call is refused for the length before its identity is read,
    so the row is filed under the token's org with no namespace and no agent."""
    op, wired, rows = env["needs"], env["wired"], env["rows"]
    refused = wired.post(op, {**IDENT, "org": _LONG})
    assert refused.status_code == 422 and refused.json()["detail"]["field"] == "org"
    (row,) = rows
    assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
    assert _columns(row) == {**_UNSET, "org": "o", "memory_key": ""}
    assert env["ran"] == []


async def _endpoint(op: Any, body: dict[str, Any]) -> Any:
    """`POST /v1/{op}` as the router calls its endpoint, so what ends the call reaches
    the test as it is."""
    scope = {
        "type": "http",
        "method": "POST",
        "path": f"/v1/{op.name}",
        "headers": [(b"authorization", b"Bearer alice"), (b"content-type", b"application/json")],
        "query_string": b"",
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}

    return await http._make_endpoint(op)(Request(scope, receive), Response())


def _row_of(
    env: dict[str, Any], outcome: str, transport: str, body: dict[str, Any], *, bare: bool = False
) -> Any:
    """The one row `body` leaves when its call is served, refused at validation, runs and
    fails, or is interrupted, over `transport`. `bare` calls the probes whose input has
    no identity field."""
    wired, rows = env["wired"], env["rows"]
    kind = "bare_" if bare else ""
    if outcome == "served":
        if transport == "http":
            assert wired.post(env[kind + "op"], body).status_code == 200
        else:
            assert wired.call(env[kind + "op"], body)["isError"] is False
    elif outcome == "refused":
        if transport == "http":
            assert wired.post(env[kind + "needs"], body).status_code == 422
        else:
            assert wired.call(env[kind + "needs"], body)["isError"] is True
    elif outcome == "failed":
        if transport == "http":
            assert wired.post(env[kind + "fails"], body).status_code == 500
        else:
            assert "error" in wired.frames(env[kind + "fails"], body, batch=False).json()
    else:
        with pytest.raises(_Stopped):
            if transport == "http":
                asyncio.run(_endpoint(env[kind + "stops"], body))
            else:
                wired.call(env[kind + "stops"], body)
    (row,) = rows
    served = outcome == "served"
    assert (row.success, row.error_code) == (served, "" if served else _CODE[outcome])
    assert row.transport == transport
    return row


@pytest.mark.parametrize("transport", ["http", "mcp"])
@pytest.mark.parametrize("outcome", ["served", *sorted(_CODE)])
def test_a_call_to_an_op_with_no_identity_field_is_filed_where_it_was_admitted(
    env: dict[str, Any], outcome: str, transport: str
) -> None:
    """Fails when the row of a call to an op whose input has no identity field names a
    namespace other than the one the gate admitted the call in, or drops an agent, a user
    or a session that is a string within the bound: a served call, a refusal, a call
    whose handler failed and an interrupted call, on both transports, are filed in the
    token's org with no namespace."""
    body = {**IDENT, "user_id": "u", "session_id": "s"}
    row = _row_of(env, outcome, transport, body, bare=True)
    assert _columns(row) == {**body, "namespace": "-", "memory_key": ""}


@pytest.mark.parametrize("transport", ["http", "mcp"])
@pytest.mark.parametrize("outcome", sorted(_CODE))
@pytest.mark.parametrize("shape", sorted(_UNTAKEN))
@pytest.mark.parametrize("field", ["user_id", "session_id"])
def test_a_row_that_does_not_take_an_identity_field_holds_nothing_else_of_the_call(
    env: dict[str, Any], field: str, shape: str, outcome: str, transport: str
) -> None:
    """Fails when the row of a call that did not succeed leaves unset a `user_id` or a
    `session_id` the call sent (a list, a number, a string past the bound) and still
    holds the call's `memory_key`, its run or an entry of its arguments: an erasure
    finds a row by the id the call sent, so a row filed without it names nothing of the
    call. A refusal, a call whose handler failed and an interrupted call, on both
    transports."""
    value = _UNTAKEN[shape]
    body = {**IDENT, "memory_key": "key-canary", "run_id": "run-canary", field: value}
    row = _row_of(env, outcome, transport, body)
    assert _columns(row) == {**_FILED, "memory_key": ""}
    assert _of_the_call(row, body) == []
    held = [*_columns(row).values(), row.run_id, *row.args, *row.args.values()]
    assert not [text for text in held if "canary" in text or text == str(value)]


@pytest.mark.parametrize("transport", ["http", "mcp"])
@pytest.mark.parametrize("outcome", sorted(_CODE))
@pytest.mark.parametrize("shape", sorted(_TAKEN))
def test_a_row_that_takes_every_identity_field_keeps_the_key_and_the_arguments(
    env: dict[str, Any], shape: str, outcome: str, transport: str
) -> None:
    """Fails when the row of a call that did not succeed, whose identity fields are all
    strings within their bounds (a plain, an empty or a padded one, or one that holds a
    NUL), loses the call's `memory_key`, its run or its arguments."""
    taken = _TAKEN[shape]
    body = {
        **IDENT,
        "user_id": taken,
        "session_id": taken,
        "memory_key": "key-canary",
        "run_id": "run-canary",
    }
    row = _row_of(env, outcome, transport, body)
    assert row.run_id == "run-canary"
    identity = {**IDENT, "user_id": taken, "session_id": taken}
    if outcome == "interrupted":  # that row holds the call's attribution and no argument
        assert _columns(row) == {**identity, "memory_key": ""}
        assert _of_the_call(row, body) == []
        return
    # MCP files no `memory_key` column.
    column = "key-canary" if transport == "http" else ""
    assert _columns(row) == {**identity, "memory_key": column}
    assert _of_the_call(row, body) == ["_sha256", "memory_key"]
    assert row.args["memory_key"] == "key-canary"


def test_the_row_of_a_call_whose_handler_failed_is_filed_as_a_refusal_is(
    env: dict[str, Any],
) -> None:
    """Fails when the row of a call that ran and failed stores the text of a number, or a
    string of 100,000 characters, sent as an identity field or as `memory_key` that
    the op does not read: each such column is unset, on both transports."""
    op, wired, rows = env["fails"], env["wired"], env["rows"]
    call = {**IDENT, "user_id": 7, "session_id": _LONG, "memory_key": _LONG}
    assert wired.post(op, call).status_code == 500
    assert "error" in wired.frames(op, call, batch=False).json()
    assert len(rows) == 2
    for row in rows:
        assert (row.success, row.error_code) == (False, "INTERNAL_ERROR")
        assert _columns(row) == {**_FILED, "memory_key": ""}
        assert _of_the_call(row, call) == []


def test_an_admitted_call_that_fails_is_filed_under_the_namespace_it_was_admitted_in(
    env: dict[str, Any],
) -> None:
    """Fails when the row of a call the gate admitted, which then failed, is filed
    outside the namespace it was admitted in: the longest namespace a call may send, 128
    characters, is the row's namespace as the call sent it, on both transports. The tool
    call starts past the MCP screen, which admits a token to the namespaces it lists."""
    op, wired, rows = env["fails"], env["wired"], env["rows"]
    admitted = "n" * NAMESPACE_MAX_LEN
    body = {**IDENT, "namespace": admitted, "memory_key": "k"}
    assert ledger_identity(op.name, body, failed=True)["namespace"] == admitted
    assert wired.post(op, body).status_code == 500
    params = {"name": tool(op), "arguments": body}
    answer = asyncio.run(mcp_call._call_tool(1, params, auth=wired.auth))
    assert "result" not in answer  # the handler's failure is the protocol's error
    assert len(rows) == 2
    # MCP files no `memory_key` column.
    for row, key in zip(rows, ("k", ""), strict=True):
        assert (row.success, row.error_code) == (False, "INTERNAL_ERROR")
        assert _columns(row) == {**_FILED, "namespace": admitted, "memory_key": key}


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_the_row_of_an_interrupted_call_is_filed_as_a_refusal_is(
    env: dict[str, Any], transport: str
) -> None:
    """Fails when the row of a marked call that ends with no answer stores the text of a
    number, or a string of 100,000 characters, sent as an identity field the op does
    not read: each such column is unset, on both transports."""
    op, wired, rows = env["stops"], env["wired"], env["rows"]
    call = {**IDENT, "user_id": 7, "session_id": _LONG}
    with pytest.raises(_Stopped):
        if transport == "http":
            asyncio.run(_endpoint(op, call))
        else:
            wired.call(op, call)
    (row,) = rows
    assert (row.success, row.error_code) == (False, "REQUEST_INTERRUPTED")
    assert row.transport == transport
    assert _columns(row) == {**_FILED, "memory_key": ""}


@pytest.mark.parametrize("unheld", [(_LONG, "y" * 100_000), (["text-canary"], {"b": 1}, 7, True)])
def test_a_batch_writes_one_refusal_row_for_every_org_its_rows_are_filed_under(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, unheld: tuple[Any, ...]
) -> None:
    """Fails when a batch whose entries are refused with one code writes a row for each
    `org` the row does not hold (a string past the bound, a list, an object, a number, a
    boolean): those rows are filed under one org, so the batch writes one of them, and
    it still writes one row for each org an entry names within the bound."""
    op, rows = env["op"], env["rows"]

    class _Emitter:  # takes the count of rows not repeated, in place of the process's emitter
        batch_repeats = 0

    monkeypatch.setattr(events, "get_emitter", _Emitter)
    with one_refusal_row_each():
        wrote = [
            mcp_call._emit_refused(
                op.name, {**IDENT, "org": org}, error_code="VALIDATION_FAILED", request_id="r"
            )
            for org in (*unheld, "o1", "o2", "o1")
        ]
    assert wrote == [True, *[False] * (len(unheld) - 1), True, True, False]
    assert [row.org for row in rows] == ["-", "o1", "o2"]


@pytest.mark.parametrize(
    ("field", "fits", "longer"),
    [
        ("org", "é" * (ORG_MAX_BYTES // 2), "é" * (ORG_MAX_BYTES // 2) + "x"),
        ("namespace", "n" * NAMESPACE_MAX_LEN, "n" * (NAMESPACE_MAX_LEN + 1)),
        ("agent", "é" * ROW_NAME_CHARS, "é" * (ROW_NAME_CHARS + 1)),
        ("user_id", "u" * ROW_NAME_CHARS, "u" * (ROW_NAME_CHARS + 1)),
        ("session_id", "s" * ROW_NAME_CHARS, "s" * (ROW_NAME_CHARS + 1)),
    ],
)
def test_a_field_at_its_bound_is_filed_and_one_past_it_is_unset(
    field: str, fits: str, longer: str
) -> None:
    """Fails when the row of a call that did not succeed drops an identity field at its
    bound (an org's 2,048 bytes, a namespace's 128 characters, 1,024 characters for the
    rest) or keeps one past it, or when a row that takes every field loses its
    arguments, or one that does not take a field keeps them."""
    op = _DECLARES_ALL
    assert ledger_identity(op, {**IDENT, field: fits}, failed=True) == {**_FILED, field: fits}
    # An org the row does not take names nothing, and the namespace sent with it neither.
    # With no token the row is then under no org, and holds no label.
    unset = _UNSET if field == "org" else {**_FILED, field: "-"}
    assert ledger_identity(op, {**IDENT, field: longer}, failed=True) == unset
    kept = {**IDENT, "memory_key": "k", field: fits}
    assert ledger_arguments(op, kept, failed=True) == kept
    assert ledger_arguments(op, {**IDENT, "memory_key": "k", field: longer}, failed=True) == {}


@pytest.mark.parametrize("shape", sorted(_TAKEN))
@pytest.mark.parametrize("field", ["org", "namespace", "agent", "user_id", "session_id"])
def test_a_string_within_its_bound_is_filed_as_the_gates_read_it(field: str, shape: str) -> None:
    """Fails when the row of a call that did not succeed leaves unset an identity field
    that is an empty or a padded string, or one that holds a NUL: an org and a namespace
    are filed stripped, a blank one as unset, and the other fields as sent."""
    value = _TAKEN[shape]
    filed = (value.strip() or "-") if field in ("org", "namespace") else value
    named = ledger_identity(_DECLARES_ALL, {**IDENT, field: value}, failed=True)
    body = {**IDENT, "memory_key": "k", field: value}
    if (field, filed) == ("org", "-"):
        # A call with no token and a blank org is filed under no org: no label, no argument.
        assert named == {**_UNSET, "namespace": "n"}
        assert ledger_arguments(_DECLARES_ALL, body, failed=True) == {}
        return
    assert named == {**_FILED, field: filed}
    assert ledger_arguments(_DECLARES_ALL, body, failed=True) == body


@pytest.mark.parametrize("shape", sorted(_NOT_A_STRING))
@pytest.mark.parametrize("field", ["org", "namespace", "agent", "user_id", "session_id"])
def test_only_a_failed_call_that_sent_an_untaken_field_is_filed_without_arguments(
    field: str, shape: str
) -> None:
    """Fails when a served call's row loses its arguments for a field the op's input
    declares, or the row of a call that did not succeed keeps them beside an identity
    field it does not take. A null field is one the call did not send."""
    body = {**IDENT, "memory_key": "k", "text": "t", field: _NOT_A_STRING[shape]}
    absent = {**body, field: None}

    def check() -> None:
        assert ledger_arguments(_DECLARES_ALL, body, failed=False) == body
        assert ledger_arguments(_DECLARES_ALL, body, failed=True) == {}
        assert ledger_arguments(_DECLARES_ALL, absent, failed=True) == absent

    _as(_token(), check)


@pytest.mark.parametrize("shape", sorted(_UNTAKEN))
@pytest.mark.parametrize("field", ["agent", "user_id", "session_id"])
def test_a_label_the_input_has_no_field_for_is_bounded_on_a_served_row_too(
    field: str, shape: str
) -> None:
    """Fails when a served call's row holds the text of a list or a number, or a string
    past the bound, sent as an `agent`, a `user_id` or a `session_id` the op's input has
    no field for, or keeps that key among its arguments, or loses its `memory_key` or
    another argument beside it; or when the row of a call that did not succeed keeps an
    argument beside such a label. An `org` and a `namespace` the input has no field for,
    within their bounds, name nothing on the row and keep its arguments."""
    taken = {**IDENT, "memory_key": "k", "text": "t", "user_id": "u", "session_id": "s"}
    named = {"org": "o", "namespace": "-", "agent": "a", "user_id": "u", "session_id": "s"}
    body = {**taken, field: _UNTAKEN[shape]}

    def check() -> None:
        assert ledger_arguments(_DECLARES_NONE, taken, failed=False) == taken
        assert ledger_identity(_DECLARES_NONE, taken) == named
        for failed in (False, True):
            assert ledger_identity(_DECLARES_NONE, body, failed=failed) == {**named, field: "-"}
        kept = {k: v for k, v in taken.items() if k != field}
        assert ledger_arguments(_DECLARES_NONE, body, failed=False) == kept
        assert ledger_arguments(_DECLARES_NONE, body, failed=True) == {}
        # The same call to an op whose input declares the field keeps both.
        assert ledger_arguments(_DECLARES_ALL, body, failed=False) == body
        assert ledger_identity(_DECLARES_ALL, body)[field] == str(_UNTAKEN[shape])

    _as(_token(), check)


@pytest.mark.parametrize("failed", [False, True])
def test_a_name_no_op_has_declares_no_field(failed: bool) -> None:
    """Fails when a row filed under a name no op has takes an `org` or a `namespace` from
    its arguments, or an `agent`, a `user_id` or a `session_id` other than as a string
    within the bound: the org is the token's, there is no namespace, and an argument is
    kept beside a label the row does not take only on a served row."""
    name = "no.such.op"
    assert name not in registry.OPERATIONS_BY_NAME
    body = {**IDENT, "org": "other", "user_id": "u", "session_id": "s", "memory_key": "k"}
    named = {"org": "o", "namespace": "-", "agent": "a", "user_id": "u", "session_id": "s"}

    def check() -> None:
        assert ledger_identity(name, body, failed=failed) == named
        assert ledger_arguments(name, body, failed=failed) == body
        for label in _LABELS:
            untaken = {**body, label: 7}
            assert ledger_identity(name, untaken, failed=failed) == {**named, label: "-"}
            kept = {} if failed else {k: v for k, v in body.items() if k != label}
            assert ledger_arguments(name, untaken, failed=failed) == kept

    _as(_token(), check)
    # With no token nothing names an org, and the row holds nothing of the call.
    _as(None, lambda: _is_under_no_org(name, body, failed))


def _is_under_no_org(op: str, body: dict[str, Any], failed: bool, **named: str) -> None:
    assert ledger_identity(op, body, failed=failed) == {**_UNSET, **named}
    assert ledger_arguments(op, body, failed=failed) == {}


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("op", [_DECLARES_ALL, _DECLARES_NONE])
def test_a_row_under_no_org_names_only_what_the_token_pins(op: str, failed: bool) -> None:
    """Fails when a row whose org stays unset (no org named, by a token of every org or
    with no token) holds an `agent`, a `user_id` or a `session_id` the call sent, or is
    built from one of its arguments: the erasure of a user selects a row by its org. The
    user a token is pinned to is the token's, and the row names it."""
    body = {**IDENT, "user_id": "u", "session_id": "s", "memory_key": "k", "text": "t"}
    del body["org"]
    namespace = "n" if op == _DECLARES_ALL else "-"
    _as(_token("*"), lambda: _is_under_no_org(op, body, failed, namespace=namespace))
    _as(None, lambda: _is_under_no_org(op, body, failed, namespace=namespace))
    pinned = _token("*", read_user_id="pinned")
    _as(pinned, lambda: _is_under_no_org(op, body, failed, namespace=namespace, user_id="pinned"))


@pytest.mark.parametrize("failed", [False, True])
def test_a_call_with_no_token_on_a_single_user_server_is_the_installs_own(
    monkeypatch: pytest.MonkeyPatch, failed: bool
) -> None:
    """Fails when the row of a call with no token on a single-user server, which names no
    org the row takes, is filed under another org than the install's own, or loses the
    call's labels or arguments."""
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "self_signup_org", "install")
    body = {**IDENT, "org": "other", "user_id": "u", "session_id": "s", "memory_key": "k"}
    named = {"org": "install", "namespace": "-", "agent": "a", "user_id": "u", "session_id": "s"}

    def check() -> None:
        assert ledger_identity(_DECLARES_NONE, body, failed=failed) == named
        assert ledger_arguments(_DECLARES_NONE, body, failed=failed) == body

    _as(None, check)


@pytest.mark.parametrize("failed", [False, True])
def test_a_row_filed_before_admission_names_no_org_the_token_may_not_act_in(
    failed: bool,
) -> None:
    """Fails when a row filed before the gate admitted its call names an org the token
    may not act in, or the namespace sent with it: the row is in the token's own org
    with no namespace and keeps the call's labels and arguments. A token of every org
    (`*`) acts in the host's org alone on an org host, and has no org of its own."""
    body = {**IDENT, "org": "other", "user_id": "u", "memory_key": "k"}
    own = {"org": "o", "namespace": "-", "agent": "a", "user_id": "u", "session_id": "-"}

    def another_org() -> None:
        assert ledger_identity(_DECLARES_ALL, body, failed=failed) == own
        assert ledger_arguments(_DECLARES_ALL, body, failed=failed) == body

    def an_org_it_acts_in() -> None:
        named = {**own, "org": "other", "namespace": "n"}
        assert ledger_identity(_DECLARES_ALL, body, failed=failed) == named
        assert ledger_arguments(_DECLARES_ALL, body, failed=failed) == body

    _as(_token(), another_org)
    _as(_token("*"), an_org_it_acts_in)
    _as(_token("*"), an_org_it_acts_in, host="other")
    _as(_token("*"), lambda: _is_under_no_org(_DECLARES_ALL, body, failed), host="o")

    # A scope the gate admitted is the row's, whatever the token may act in.
    def admitted() -> None:
        request_work.begin().admitted = ("other", "n")
        an_org_it_acts_in()

    _as(_token(), admitted)


@pytest.mark.parametrize("shape", sorted(_NOT_A_STRING))
@pytest.mark.parametrize("failed", [False, True])
def test_a_memory_key_that_is_no_string_is_left_out_of_every_rows_arguments(
    shape: str, failed: bool
) -> None:
    """Fails when the arguments a row is built from keep a `memory_key` that is a list,
    an object, a number or a boolean, on a served call's row or a failed one's, or lose
    another argument with it."""
    body = {**IDENT, "text": "t", "memory_key": _NOT_A_STRING[shape]}
    assert ledger_arguments(_DECLARES_ALL, body, failed=failed) == {**IDENT, "text": "t"}
    assert "memory_key" in body


def test_a_memory_key_at_its_bound_is_filed_and_one_past_it_is_unset(
    env: dict[str, Any],
) -> None:
    """Fails when the row of a refusal drops a `memory_key` of 1,024 characters or keeps
    one of 1,025, in its column or in `args`, or when the row of a served call stops
    holding the key it was sent. `args` holds a key the column holds in the identifier
    form, cut at 200 characters."""
    op, needs, wired, rows = env["op"], env["needs"], env["wired"], env["rows"]
    fits, longer = "k" * ROW_NAME_CHARS, "k" * (ROW_NAME_CHARS + 1)
    cut = "k" * 199 + "…"
    assert wired.post(needs, {**IDENT, "memory_key": fits}).status_code == 422
    assert wired.post(needs, {**IDENT, "memory_key": longer}).status_code == 422
    assert wired.post(op, {**IDENT, "memory_key": longer}).status_code == 200
    assert wired.call(needs, {**IDENT, "memory_key": fits})["isError"] is True
    assert wired.call(needs, {**IDENT, "memory_key": longer})["isError"] is True
    assert wired.call(op, {**IDENT, "memory_key": longer})["isError"] is False
    # MCP files no `memory_key` column.
    assert [row.memory_key for row in rows] == [fits, "", longer, "", "", ""]
    assert [row.args.get("memory_key") for row in rows] == [cut, None, cut] * 2
