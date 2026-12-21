"""A call's ledger row names the org and namespace the gate admitted the call in. Before
admission it takes an `org` or a `namespace` only where the op's input has the field and
the token may act in the org. An `agent`, a `user_id` or a `session_id` the op's input has
no field for is taken only as a string of at most 1,024 characters. A row under no org
holds no label and no argument of the call. The trace row of a refused `code.*` call, the
rows a connection files and the key of the mentor hint name what the ledger row names.

The real router, MCP dispatch and role gate run up to stub handlers
(`tests.unit.test_op_transport_contract`), and each row is kept where the ledger delivers
it."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Iterator
from typing import Any

import pytest

import tests.unit.test_op_transport_contract as contract
from server.code.app import common as code_common
from server.core import idempotency, request_work
from server.identity.app.policy_gate import PolicyForbiddenError
from server.identity.domain.policy_rules import PolicyDecision
from server.insights.app import mentor
from server.observability import event_args, ledger
from server.operations.arguments import known_fields
from server.operations.base import Operation, Role
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import gates, mcp_call, mcp_outcome, mcp_primer, post_rows
from server.transport import http as http_mod
from server.transport._common import IDENTITY_FIELDS, ROW_NAME_CHARS

_LABELS = ("agent", "user_id", "session_id")
# What a call sends as a label that its row does not take.
_UNTAKEN: dict[str, Any] = {
    "list": ["text-canary"],
    "object": {"text-canary": 1},
    "number": 7,
    "past-the-bound": "x" * (ROW_NAME_CHARS + 1),
}
_ONE_NAMESPACE = dataclasses.replace(
    contract._principal(Role.VIEWER), subject="reads-n", namespaces=("n",)
)
_ORG_WIDE = dataclasses.replace(
    contract._principal(Role.PLATFORM_ADMIN), subject="org-wide", org="*"
)


@pytest.fixture(scope="module")
def _served() -> Iterator[tuple[contract._Env, list[Any]]]:
    """Every op behind the real router and MCP dispatch, with the transports' own row
    builders and each row appended to a list in place of its delivery."""
    rows: list[Any] = []
    real = http_mod._emit_event, mcp_call._emit_mcp_event, mcp_outcome._emit_mcp_event
    with pytest.MonkeyPatch.context() as mp:
        served = contract._patched_app(mp)
        app_env = next(served)
        mp.setattr(http_mod, "_emit_event", real[0])
        mp.setattr(mcp_call, "_emit_mcp_event", real[1])
        mp.setattr(mcp_outcome, "_emit_mcp_event", real[2])
        mp.setattr(ledger, "_dispatch_event", rows.append)
        mp.setitem(contract._TOKENS, "tok-one-namespace", _ONE_NAMESPACE)
        mp.setitem(contract._TOKENS, "tok-org-wide", _ORG_WIDE)
        yield app_env, rows
        served.close()


@pytest.fixture
def env(_served: tuple[contract._Env, list[Any]]) -> Iterator[tuple[contract._Env, list[Any]]]:
    _served[1].clear()
    yield _served
    _served[1].clear()


def _post(
    app_env: contract._Env, op: Operation, body: dict[str, Any], token: str | None, **kw: Any
) -> Any:
    """`body` posted to `op` with `token`, or with no token."""
    return contract._post(app_env, op, body, f"Bearer {token}" if token else None, **kw)


def _no_token(monkeypatch: pytest.MonkeyPatch, identity_provider: str) -> None:
    """A server that verifies no token, under `identity_provider` ("" is the single-user
    one such a server takes)."""
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    monkeypatch.setattr(settings, "identity_provider", identity_provider)


def _tenant(row: Any) -> tuple[str, str]:
    return row.org, row.namespace


def _labels(row: Any) -> dict[str, str]:
    return {label: getattr(row, label) for label in _LABELS}


def _of_the_call(row: Any, body: dict[str, Any]) -> list[str]:
    """The entries of a row's `args` that come from `body`: its digest and its keys."""
    return sorted(key for key in row.args if key == "_sha256" or key in body)


@pytest.mark.parametrize("name", ["erasure.status", "memory.cross_promote", "memory.copy_to"])
def test_a_served_call_is_filed_in_the_org_it_was_admitted_in(
    env: tuple[contract._Env, list[Any]], name: str
) -> None:
    """Fails when the row of a served call to an op whose input has no `org` field names
    an org or a namespace other than the ones the gate admitted the call in: the token's
    org and no namespace, with the token's subject."""
    app_env, rows = env
    op = OPERATIONS_BY_NAME[name]
    assert not {"org", "namespace"} & set(op.input_model.model_fields)
    body = {**contract._body(op), "org": contract.ORG, "namespace": contract.NAMESPACE}
    assert _post(app_env, op, body, "tok-rival").status_code == 200
    (row,) = rows
    assert _tenant(row) == ("rival", "-")
    assert (row.subject, row.success) == ("rival-admin", True)


_SENT = {"agent": "a", "user_id": "u", "session_id": "s"}


async def _agent_default(*_a: Any, **_k: Any) -> dict[str, Any]:
    """The defaults of an MCP connection whose client name gives the agent `client`."""
    return {"org": contract.ORG, "namespace": contract.NAMESPACE, "agent": "client"}


@pytest.mark.parametrize("names_an_org", [True, False])
@pytest.mark.parametrize(
    ("caller", "transport"),
    [
        ("a-token-of-every-org", "http"),
        ("a-token-of-every-org", "mcp"),
        ("a-token-of-every-org", "mcp with an agent default"),
        ("no-token", "http"),
    ],
)
def test_a_row_under_no_org_holds_no_label_and_no_argument_of_the_call(
    env: tuple[contract._Env, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
    caller: str,
    transport: str,
    names_an_org: bool,
) -> None:
    """Fails when a row filed under no org holds an `agent`, a `user_id` or a `session_id`
    the call sent, its `memory_key` or an entry of its arguments: the erasure of a user
    selects a row by its org, so a row no org holds names nothing of the call. The gate
    admits in no org a call to an op whose input has no `org` field by a token of every
    org (`*`), over HTTP and over MCP, and one with no token on a server that is not a
    single-user one. Fails also when such a row over MCP, for a call that names no agent
    on a connection that has an agent default, holds the connection's agent."""
    app_env, rows = env
    op = OPERATIONS_BY_NAME["memory.copy_to"]
    assert "org" not in op.input_model.model_fields
    body = {**contract._body(op), **_SENT}
    if transport == "mcp with an agent default":
        monkeypatch.setattr(mcp_call, "_caller_defaults", _agent_default)
        del body["agent"]
    if names_an_org:
        body.update(org=contract.ORG, namespace=contract.NAMESPACE)
    if caller == "no-token":
        _no_token(monkeypatch, "gateway")
    token = "tok-org-wide" if caller == "a-token-of-every-org" else None
    if transport == "http":
        assert _post(app_env, op, body, token).status_code == 200
    else:
        assert contract._mcp(op, body, _ORG_WIDE)["result"]["isError"] is False
    (row,) = rows
    assert (row.success, row.subject) == (True, "org-wide" if token else "")
    assert _tenant(row) == ("-", "-")
    assert _labels(row) == dict.fromkeys(_LABELS, "-")
    assert row.memory_key == ""
    assert _of_the_call(row, body) == []


def test_a_call_with_no_token_on_a_single_user_server_is_filed_in_the_installs_org(
    env: tuple[contract._Env, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the row of a call with no token on a single-user server, to an op whose
    input has no `org` field, names another org than the install's own, or drops the
    call's agent, user or session: that org's erasure of the user selects the row. Or
    when the row of such a copy drops its `memory_key` or arguments once a check has
    placed it in the namespace the copy writes to, or holds the key before one has. The
    handlers are stubs, so the note of the copy's own check is made in their place."""
    app_env, rows = env
    op = OPERATIONS_BY_NAME["memory.copy_to"]
    _no_token(monkeypatch, "")
    monkeypatch.setattr(settings, "self_signup_org", "install")
    body = {**contract._body(op), **_SENT, "org": "other", "namespace": contract.NAMESPACE}
    assert _post(app_env, op, body, None).status_code == 200
    (row,) = rows
    assert (row.success, _tenant(row)) == (True, ("install", "-"))
    assert _labels(row) == _SENT
    assert row.memory_key == "" and "memory_key" not in row.args

    async def _checked(*_a: Any, **_k: Any) -> None:
        request_work.note_row_namespace("install", body["to_namespace"])

    monkeypatch.setattr(gates, "admitted", _checked)
    rows.clear()
    assert _post(app_env, op, body, None).status_code == 200
    (row,) = rows
    assert (row.success, _tenant(row)) == (True, ("install", body["to_namespace"]))
    assert _labels(row) == _SENT
    assert row.memory_key == body["memory_key"] != ""
    assert "memory_key" in _of_the_call(row, body)


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_the_budget_row_of_a_call_admitted_in_the_plane_org_names_the_ledger_rows_agent(
    env: tuple[contract._Env, list[Any]], monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when the budget row of a call by a token of every org (`*`) that names no
    org, which the gate admitted in the code plane's org, names another agent than the
    call's ledger row: the row is in the org the gate admitted the call in and holds
    the agent the call sent."""
    app_env, rows = env
    op = OPERATIONS_BY_NAME["code.search"]
    agents: list[str] = []

    async def _rows(_op: Any, **kw: Any) -> None:
        agents.append(kw["agent"])

    monkeypatch.setattr(http_mod, "post_handler_rows", _rows)
    monkeypatch.setattr(post_rows, "post_handler_rows", _rows)
    body = {k: v for k, v in contract._body(op).items() if k != "org"} | {"agent": "a"}
    if transport == "http":
        assert _post(app_env, op, body, "tok-org-wide").status_code == 200
    else:
        assert contract._mcp(op, body, _ORG_WIDE)["result"]["isError"] is False
    (row,) = rows
    assert (_tenant(row), row.agent) == ((contract.ORG, contract.NAMESPACE), "a")
    assert agents == [row.agent]


@pytest.mark.parametrize("transport", ["http", "mcp"])
@pytest.mark.parametrize("outcome", ["served", "refused"])
def test_a_namespace_the_input_has_no_field_for_names_nothing_on_the_row(
    env: tuple[contract._Env, list[Any]], outcome: str, transport: str
) -> None:
    """Fails when the row of a call to an op whose input has no `namespace` field names
    a namespace other than the one the gate admitted the call in, served or refused at
    validation."""
    app_env, rows = env
    op = OPERATIONS_BY_NAME["help.search"]
    assert "namespace" not in op.input_model.model_fields
    body = {**contract._body(op), "namespace": "other" if transport == "http" else "team"}
    if outcome == "refused":
        body["query"] = ""
    if transport == "http":
        answered = _post(app_env, op, body, "tok-one-namespace").status_code
        assert answered == (200 if outcome == "served" else 422)
    else:
        result = contract._mcp(op, body, Role.ORG_ADMIN)["result"]
        assert result["isError"] is (outcome == "refused")
    (row,) = rows
    assert row.success is (outcome == "served")
    assert _tenant(row) == (contract.ORG, "-")


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_label_the_input_has_no_field_for_is_filed_as_a_string_within_its_bound(
    env: tuple[contract._Env, list[Any]], transport: str
) -> None:
    """Fails when a served call's row holds the text of a list, an object or a number, or
    a string of 1,025 characters, sent as an `agent`, a `user_id` or a `session_id` the
    op's input has no field for, or drops a label that is a string of at most 1,024
    characters, or loses the call's arguments beside a label it does not take."""
    app_env, rows = env
    op = OPERATIONS_BY_NAME["help.search"]
    assert not set(_LABELS) & set(op.input_model.model_fields)

    def _row_of(body: dict[str, Any]) -> Any:
        rows.clear()
        if transport == "http":
            assert _post(app_env, op, body, "tok-viewer").status_code == 200
        else:
            assert contract._mcp(op, body, Role.VIEWER)["result"]["isError"] is False
        (row,) = rows
        assert row.success is True
        return row

    sent = {"agent": "a", "user_id": "u", "session_id": "s" * ROW_NAME_CHARS}
    body = {**contract._body(op), **sent}
    row = _row_of(body)
    assert _labels(row) == sent
    assert _of_the_call(row, contract._body(op)) == ["_sha256", "query"]
    for label in _LABELS:
        for shape, value in _UNTAKEN.items():
            body = {**contract._body(op), **sent, label: value}
            row = _row_of(body)
            assert _labels(row) == {**sent, label: "-"}, (label, shape)
            assert _of_the_call(row, contract._body(op)) == ["_sha256", "query"], (label, shape)
            assert label not in row.args and "canary" not in str(row.args), (label, shape)


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_served_call_keeps_its_key_and_arguments_beside_a_label_its_row_does_not_take(
    env: tuple[contract._Env, list[Any]], transport: str
) -> None:
    """Fails when the row of a served call that also sent a `session_id` the op's input
    has no field for, as a number, holds another session than none, loses an entry of
    the call's arguments, or holds a `session_id` entry: the row of a served call is
    the one a history policy's argument leaf and the per-key rollups read."""
    app_env, rows = env
    op = OPERATIONS_BY_NAME["code.search"]
    assert "session_id" not in op.input_model.model_fields
    plain = {**contract._body(op), "user_id": "u", "top_k": 3}

    def _row_of(body: dict[str, Any]) -> Any:
        rows.clear()
        if transport == "http":
            assert _post(app_env, op, body, "tok-viewer").status_code == 200
        else:
            assert contract._mcp(op, body, Role.VIEWER)["result"]["isError"] is False
        (row,) = rows
        assert row.success is True
        return row

    def _held(row: Any) -> dict[str, str]:
        return {key: row.args[key] for key in _of_the_call(row, plain)}

    kept = _held(_row_of(plain))
    assert {"_sha256", "query", "top_k"} <= set(kept)
    row = _row_of({**plain, "session_id": 7})
    assert _tenant(row) == (contract.ORG, contract.NAMESPACE)
    assert _labels(row) == {"agent": "probe", "user_id": "u", "session_id": "-"}
    assert _held(row) == kept
    assert "session_id" not in row.args


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_every_op_files_no_org_or_namespace_its_input_has_no_field_for(
    env: tuple[contract._Env, list[Any]], transport: str
) -> None:
    """Fails when any op's served row holds an `org` or a `namespace` its input has no
    field for, or drops an `agent`, a `user_id` or a `session_id` it has no field for
    that is a string within the bound. Every op is called at its own role, over HTTP and,
    where the op is on MCP, over MCP."""
    app_env, rows = env
    failures: list[str] = []
    lacking = dict.fromkeys(IDENTITY_FIELDS, 0)
    for op in ALL_OPERATIONS if transport == "http" else contract._ON_MCP:
        fields = known_fields(op.input_model, include_forbidden=True)
        assert fields is not None, f"{op.name} keeps extra arguments itself"
        canaries = {k: f"{k}-canary" for k in IDENTITY_FIELDS if k not in fields}
        for field in canaries:
            lacking[field] += 1
        rows.clear()
        body = {**contract._body(op), **canaries}
        if transport == "http":
            answered = _post(app_env, op, body, contract._token(op.required_role)).status_code
            served = answered == 200
        else:
            answered = contract._mcp(op, body, op.required_role)["result"]["isError"]
            served = answered is False
        if not served or len(rows) != 1:
            failures.append(f"{op.name}: answered {answered}, {len(rows)} row(s)")
            continue
        (row,) = rows
        # An org or a namespace canary on the row, or a label canary missing from it.
        wrong = {
            k: getattr(row, k)
            for k, canary in canaries.items()
            if (getattr(row, k) == canary) is (k in ("org", "namespace"))
        }
        if wrong:
            failures.append(f"{op.name}: {wrong}")
    contract._report(failures)
    # Each field is lacked by some op, so each half of the rule was exercised.
    assert all(lacking.values()), lacking


@pytest.mark.parametrize("transport", ["http", "mcp"])
@pytest.mark.parametrize("outcome", ["refused-by-policy", "replayed"])
def test_a_row_filed_after_admission_names_the_scope_the_call_was_admitted_in(
    env: tuple[contract._Env, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    transport: str,
) -> None:
    """Fails when the row of a call the history policy refuses, or of a replayed answer,
    to an op whose input has no `org` and no `namespace` field, names an org or a
    namespace other than the ones the gate admitted the call in."""
    app_env, rows = env
    op = OPERATIONS_BY_NAME["memory.copy_to"]
    assert not {"org", "namespace"} & set(op.input_model.model_fields)
    body = {**contract._body(op), "org": "other", "namespace": "elsewhere"}

    async def _deny(*_a: Any, **_k: Any) -> None:
        denied = PolicyDecision("deny", ["r"], [], [], enforcing_rules=["r"])
        raise PolicyForbiddenError("denied by a rule", denied)

    async def _replay(*_a: Any, **_k: Any) -> gates.Replay:
        return gates.Replay(hit=idempotency.CacheHit(200, {}, {}))

    if outcome == "refused-by-policy":
        monkeypatch.setattr(gates, "policy", _deny)
    else:
        monkeypatch.setattr(gates, "idempotency_check", _replay)
    app_env.ran.clear()
    if transport == "http":
        answered = _post(app_env, op, body, contract._token(op.required_role)).status_code
        assert answered == (403 if outcome == "refused-by-policy" else 200)
    else:
        result = contract._mcp(op, body, op.required_role)["result"]
        assert result["isError"] is (outcome == "refused-by-policy")
    (row,) = rows
    code = "POLICY_FORBIDDEN" if outcome == "refused-by-policy" else ""
    assert (row.success, row.error_code) == (outcome == "replayed", code)
    assert _tenant(row) == (contract.ORG, "-")
    assert app_env.ran == []


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_the_trace_row_of_a_refused_code_call_names_what_its_ledger_row_names(
    env: tuple[contract._Env, list[Any]], monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when the trace row of a `code.*` call refused at validation names an org, a
    namespace, an agent or a user its ledger row does not name, holds the digest of a
    query the ledger row holds no argument of, or stores as `consumer` a value that is
    no consumer."""
    app_env, rows = env
    traced: list[dict[str, Any]] = []
    monkeypatch.setattr(code_common, "schedule_code_trace", lambda **kw: traced.append(kw))
    op = OPERATIONS_BY_NAME["code.search"]
    plain = {**contract._body(op), "agent": "a", "user_id": "u"}
    assert plain["query"]

    def refuse(body: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        """The ledger row and the trace row `body` leaves with a `top_k` of the wrong type."""
        rows.clear()
        traced.clear()
        call = {**body, "top_k": "many"}
        if transport == "http":
            assert _post(app_env, op, call, "tok-viewer").status_code == 422
        else:
            assert contract._mcp(op, call, Role.VIEWER)["result"]["isError"] is True
        (row,) = rows
        assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
        (trace,) = traced
        return row, trace

    def _names(trace: dict[str, Any]) -> tuple[str, str, str, str]:
        return trace["org"], trace["ns"], trace["agent"], trace["user_id"]

    # A label and a consumer the ledger row does not take.
    row, trace = refuse({**plain, "agent": "a" * 2000, "user_id": 7, "consumer": ["c"]})
    assert _names(trace) == (row.org, row.namespace, row.agent, row.user_id)
    assert _names(trace) == (contract.ORG, contract.NAMESPACE, "-", "-")
    assert (trace["consumer"], trace["query"], trace["args"]) == ("", "", {})

    # A namespace past its bound. Both transports refuse it before validation
    # (`arg_check.unservable_name`): over HTTP the ledger row takes no argument and no
    # trace row is written. `contract._mcp` calls the tool below the MCP check, so only
    # the MCP case reaches the validation trace.
    past_bound = {**plain, "namespace": "n" * 150}
    if transport == "http":
        rows.clear()
        traced.clear()
        assert _post(app_env, op, past_bound, "tok-viewer").status_code == 422
        (row,) = rows
        assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
        assert (row.org, row.namespace, row.agent, row.user_id) == (contract.ORG, "-", "-", "-")
        assert traced == []
    else:
        row, trace = refuse(past_bound)
        assert _names(trace) == (row.org, row.namespace, row.agent, row.user_id)
        assert _names(trace) == (contract.ORG, "-", "a", "u")
        assert trace["query"] == ""

    # Every field within its bound.
    row, trace = refuse({**plain, "consumer": "c"})
    assert _names(trace) == (row.org, row.namespace, row.agent, row.user_id)
    assert _names(trace) == (contract.ORG, contract.NAMESPACE, "a", "u")
    assert trace["consumer"] == "c" and trace["query"].startswith("sha256:")

    # No org: the token's.
    row, trace = refuse({k: v for k, v in plain.items() if k != "org"})
    assert trace["org"] == row.org == contract.ORG


@pytest.mark.parametrize("row_of", ["mcp.initialize", "loom_activate"])
def test_a_connection_row_is_filed_under_the_connections_defaults(
    env: tuple[contract._Env, list[Any]], monkeypatch: pytest.MonkeyPatch, row_of: str
) -> None:
    """Fails when a row the MCP transport files for a connection names another org,
    namespace or agent than the connection's defaults, or holds the text of an agent
    default that is no string or is longer than 1,024 characters. No gate admitted a
    connection, so a scope its request holds is not the row's: the case records one by
    hand before the row is built, to hold the builder to that.

    Fails too when the row is built from an argument: the defaults are its identity and
    nothing else, so its `args` hold no digest, which a restricted namespace keeps of a
    row's arguments."""
    _, rows = env
    defaults: dict[str, Any] = {"org": "o", "namespace": "n", "agent": "a"}

    async def _defaults(*_a: Any, **_k: Any) -> dict[str, Any]:
        bag = request_work.current()
        assert bag is not None
        bag.admitted = ("another-org", "another-namespace")
        return defaults

    async def _primer(*_a: Any, **_k: Any) -> str:
        return "primer"

    class _Restricted:
        def is_restricted_cached(self, org: str, namespace: str) -> bool:
            return True

    monkeypatch.setattr(mcp_primer, "_caller_defaults", _defaults)
    monkeypatch.setattr(mcp_primer, "_loom_primer_text", _primer)
    monkeypatch.setattr(event_args, "directory", _Restricted)

    async def _after_an_admitted_call() -> None:
        request_work.begin()
        if row_of == "mcp.initialize":
            await mcp_primer._emit_initialize_event(None, "client")
        else:
            await mcp_primer._render_primer_and_emit(None, "client", row_of)

    def _row() -> Any:
        rows.clear()
        asyncio.run(_after_an_admitted_call())
        (row,) = rows
        assert (row.operation, row.success) == (row_of, True)
        return row

    row = _row()
    assert (row.org, row.namespace, row.agent) == ("o", "n", "a")
    assert "_sha256" not in row.args
    for agent in (["text-canary"], 7, "a" * (ROW_NAME_CHARS + 1)):
        defaults["agent"] = agent
        row = _row()
        assert (row.org, row.namespace, row.agent) == ("o", "n", "-")


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_the_mentor_hint_is_keyed_on_the_rows_tenant_and_agent(
    env: tuple[contract._Env, list[Any]], monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when the mentor hint of a call to an op whose input has no `namespace` field
    is keyed on another org, namespace or agent than its ledger row names: the row's
    org, no namespace and the row's agent."""
    app_env, rows = env
    op = OPERATIONS_BY_NAME["memory.update_by_id"]
    assert "namespace" not in op.input_model.model_fields
    keyed: list[tuple[str, str, str]] = []

    def _hint(*_a: Any, org: str, namespace: str, agent: str, **_k: Any) -> None:
        keyed.append((org, namespace, agent))

    monkeypatch.setattr(mentor, "call_hint", _hint)
    body = {**contract._body(op), "namespace": contract.NAMESPACE, "agent": "a"}
    if transport == "http":
        assert _post(app_env, op, body, contract._token(op.required_role)).status_code == 200
    else:
        assert contract._mcp(op, body, op.required_role)["result"]["isError"] is False
    (row,) = rows
    assert _tenant(row) == (contract.ORG, "-")
    assert keyed == [(row.org, "", row.agent)]
    assert row.agent == "a"
