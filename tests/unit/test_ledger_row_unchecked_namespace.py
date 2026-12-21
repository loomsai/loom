"""The ledger row of a call to an op that names a namespace the gate does not check is
filed in that namespace once the op's handler has admitted the caller on it. Until then
it is filed under no namespace and keeps, of the call's arguments, only the measurements,
counts, flags, modes and fixed words (`event_args.UNPLACED_ROW_KEYS`): no text-class
argument, no key, id, path or other name, and an empty `memory_key` column. So is the
row of a code op that skips the check and names no namespace. The mentor is handed the
namespace the row is filed in, and the namespace rate tier is drawn only for a namespace
the gate authorized.

Probe ops that declare `namespace` run behind the real router and MCP dispatch
(`tests.unit.nesting_transports`). Two skip the gate's namespace check: the handler of
one calls the real `authz.row_in_scope` with `files_row`, the handler of the other checks
nothing. The gate checks the namespace of a third. `memory.copy_to` runs there behind a
handler that makes the real handler's two checks. The token reads namespace `n` of org
`o`, and no namespace is restricted unless a case says otherwise."""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
from datetime import datetime
from types import SimpleNamespace, UnionType
from typing import Any, Literal, Union, get_args, get_origin

import pytest
from pydantic import BaseModel

from server.auth import authz
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.code.app import repo_scope
from server.core import ratelimit, request_work
from server.core.errors import AuthInsufficientError, register_exception_handler
from server.identity.app.policy_gate import PolicyForbiddenError
from server.identity.domain.policy_rules import PolicyDecision
from server.insights.app import mentor
from server.observability import event_args
from server.observability.event_args import IDENTIFIER_KEYS, TEXT_KEYS, UNPLACED_ROW_KEYS
from server.operations import registry
from server.operations.base import Operation, Role
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import gates
from server.transport._common import (
    NAMESPACE_FIELDS,
    gate_resolves_no_checked_namespace,
    names_unchecked_namespace,
)
from server.transport.mcp_op import is_hidden
from tests.unit.nesting_transports import Transports, probe, wire
from tests.unit.test_ledger_row_handler_namespace import (
    _authz_without_a_store,
    _Directory,
    _tenant,
    _text_entries,
)

_TEXT = "text-canary"
_DIGEST = f"/{len(_TEXT)}"  # a text-class entry is `sha256:<16 hex>/<length>`

# The code ops that skip the gate's namespace check and declare no `namespace` field.
_CODE_OPS_NAMING_NONE = (
    "code.draft_targets",
    "code.repo.add",
    "code.repo.remote_branches",
    "code.repo_group.delete",
    "code.repo_group.list",
    "code.repo_group.set",
    "code.session_timeline",
)
# The two of them that take a text-class argument, each with a call that sends it, and
# the one MCP serves, which declares none: its call sends one the op does not declare.
_CODE_CALLS: dict[str, tuple[dict[str, Any], str]] = {
    "code.repo_group.set": (
        {"repo_group": "g", "members": ["m", "m2"], "description": _TEXT},
        "description",
    ),
    "code.repo.remote_branches": ({"org": "o", "repo": "r", "query": _TEXT}, "query"),
    "code.repo_group.list": ({"description": _TEXT}, "description"),
}


_KEY = "key-canary"
_COPY = OPERATIONS_BY_NAME["memory.copy_to"]


class _Named(BaseModel):
    org: str
    namespace: str
    agent: str = "-"
    description: str = ""
    memory_key: str = ""
    limit: int = 0


class _Out(BaseModel):
    found: bool = True


def _naming(namespace: str) -> dict[str, Any]:
    return {"org": "o", "namespace": namespace, "agent": "a", "description": _TEXT}


def _keyed(namespace: str, limit: int = 7) -> dict[str, Any]:
    """A call by key: it names a key of the namespace and sends a count."""
    return {**_naming(namespace), "memory_key": _KEY, "limit": limit}


def _copy(to: str) -> dict[str, Any]:
    """A copy of a key of namespace `n` into the namespace `to`."""
    return {
        "from_org": "o",
        "from_namespace": "n",
        "memory_key": _KEY,
        "to_namespace": to,
        "target_key": "copy-canary",
        "rationale": _TEXT,
    }


@dataclasses.dataclass
class _Env:
    wired: Transports
    rows: list[Any]
    asked: list[dict[str, Any]]  # the keywords each call asked the mentor with
    checks: Operation  # the handler asks `row_in_scope` for the namespace the call names
    unchecked: Operation  # the handler checks no role on the namespace the call names
    gated: Operation  # the gate checks the caller's role on the namespace the call names
    copies: Operation  # `memory.copy_to`: the handler checks the source, then the destination


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> _Env:
    rows: list[Any] = []
    asked: list[dict[str, Any]] = []

    async def _check(inp: Any) -> _Out:
        admitted = await authz.row_in_scope(inp.org, inp.namespace, Role.VIEWER, files_row=True)
        return _Out(found=admitted)

    async def _served(_inp: Any) -> _Out:
        return _Out()

    async def _copied(inp: Any) -> _Out:
        # The two checks of `handle_memory_copy_to`, in its order, at the token's role.
        if not await authz.row_in_scope(inp.from_org, inp.from_namespace, Role.VIEWER):
            raise AuthInsufficientError(f"cannot read {inp.from_org}/{inp.from_namespace}")
        if not await authz.row_in_scope(
            inp.from_org, inp.to_namespace, Role.VIEWER, files_row=True
        ):
            raise AuthInsufficientError(f"cannot write {inp.from_org}/{inp.to_namespace}")
        return _Out()

    def _hint(_op: str, _arguments: Any, _result: Any, **kw: Any) -> None:
        asked.append(kw)

    _authz_without_a_store(monkeypatch)
    monkeypatch.setattr(event_args, "directory", lambda: _Directory())
    monkeypatch.setattr(mentor, "call_hint", _hint)
    probes = {
        "checks": probe("test.checks_namespace", _Named, _Out, _check),
        "unchecked": probe("test.checks_nothing", _Named, _Out, _served),
    }
    ops = {k: dataclasses.replace(op, skip_namespace_authz=True) for k, op in probes.items()}
    ops["gated"] = probe("test.gate_checks_namespace", _Named, _Out, _served)
    code_ops = [
        dataclasses.replace(
            OPERATIONS_BY_NAME[name], handler=_served, output_model=_Out, audit=False
        )
        for name in _CODE_CALLS
    ]
    # The token is a viewer, so the role gate admits the copy at that role.
    copies = dataclasses.replace(
        _COPY, handler=_copied, output_model=_Out, audit=False, required_role=Role.VIEWER
    )
    wired = wire(monkeypatch, [*ops.values(), *code_ops, copies], rows)
    register_exception_handler(wired.app)
    for op in ops.values():
        monkeypatch.setitem(registry.OPERATIONS_BY_NAME, op.name, op)
    return _Env(wired=wired, rows=rows, asked=asked, copies=copies, **ops)


def _a_code_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deployment's code namespace is `codens` of org `o`, set by the operator alone."""
    monkeypatch.setattr(settings, "code_org", "o")
    monkeypatch.setattr(settings, "code_namespace", "codens")
    monkeypatch.setattr(settings, "code_self_service_enabled", False)


def _serve(env: _Env, op: Operation, body: dict[str, Any], transport: str, key: str = "") -> Any:
    """`body` sent to `op` over `transport` and served: the one more row it left."""
    before = len(env.rows)
    if transport == "http":
        assert env.wired.post(op, body, key).status_code == 200
    else:
        assert env.wired.call(op, body, key)["isError"] is False
    (row,) = env.rows[before:]
    assert (row.success, row.transport) == (True, transport)
    return row


def _refused(
    env: _Env, op: Operation, body: dict[str, Any], transport: str, code: str, key: str = ""
) -> Any:
    """`body` sent to `op` over `transport` and refused with `code`: the one more row it
    left."""
    before = len(env.rows)
    if transport == "http":
        assert env.wired.post(op, body, key).status_code >= 400
    else:
        assert env.wired.call(op, body, key)["isError"] is True
    (row,) = env.rows[before:]
    assert (row.success, row.error_code, row.transport) == (False, code, transport)
    return row


def _handed(env: _Env) -> tuple[str, str, str]:
    """The org, namespace and session key the one call since the last read handed the
    mentor."""
    (asked,) = env.asked
    env.asked.clear()
    return asked["org"], asked["namespace"], asked["session_key"]


def _admitted_scope(
    op: Operation, auth: AuthInfo, *, org: str | None = None, namespace: str | None = None
) -> tuple[str, str] | None:
    """The scope the gate admits a call of `op` under, for the org and namespace it names."""

    def request() -> tuple[str, str] | None:
        request_work.begin()
        gates._note_admitted(gates.authz_target(op, org=org, namespace=namespace, auth=auth))
        return request_work.admitted_scope()

    return contextvars.copy_context().run(request)


def test_the_gate_admits_an_op_that_skips_its_namespace_check_under_no_namespace(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The admitted scope names a namespace only where the gate checked the caller's role
    on it. Fails when a call to an op that skips the namespace check is admitted under the
    namespace it names, or a code op of that kind that names none under the deployment's
    code namespace; or when an op the gate checks is admitted under no namespace."""
    _a_code_namespace(monkeypatch)
    alice = env.wired.auth
    assert _admitted_scope(env.unchecked, alice, org="o", namespace="other") == ("o", "-")
    for name in ("code.repos", *_CODE_OPS_NAMING_NONE):
        op = OPERATIONS_BY_NAME[name]
        assert op.skip_namespace_authz, name
        assert _admitted_scope(op, alice) == ("o", "-"), name
    assert _admitted_scope(OPERATIONS_BY_NAME["code.search"], alice) == ("o", "codens")
    assert _admitted_scope(OPERATIONS_BY_NAME["memory.get"], alice, org="o", namespace="n") == (
        "o",
        "n",
    )


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_call_the_handler_admitted_is_filed_in_the_namespace_it_named(
    env: _Env, transport: str
) -> None:
    """Fails when the row of a served call to an op that skips the gate's namespace check,
    whose handler admitted the caller on the namespace the call names, is filed outside
    that namespace or loses the digest of its text; or when the mentor is handed another
    namespace than the row is filed in."""
    row = _serve(env, env.checks, _naming("n"), transport)
    assert (_tenant(row), row.agent) == (("o", "n"), "a")
    assert row.args["description"].startswith("sha256:")
    assert row.args["description"].endswith(_DIGEST)
    assert _handed(env) == ("o", "n", "o/n/a")


def _is_unplaced(row: Any) -> None:
    """The row is under no namespace, with the agent the call sent and no text."""
    assert (_tenant(row), row.agent) == (("o", "-"), "a")
    assert _text_entries(row) == []


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_call_no_check_admitted_names_no_namespace_and_holds_no_text(
    env: _Env, transport: str
) -> None:
    """Fails when the row of a call to an op that skips the gate's namespace check, whose
    handler admitted the caller on no namespace (its check refused, it makes none, or the
    call was answered from a stored result), names a namespace, loses the agent the call
    sent or holds a text-class entry; or when the mentor is handed a namespace for it, or
    a session key that holds the name the call sent."""
    for op, namespace in ((env.checks, "other"), (env.unchecked, "other"), (env.unchecked, "n")):
        _is_unplaced(_serve(env, op, _naming(namespace), transport))
        assert _handed(env) == ("o", "", "o/-/a"), (op.name, namespace)
    # A keyed call is filed where its handler's check placed it, and its replay, which
    # runs no handler, under no namespace.
    first = _serve(env, env.checks, _naming("n"), transport, key=f"key-{transport}")
    assert _tenant(first) == ("o", "n")
    _is_unplaced(_serve(env, env.checks, _naming("n"), transport, key=f"key-{transport}"))
    # A call refused before the gate admitted it: its body fails validation.
    unread = {**_naming("n"), "limit": "not-a-number"}
    assert _text_entries(_refused(env, env.checks, unread, transport, "VALIDATION_FAILED")) == []


def _names(row: Any) -> list[str]:
    """What a row holds of the names a call sent: its `memory_key` column, and each entry
    of its `args` outside the keys a row no check placed keeps."""
    held = sorted((IDENTIFIER_KEYS | TEXT_KEYS) & set(row.args) - UNPLACED_ROW_KEYS)
    return [*(["memory_key column"] if row.memory_key else []), *held]


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_row_no_check_placed_holds_no_name_of_what_a_namespace_holds(
    env: _Env, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when the row of a call by key to an op that skips the gate's namespace check,
    filed with no handler's check having placed it (a stored answer replayed, a key sent
    again with another body, a call the history policy refuses), holds the key in its
    `memory_key` column or in its `args`, or loses the count the call sent; or when the
    row the handler's check placed loses the key."""
    key = f"key-{transport}"
    placed = _serve(env, env.checks, _keyed("n"), transport, key=key)
    assert _tenant(placed) == ("o", "n")
    assert placed.args["memory_key"] == _KEY and placed.args["limit"] == "7"
    assert placed.memory_key == (_KEY if transport == "http" else "")  # MCP writes no column
    replayed = _serve(env, env.checks, _keyed("n"), transport, key=key)
    reused = _refused(env, env.checks, _keyed("n", 8), transport, "IDEMPOTENT_CONFLICT", key)

    async def _deny(*_a: Any, **_k: Any) -> None:
        denied = PolicyDecision("deny", ["rule-canary"], [], [], enforcing_rules=["rule-canary"])
        raise PolicyForbiddenError("denied by policy rule-canary on o/n", denied)

    monkeypatch.setattr(gates, "policy", _deny)
    denied = _refused(env, env.checks, _keyed("n", 9), transport, "POLICY_FORBIDDEN")
    for row, limit in ((replayed, "7"), (reused, "8"), (denied, "9")):
        assert _tenant(row) == ("o", "-"), row.error_code
        assert _names(row) == [], row.error_code
        assert row.args["limit"] == limit, row.error_code


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_row_in_a_namespace_the_gate_checked_keeps_the_names_the_call_sent(
    env: _Env, transport: str
) -> None:
    """Fails when the row of a call to an op whose namespace the gate checks, or the row
    of its replay, which no handler's check placed, loses the key or the text digest the
    call sent: the rule for a row no check placed is for the ops whose namespace the gate
    does not decide."""
    assert not gate_resolves_no_checked_namespace(env.gated)
    for _ in ("served", "replayed"):
        row = _serve(env, env.gated, _keyed("n"), transport, key=f"gated-{transport}")
        assert _tenant(row) == ("o", "n")
        assert row.args["memory_key"] == _KEY and row.args["limit"] == "7"
        assert row.args["description"].endswith(_DIGEST)
        assert row.memory_key == (_KEY if transport == "http" else "")


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_copy_is_filed_in_the_namespace_it_writes_to_once_its_check_admits_the_caller(
    env: _Env, transport: str
) -> None:
    """Fails when the row of a copy refused at its destination check, which no check
    placed, names a namespace or holds the source namespace, the source or destination
    key or the digest of its rationale; or when the row of a copy the destination check
    admitted is filed outside the namespace it writes to or loses one of them; or when
    the mentor is handed another namespace than that row is filed in."""
    assert names_unchecked_namespace(_COPY) and "namespace" not in _COPY.input_model.model_fields
    refused = _refused(env, env.copies, _copy("other"), transport, "AUTH_INSUFFICIENT")
    assert _tenant(refused) == ("o", "-")
    assert _names(refused) == []
    assert env.asked == []
    row = _serve(env, env.copies, _copy("n"), transport)
    assert _tenant(row) == ("o", "n")
    assert (row.args["from_namespace"], row.args["memory_key"]) == ("n", _KEY)
    assert row.args["target_key"] == "copy-canary" and row.args["rationale"].endswith(_DIGEST)
    assert _handed(env)[:2] == ("o", "n")


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_the_error_of_a_row_no_check_placed_keeps_its_code_and_class_and_no_message(
    env: _Env, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when the row of a call the gate admitted and then refused, to an op whose
    namespace the gate does not decide and that no handler's check placed, holds the
    refusal's message, which can name a namespace, a rule or a value the call sent, or
    loses the refusal's code or class; or when the caller is not told the message; or
    when the row of such a refusal in a namespace the gate checked loses its message."""
    # A refusal at the handler's own check, which names the namespace it refused.
    refused = _refused(env, env.copies, _copy("other"), transport, "AUTH_INSUFFICIENT")
    assert _tenant(refused) == ("o", "-")
    assert refused.args["error_class"] == "AuthInsufficientError"
    assert "error" not in refused.args
    told = "denied by policy rule-canary on o/vault-canary"

    async def _deny(*_a: Any, **_k: Any) -> None:
        denied = PolicyDecision("deny", ["rule-canary"], [], [], enforcing_rules=["rule-canary"])
        raise PolicyForbiddenError(told, denied)

    monkeypatch.setattr(gates, "policy", _deny)
    row = _refused(env, env.unchecked, _naming("vault-canary"), transport, "POLICY_FORBIDDEN")
    assert _tenant(row) == ("o", "-")
    assert row.args["error_class"] == "PolicyForbiddenError"
    assert "error" not in row.args
    assert not [v for v in row.args.values() if "canary" in v]
    kept = _refused(env, env.gated, _naming("n"), transport, "POLICY_FORBIDDEN")
    assert _tenant(kept) == ("o", "n")
    assert (kept.args["error_class"], kept.args["error"]) == ("PolicyForbiddenError", told)
    # The caller is answered with the message either way.
    if transport == "http":
        answer = env.wired.post(env.unchecked, _naming("vault-canary"))
        assert answer.status_code == 403 and told in answer.text
    else:
        answer = env.wired.call(env.unchecked, _naming("vault-canary"))
        assert answer["isError"] is True and told in str(answer)


@pytest.mark.parametrize("transport", ["http", "mcp"])
@pytest.mark.parametrize("restricted", [True, False])
@pytest.mark.parametrize("name", sorted(_CODE_CALLS))
def test_a_code_op_that_names_no_namespace_is_filed_under_none_without_text(
    env: _Env, monkeypatch: pytest.MonkeyPatch, name: str, restricted: bool, transport: str
) -> None:
    """Fails when the row of a code op that skips the gate's namespace check and declares
    no `namespace` field is filed in the deployment's code namespace, or holds its
    text-class argument (`description`, `query`), whether or not that namespace is
    restricted, over either transport. MCP refuses the ops it does not serve, and the row
    of that refusal is filed the same way."""
    _a_code_namespace(monkeypatch)
    directory = _Directory(("o", "codens")) if restricted else _Directory()
    monkeypatch.setattr(event_args, "directory", lambda: directory)
    body, text = _CODE_CALLS[name]
    op = OPERATIONS_BY_NAME[name]
    if transport == "mcp" and is_hidden(name):
        row = _refused(env, op, body, transport, "OP_NOT_ON_MCP")
    else:
        row = _serve(env, op, body, transport)
    assert _tenant(row) == ("o", "-")
    assert text not in row.args
    assert _text_entries(row) == []


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_restricted_namespace_redacts_the_row_filed_in_it_and_no_other(
    env: _Env, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when the row of a call the handler admitted into a restricted namespace holds
    a text-class entry, or loses its digest where the namespace is not restricted; or when
    the row of a call no check admitted differs with the classification of the namespace
    the call names."""
    plain = _serve(env, env.checks, _naming("n"), transport)
    assert plain.args["description"].endswith(_DIGEST)
    monkeypatch.setattr(event_args, "directory", lambda: _Directory(("o", "n")))
    redacted = _serve(env, env.checks, _naming("n"), transport)
    assert _tenant(redacted) == ("o", "n")
    assert _text_entries(redacted) == []

    def _filed(row: Any) -> tuple[Any, ...]:
        return row.org, row.namespace, row.agent, row.args

    for op in (env.checks, env.unchecked):
        monkeypatch.setattr(event_args, "directory", lambda: _Directory())
        unclassified = _serve(env, op, _naming("other"), transport)
        monkeypatch.setattr(event_args, "directory", lambda: _Directory(("o", "other")))
        classified = _serve(env, op, _naming("other"), transport)
        _is_unplaced(classified)
        assert _filed(classified) == _filed(unclassified), op.name


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_both_transports_ask_the_namespace_tier_with_the_target_the_gate_built(
    env: _Env, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when a transport asks the namespace rate tier with another target than the
    gate built: for an op that skips the namespace check, one whose authorized namespace
    is None beside the name the call sent."""
    asked: list[gates.Target] = []

    def _tier(_op: Operation, _auth: Any, target: gates.Target, _traffic: str) -> None:
        asked.append(target)

    monkeypatch.setattr(gates, "rate_limit", _tier)
    _serve(env, env.unchecked, _naming("other"), transport)
    (target,) = asked
    assert (target.org, target.namespace, target.named_namespace) == ("o", None, "other")


_ALICE = AuthInfo(
    subject="alice", org="o", namespaces=("n",), roles=(Role.VIEWER,), is_service_account=True
)
_EVERY_ORG = dataclasses.replace(_ALICE, org="*", namespaces=("*",))


@pytest.mark.parametrize(
    ("auth", "late_org_buckets"),
    [(_ALICE, []), (_EVERY_ORG, [("o", "default")]), (None, [("o", "default")])],
    ids=["a token of the org", "a token of every org", "no token"],
)
def test_the_namespace_tier_is_drawn_only_for_a_namespace_the_gate_authorized(
    monkeypatch: pytest.MonkeyPatch, auth: AuthInfo | None, late_org_buckets: list[Any]
) -> None:
    """Fails when a call to an op that skips the gate's namespace check draws a namespace
    or an actor bucket of the namespace it names, or when its rate refusal names that
    namespace. For such an op the org's bucket is drawn late, once, where the early charge
    could not draw it: for a token of every org, and for a call with no token that names
    a namespace. A call with no token that names no namespace draws none."""
    limiter = ratelimit.Limiter()
    monkeypatch.setattr(ratelimit, "_limiter", limiter)
    monkeypatch.setattr(settings, "ratelimit_actor_fraction", 0.5)  # an actor tier exists

    async def _served(_inp: Any) -> _Out:
        return _Out()

    skips = dataclasses.replace(
        probe("test.checks_nothing", _Named, _Out, _served), skip_namespace_authz=True
    )
    if auth is None:
        unnamed = gates.authz_target(skips, org="o", namespace=None, auth=None)
        assert gates.rate_limit(skips, None, unnamed, "") is None
        assert limiter._org_buckets == {}
    target = gates.authz_target(skips, org="o", namespace="other", auth=auth)
    late = gates.rate_limit(skips, auth, target, "")
    assert (late is not None and late.allowed) is bool(late_org_buckets)
    assert (limiter._ns_buckets, limiter._actor_buckets) == ({}, {})
    assert list(limiter._org_buckets) == late_org_buckets
    if late is not None:
        assert int(late.limit) - int(late.remaining) == 1  # one token of the org's bucket
    message = gates.rate_limited_message(skips, target)
    assert "org 'o'" in message and "other" not in message


def test_a_call_to_an_op_the_gate_checks_draws_its_namespaces_buckets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a call to an op whose namespace the gate checks stops drawing the
    namespace's bucket and the actor's, or when its rate refusal stops naming the
    namespace."""
    limiter = ratelimit.Limiter()
    monkeypatch.setattr(ratelimit, "_limiter", limiter)
    monkeypatch.setattr(settings, "ratelimit_actor_fraction", 0.5)  # an actor tier exists
    get = OPERATIONS_BY_NAME["memory.get"]
    checked = gates.authz_target(get, org="o", namespace="n", auth=_ALICE)
    drawn = gates.rate_limit(get, _ALICE, checked, "")
    assert drawn is not None and drawn.allowed
    assert list(limiter._ns_buckets) == [("o", "n", "memory.read")]
    assert list(limiter._actor_buckets) == [("o", "n", "alice", "memory.read")]
    assert "namespace 'n'" in gates.rate_limited_message(get, checked)


def test_every_identifier_key_is_kept_or_left_out_of_a_row_no_check_placed() -> None:
    """Fails when an identifier key is in neither set, or in both: the keys a row no check
    placed keeps (`event_args.UNPLACED_ROW_KEYS`: measurements, counts, flags, modes and
    fixed words) and the keys listed here, which it leaves out because each names
    something a namespace holds or is a word its writer chose. Whoever adds an identifier
    key decides which."""
    left_out = {
        # Keys.
        "memory_key",
        "target_key",
        "block_key",
        "procedure_key",
        "procedure_keys",
        "procedure_keys_withheld",
        # Ids.
        "memory_id",
        "memory_ids",
        "thread_id",
        "message_id",
        "symbol_id",
        "duplicate_of",
        "read_user_id",
        "run_id_created",
        "trace_run_id",
        # Paths, prefixes, patterns and sources.
        "path",
        "prefix",
        "pattern",
        "locations",
        "source",
        "source_id",
        "source_uri",
        # Names, subjects and entities.
        "name",
        "symbol",
        "tool_name",
        "subject",
        "entity",
        # The source org and namespace of a copy.
        "from_org",
        "from_namespace",
        # Words a writer chose: a tag, a label, a category, a relation, a type, and a
        # version, which is a release's name on the tracker ops.
        "tags",
        "label",
        "category",
        "relation",
        "memory_type",
        "version",
        # The dates a stored row states.
        "observation_date",
        "valid_at",
        # Digests and notes of stored content.
        "content_sha256",
        "sql_digest",
        "extract_prompt_keys",
        "advisories",
    }
    assert UNPLACED_ROW_KEYS <= IDENTIFIER_KEYS
    assert left_out <= IDENTIFIER_KEYS
    assert UNPLACED_ROW_KEYS.isdisjoint(left_out)
    assert sorted(IDENTIFIER_KEYS - UNPLACED_ROW_KEYS - left_out) == []
    assert UNPLACED_ROW_KEYS.isdisjoint(TEXT_KEYS)


def _names_nothing(annotation: Any) -> bool:
    """Whether a field of this type holds a number, a flag, a time or one of a fixed set
    of words, and so no name a caller chose."""
    if annotation in (bool, int, float, datetime, type(None)):
        return True
    origin = get_origin(annotation)
    if origin in (Union, UnionType):
        return all(_names_nothing(member) for member in get_args(annotation))
    return origin is Literal


def test_every_kept_key_of_an_op_whose_namespace_the_gate_does_not_decide_names_nothing() -> None:
    """Fails when an op whose namespace the gate does not decide declares, as free text, a
    field the row no check placed keeps: the key is kept by its name, so such a field
    would put a word its caller chose on a row under no namespace. `consumer` is the
    client's own tag, which the row holds in a column of its own whatever its arguments
    hold. Whoever adds such a field leaves the key out or gives it a closed type."""
    free = sorted(
        f"{op.name}.{name}"
        for op in ALL_OPERATIONS
        if gate_resolves_no_checked_namespace(op)
        for name, field in op.input_model.model_fields.items()
        if name in UNPLACED_ROW_KEYS - {"consumer"} and not _names_nothing(field.annotation)
    )
    assert free == []


def test_every_field_that_names_a_namespace_the_gate_does_not_check_is_listed() -> None:
    """Fails when an op that skips the gate's namespace check declares a field whose name
    ends in `namespace` outside `NAMESPACE_FIELDS`: the op would name a namespace the gate
    does not check and keep its names on a row no check placed. The two copy ops name the
    namespaces they read and write in `from_namespace` and `to_namespace`."""
    unlisted = sorted(
        f"{op.name}.{name}"
        for op in ALL_OPERATIONS
        if op.skip_namespace_authz
        for name in op.input_model.model_fields
        if name.endswith("namespace") and name not in NAMESPACE_FIELDS
    )
    assert unlisted == []
    for name in ("memory.copy_to", "memory.cross_promote"):
        op = OPERATIONS_BY_NAME[name]
        assert names_unchecked_namespace(op) and gate_resolves_no_checked_namespace(op), name
    for name in ("memory.get", "ui.vitals", "help.search"):
        assert not gate_resolves_no_checked_namespace(OPERATIONS_BY_NAME[name]), name


@pytest.mark.parametrize("files_row", [False, True])
def test_a_repository_read_files_the_row_only_for_the_caller_that_asks(
    monkeypatch: pytest.MonkeyPatch, files_row: bool
) -> None:
    """Fails when `readable_repository` called without `files_row`, as a side read of an
    op the gate checks calls it, notes the namespace it read for the call's ledger row;
    or when it notes none for the caller that passes `files_row`."""
    _authz_without_a_store(monkeypatch)
    found = SimpleNamespace(repo_id="r1", code_namespace="n")
    monkeypatch.setattr(repo_scope, "namespace_repo_tag", lambda _org, _namespace: "")
    monkeypatch.setattr(repo_scope, "resolve_repository", lambda _org, _ref: found)
    monkeypatch.setattr(repo_scope, "repo_for_namespace", lambda _org, _namespace: object())

    async def read() -> tuple[str, str] | None:
        set_current_auth(_ALICE)  # in the task's own context
        request_work.begin()
        keyword = {"files_row": True} if files_row else {}
        readable = await repo_scope.readable_repository(
            "o", repo="acme/app", namespace="", **keyword
        )
        assert readable is not None and readable.namespace == "n"
        return request_work.row_namespace()

    assert asyncio.run(read()) == (("o", "n") if files_row else None)
