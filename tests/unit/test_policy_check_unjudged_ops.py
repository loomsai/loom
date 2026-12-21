"""`policy.check` says when no call to an operation is judged by a namespace's history
rules, and a rule in the answers of `policy.set` and `policy.list` names the entries of its
`actions` that judge no call.

The real `policy.check`, `policy.list` and `policy.set` run behind the real router and MCP
dispatch (`tests.unit.nesting_transports`) with their own handlers, over a stand-in rule
store, trace and emitter. The deployment enforces, and `(o, n)` holds one rule on every op
that denies each call it applies to, unless a case stores others."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

import server.auth.bearer as bearer_mod
from server.core.errors import register_exception_handler
from server.identity.app import history_policy, policy_gate
from server.identity.store import policy as policy_repo
from server.insights.app import mentor
from server.operations.base import Operation, Role
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import gates
from tests.unit.nesting_transports import Transports, wire

_SCOPE = {"org": "o", "namespace": "n"}
_TRANSPORTS = ("http", "mcp")
# A count is never below zero, so a `forbid` rule on this leaf denies every call it
# applies to.
_ALWAYS = {
    "op": "count_within",
    "within": "1h",
    "operation": ["memory.set"],
    "cmp": "gte",
    "value": 0,
}
# An operation no call of which a namespace's rules judge, and why.
_UNJUDGED = {
    "policy.set": "the gate never applies to `policy.*`",
    "ops.health": "nor to `ops.*`",
    "admin.users": "the role gate checks no namespace and the handler asks no rule",
    "org.delete": "the same",
    "erasure.request": "the same",
    "help.search": "the same",
    "namespace.list_mine": "the op takes no namespace",
    "no.such_op": "no op has the name",
}
_JUDGED = ("memory.delete", "memory.get_by_id")  # at the gate, and in its handler


def _row(policy_id: str, actions: list[str]) -> dict[str, Any]:
    """A stored rule that denies every call it applies to, in the deployment's mode."""
    return {
        "policy_id": policy_id,
        "effect": "forbid",
        "actions": actions,
        "condition": json.dumps(_ALWAYS),
        "description": "",
        "enabled": True,
        "mode": "inherit",
        "created_by": "alice",
    }


@dataclasses.dataclass
class _Stores:
    """The stand-in rule store, trace and emitter, and what each was asked."""

    rows: dict[str, dict[str, Any]]  # the rules of `(o, n)`, by policy id
    read: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    written: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    flushes: int = 0
    statements: list[dict[str, Any]] = dataclasses.field(default_factory=list)

    async def query_all(self, _sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.statements.append(dict(params or {}))
        return [{"protected_history": 0, "n": 0}]

    def leaves(self) -> list[dict[str, Any]]:
        """The statements of a rule's leaves, which are bound to a window: the client
        receives other statements of a request too."""
        return [bound for bound in self.statements if "p_secs" in bound]

    def asked(self) -> tuple[int, int, int]:
        """How many rule reads, flushes and leaf statements the stand-ins saw."""
        return len(self.read), self.flushes, len(self.leaves())


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Stores]:
    held = _Stores(rows={"no-calls-here": _row("no-calls-here", ["*"])})

    async def _list(org: str, namespace: str, **_: Any) -> list[dict[str, Any]]:
        held.read.append((org, namespace))
        if (org, namespace) != ("o", "n"):
            return []
        return [held.rows[policy_id] for policy_id in sorted(held.rows)]

    async def _get(org: str, namespace: str, policy_id: str, **_: Any) -> dict[str, Any] | None:
        return held.rows.get(policy_id) if (org, namespace) == ("o", "n") else None

    async def _upsert(row: dict[str, Any], **_: Any) -> None:
        held.written.append(row)
        held.rows[row["policy_id"]] = row

    async def _flushed() -> None:
        held.flushes += 1

    async def _nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(settings, "policy_mode", "enforce")
    monkeypatch.setattr(policy_repo, "list_rules", _list)
    monkeypatch.setattr(policy_repo, "get_rule_row", _get)
    monkeypatch.setattr(policy_repo, "upsert_rule", _upsert)
    monkeypatch.setattr(policy_repo, "insert_decision", _nothing)
    monkeypatch.setattr("server.core.ch.get_client", lambda: held)
    monkeypatch.setattr(
        "server.observability.events.get_emitter", lambda: SimpleNamespace(flush_now=_flushed)
    )
    # A served `policy.set` writes its op audit row.
    monkeypatch.setattr("server.observability.audit.emit_unawaited", _nothing)
    monkeypatch.setattr(mentor, "call_hint", lambda *_a, **_k: None)
    history_policy.invalidate()
    yield held
    history_policy.invalidate()


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch, stores: _Stores) -> Transports:
    """The three ops behind both transports, for an admin of `(o, n)`."""
    ops = [OPERATIONS_BY_NAME[name] for name in ("policy.check", "policy.list", "policy.set")]
    wired = wire(monkeypatch, ops)
    register_exception_handler(wired.app)
    wired.auth = dataclasses.replace(wired.auth, roles=(Role.ADMIN,))
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(return_value=wired.auth))
    return wired


def _send(
    served: Transports, transport: str, op: str, body: dict[str, Any]
) -> tuple[int | None, dict[str, Any]]:
    """The call's status and answer: over HTTP the response's and its body (the `detail`
    of a refusal), over MCP 200 or a refusal's `status`, and the structured content."""
    operation = OPERATIONS_BY_NAME[op]
    if transport == "http":
        response = served.post(operation, body)
        said = response.json()
        refused = response.status_code != 200
        return response.status_code, said["detail"] if refused else said
    result = served.call(operation, body)
    content = result.get("structuredContent") or {}
    return (content.get("status") if result["isError"] else 200), content


def _asked(op: Operation) -> bool:
    """Whether the rules are asked for any call of `op` by one of the two places that
    ask them: the transports' gate, under the namespace the role gate checks
    (`gates.authz_target`: the one the call names, else the op's plane default), or the
    op's handler once it holds the row (`policy_gate.HANDLER_ASKS`). `policy.*` and
    `ops.*` are asked for by neither."""
    named = "n" if "namespace" in op.input_model.model_fields else None
    checked = gates.authz_target(op, org="o", namespace=named, auth=None).namespace
    exempt = op.name.startswith(("policy.", "ops."))
    return (op.name in policy_gate.HANDLER_ASKS or checked is not None) and not exempt


def test_judges_agrees_with_the_gate_and_the_handlers_for_every_op(
    scalar_code_repo: dict[str, Any],
) -> None:
    """Fails when `policy_gate.judges` answers for a registered op other than what the
    two places that ask the rules do (`_asked`), on a deployment that sets a code
    namespace, where a code call that names none is checked under it. `policy.check`
    would then call an op judged that no rule judges, or the reverse."""
    assert policy_gate.HANDLER_ASKS <= set(OPERATIONS_BY_NAME)
    for op in ALL_OPERATIONS:
        assert policy_gate.judges(op) is _asked(op), op.name
    for name in _UNJUDGED:
        assert policy_gate.judges(OPERATIONS_BY_NAME.get(name)) is False, name
    for name in (*_JUDGED, "code.why"):
        assert policy_gate.judges(OPERATIONS_BY_NAME[name]) is True, name


def test_the_case_for_every_op_names_a_code_op_that_takes_no_namespace(
    scalar_code_repo: dict[str, Any],
) -> None:
    """Fails when the case above would pass a code op whose input has no `namespace`
    field and whose namespace the role gate checks: the gate asks the rules for it under
    the deployment's code namespace, which `judges` has no clause for while no
    registered op is one. The op here stands in for one added to the registry."""

    class _NamesNoNamespace(BaseModel):
        org: str | None = None

    added = dataclasses.replace(
        OPERATIONS_BY_NAME["code.search"], name="code.stand_in", input_model=_NamesNoNamespace
    )
    assert not added.skip_namespace_authz
    assert _asked(added) is True
    assert policy_gate.judges(added) is not _asked(added)


@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("operation", sorted(_UNJUDGED))
def test_policy_check_says_no_call_is_judged(
    served: Transports, stores: _Stores, transport: str, operation: str
) -> None:
    """Fails when `policy.check` answers `deny` for an operation no call of which a
    namespace's rules judge, or reads a rule, flushes the trace or runs a leaf for it:
    the stored rule on every op refuses no call to that operation."""
    status, said = _send(served, transport, "policy.check", {**_SCOPE, "operation": operation})
    assert status == 200
    assert (said["judged"], said["decision"], said["would_enforce"]) == (False, "allow", False)
    assert (said["determining_rules"], said["errors"], said["rules"]) == ([], [], [])
    assert (said["latency_ms"], said["mode"]) == (0, "enforce")
    op = OPERATIONS_BY_NAME.get(operation)
    # Whether the operation writes, as for any op; over MCP a null field is left out.
    assert said.get("write_shaped") == (policy_gate.is_write_shaped(op) if op else None)
    assert stores.asked() == (0, 0, 0)


@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("operation", _JUDGED)
def test_policy_check_judges_an_op_the_gate_or_its_handler_asks_for(
    served: Transports, stores: _Stores, transport: str, operation: str
) -> None:
    """Fails when `policy.check` stops evaluating the rules for an operation the
    transports' gate or its own handler asks them for, or does not say it is judged."""
    status, said = _send(served, transport, "policy.check", {**_SCOPE, "operation": operation})
    assert status == 200
    assert (said["judged"], said["decision"], said["would_enforce"]) == (True, "deny", True)
    assert said["determining_rules"] == ["no-calls-here"]
    assert stores.asked() == (1, 1, 1)


@pytest.mark.parametrize("transport", _TRANSPORTS)
def test_policy_check_refuses_a_rule_that_does_not_parse_for_any_op(
    served: Transports, stores: _Stores, transport: str
) -> None:
    """Fails when a candidate rule that does not parse is accepted because the operation
    is one no call of which is judged: the candidate rules are parsed first."""
    unparsed = {**_row("candidate", ["org.delete"]), "condition": {"op": "no-such-leaf"}}
    body = {**_SCOPE, "operation": "org.delete", "rules": [unparsed]}
    status, said = _send(served, transport, "policy.check", body)
    assert status == 422
    assert said["code"] == "VALIDATION_FAILED"
    assert stores.asked() == (0, 0, 0)


@pytest.mark.parametrize(
    ("actions", "unjudged"),
    [
        (["*"], []),
        (["org.delete"], ["org.delete"]),
        (["policy.*", "ops.health"], ["policy.*", "ops.health"]),
        (["no.such_op"], ["no.such_op"]),
        (["org.*", "memory.delete"], ["org.*"]),
    ],
)
def test_a_rules_answer_names_the_actions_that_judge_no_call(
    served: Transports, stores: _Stores, actions: list[str], unjudged: list[str]
) -> None:
    """Fails when the rule `policy.set` answers does not name, in their order, the entries
    of its `actions` that match no operation a call of which is judged, or when such a
    rule is refused or stored otherwise than as it was sent."""
    stores.rows.clear()
    body = {
        **_SCOPE,
        "policy_id": "r1",
        "effect": "forbid",
        "actions": actions,
        "condition": _ALWAYS,
    }
    status, said = _send(served, "http", "policy.set", body)
    assert status == 200
    assert said["rule"]["actions"] == actions
    assert said["rule"]["unjudged_actions"] == unjudged
    (stored,) = stores.written
    assert (stored["policy_id"], stored["actions"]) == ("r1", actions)
    assert "unjudged_actions" not in stored


@pytest.mark.parametrize("transport", _TRANSPORTS)
def test_policy_list_carries_the_note_over_http_and_mcp(
    served: Transports, stores: _Stores, transport: str
) -> None:
    """Fails when `policy.list` leaves the note off a stored rule: the note is computed
    for the rule as answered, so a rule stored without one carries it too."""
    stores.rows["mixed"] = _row("mixed", ["org.*", "memory.delete"])
    status, said = _send(served, transport, "policy.list", _SCOPE)
    assert status == 200
    # Over MCP an empty list inside a rule is left out.
    noted = {rule["policy_id"]: rule.get("unjudged_actions", []) for rule in said["rules"]}
    assert noted == {"mixed": ["org.*"], "no-calls-here": []}
    if transport == "http":
        assert all("unjudged_actions" in rule for rule in said["rules"])
