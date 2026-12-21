"""A call names a namespace of at most 128 characters and an org of at most 2,048 UTF-8
bytes. A longer one is refused by the field's name and two sizes on `POST /v1/{op}` and on
`/mcp`, with auth on and off, before a gate after the early charge reads the name: no
handler runs, and no limiter bucket, traffic class entry, statement, log line or ledger
column holds it. The claims check refuses the same two bounds for every route and handler
that authorizes a pair itself, and the admin routes, the saved default, the assistant
chat route, the task watch, the source push hook and the owner claim refuse them where
they admit a name. The status of an erasure of such a namespace is read with auth off, by
a platform admin, and by an org-wide admin from whom an org-wide read does not hide the
namespace, and that of a namespace-list erasure that names one by no caller that reads a
list only where the gate admits it to every name. The bound counts length only, for a new
name and for one in use, and answers before anything is read of the name. A name within it
must still encode as UTF-8, is still subject to the reserved names, and starts a namespace
only where the rule for new names takes it (`namespace_autoregister.refuse_new_name`)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

import server.auth.authz as authz
import server.auth.bearer as bearer_mod
import server.code.app.member_writes as member_writes
from server.auth import attempts, org_claims, scim_people, tenancy
from server.auth.context import set_current_auth
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthInfo
from server.core import governance_journal, org_admins, ratelimit, tenant_slots
from server.core.cell import ORG_MAX_BYTES
from server.core.errors import BACKEND_NOT_NOW, register_exception_handler
from server.core.naming import (
    NAMESPACE_MAX_LEN,
    NEW_NAME_REFUSED,
    fits_rule,
    sent_name_refusal,
    validate_namespace_name,
)
from server.erasure.app import handlers as erasure_handlers
from server.identity.app import (
    me_callers,
    me_routes,
    namespace_autoregister,
    traffic_class_registry,
)
from server.insights.app import admin_routes
from server.knowledge.app import source_push_routes
from server.knowledge.app.download_routes import download_router
from server.knowledge.app.upload_routes import upload_router
from server.operations import registry
from server.operations.base import Operation, Role
from server.settings import settings
from server.tasks.app import watch_routes
from server.transport import gates
from server.transport import mcp as mcp_mod
from server.transport._common import NAMESPACE_FIELDS
from server.transport.arg_check import ORG_FIELDS
from tests.unit.ch_fake import RecordingCH
from tests.unit.nesting_transports import Transports, probe, wire

# `wire` serves with the role gate stubbed and with both draws on the limiter stubbed, the
# early charge and the rate limit gate; these cases put the role gate and both draws back.
_AUTHORIZE_OP = member_writes.authorize_op
_RATE_LIMIT = gates.rate_limit
_CHARGE_CALL = gates.charge_call
# And with what an admitted call leaves stubbed, the first-write registration included:
# the cases on the rule for new names put it back.
_ADMITTED = gates.admitted
# The unit suite reads no stored row for a governed write (`_no_governance_reads` of the
# conftest): the case on a recorded clear puts the read back.
_HELD = governance_journal._held

ORG = "o"
_PAST = "n" * (NAMESPACE_MAX_LEN + 1)
_LONG = "n" * 100_000
_ORG_PAST = "g" * (ORG_MAX_BYTES + 1)
_ORG_SENTENCE = "org name is 2049 bytes, longer than the 2048 bytes an org name may have"
# Upper case and an underscore, which the rule for new names does not take
# (`naming.fits_rule`): the first is at the bound a call may send, the second one past it.
_OTHER = "Team_X" + "N" * (NAMESPACE_MAX_LEN - 6)
_BOTH = _OTHER + "N"
# The registry read of the rule for new names (`namespace_autoregister._registered`).
_REGISTRY_READ = "FROM loom.namespaces\n"


def _token(org: str, *roles: Role, subject: str = "alice") -> AuthInfo:
    return AuthInfo(
        subject=subject, org=org, namespaces=("*",), roles=roles, is_service_account=True
    )


# A token whose namespaces claim is `*`, a token of every org, a platform admin, and a
# deployment with auth off.
_CALLERS: dict[str, AuthInfo | None] = {
    "star": _token(ORG, Role.WRITER),
    "every-org": _token("*", Role.WRITER),
    "platform": _token("*", Role.PLATFORM_ADMIN, subject="root"),
    "off": None,
}
_NAMESPACE_CALLERS = pytest.mark.parametrize("caller", ["star", "platform", "off"])
_ORG_CALLERS = pytest.mark.parametrize("caller", ["every-org", "platform", "off"])


class _Named(BaseModel):
    org: str = ""
    namespace: str = ""
    agent: str = "-"


class _Out(BaseModel):
    ran: bool = True


@dataclasses.dataclass
class _Env:
    wired: Transports
    rows: list[Any]
    ran: list[Any]
    ops: dict[str, Operation]
    ch: RecordingCH
    limiter: ratelimit.Limiter
    monkeypatch: pytest.MonkeyPatch
    caller: AuthInfo | None = None

    def carry(self, caller: str) -> None:
        """Every later call is made by `caller`; `off` sends no token to a deployment
        that asks for none."""
        token = self.caller = _CALLERS[caller]
        self.wired.auth = token  # type: ignore[assignment]
        self.monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(return_value=token))
        self.monkeypatch.setattr(mcp_mod, "_verify_bearer", AsyncMock(return_value=token))
        required = token is not None
        self.monkeypatch.setattr(settings, "auth_required", required)
        self.monkeypatch.setattr(type(settings), "auth_actually_required", lambda _s: required)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer alice"} if self.caller is not None else {}

    def post(self, op: str, body: dict[str, Any]) -> httpx.Response:
        headers = {**self._headers(), "Content-Type": "application/json"}
        return self.wired.http.post(
            f"/v1/{self.ops[op].name}", content=json.dumps(body).encode(), headers=headers
        )

    def tool(self, op: str, arguments: dict[str, Any], *, loom_op: bool = False) -> dict[str, Any]:
        """The tool call through `/mcp`: the JSON-RPC `result`."""
        answer = self.wired.frames(self.ops[op], arguments, batch=False, loom_op=loom_op)
        return answer.json()["result"]  # type: ignore[no-any-return]

    def named_tool(
        self, name: str, arguments: dict[str, Any], *, toolset: str = ""
    ) -> dict[str, Any]:
        """A `tools/call` of the tool `name` through `/mcp`, on a connection of `toolset`
        when one is given: the JSON-RPC `result`."""
        call = {"name": name, "arguments": arguments}
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
        url = f"http://test/mcp?toolset={toolset}" if toolset else "http://test/mcp"

        async def _post() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.wired.app)
            async with httpx.AsyncClient(transport=transport) as client:
                return await client.post(url, json=request)

        return asyncio.run(_post()).json()["result"]  # type: ignore[no-any-return]

    def kept(self) -> str:
        """Every key the limiter holds, in a bucket map or an override map, and every
        statement the client was sent, as text."""
        tables = (
            self.limiter._ns_buckets,
            self.limiter._slot_buckets,
            self.limiter._org_buckets,
            self.limiter._actor_buckets,
            self.limiter._subject_buckets,
            self.limiter._group_buckets,
            self.limiter._group_seen,
            self.limiter._ns_overrides,
            self.limiter._org_overrides,
            self.limiter._actor_overrides,
        )
        keys = [key for table in tables for key in table]
        sent = [(call.sql, call.params, call.table, call.rows) for call in self.ch.calls]
        return repr((keys, sent))


_REAL_OPS = ("memory.copy_to", "memory.cross_promote", "procedure.fork", "namespace.restore")


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> _Env:
    """A viewer's read, a writer's write and four ops that name a second org or namespace,
    each with a stand-in handler, behind both transports with the role gate and a limiter
    as in service, a client that records every statement and each ledger row kept. No
    repository is configured, nobody holds a grant and nothing is restricted."""
    import server.code.domain.index.repos as repos
    from server.identity.app import namespace_classification

    rows: list[Any] = []
    ran: list[Any] = []

    async def _run(inp: Any) -> _Out:
        ran.append(inp)
        return _Out()

    async def _no_grant(_org: str, _ns: str, _subject: str) -> None:
        return None

    async def _not_restricted(_org: str, _ns: str) -> bool:
        return False

    ops = {
        "read": probe("test.sent_read", _Named, _Out, _run, writes=False),
        "write": dataclasses.replace(
            probe("test.sent_write", _Named, _Out, _run), required_role=Role.WRITER
        ),
    }
    for name in _REAL_OPS:
        ops[name] = dataclasses.replace(
            registry.OPERATIONS_BY_NAME[name], handler=_run, output_model=_Out
        )
    wired = wire(monkeypatch, list(ops.values()), rows)
    register_exception_handler(wired.app)
    for op in ops.values():
        monkeypatch.setitem(registry.OPERATIONS_BY_NAME, op.name, op)
    limiter = ratelimit.Limiter()
    monkeypatch.setattr(ratelimit, "_limiter", limiter)
    monkeypatch.setattr(member_writes, "authorize_op", _AUTHORIZE_OP)
    monkeypatch.setattr(gates, "rate_limit", _RATE_LIMIT)
    monkeypatch.setattr(gates, "charge_call", _CHARGE_CALL)
    monkeypatch.setattr(repos, "config_entry", lambda _org, _ns: None)
    monkeypatch.setattr(authz, "_lookup_grant", _no_grant)
    monkeypatch.setattr(authz, "may_be_restricted", _not_restricted)
    monkeypatch.setitem(namespace_classification._closed, ORG, frozenset())
    traffic_class_registry.forget_all()
    ch = RecordingCH(strict=False).install(monkeypatch)
    return _Env(wired, rows, ran, ops, ch, limiter, monkeypatch)


def _holds_no_run_of(text: str, name: str) -> bool:
    """Whether `text` holds no 16 characters in a row of `name`."""
    return name[:16] not in text


def _row_org(caller: str, transport: str) -> str:
    """The org of the refusal's ledger row: the token's own for a token of one org, none
    for a token of every org, and with auth off the single-user install's own org over
    HTTP and none over MCP."""
    if caller == "star":
        return ORG
    if caller == "off" and transport == "http":
        return settings.self_signup_org
    return "-"


def _class_entries(name: str) -> list[tuple[str, str]]:
    """The traffic class entries, keyed (org, namespace), that hold a run of `name` in
    either place."""
    return traffic_class_registry._cache._cache.keys_where(
        lambda key: not all(_holds_no_run_of(part, name) for part in key)
    )


def _nothing_kept(env: _Env, caplog: pytest.LogCaptureFixture, name: str, org: str) -> None:
    """The handler did not run, and one row, no limiter key, no traffic class entry, no
    statement and no log record hold a run of `name`."""
    assert env.ran == []
    (row,) = env.rows
    assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
    assert (row.org, row.namespace, row.agent) == (org, "-", "-")
    # Written as the name is, not as its ASCII escapes: a name outside ASCII is seen.
    assert _holds_no_run_of(json.dumps(row.args, ensure_ascii=False), name)
    assert _holds_no_run_of(env.kept(), name)
    assert env.ch.calls == []
    assert _class_entries(name) == []
    for record in caplog.records:
        assert _holds_no_run_of(record.getMessage(), name), record.name


def _charged_before_refused(env: _Env, caller: str) -> None:
    """The refusal came after the early rate charge: a token's call drew its credential's
    bucket, the one map the charge keys by no name the body sends."""
    assert len(env.limiter._subject_buckets) == (0 if caller == "off" else 1)


# ------------------------------------------------------------------ the two transports


@_NAMESPACE_CALLERS
@pytest.mark.parametrize("op", ["read", "write"])
@pytest.mark.parametrize("name", [_PAST, _LONG], ids=["129", "100000"])
def test_a_namespace_past_the_bound_is_refused_before_any_gate_over_http(
    env: _Env, caplog: pytest.LogCaptureFixture, caller: str, op: str, name: str
) -> None:
    """Fails when `POST /v1/{op}` admits a namespace of more than 128 characters, for a
    `*` claim, a platform admin or with auth off, or keeps a run of it anywhere."""
    env.carry(caller)
    with caplog.at_level(logging.DEBUG):
        refused = env.post(op, {"org": ORG, "namespace": name})
    assert refused.status_code == 422
    detail = refused.json()["detail"]
    assert (detail["code"], detail["field"]) == ("VALIDATION_FAILED", "namespace")
    told = f"`namespace`: namespace name is {len(name)} characters; the maximum is 128"
    assert detail["message"] == told
    assert len(refused.content) < 300 and _holds_no_run_of(refused.text, name)
    _nothing_kept(env, caplog, name, _row_org(caller, "http"))
    _charged_before_refused(env, caller)


@_NAMESPACE_CALLERS
@pytest.mark.parametrize("loom_op", [False, True], ids=["tool", "loom_op"])
@pytest.mark.parametrize("name", [_PAST, _LONG], ids=["129", "100000"])
def test_a_namespace_past_the_bound_is_refused_before_the_screen_over_mcp(
    env: _Env, caplog: pytest.LogCaptureFixture, caller: str, loom_op: bool, name: str
) -> None:
    """Fails when a `tools/call`, of an op's own tool or through `loom_op`, admits a
    namespace of more than 128 characters or answers it another way than HTTP does."""
    env.carry(caller)
    with caplog.at_level(logging.DEBUG):
        result = env.tool("write", {"org": ORG, "namespace": name}, loom_op=loom_op)
    body = result["structuredContent"]
    assert result["isError"] is True
    assert (body["code"], body["field"]) == ("VALIDATION_FAILED", "namespace")
    told = f"`namespace`: namespace name is {len(name)} characters; the maximum is 128"
    assert body["message"] == told and told in result["content"][0]["text"]
    assert len(json.dumps(result)) < 600 and _holds_no_run_of(json.dumps(result), name)
    _nothing_kept(env, caplog, name, _row_org(caller, "mcp"))
    _charged_before_refused(env, caller)


@_NAMESPACE_CALLERS
def test_loom_search_refuses_a_namespace_past_the_bound(env: _Env, caller: str) -> None:
    """Fails when `loom_search`, which reads no `namespace` it is sent, serves a call that
    names one of more than 128 characters."""
    env.carry(caller)
    result = env.named_tool("loom_search", {"query": "q", "namespace": _PAST})
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "VALIDATION_FAILED"
    assert result["structuredContent"]["field"] == "namespace"
    assert env.ch.calls == []


@_NAMESPACE_CALLERS
@pytest.mark.parametrize(
    ("field", "value", "told"),
    [
        ("namespace", _PAST, "namespace name is 129 characters; the maximum is 128"),
        ("org", _ORG_PAST, _ORG_SENTENCE),
    ],
    ids=["namespace", "org"],
)
def test_a_loom_op_call_on_the_assistant_toolset_is_measured_by_its_own_keys(
    env: _Env, caller: str, field: str, value: str, told: str
) -> None:
    """Fails when a `loom_op` call on an assistant connection, where the screen reads the
    `org` and `namespace` keys of the call itself, answers one past its bound another way
    than every other call does, or with a run of the name."""
    env.carry(caller)
    call = {"op": "test.sent_read", "arguments": {"org": ORG, "namespace": "n"}, field: value}
    result = env.named_tool("loom_op", call, toolset="assistant")
    body = result["structuredContent"]
    assert result["isError"] is True
    assert (body["code"], body["field"]) == ("VALIDATION_FAILED", field)
    assert body["message"] == f"`{field}`: {told}"
    assert len(json.dumps(result)) < 600 and _holds_no_run_of(json.dumps(result), value)
    assert env.ran == [] and env.ch.calls == [] and _holds_no_run_of(env.kept(), value)


@_ORG_CALLERS
@pytest.mark.parametrize(
    ("org", "size"),
    [(_ORG_PAST, 2_049), ("\U0001f600" * 513, 2_052)],
    ids=["2049-bytes", "513-four-byte-characters"],
)
@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_an_org_past_the_bound_is_refused_on_both_transports(
    env: _Env, caplog: pytest.LogCaptureFixture, caller: str, transport: str, org: str, size: int
) -> None:
    """Fails when a token of every org, a platform admin or a caller with auth off is
    admitted with an `org` of more than 2,048 UTF-8 bytes, or the org is measured in
    characters."""
    env.carry(caller)
    told = f"`org`: org name is {size} bytes, longer than the 2048 bytes an org name may have"
    with caplog.at_level(logging.DEBUG):
        if transport == "http":
            refused = env.post("read", {"org": org, "namespace": "n"})
            assert refused.status_code == 422 and len(refused.content) < 300
            body = refused.json()["detail"]
        else:
            result = env.tool("read", {"org": org, "namespace": "n"})
            assert result["isError"] is True
            body = result["structuredContent"]
    assert (body["code"], body["field"], body["message"]) == ("VALIDATION_FAILED", "org", told)
    _nothing_kept(env, caplog, org, _row_org(caller, transport))
    _charged_before_refused(env, caller)


@_ORG_CALLERS
@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_an_org_at_the_bound_is_admitted(env: _Env, caller: str, transport: str) -> None:
    """Fails when an org of exactly 2,048 bytes is refused for its length on either
    transport, for a token of every org, a platform admin or with auth off."""
    env.carry(caller)
    org = "g" * ORG_MAX_BYTES
    body = {"org": org, "namespace": "n"}
    if transport == "http":
        assert env.post("read", body).status_code == 200
    else:
        assert env.tool("read", body).get("isError") is not True
    assert [inp.org for inp in env.ran] == [org]
    # A served call keys its buckets by the org, and the helper sees a name that is kept.
    assert not _holds_no_run_of(env.kept(), org)


@pytest.mark.parametrize("op", ["memory.copy_to", "memory.cross_promote", "procedure.fork"])
@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_second_org_past_the_bound_is_refused_by_its_field(
    env: _Env, op: str, transport: str
) -> None:
    """Fails when `from_org`, which names an org on three ops, is admitted past 2,048
    bytes or left for the handler to judge, or when one that holds a lone surrogate ends
    the call with a 500."""
    env.carry("star")
    body = {"org": ORG, "namespace": "n", "from_namespace": "m", "from_org": _ORG_PAST}
    if transport == "http":
        refused = env.post(op, body)
        assert refused.status_code == 422
        told = refused.json()["detail"]
        unencodable = env.post(op, {**body, "from_org": "g" * 599 + "\ud800"})
        assert unencodable.status_code == 422
    else:
        told = env.tool(op, body)["structuredContent"]
    assert (told["code"], told["field"]) == ("VALIDATION_FAILED", "from_org")
    assert told["message"] == f"`from_org`: {_ORG_SENTENCE}"
    assert env.ran == []


@pytest.mark.parametrize(
    "name",
    ["Team_A.b/c:d e\x00" * 8 + "abcdefgh", "\U0001f600" * NAMESPACE_MAX_LEN, "acme/app@main"],
    ids=["mixed-characters", "four-byte-characters", "repository-at-branch"],
)
@pytest.mark.parametrize("transport", ["http", "mcp"])
@pytest.mark.parametrize("caller", ["platform", "off"])
def test_the_bound_refuses_no_name_within_it_whatever_its_characters(
    env: _Env, caller: str, transport: str, name: str
) -> None:
    """Fails when the bound judges anything but the length: a read that names 128
    characters with upper case, `_`, `.`, a slash, a colon, a space and a NUL, 128
    four-byte characters, or a repository at a branch is served to a platform admin and
    with auth off. A read starts no namespace, so the rule for new names
    (`namespace_autoregister.refuse_new_name`) is not asked of it."""
    assert len(name) <= NAMESPACE_MAX_LEN and not sent_name_refusal("namespace", name)
    env.carry(caller)
    body = {"org": ORG, "namespace": name}
    if transport == "http":
        assert env.post("read", body).status_code == 200
    else:
        assert env.tool("read", body).get("isError") is not True
    assert [inp.namespace for inp in env.ran] == [name]


@pytest.mark.parametrize(
    ("op", "field"),
    [
        ("memory.copy_to", "from_namespace"),
        ("memory.copy_to", "to_namespace"),
        ("namespace.restore", "target_namespace"),
    ],
)
@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_each_field_that_holds_one_namespace_is_bounded(
    env: _Env, op: str, field: str, transport: str
) -> None:
    """Fails when a field that names one namespace beside `namespace` is admitted past 128
    characters, or the refusal names another field."""
    env.carry("star")
    body = {"org": ORG, "namespace": "n", field: _PAST}
    if transport == "http":
        refused = env.post(op, body)
        assert refused.status_code == 422
        told = refused.json()["detail"]
    else:
        told = env.tool(op, body)["structuredContent"]
    assert (told["code"], told["field"]) == ("VALIDATION_FAILED", field)
    assert told["message"] == f"`{field}`: namespace name is 129 characters; the maximum is 128"
    assert env.ran == [] and env.ch.calls == []


# ------------------------------------------------------------------ the claims check


def _raises_if_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tenancy, a grant and the restricted set each fail the case when they are read."""

    async def _asked(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("read by a name past the bound")

    monkeypatch.setattr(tenancy, "acted_for_and_held", _asked)
    monkeypatch.setattr(authz, "_lookup_grant", _asked)
    monkeypatch.setattr(authz, "may_be_restricted", _asked)
    monkeypatch.setattr(authz, "_check_restricted", _asked)


@pytest.mark.parametrize("caller", sorted(_CALLERS))
def test_the_claims_check_refuses_a_name_past_the_bound(
    monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    """Fails when `check_authorized` admits a namespace of more than 128 characters or an
    org of more than 2,048 bytes for any caller, reads tenancy, a grant or the restricted
    set by it, or raises anything but `PermissionError` for an org that holds a lone
    surrogate; a read by id of a row stored under such a name answers as for a missing
    row."""
    _raises_if_asked(monkeypatch)
    auth = _CALLERS[caller]
    for org, namespace, told in (
        (ORG, _PAST, "namespace name is 129 characters; the maximum is 128"),
        (_ORG_PAST, "n", _ORG_SENTENCE),
        ("\ud800" * 683, "n", _ORG_SENTENCE),
    ):
        with pytest.raises(PermissionError) as refused:
            asyncio.run(authz.check_authorized(auth, Role.VIEWER, org=org, namespace=namespace))
        assert str(refused.value) == told

        async def _reach(org: str = org, namespace: str = namespace) -> bool | None:
            set_current_auth(auth)
            return await authz.row_reach(org, namespace)

        assert asyncio.run(_reach()) is False


def _raw_routes(env: _Env) -> TestClient:
    env.wired.app.include_router(upload_router)
    env.wired.app.include_router(download_router)
    return env.wired.http


@pytest.mark.parametrize("caller", ["star", "off"])
def test_an_upload_naming_a_namespace_past_the_bound_draws_no_bucket(
    env: _Env, caller: str
) -> None:
    """Fails when the upload or the download route, which authorize the pair themselves,
    admit a namespace of more than 128 characters or draw a bucket keyed by it."""
    env.carry(caller)
    client = _raw_routes(env)
    query = {"org": ORG, "namespace": _PAST}
    upload = client.post(
        "/v1/knowledge.upload",
        params={**query, "filename": "a.txt"},
        content=b"text",
        headers=env._headers(),
    )
    download = client.get(
        "/v1/knowledge.download", params={**query, "source_uri": "s"}, headers=env._headers()
    )
    for refused in (upload, download):
        assert refused.status_code == 403, refused.text
        detail = refused.json()["detail"]
        assert detail["code"] == "AUTH_INSUFFICIENT"
        assert detail["message"] == "namespace name is 129 characters; the maximum is 128"
    assert _holds_no_run_of(env.kept(), _PAST) and env.ch.calls == []


@pytest.mark.parametrize("route", ["upload", "download"])
def test_an_upload_naming_an_org_past_the_bound_reads_nothing_by_it(env: _Env, route: str) -> None:
    """Fails when the provisioning check, which a token of every org reaches before the
    claims check on the upload and download routes, sends a statement with an org of
    more than 2,048 bytes or keeps a decision keyed by it."""
    env.carry("every-org")
    env.monkeypatch.setattr(scim_people, "requires_provisioning", lambda: True)
    client = _raw_routes(env)
    query = {"org": _ORG_PAST, "namespace": "n"}
    if route == "upload":
        refused = client.post(
            "/v1/knowledge.upload",
            params={**query, "filename": "a.txt"},
            content=b"text",
            headers=env._headers(),
        )
    else:
        refused = client.get(
            "/v1/knowledge.download", params={**query, "source_uri": "s"}, headers=env._headers()
        )
    assert refused.status_code == 403, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["message"]) == ("AUTH_INSUFFICIENT", _ORG_SENTENCE)
    assert env.ch.calls == []
    assert authz._ENDED.keys_where(lambda key: _ORG_PAST in key) == []
    assert _holds_no_run_of(env.kept(), _ORG_PAST)


# ------------------------------------------------------------------ routes with their own admission


@pytest.mark.parametrize("caller", ["star", "off", "every-org"])
@pytest.mark.parametrize("name", [_PAST, "n" * 2_000], ids=["129", "2000"])
def test_an_ask_naming_a_namespace_past_the_bound_is_filed_under_no_namespace(
    env: _Env, caplog: pytest.LogCaptureFixture, caller: str, name: str
) -> None:
    """Fails when `POST /v1/assistant/chat/completions`, which takes its namespace from the
    `X-Loom-Namespace` header, authorizes an ask in one of more than 128 characters, files
    the refusal's row under it, repeats it in the refusal, or keeps it in a limiter map,
    the traffic class cache, a statement or a log line. The refusal reads as a namespace
    the caller cannot read (`no_read`), with the outcome and next step every refusal of
    the route carries. A token of every org is refused before the bound is asked, and its
    row is filed under no namespace as well."""
    from server.assistant.app import routes as assistant_routes
    from server.assistant.domain import outcomes as assistant_outcomes

    env.carry(caller)
    env.monkeypatch.setattr(settings, "assistant_enabled", True)
    env.wired.app.include_router(assistant_routes.router)
    with caplog.at_level(logging.DEBUG):
        refused = env.wired.http.post(
            "/v1/assistant/chat/completions",
            headers={**env._headers(), "X-Loom-Namespace": name},
            json={"messages": [{"role": "user", "content": "q"}]},
        )
    assert refused.status_code == 403, refused.text[:300]
    detail = refused.json()["detail"]
    told, reason = f"namespace name is {len(name)} characters; the maximum is 128", "no_read"
    if caller == "every-org":
        told = "an org-wide token cannot ask the assistant: an answer reads one org"
        reason = "org_wide"
    assert (detail["code"], detail["message"]) == ("AUTH_INSUFFICIENT", told)
    assert (detail["reason"], detail["outcome"]) == (reason, "misconfigured")
    assert detail["next_step"] == assistant_outcomes.ROWS["misconfigured"].next_step
    assert _holds_no_run_of(refused.text, name)
    org = _row_org(caller, "http")
    (row,) = env.rows
    assert (row.operation, row.success, row.error_code) == (
        "assistant.ask",
        False,
        "AUTH_INSUFFICIENT",
    )
    assert (row.org, row.namespace, row.agent) == (org, "-", "-")
    assert _holds_no_run_of(env.kept(), name) and env.ch.calls == []
    assert traffic_class_registry.cached_class(org, name) is None
    for record in caplog.records:
        assert _holds_no_run_of(record.getMessage(), name), record.name


def test_a_saved_default_past_the_bound_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `POST /v1/me/set-default-namespace` stores a name of more than 128
    characters, or refuses for its length one of 128 that a registry row holds."""
    ch = RecordingCH(strict=False).install(monkeypatch)
    monkeypatch.setattr(me_callers, "caller_identity", AsyncMock(return_value=("alice", ORG)))
    monkeypatch.setattr(bearer_mod, "verify_bearer_header", AsyncMock(return_value=None))
    app = FastAPI()
    app.include_router(me_routes.me_router)
    client = TestClient(app)
    refused = client.post("/v1/me/set-default-namespace", json={"namespace": f" {_PAST} "})
    assert refused.status_code == 422
    assert refused.json()["detail"] == {
        "code": "VALIDATION_FAILED",
        "message": "`namespace`: namespace name is 129 characters; the maximum is 128",
        "field": "namespace",
    }
    assert ch.calls == []
    kept = "N" * NAMESPACE_MAX_LEN
    ch.on(_REGISTRY_READ, [{"present": 1}])  # a name in use: the rule for new names takes it
    assert client.post("/v1/me/set-default-namespace", json={"namespace": kept}).status_code == 200
    assert [row["default_namespace"] for row in ch.inserted("loom.user_state")] == [kept]


@pytest.mark.parametrize(
    ("field", "value", "told"),
    [
        ("namespace", _PAST, "namespace name is 129 characters; the maximum is 128"),
        ("org", _ORG_PAST, _ORG_SENTENCE),
    ],
)
@pytest.mark.parametrize("route", ["audit.summary", "events.tail"])
def test_an_admin_read_refuses_a_name_past_the_bound(
    monkeypatch: pytest.MonkeyPatch, route: str, field: str, value: str, told: str
) -> None:
    """Fails when an admin read under `/v1/admin/`, which runs outside the op gate, sends
    a statement that holds a namespace filter or an org past its bound."""
    ch = RecordingCH(strict=False).install(monkeypatch)
    app = FastAPI()
    register_exception_handler(app)
    app.include_router(admin_routes.admin_router)
    app.dependency_overrides[admin_routes.require_admin] = lambda: None
    refused = TestClient(app).post(f"/v1/admin/{route}", json={field: value})
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["field"]) == ("VALIDATION_FAILED", field)
    assert detail["message"] == f"`{field}`: {told}"
    assert ch.calls == []


@pytest.fixture
def admin(env: _Env) -> TestClient:
    """The admin routes beside the transports on a deployment with auth off, the caller
    every admin route admits, with an override table that answers a version."""
    from server.core import runtime_overrides
    from server.identity.app import admin_account_routes

    env.carry("off")
    env.monkeypatch.setattr(runtime_overrides, "_own", {})
    env.monkeypatch.setattr(runtime_overrides, "_last_version", 0)
    env.ch.on("toUnixTimestamp64Nano", [{"v": 1}])
    for router in (
        admin_routes.admin_router,
        admin_routes.org_admin_router,
        admin_account_routes.router,
    ):
        env.wired.app.include_router(router)
    return env.wired.http


def _names_the_namespace_bound(refused: httpx.Response) -> None:
    """The 422 of a namespace of 129 characters: the field and two sizes, no run of it."""
    assert refused.status_code == 422, refused.text[:300]
    detail = refused.json()["detail"]
    assert (detail["code"], detail["field"]) == ("VALIDATION_FAILED", "namespace")
    assert detail["message"] == "`namespace`: namespace name is 129 characters; the maximum is 128"
    assert _holds_no_run_of(refused.text, _PAST)


def test_a_rate_limit_is_installed_only_for_a_namespace_within_the_bound(
    env: _Env, admin: TestClient
) -> None:
    """Fails when `/v1/admin/ratelimit.set` stores or installs an override for a namespace
    of more than 128 characters, or does not remove an override held under one."""
    from server.core import runtime_overrides

    limit = {"op_class": "write", "capacity": 5, "rate": 1}
    refused = admin.post("/v1/admin/ratelimit.set", json={"namespace": _PAST, **limit})
    _names_the_namespace_bound(refused)
    assert env.ch.calls == [] and runtime_overrides._own == {}
    assert env.limiter._ns_overrides == {} and _holds_no_run_of(env.kept(), _PAST)
    cleared = admin.post(
        "/v1/admin/ratelimit.set", json={"namespace": _PAST, "op_class": "write", "clear": True}
    )
    assert cleared.status_code == 200 and cleared.json()["cleared"] is True
    stored = env.ch.inserted(runtime_overrides.TABLE)
    assert [(row["key"], row["deleted"]) for row in stored] == [(json.dumps([_PAST, "write"]), 1)]
    within = "N" * NAMESPACE_MAX_LEN
    installed = admin.post("/v1/admin/ratelimit.set", json={"namespace": within, **limit})
    assert installed.status_code == 200 and installed.json()["key"] == within
    assert list(env.limiter._ns_overrides) == [(within, "write")]


@pytest.mark.parametrize(("size", "cleared"), [(16_000, True), (20_000, False)])
def test_a_recorded_clear_removes_an_override_whose_record_fits_a_record_body(
    env: _Env, admin: TestClient, size: int, cleared: bool
) -> None:
    """Fails when, with a governance journal store, `/v1/admin/ratelimit.set` does not
    clear an override above the default held under an ASCII name of 16,000 characters,
    whose record fits a record body, or answers the clear of one held under 20,000
    characters, whose record does not, another way than a 500 that leaves the override."""
    from server.core import runtime_overrides
    from server.core.ratelimit import DEFAULT_LIMITS, Limit
    from server.core.store import governance_outbox

    name = "n" * size
    default = DEFAULT_LIMITS.get("write", DEFAULT_LIMITS["default"])
    above = Limit(capacity=default.capacity * 2, rate=default.rate * 2)
    held = {
        "kind": runtime_overrides.RATELIMIT_NAMESPACE,
        "key": json.dumps([name, "write"]),
        "value": json.dumps({"capacity": above.capacity, "rate": above.rate}),
        "deleted": 0,
        "version": 1,
    }
    records: list[dict[str, Any]] = []

    async def _insert(rows: list[dict[str, Any]], **_: Any) -> None:
        records.extend(rows)

    env.monkeypatch.setattr(settings, "governance_journal_store", "bucket")
    env.monkeypatch.setattr(governance_journal, "_held", _HELD)
    env.monkeypatch.setattr(governance_outbox, "insert_ch", _insert)
    env.ch.on(f"FROM {runtime_overrides.TABLE} FINAL", [held])
    env.limiter.set_namespace_limit(name, "write", above)
    answered = TestClient(env.wired.app, raise_server_exceptions=False).post(
        "/v1/admin/ratelimit.set", json={"namespace": name, "op_class": "write", "clear": True}
    )
    stored = env.ch.inserted(runtime_overrides.TABLE)
    if cleared:
        assert answered.status_code == 200 and answered.json()["cleared"] is True
        (record,) = records
        assert (
            record["effect"] == "restrictive"
            and name in json.loads(record["body"])["rows"][0]["key"]["key"]
        )
        assert len(record["body"].encode()) <= governance_journal.BODY_MAX_BYTES
        assert [(row["key"], row["deleted"]) for row in stored] == [(held["key"], 1)]
        assert env.limiter._ns_overrides == {}
    else:
        assert answered.status_code == 500
        assert records == [] and stored == []
        assert env.limiter._ns_overrides == {(name, "write"): above}


def test_an_adoption_reads_no_namespace_past_the_bound(env: _Env, admin: TestClient) -> None:
    """Fails when `/v1/admin/namespace.adopt` reads the registry by a namespace of more
    than 128 characters, or refuses one of 128 for its length."""
    adopt = {"org": ORG, "new_admin": "bob"}
    refused = admin.post("/v1/admin/namespace.adopt", json={**adopt, "namespace": _PAST})
    _names_the_namespace_bound(refused)
    assert env.ch.calls == [] and _holds_no_run_of(env.kept(), _PAST)
    within = "N" * NAMESPACE_MAX_LEN
    unknown = admin.post("/v1/admin/namespace.adopt", json={**adopt, "namespace": within})
    assert unknown.status_code == 404, unknown.text[:300]
    assert unknown.json()["detail"]["code"] == "NAMESPACE_NOT_FOUND"
    assert within in env.kept()


def test_an_sso_link_reads_no_namespace_past_the_bound(env: _Env, admin: TestClient) -> None:
    """Fails when `/v1/admin/sso.link` looks an account up by a namespace of more than 128
    characters or repeats the name, or refuses one of 128 for its length."""
    from server.identity.app import account_admin

    no_account = ValueError("no such account")
    link = AsyncMock(side_effect=no_account)
    env.monkeypatch.setattr(account_admin, "link_account", link)
    account = {"email": "a@example.com", "org": ORG}
    refused = admin.post("/v1/admin/sso.link", json={**account, "namespace": _PAST})
    _names_the_namespace_bound(refused)
    assert link.await_count == 0 and env.ch.calls == []
    within = "N" * NAMESPACE_MAX_LEN
    unknown = admin.post("/v1/admin/sso.link", json={**account, "namespace": within})
    assert unknown.status_code == 422
    assert unknown.json()["detail"]["message"] == "no such account"
    assert link.await_args is not None and link.await_args.args[2] == within


@pytest.mark.parametrize("org", [f" {_ORG_PAST}", f"{_ORG_PAST}*"], ids=["padded", "star"])
def test_a_revocation_naming_no_one_org_does_not_repeat_an_org_past_the_bound(
    env: _Env, admin: TestClient, org: str
) -> None:
    """Fails when `/v1/admin/revoke_subject`, which refuses an org that is padded or holds
    a `*` before it measures it, repeats one of more than 2,048 bytes in that refusal, or
    stops naming one within the bound."""
    refused = admin.post("/v1/admin/revoke_subject", json={"org": org, "subject": "bob"})
    assert refused.status_code == 422, refused.text[:300]
    detail = refused.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED"
    assert detail["message"] == "org must name one org, got (name not shown)"
    assert _holds_no_run_of(refused.text, _ORG_PAST) and env.ch.calls == []
    named = admin.post("/v1/admin/revoke_subject", json={"org": " acme", "subject": "bob"})
    assert named.json()["detail"]["message"] == "org must name one org, got ' acme'"


@pytest.mark.parametrize("caller", sorted(_CALLERS))
def test_a_task_watch_naming_an_org_past_the_bound_holds_nothing_by_it(
    env: _Env, caller: str
) -> None:
    """Fails when `GET /v1/task/watch`, which admits its org itself, serves an org of more
    than 2,048 bytes for any caller, holds a slot or a bucket by it, sends a statement
    that holds it, or repeats it in the refusal."""
    env.carry(caller)
    held: list[Any] = []
    env.monkeypatch.setattr(tenant_slots, "hold_until_answered", held.append)
    env.wired.app.include_router(watch_routes.watch_router)
    watch = {"org": _ORG_PAST, "posted_by_me": 1, "max_seconds": 1, "heartbeat_seconds": 1}
    refused = env.wired.http.get("/v1/task/watch", params=watch, headers=env._headers())
    assert refused.status_code == 422, refused.text[:300]
    detail = refused.json()["detail"]
    assert (detail["code"], detail["field"]) == ("VALIDATION_FAILED", "org")
    assert detail["message"] == f"`org`: {_ORG_SENTENCE}"
    assert _ORG_PAST not in held
    assert env.ch.calls == [] and _holds_no_run_of(env.kept(), _ORG_PAST)


_SOURCE = "00000000-0000-0000-0000-000000000001"


@pytest.mark.parametrize(
    ("org", "namespace"), [(_ORG_PAST, "n"), (ORG, _PAST)], ids=["org", "namespace"]
)
def test_a_source_push_naming_a_name_past_the_bound_is_refused_unread(
    monkeypatch: pytest.MonkeyPatch, org: str, namespace: str
) -> None:
    """Fails when the push hook, which no token reaches, reads the cell, the registry or a
    source by an org of more than 2,048 bytes or a namespace of more than 128 characters,
    or refuses a push whose names are within the bounds."""
    read = AsyncMock(return_value=True)
    for owner, name in ((tenancy, "is_held"), (tenancy, "check_registry")):
        monkeypatch.setattr(owner, name, read)
    monkeypatch.setattr(source_push_routes, "receive", read)
    app = FastAPI()
    source_push_routes.attach(app)
    client = TestClient(app)
    refused = client.post(
        f"/hooks/knowledge/{namespace}/{_SOURCE}/{_SOURCE}", params={"org": org}, content=b"{}"
    )
    assert (refused.status_code, refused.content) == (403, b"")
    assert read.await_count == 0
    taken = client.post(
        f"/hooks/knowledge/{'N' * NAMESPACE_MAX_LEN}/{_SOURCE}/{_SOURCE}",
        params={"org": "g" * ORG_MAX_BYTES},
        content=b"{}",
    )
    assert taken.status_code == 200 and read.await_count == 3


@pytest.mark.parametrize("path", ["/org/claim", "/org/claim/redeem"])
def test_an_owner_claim_naming_an_org_past_the_bound_looks_no_org_up(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Fails when an owner claim, which no token reaches, looks up an org of more than
    2,048 bytes in the directory, or answers it another way than a claim no org has."""
    looked_up: list[str] = []

    class _Directory:
        async def claimable(self, org: str) -> None:
            looked_up.append(org)

    async def _blocked(_self: Any, _key: str) -> bool:
        return False

    async def _record(_self: Any, _key: str) -> None:
        return None

    monkeypatch.setattr(org_claims, "org_directory", lambda: _Directory())
    monkeypatch.setattr(org_admins, "local", lambda: True)
    monkeypatch.setattr(attempts.Attempts, "blocked", _blocked)
    monkeypatch.setattr(attempts.Attempts, "record", _record)
    app = FastAPI()
    org_claims.attach(app)
    client = TestClient(app)
    claim = {"claim": "0" * 64}
    refused = client.post(path, data={"org": _ORG_PAST, **claim})
    assert refused.status_code == 404 and _holds_no_run_of(refused.text, _ORG_PAST)
    assert looked_up == []
    assert client.post(path, data={"org": "acme", **claim}).status_code == 404
    assert looked_up == ["acme"]


# ------------------------------------------------------------------ the bound beside the rule for new names


@pytest.fixture
def judged(env: _Env) -> Iterator[_Env]:
    """`env` with what an admitted call leaves put back (`gates.admitted`), so a token's
    first write registers its namespace and the rule for new names
    (`namespace_autoregister.refuse_new_name`) is asked, in a process that has judged no
    name. A token whose namespaces claim is `*` makes the calls: with auth off nothing is
    registered and the rule judges nothing."""
    assert not fits_rule(_OTHER) and not sent_name_refusal("namespace", _OTHER)
    assert not fits_rule(_BOTH) and sent_name_refusal("namespace", _BOTH)
    env.monkeypatch.setattr(gates, "admitted", _ADMITTED)
    env.monkeypatch.setattr(me_callers, "caller_identity", AsyncMock(return_value=("alice", ORG)))
    env.wired.app.include_router(me_routes.me_router)
    namespace_autoregister.forget_all()
    env.carry("star")
    yield env
    namespace_autoregister.forget_all()


# Each path a call names a namespace by, and the field its refusal names (none on the
# upload route, whose claims check answers 403 with the sentence alone).
_PATHS: dict[str, tuple[str, str | None]] = {
    "http": ("VALIDATION_FAILED", "namespace"),
    "tool": ("VALIDATION_FAILED", "namespace"),
    "loom_op": ("VALIDATION_FAILED", "namespace"),
    "copy-target": ("VALIDATION_FAILED", "to_namespace"),
    "restore-target": ("VALIDATION_FAILED", "target_namespace"),
    "upload": ("AUTH_INSUFFICIENT", None),
    "saved-default": ("VALIDATION_FAILED", "namespace"),
}


def _refusal_over(env: _Env, path: str, name: str) -> dict[str, Any]:
    """What a call that names the namespace `name` on `path` is refused with (the detail of
    an HTTP refusal, the structured content of a tool error), `{}` for a call that is
    served."""
    named = {"org": ORG, "namespace": name}
    if path in ("tool", "loom_op"):
        result = env.tool("write", named, loom_op=path == "loom_op")
        return result["structuredContent"] if result.get("isError") is True else {}
    if path == "upload":
        answer = _raw_routes(env).post(
            "/v1/knowledge.upload",
            params={**named, "filename": "a.txt"},
            content=b"text",
            headers=env._headers(),
        )
    elif path == "saved-default":
        answer = env.wired.http.post("/v1/me/set-default-namespace", json={"namespace": name})
    elif path == "copy-target":
        answer = env.post("memory.copy_to", {"org": ORG, "namespace": "n", "to_namespace": name})
    elif path == "restore-target":
        body = {"org": ORG, "namespace": "n", "target_namespace": name}
        answer = env.post("namespace.restore", body)
    else:
        answer = env.post("write", named)
    return {} if answer.status_code == 200 else answer.json()["detail"]


@pytest.mark.parametrize("path", sorted(_PATHS))
def test_a_name_past_the_bound_and_of_another_alphabet_is_answered_by_the_bound_unread(
    judged: _Env, path: str
) -> None:
    """Fails when a path that names a namespace asks the rule for new names before the
    bound: a name of 129 characters with upper case and an underscore is answered with the
    bound's sentence, and with its field where the path's refusal names one, never with the
    form a new name takes. No statement is sent for it, the registry read and the in-use
    read of that rule included, nor is a verdict on it kept."""
    code, field = _PATHS[path]
    told = "namespace name is 129 characters; the maximum is 128"
    refused = _refusal_over(judged, path, _BOTH)
    assert (refused.get("code"), refused.get("field")) == (code, field)
    assert refused["message"] == (f"`{field}`: {told}" if field else told)
    assert judged.ran == [] and judged.ch.calls == []
    assert namespace_autoregister._known.get((ORG, _BOTH)) is None
    assert _holds_no_run_of(judged.kept(), _BOTH)


@pytest.mark.parametrize("path", ["http", "tool", "loom_op"])
def test_a_new_name_within_the_bound_follows_the_rule_for_new_names(
    judged: _Env, path: str
) -> None:
    """Fails when a token's first write into a namespace of 128 characters with upper case
    and an underscore, which no registry row holds and no rows are stored under, is
    answered by the bound or served: within the bound the rule for new names answers, with
    its own sentence and no field, once the registry is read."""
    refused = _refusal_over(judged, path, _OTHER)
    told = (refused.get("code"), refused.get("message"))
    assert told == ("VALIDATION_FAILED", NEW_NAME_REFUSED)
    assert "field" not in refused and judged.ran == []
    assert [call.sql for call in judged.ch.calls if _REGISTRY_READ in (call.sql or "")]


@pytest.mark.parametrize("path", ["http", "tool", "loom_op"])
def test_a_name_in_use_within_the_bound_is_served_whatever_its_characters(
    judged: _Env, path: str
) -> None:
    """Fails when a write into a namespace of 128 characters with upper case and an
    underscore that a registry row holds is refused, by the bound or by the rule for new
    names: the bound judges its length alone, and that rule takes a name in use."""
    judged.ch.on(_REGISTRY_READ, [{"present": 1}])
    assert _refusal_over(judged, path, _OTHER) == {}
    assert [inp.namespace for inp in judged.ran] == [_OTHER]


# ------------------------------------------------------------------ the erasure of such a namespace


def _past_scope(scope_type: str) -> str:
    """The scope of a namespace erasure of the namespace past the bound, or of a session
    erasure in it."""
    if scope_type == "session":
        return json.dumps({"namespace": _PAST, "session_id": "s-1"})
    return _PAST


def _saga_row(scope_type: str, scope_value: str) -> dict[str, Any]:
    """The ledger row of the completed erasure `e1` of `scope_value` in `ORG`, as
    `erasure.status` reads it."""
    return {
        "id": "e1",
        "org": ORG,
        "scope_type": scope_type,
        "scope_value": scope_value,
        "requester": "someone",
        "status": "completed",
        "current_step": 99,
        "requested_at": None,
        "completed_at": None,
        "failure_reason": "",
    }


_STATUS_READERS: dict[str, tuple[AuthInfo | None, bool]] = {
    "auth-off": (None, True),
    "org-admin": (_token(ORG, Role.ORG_ADMIN), True),
    "platform-admin": (_token("*", Role.PLATFORM_ADMIN), True),
    "star-writer": (_token(ORG, Role.WRITER), False),
    "admin-of-another-org": (_token("other", Role.ORG_ADMIN), False),
}


@pytest.mark.parametrize("reader", sorted(_STATUS_READERS))
@pytest.mark.parametrize("scope_type", ["namespace", "session"])
def test_the_status_of_an_erasure_of_a_namespace_past_the_bound_is_read_by_who_may_request_it(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, reader: str
) -> None:
    """Fails when the status of an erasure whose namespace no call may name is hidden from
    a caller who may request that erasure (anyone with auth off, an org admin, a platform
    admin), or shown to a writer of the org or an admin of another org."""
    auth, reads = _STATUS_READERS[reader]
    monkeypatch.setattr(authz, "_lookup_grant", AsyncMock(return_value=None))
    monkeypatch.setattr(authz, "may_be_restricted", AsyncMock(return_value=False))
    monkeypatch.setattr(tenancy, "acted_for_and_held", AsyncMock(return_value=None))
    row: Any = _saga_row(scope_type, _past_scope(scope_type))

    async def _read() -> bool:
        set_current_auth(auth)
        return await erasure_handlers._authorize_status_read(row)

    assert asyncio.run(_read()) is reads


# The readers of the erasure of a restricted namespace past the bound, on which nobody
# holds a grant: whether `erasure.status` answers it.
_RESTRICTED_READERS: dict[str, tuple[AuthInfo | None, bool]] = {
    "auth-off": (None, True),
    "platform-admin": (_token("*", Role.PLATFORM_ADMIN), True),
    "org-admin": (_token(ORG, Role.ORG_ADMIN), False),
    "org-admin-of-every-org": (_token("*", Role.ORG_ADMIN), False),
}


@pytest.mark.parametrize("reader", sorted(_RESTRICTED_READERS))
@pytest.mark.parametrize("scope_type", ["namespace", "session"])
def test_a_hidden_namespace_past_the_bound_keeps_its_erasure_status_from_an_org_admin(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, reader: str
) -> None:
    """Fails when `erasure.status` answers the erasure of a restricted namespace no call
    may name to an org admin who holds no grant on it, the caller `erasure.list` keeps
    that saga from, or answers it as an unknown id to a platform admin or with auth off."""
    from server.core import grant_cache
    from server.erasure.api.erasure import ErasureStatusInput
    from server.erasure.store import ledger as erasure_ledger
    from server.identity.app import namespace_classification

    auth, reads = _RESTRICTED_READERS[reader]
    RecordingCH(strict=False).install(monkeypatch)
    restricted = AsyncMock(return_value=frozenset({_PAST}))
    monkeypatch.setattr(namespace_classification, "restricted_set", restricted)
    monkeypatch.setattr(authz, "grant_role_for", AsyncMock(return_value=None))
    monkeypatch.setattr(authz, "_lookup_grant", AsyncMock(return_value=None))
    monkeypatch.setattr(grant_cache, "grant_map", AsyncMock(return_value=grant_cache.GrantMap({})))
    monkeypatch.setattr(tenancy, "acted_for_and_held", AsyncMock(return_value=None))
    scope_value = _past_scope(scope_type)
    row = _saga_row(scope_type, scope_value)
    monkeypatch.setattr(erasure_ledger, "fetch_request_status", AsyncMock(return_value=row))

    async def _status() -> Any:
        set_current_auth(auth)
        return await erasure_handlers.handle_erasure_status(ErasureStatusInput(erasure_id="e1"))

    answered = asyncio.run(_status())
    assert answered.found is reads
    assert (answered.scope_value, answered.requester) == (
        (scope_value, "someone") if reads else (None, None)
    )


@pytest.mark.parametrize("error", [ClassificationUnavailable, *BACKEND_NOT_NOW])
@pytest.mark.parametrize("scope_type", ["namespace", "session"])
def test_a_failed_org_wide_read_answers_the_status_of_a_namespace_past_the_bound_as_an_unknown_id(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, error: type[Exception]
) -> None:
    """Fails when `erasure.status` of an erasure of a namespace no call may name raises for
    an org admin while whether an org-wide read hides the namespace from that admin cannot
    be read (the repository registry, a grant map): a 503 or 504 would tell the caller the
    id exists. The read is refused as the server's."""
    import server.auth.context as auth_context
    from server.auth import fail_closed
    from server.core import request_work

    unread = AsyncMock(side_effect=error("could not be read"))
    monkeypatch.setattr(auth_context, "org_wide_read_shows", unread)
    row: Any = _saga_row(scope_type, _past_scope(scope_type))

    async def _read() -> tuple[bool, bool]:
        set_current_auth(_token(ORG, Role.ORG_ADMIN))
        request_work.begin()
        served = await erasure_handlers._authorize_status_read(row)
        return served, fail_closed.answered_unverified()

    assert asyncio.run(_read()) == (False, True)
    unread.assert_awaited_once()


_CREATOR = "human:carol"


def _claiming(auth: AuthInfo, *namespaces: str) -> AuthInfo:
    """`auth` with a claim that names `namespaces` and no `*`."""
    return dataclasses.replace(auth, namespaces=namespaces)


@pytest.mark.parametrize("scope_type", ["namespace", "session"])
def test_an_unread_grant_marks_the_unknown_id_of_a_restricted_namespace_past_the_bound_the_servers(
    monkeypatch: pytest.MonkeyPatch, scope_type: str
) -> None:
    """Fails when `erasure.status` answers the erasure of a restricted namespace no call
    may name as an unknown id that is the caller's own while the direct grant of the org
    admin whose claim names it cannot be read. That admin may hold the grant, so the
    answer is marked the server's, as that of a namespace-list erasure is."""
    from server.auth import fail_closed
    from server.core import request_work
    from server.erasure.api.erasure import ErasureStatusInput
    from server.erasure.store import ledger as erasure_ledger
    from server.identity.app import namespace_classification

    RecordingCH(strict=False).install(monkeypatch)
    restricted = AsyncMock(return_value=frozenset({_PAST}))
    monkeypatch.setattr(namespace_classification, "restricted_set", restricted)
    unread = AsyncMock(side_effect=ConnectionError("the grants could not be read"))
    monkeypatch.setattr(authz, "read_grant_role", unread)
    monkeypatch.setattr(tenancy, "acted_for_and_held", AsyncMock(return_value=None))
    row = _saga_row(scope_type, _past_scope(scope_type))
    monkeypatch.setattr(erasure_ledger, "fetch_request_status", AsyncMock(return_value=row))

    async def _status() -> tuple[Any, bool]:
        set_current_auth(_claiming(_token(ORG, Role.ORG_ADMIN), _PAST))
        request_work.begin()
        status = ErasureStatusInput(erasure_id="e1")
        answered = await erasure_handlers.handle_erasure_status(status)
        return answered, fail_closed.answered_unverified()

    answered, the_servers = asyncio.run(_status())
    assert (answered.found, answered.scope_value, answered.requester) == (False, None, None)
    assert the_servers
    unread.assert_awaited()


# The readers of a namespace-list erasure that names a namespace past the bound and
# `team`: the caller, the listed name that is restricted with no grant on it, whether
# `erasure.status` answers that erasure, and whether it answers one of `team` alone. The
# claims of the member and of the org admin of every org name both namespaces and the
# delegated token's creator holds a grant on both, so the gate admits each to every listed
# name within the bound.
_LIST_READERS: dict[str, tuple[AuthInfo | None, str, bool, bool]] = {
    "auth-off": (None, "", True, True),
    "org-admin": (_claiming(_token(ORG, Role.ORG_ADMIN), "personal"), "", True, True),
    "platform-admin": (_claiming(_token("*", Role.PLATFORM_ADMIN), "personal"), "", True, True),
    "star-writer": (_token(ORG, Role.WRITER), "", True, True),
    "member": (_claiming(_token(ORG, Role.WRITER), _PAST, "team"), "", False, True),
    "delegated-star-writer": (
        dataclasses.replace(_token(ORG, Role.WRITER), creator=_CREATOR),
        "",
        False,
        True,
    ),
    "platform-admin-of-another-org": (_token("other", Role.PLATFORM_ADMIN), "", False, False),
    # An org admin of every org holds no org-wide view: it reads a list as a member does.
    "org-admin-of-every-org": (
        _claiming(_token("*", Role.ORG_ADMIN), _PAST, "team"),
        "",
        False,
        True,
    ),
    "org-admin-hidden": (_claiming(_token(ORG, Role.ORG_ADMIN), "personal"), _PAST, False, True),
    "platform-admin-hidden": (_token("*", Role.PLATFORM_ADMIN), "team", False, False),
}


@pytest.mark.parametrize("reader", sorted(_LIST_READERS))
def test_a_list_erasure_naming_a_namespace_past_the_bound_is_read_by_no_caller_admitted_by_name(
    monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    """Fails when `erasure.status` answers a namespace-list erasure that names a namespace
    no call may name to a caller that reads a list by being admitted to each name (a
    member, an org admin of every org, a delegated token whatever its claim), to a token
    of another org, or to a caller from whom an org-wide read hides a listed name; or
    answers it as an unknown id with auth off, to an org admin of the erasure's org, to a
    platform admin or to a `*` claim that is not delegated. The list of `team` alone is
    the control: the member, the org admin of every org and the delegated token read it."""
    from server.auth import delegation
    from server.core import grant_cache
    from server.erasure.api.erasure import ErasureStatusInput
    from server.erasure.store import ledger as erasure_ledger
    from server.identity.app import namespace_classification

    auth, restricted_name, reads, reads_team = _LIST_READERS[reader]

    async def _grants(_org: str, subject: str) -> grant_cache.GrantMap:
        held = dict.fromkeys((_PAST, "team"), 1) if subject == _CREATOR else {}
        return grant_cache.GrantMap(held)

    RecordingCH(strict=False).install(monkeypatch)
    restricted = AsyncMock(return_value=frozenset({restricted_name} - {""}))
    monkeypatch.setattr(namespace_classification, "restricted_set", restricted)
    monkeypatch.setattr(authz, "grant_role_for", AsyncMock(return_value=None))
    monkeypatch.setattr(authz, "_lookup_grant", AsyncMock(return_value=None))
    monkeypatch.setattr(grant_cache, "grant_map", _grants)
    monkeypatch.setattr(tenancy, "acted_for_and_held", AsyncMock(return_value=None))
    monkeypatch.setattr(delegation, "creator_account_active", AsyncMock(return_value=True))

    async def _status(*listed: str) -> Any:
        row = _saga_row("namespace_list", json.dumps(list(listed)))
        monkeypatch.setattr(erasure_ledger, "fetch_request_status", AsyncMock(return_value=row))
        set_current_auth(auth)
        return await erasure_handlers.handle_erasure_status(ErasureStatusInput(erasure_id="e1"))

    for listed, answers in (((_PAST, "team"), reads), (("team",), reads_team)):
        answered = asyncio.run(_status(*listed))
        assert answered.found is answers, listed[0][:8]
        assert (answered.scope_value, answered.requester) == (
            (json.dumps(list(listed)), "someone") if answers else (None, None)
        )


# ------------------------------------------------------------------ guards


def _one_name_fields(suffix: str) -> dict[str, Any]:
    """Each top-level input field of an op that holds one name, by `<op>.<field>`: a
    string field named `suffix` or ending in `_<suffix>`."""
    found = {}
    for op in registry.ALL_OPERATIONS:
        for name, info in op.input_model.model_fields.items():
            holds_text = info.annotation in (str, str | None)
            if holds_text and (name == suffix or name.endswith(f"_{suffix}")):
                found[f"{op.name}.{name}"] = info
    return found


def _max_length(info: Any) -> int | None:
    return next((m.max_length for m in info.metadata if hasattr(m, "max_length")), None)


def test_every_field_that_holds_one_namespace_is_checked_or_bounded() -> None:
    """Fails when an op gains a string field that names one namespace or one org and is
    neither read by the transports' bound (`NAMESPACE_FIELDS`, `ORG_FIELDS`) nor declares
    a length within it: a call could send a name of any length in it."""
    namespaces = _one_name_fields("namespace")
    assert {key.rpartition(".")[2] for key in namespaces} >= set(NAMESPACE_FIELDS)
    unbounded = sorted(
        key
        for key, info in namespaces.items()
        if key.rpartition(".")[2] not in NAMESPACE_FIELDS
        and not (_max_length(info) or NAMESPACE_MAX_LEN + 1) <= NAMESPACE_MAX_LEN
    )
    assert not unbounded, f"bound these fields or read them in NAMESPACE_FIELDS: {unbounded}"
    orgs = _one_name_fields("org")
    assert {key.rpartition(".")[2] for key in orgs} >= set(ORG_FIELDS)
    unbounded = sorted(
        key
        for key, info in orgs.items()
        if key.rpartition(".")[2] not in ORG_FIELDS
        and not (_max_length(info) or ORG_MAX_BYTES + 1) <= ORG_MAX_BYTES // 4
    )
    assert not unbounded, f"bound these fields or read them in ORG_FIELDS: {unbounded}"


def test_each_transport_asks_the_bound_before_it_reads_a_name() -> None:
    """Fails when a file under `server/` other than the two transports calls the op gate,
    or a transport stops asking the bound where it asks it: a third caller of
    `gates.authorize` is listed here with the check it makes first."""
    root = Path(__file__).resolve().parents[2]
    callers = sorted(
        str(path.relative_to(root))
        for path in (root / "server").rglob("*.py")
        if "gates.authorize(" in path.read_text()
    )
    assert callers == ["server/transport/http.py", "server/transport/mcp_call.py"]
    http = (root / "server/transport/http.py").read_text()
    checked = http.index("def _checked_body(")
    assert (
        0
        < http.index("unservable_name(raw_body)", checked)
        < http.index("named_argument_error(op, raw_body)", checked)
    )
    mcp = (root / "server/transport/mcp.py").read_text()
    charged = mcp.index("async def _charged_call(")
    assert (
        0
        < mcp.index("unservable_name(args)", charged)
        < mcp.index("return await routed()", charged)
    )


def test_the_name_rule_reads_the_bound_a_call_keeps() -> None:
    """Fails when the rule for a new namespace name and the bound a call keeps are two
    numbers or two sentences."""
    with pytest.raises(ValueError, match="namespace name is 129 characters; the maximum is 128"):
        validate_namespace_name("a" * 129)
    assert sent_name_refusal("namespace", "a" * 129) == (
        "namespace name is 129 characters; the maximum is 128"
    )
    assert validate_namespace_name("a" * 128) == "a" * 128
