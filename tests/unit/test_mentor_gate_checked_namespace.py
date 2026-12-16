"""The mentor is handed the namespace a call's ledger row names: the one the gate checked
the caller's role on, or the one a handler's check noted
(`tests/unit/test_ledger_row_handler_namespace.py` and
`tests/unit/test_ledger_row_unchecked_namespace.py` hold that one). An op that skips the
gate's namespace check hands it none, whatever namespace the call names, until its
handler's check has admitted the caller on one, so such a call is told nothing and holds
no session state.

The real router, MCP dispatch and role gate run up to stub handlers
(`tests.unit.test_op_transport_contract`), for a token scoped to one namespace."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from typing import Any

import pytest

import tests.unit.test_op_transport_contract as contract
from server.insights.app import mentor
from server.operations.base import Operation, Role
from server.operations.registry import OPERATIONS_BY_NAME

_TOKEN = "tok-writes-one-namespace"
_SCOPED = dataclasses.replace(
    contract._principal(Role.WRITER), subject="writes-team", namespaces=(contract.NAMESPACE,)
)


@pytest.fixture(scope="module")
def _served() -> Iterator[contract._Env]:
    with pytest.MonkeyPatch.context() as mp:
        served = contract._patched_app(mp)
        app_env = next(served)
        mp.setitem(contract._TOKENS, _TOKEN, _SCOPED)
        yield app_env
        served.close()


@pytest.fixture
def handed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The org and namespace each call hands the mentor."""
    seen: list[tuple[str, str]] = []

    def _hint(*_a: Any, org: str, namespace: str, **_k: Any) -> None:
        seen.append((org, namespace))

    monkeypatch.setattr(mentor, "call_hint", _hint)
    return seen


def _serve(app_env: contract._Env, transport: str, op: Operation, body: dict[str, Any]) -> None:
    if transport == "http":
        assert contract._post(app_env, op, body, f"Bearer {_TOKEN}").status_code == 200
    else:
        assert contract._mcp(op, body, _SCOPED)["result"]["isError"] is False


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_an_op_that_skips_the_gates_namespace_check_hands_the_mentor_no_namespace(
    _served: contract._Env, handed: list[tuple[str, str]], transport: str
) -> None:
    op = OPERATIONS_BY_NAME["memory.verify"]
    assert op.skip_namespace_authz and "namespace" in op.input_model.model_fields
    body = {**contract._body(op), "memory_id": "m1", "namespace": "another"}
    _serve(_served, transport, op, body)
    assert handed == [(contract.ORG, "")]


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_an_op_whose_namespace_the_gate_checked_hands_the_mentor_that_namespace(
    _served: contract._Env, handed: list[tuple[str, str]], transport: str
) -> None:
    op = OPERATIONS_BY_NAME["memory.get"]
    assert not op.skip_namespace_authz
    _serve(_served, transport, op, contract._body(op))
    assert handed == [(contract.ORG, contract.NAMESPACE)]
