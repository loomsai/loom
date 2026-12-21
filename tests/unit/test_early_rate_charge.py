"""A call is charged to its token's org and credential buckets before any gate work, on
both transports: over HTTP right after the parse, before session protection, the body
checks, branch resolution, validation and authorization; over MCP right after the
entry's process slot, before `loom_op` routing and the screen, both of which read
grants and write refusal rows. An early refusal is ledgered with an empty body and,
on MCP, answers at once. The namespace tier comes after authorization and before the
audit row and the first-write registration, and a call it refuses gets its org token
back. An identity field UTF-8 cannot encode is refused right after the charge and the
org's slot, over HTTP after session protection too, before any other gate reads it."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

import server.auth.bearer as bearer_mod
import server.transport.mcp_call as mcp_call
import server.transport.mcp_outcome as mcp_outcome
from server.auth.jwt import AuthInfo, TokenError
from server.core import admission, ratelimit, tenant_slots
from server.core.ratelimit import Limit, Limiter
from server.operations.base import Operation, Role
from server.settings import settings
from server.settings.catalog import OP_BUDGETS_P99_MS

ORG, NS = "acme", "team"
TOOL = "loom_test_early_probe"


class _In(BaseModel):
    org: str = ""
    namespace: str = ""
    wait_seconds: int = 0  # above 0, a long-poll


class _Out(BaseModel):
    ok: bool = True


def _principal(subject: str, org: str = ORG) -> AuthInfo:
    return AuthInfo(
        subject=subject, org=org, namespaces=(NS,), roles=(Role.WRITER,), is_service_account=True
    )


def _no_slots_left() -> None:
    assert admission.reading()["in_use"]["requests"] == 0
    assert tenant_slots._IN_FLIGHT == {} and tenant_slots._HELD == {}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, settings_override: Any) -> dict[str, Any]:
    """One probe op on both transports (HTTP and POST /mcp); the role gate refuses
    "intruder" and "gateway" (a trusted caller); "wild" is a wildcard-org token; a real
    limiter whose org bucket holds two tokens; spies on every gate a refused call must
    not reach."""
    import server.code.app.member_writes as member_writes
    from server.transport import gates
    from server.transport import http as http_mod
    from server.transport import mcp as mcp_mod

    settings_override(
        ratelimit_shared="off",
        ratelimit_subject_fraction=1.0,
        replica_count=1,
        web_workers=1,
        trusted_callers="gateway",
    )
    monkeypatch.setattr(tenant_slots, "_IN_FLIGHT", {})
    monkeypatch.setattr(tenant_slots, "_HELD", {})
    seen: dict[str, list[Any]] = {
        k: [] for k in ("gate", "ledger", "audit", "registered", "ran", "slept")
    }

    async def _handler(inp: Any) -> _Out:
        seen["ran"].append(inp.namespace)
        return _Out()

    op = Operation(
        name="test.early_probe",
        input_model=_In,
        output_model=_Out,
        handler=_handler,
        idempotent=False,
        required_role=Role.VIEWER,
    )

    async def _authorize_op(auth: Any, op_: Any, **_k: Any) -> None:
        seen["gate"].append("authorize")
        if auth.subject in ("intruder", "gateway"):
            raise PermissionError("not a member")

    async def _session(*_a: Any) -> None:
        seen["gate"].append("session")

    real_branch = gates.with_branch_name

    async def _branch(*a: Any) -> Any:
        seen["gate"].append("branch")
        return await real_branch(*a)

    real_route = mcp_mod.route_loom_op

    def _route(req: Any, **kw: Any) -> Any:
        seen["gate"].append("route")
        return real_route(req, **kw)

    async def _screen(*_a: Any, **_k: Any) -> None:
        seen["gate"].append("screen")

    async def _audit(auth: Any, **kw: Any) -> bool:
        seen["audit"].append(kw["namespace"])
        return True

    async def _register(*_a: Any, **kw: Any) -> None:
        seen["registered"].append(kw["namespace"])

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    async def _sleep(seconds: float) -> None:
        seen["slept"].append(seconds)

    limiter = Limiter()
    limiter.set_org_limit(ORG, "default", Limit(capacity=2, rate=1e-9))
    monkeypatch.setattr(ratelimit, "_limiter", limiter)
    tokens = {name: _principal(name) for name in ("alice", "bob", "intruder", "gateway")}
    tokens["wild"] = _principal("wild", org="*")

    def _verify(token: str) -> AuthInfo:
        if token not in tokens:
            raise TokenError("bad token")
        return tokens[token]

    monkeypatch.setattr(member_writes, "authorize_op", _authorize_op)
    monkeypatch.setattr(gates, "session_content", _session)
    monkeypatch.setattr(gates, "with_branch_name", _branch)
    monkeypatch.setattr(mcp_mod, "route_loom_op", _route)
    monkeypatch.setattr(mcp_mod, "_screen_tool_call", _screen)
    monkeypatch.setattr(mcp_call.asyncio, "sleep", _sleep)
    monkeypatch.setattr("server.identity.app.restricted_access.note_restricted_access", _audit)
    monkeypatch.setattr("server.identity.app.namespace_autoregister.maybe_autoregister", _register)
    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", _noop)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [op])
    monkeypatch.setitem(OP_BUDGETS_P99_MS, op.name, 10_000)
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, TOOL, op)
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(side_effect=_verify))
    monkeypatch.setattr("server.auth.jwt.authenticate_token", AsyncMock(side_effect=_verify))

    def _http_row(_op: Any, _rid: str, body: dict[str, Any], *_a: Any, **k: Any) -> None:
        seen["ledger"].append(("http", k["error_code"], dict(body)))

    def _mcp_refusal(name: str, auth: Any, *, error_code: str, **_k: Any) -> None:
        seen["ledger"].append(("mcp", error_code, {}))

    def _mcp_row(_name: str, args: dict[str, Any], *_a: Any, **k: Any) -> None:
        seen["ledger"].append(("mcp", k.get("error_code", ""), dict(args)))

    monkeypatch.setattr(http_mod, "_emit_event", _http_row)
    monkeypatch.setattr(mcp_mod, "emit_token_refusal", _mcp_refusal)
    for mod in (mcp_call, mcp_outcome):
        monkeypatch.setattr(mod, "_emit_mcp_event", _mcp_row)

    async def _no_defaults(auth: Any, client_name: str | None = None) -> None:
        return None

    monkeypatch.setattr(mcp_call, "_caller_defaults", _no_defaults)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    mcp_mod.attach(app)
    return {"seen": seen, "limiter": limiter, "client": TestClient(app), "app": app}


def _http(world: dict[str, Any], who: str, body: dict[str, Any]) -> Any:
    return world["client"].post(
        "/v1/test.early_probe", json=body, headers={"Authorization": f"Bearer {who}"}
    )


def _mcp(world: dict[str, Any], who: str, params: dict[str, Any] | None) -> dict[str, Any]:
    r = world["client"].post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": params},
        headers={"Authorization": f"Bearer {who}"},
    )
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


def _tool(args: dict[str, Any]) -> dict[str, Any]:
    return {"name": TOOL, "arguments": args}


def _org_tokens(world: dict[str, Any]) -> float:
    bucket = world["limiter"]._org_buckets[(ORG, "default")]
    tokens: float = bucket.tokens
    return round(tokens, 3)


def _spend_the_org(world: dict[str, Any]) -> None:
    for _ in range(2):
        assert _http(world, "alice", {"org": ORG, "namespace": NS}).status_code == 200
    for key in ("gate", "ledger", "audit", "registered"):
        world["seen"][key].clear()


def test_http_over_its_orgs_rate_is_refused_before_any_gate(world: dict[str, Any]) -> None:
    _spend_the_org(world)
    r = _http(world, "bob", {"org": ORG, "namespace": "repo@main", "bogus": 1})
    assert r.status_code == 429 and r.json()["detail"]["code"] == "RATE_LIMITED"
    assert r.json()["detail"]["tier"] == "org"
    assert int(r.headers["Retry-After"]) >= 1
    assert r.headers["X-RateLimit-Limit"] == "2" and r.headers["X-RateLimit-Remaining"] == "0"
    # No session protection, body check, branch lookup, validation or authorization.
    assert world["seen"]["gate"] == []
    assert world["seen"]["ledger"] == [("http", "RATE_LIMITED", {})]


@pytest.mark.parametrize(
    "params",
    [
        _tool({"org": ORG, "namespace": "repo@main"}),  # a branch the screen would resolve
        _tool({"org": ORG, "namespace": "unreadable"}),  # one the screen would refuse
        _tool({"org": "another-org", "namespace": NS}),  # another org
        {"name": "loom_op", "arguments": {"op": "memory.get", "arguments": {}}},
    ],
)
def test_mcp_over_its_orgs_rate_is_refused_before_routing_and_the_screen(
    world: dict[str, Any], params: dict[str, Any]
) -> None:
    world["limiter"].set_org_limit(ORG, "memory.read", Limit(capacity=1, rate=1e-9))
    assert world["limiter"].check_caller(ORG, None, "memory.get").allowed
    _spend_the_org(world)
    out = _mcp(world, "bob", params)
    result = out["result"]
    assert result["isError"] is True and result["structuredContent"]["code"] == "RATE_LIMITED"
    assert result["structuredContent"]["retry_after_s"] >= 1
    assert result["structuredContent"]["tier"] == "org"
    assert world["seen"]["gate"] == []  # neither `loom_op` routing nor the screen ran
    assert world["seen"]["ledger"] == [("mcp", "RATE_LIMITED", {})]
    assert world["seen"]["slept"] == []  # answered at once
    _no_slots_left()


def test_mcp_over_its_rate_with_null_params_gets_a_refusal(world: dict[str, Any]) -> None:
    _spend_the_org(world)
    out = _mcp(world, "bob", None)
    assert out["result"]["structuredContent"]["code"] == "RATE_LIMITED"
    _no_slots_left()


def test_a_namespace_tier_refusal_leaves_no_audit_row_or_registration(
    world: dict[str, Any],
) -> None:
    world["limiter"].set_namespace_limit(NS, "default", Limit(capacity=1, rate=1e-9))
    assert _http(world, "alice", {"org": ORG, "namespace": NS}).status_code == 200
    assert world["seen"]["audit"] == [NS] and world["seen"]["registered"] == [NS]
    before = _org_tokens(world)
    r = _http(world, "alice", {"org": ORG, "namespace": NS})
    assert r.status_code == 429 and r.json()["detail"]["tier"] == "namespace"
    # Another caller, whose own subject bucket is full: the namespace tier refuses it.
    out = _mcp(world, "bob", _tool({"org": ORG, "namespace": NS}))
    assert out["result"]["structuredContent"]["code"] == "RATE_LIMITED"
    assert out["result"]["structuredContent"]["tier"] == "namespace"
    assert world["seen"]["audit"] == [NS] and world["seen"]["registered"] == [NS]
    assert _org_tokens(world) == before  # both refusals got their org token back
    assert world["seen"]["ran"] == [NS]


def test_a_token_earning_only_403s_leaves_its_org_bucket_full(world: dict[str, Any]) -> None:
    for _ in range(2):
        assert _http(world, "intruder", {"org": ORG, "namespace": NS}).status_code == 403
    assert _org_tokens(world) == 2
    # Its own subject bucket is spent: the next call is refused before the gate.
    world["seen"]["gate"].clear()
    r = _http(world, "intruder", {"org": ORG, "namespace": NS})
    assert r.status_code == 429 and r.json()["detail"]["tier"] == "subject"
    out = _mcp(world, "intruder", _tool({"org": ORG, "namespace": NS}))
    assert out["result"]["structuredContent"]["code"] == "RATE_LIMITED"
    assert out["result"]["structuredContent"]["tier"] == "subject"
    assert world["seen"]["gate"] == []
    # The org's other callers keep its whole budget.
    assert _http(world, "alice", {"org": ORG, "namespace": NS}).status_code == 200
    assert _mcp(world, "bob", _tool({"org": ORG, "namespace": NS}))["result"]["isError"] is False


def test_a_trusted_callers_refused_calls_spend_its_org_bucket(world: dict[str, Any]) -> None:
    """A trusted caller has no subject bucket, so its refused calls keep their org token:
    a gateway relaying users who get 403 is bounded by its org's bucket."""
    for _ in range(2):
        assert _http(world, "gateway", {"org": ORG, "namespace": NS}).status_code == 403
    assert _org_tokens(world) == 0
    world["seen"]["gate"].clear()
    assert _http(world, "gateway", {"org": ORG, "namespace": NS}).status_code == 429
    assert world["seen"]["gate"] == []


def test_an_op_that_names_no_namespace_is_limited_by_the_early_charge(
    world: dict[str, Any],
) -> None:
    """As namespace.list: no namespace tier, so the org's bucket bounds it."""
    first = _http(world, "alice", {"org": ORG})
    assert first.status_code == 200 and first.headers["X-RateLimit-Remaining"] == "1"
    assert _http(world, "alice", {"org": ORG}).status_code == 200
    assert _http(world, "alice", {"org": ORG}).status_code == 429
    assert _mcp(world, "bob", _tool({"org": ORG}))["result"]["isError"] is True


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_wildcard_token_with_no_namespace_draws_its_target_orgs_bucket(
    world: dict[str, Any], transport: str
) -> None:
    """Its early charge cannot draw the org bucket, so the late charge does."""
    for _ in range(2):
        if transport == "http":
            assert _http(world, "wild", {"org": ORG}).status_code == 200
        else:
            assert _mcp(world, "wild", _tool({"org": ORG}))["result"]["isError"] is False
    assert _org_tokens(world) == 0
    assert _http(world, "alice", {"org": ORG}).status_code == 429


def test_a_wildcard_tokens_long_poll_past_the_held_share_waits_as_a_request(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its org slot is taken once the target is authorized, and only then may the long-poll
    move to the held pools: past the org's held share it runs as a request, never a 429."""
    from server.transport.body_limit import BodyLimitMiddleware

    world["app"].add_middleware(BodyLimitMiddleware, max_bytes=1 << 20)
    monkeypatch.setitem(tenant_slots._HELD, ORG, tenant_slots.held_cap())
    r = _http(world, "wild", {"org": ORG, "namespace": NS, "wait_seconds": 5})
    assert r.status_code == 200, r.text
    assert world["seen"]["ran"] == [NS]


def test_an_mcp_batch_charges_each_tools_call_and_leaves_no_slot(world: dict[str, Any]) -> None:
    batch = [
        {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": _tool({"org": ORG})}
        for i in range(3)
    ]
    r = world["client"].post("/mcp", json=batch, headers={"Authorization": "Bearer alice"})
    answers = {a["id"]: a["result"]["isError"] for a in r.json()}
    assert answers == {0: False, 1: False, 2: True}
    _no_slots_left()


IDENTITY_FIELDS = ("agent", "namespace", "org", "run_id", "session_id", "user_id")
LONE = "x\ud800"


def _post_bytes(world: dict[str, Any], who: str, path: str, body: dict[str, Any]) -> Any:
    """`body` as the bytes a client sends: `json.dumps` writes a lone surrogate as its
    six-character escape, where a client's own encoder may refuse or rewrite the string."""
    return world["client"].post(
        path,
        content=json.dumps(body).encode("ascii"),
        headers={"Authorization": f"Bearer {who}", "Content-Type": "application/json"},
    )


def _mcp_bytes(world: dict[str, Any], who: str, params: dict[str, Any]) -> dict[str, Any]:
    call = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": params}
    r = _post_bytes(world, who, "/mcp", call)
    assert r.status_code == 200, r.text
    result: dict[str, Any] = r.json()["result"]
    return result


def _is_the_refusal(body: dict[str, Any], field: str) -> None:
    assert (body["code"], body["field"]) == ("VALIDATION_FAILED", field), body
    assert f"`{field}`" in body["message"] and "x" not in body["message"].split("`")[2]


@pytest.mark.parametrize("field", IDENTITY_FIELDS)
def test_http_refuses_an_identity_field_utf8_cannot_encode_before_the_body_gates(
    world: dict[str, Any], field: str
) -> None:
    """Fails when the field reaches branch resolution, validation, authorization or the
    handler, or when the refusal's ledger row carries the body."""
    r = _post_bytes(
        world, "alice", "/v1/test.early_probe", {"org": ORG, "namespace": NS, field: LONE}
    )
    assert r.status_code == 422, r.text
    _is_the_refusal(r.json()["detail"], field)
    assert world["seen"]["gate"] == ["session"]  # charged and session-protected, no further
    assert world["seen"]["ran"] == []
    assert world["seen"]["ledger"] == [("http", "VALIDATION_FAILED", {})]
    _no_slots_left()


@pytest.mark.parametrize("field", IDENTITY_FIELDS)
def test_mcp_refuses_an_identity_field_utf8_cannot_encode_before_routing_and_the_screen(
    world: dict[str, Any], field: str
) -> None:
    """Fails when the field reaches `loom_op` routing, the screen or the handler, when the
    refusal's ledger row carries the arguments, or when the call keeps a slot."""
    result = _mcp_bytes(world, "alice", _tool({"org": ORG, "namespace": NS, field: LONE}))
    assert result["isError"] is True
    _is_the_refusal(result["structuredContent"], field)
    assert world["seen"]["gate"] == [] and world["seen"]["ran"] == []
    assert world["seen"]["ledger"] == [("mcp", "VALIDATION_FAILED", {})]
    assert world["seen"]["slept"] == []  # answered at once
    _no_slots_left()


def test_mcp_refuses_the_identity_field_of_a_loom_op_call_before_routing(
    world: dict[str, Any],
) -> None:
    """Fails when `loom_op` hides its op's arguments from the check."""
    inner = {"org": ORG, "namespace": NS, "user_id": LONE, "memory_key": "k"}
    params = {"name": "loom_op", "arguments": {"op": "memory.get", "arguments": inner}}
    result = _mcp_bytes(world, "alice", params)
    assert result["isError"] is True
    _is_the_refusal(result["structuredContent"], "user_id")
    assert world["seen"]["gate"] == []  # not routed
    assert world["seen"]["ledger"] == [("mcp", "VALIDATION_FAILED", {})]
    _no_slots_left()


def test_an_mcp_notification_with_such_an_identity_field_gets_no_answer(
    world: dict[str, Any],
) -> None:
    """Fails when a call sent without an id is answered, run or ledgered."""
    call = {"jsonrpc": "2.0", "method": "tools/call", "params": _tool({"org": ORG, "agent": LONE})}
    r = _post_bytes(world, "alice", "/mcp", call)
    assert (r.status_code, r.content) == (202, b"")
    assert world["seen"]["ran"] == []
    assert world["seen"]["ledger"] == []
    _no_slots_left()


def test_two_such_identity_fields_name_the_first_in_alphabetical_order(
    world: dict[str, Any],
) -> None:
    """Fails when the field named depends on the order the body lists them in."""
    body = {"org": ORG, "namespace": NS, "user_id": LONE, "agent": LONE}
    r = _post_bytes(world, "alice", "/v1/test.early_probe", body)
    assert r.status_code == 422 and r.json()["detail"]["field"] == "agent"
    result = _mcp_bytes(world, "alice", _tool(body))
    assert result["structuredContent"]["field"] == "agent"


def test_identity_fields_utf8_can_carry_are_served(world: dict[str, Any]) -> None:
    """Fails when the refusal reaches a non-ASCII name, an emoji a client escaped as its
    two UTF-16 halves, or the `-` that names no user or session."""
    body = {
        "org": ORG,
        "namespace": NS,
        "agent": "agènt-中文-\U0001f600",
        "user_id": "-",
        "session_id": "-",
    }
    assert "\\ud83d\\ude00" in json.dumps(body)  # the pair, as two escapes
    r = _post_bytes(world, "alice", "/v1/test.early_probe", body)
    assert r.status_code == 200, r.text
    assert _mcp_bytes(world, "alice", _tool(body))["isError"] is False
    assert world["seen"]["ran"] == [NS, NS]
