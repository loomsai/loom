"""The out-of-date slot of a session-start context.pack as the transports serve it, with
sign-in on: over HTTP a request narrowed to one user or session is listed and counted
only memories inside its read scope and is named no keep operation, and a request that
reads the whole namespace is listed every user's; over MCP no pack carries the slot,
under any scope.

The real router, MCP dispatch, role gate and read-scope gate (`_patched_app` of
`tests.unit.test_op_transport_contract`) run the real pack handler over the stand-ins of
`tests.unit.test_context_pack_out_of_date`. No ClickHouse."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterator
from typing import Any

import pytest

import tests.unit.test_context_pack_out_of_date as slot
import tests.unit.test_op_transport_contract as contract
from server.auth.jwt import AuthInfo
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.event_ref_fakes import WIDGETS_TAG
from tests.unit.test_context_pack_other_namespaces import HOME, _World

world, marks = slot.world, slot.marks

PACK = OPERATIONS_BY_NAME["context.pack"]


def _token(**claims: Any) -> AuthInfo:
    return dataclasses.replace(slot.backend(**claims), roles=(Role.VIEWER,))


# token -> (the principal, what its request's body adds, the keys listed, the total)
_USER_B = (["b/old-session", "b/this-session"], 2)
_SESSION_B = (["b/this-session"], 1)
NARROWED: dict[str, tuple[AuthInfo, dict[str, Any], list[str], int]] = {
    "tok-pinned": (_token(read_user_id="user-b"), {}, *_USER_B),
    "tok-own-user": (_token(read_scope="own_user"), {"user_id": "user-b"}, *_USER_B),
    "tok-own-session": (
        _token(read_scope="own_session"),
        {"user_id": "user-b", "session_id": "s-b"},
        *_SESSION_B,
    ),
    "tok-pinned-own-session": (
        _token(read_scope="own_session", read_user_id="user-b"),
        {"session_id": "s-b"},
        *_SESSION_B,
    ),
    # a namespace-wide token whose request narrows itself
    "tok-request-narrows": (_token(), {"read_scope": "own_user", "user_id": "user-b"}, *_USER_B),
}
WHOLE = ("tok-whole-namespace", _token(), {})
TOKENS = {**{name: case[0] for name, case in NARROWED.items()}, WHOLE[0]: WHOLE[1]}
BODIES = {**{name: case[1] for name, case in NARROWED.items()}, WHOLE[0]: WHOLE[2]}


@pytest.fixture(scope="module")
def _served() -> Iterator[contract._Env]:
    """One router for the module, in which context.pack keeps its handler."""
    with pytest.MonkeyPatch.context() as mp:
        served = contract._patched_app(mp, real={PACK.name})
        app_env = next(served)
        for token, auth in TOKENS.items():
            mp.setitem(contract._TOKENS, token, auth)
        yield app_env
        served.close()


def _body(token: str) -> dict[str, Any]:
    """A session-start pack as a coding plugin's hook asks for it."""
    start = {"org": "o", "namespace": HOME, "agent": "a", "mode": "startup"}
    return {**start, "attention_slot": True, **BODIES[token]}


def _post(app_env: contract._Env, token: str) -> Any:
    """The pack over HTTP from the repository's checkout (X-Loom-Repo, X-Loom-Client)."""
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Loom-Repo": WIDGETS_TAG,
        "X-Loom-Client": "claude-code",
    }
    return app_env.http.post(PACK.http_path, json=_body(token), headers=headers)


@pytest.mark.parametrize("token", sorted(NARROWED))
def test_http_serves_a_narrowed_request_only_memories_inside_its_scope(
    _served: contract._Env, world: _World, marks: slot._Marks, token: str
) -> None:
    """The slot lists and counts the scope's memories, and the response holds no key or
    text of a memory outside it and names no `memory.verify`."""
    slot.three_users_memories(marks)
    _auth, _more, keys, total = NARROWED[token]

    answer = _post(_served, token)

    assert answer.status_code == 200, answer.text
    served = answer.json()["out_of_date"]
    assert [item["memory_key"] for item in served["items"]] == keys
    assert served["total"] == total and served["gap"] is None
    words = {"them": "it", "each": "it"} if len(keys) == 1 else {"them": "these", "each": "each"}
    assert served["instruction"] == slot.SHORT_INSTRUCTION.format(**words)
    for outside in (slot.OTHERS_KEY, "User A", "memory.verify"):
        assert outside not in answer.text


def test_http_serves_a_request_that_reads_the_whole_namespace_every_users(
    _served: contract._Env, world: _World, marks: slot._Marks
) -> None:
    slot.three_users_memories(marks)

    answer = _post(_served, WHOLE[0])

    assert answer.status_code == 200, answer.text
    served = answer.json()["out_of_date"]
    assert [item["memory_key"] for item in served["items"]] == [slot.OTHERS_KEY, "b/old-session"]
    assert served["total"] == 3
    assert "(keep: loom_op memory.verify with the memory_id" in served["instruction"]


@pytest.mark.parametrize("token", sorted(TOKENS))
def test_mcp_serves_no_slot_under_any_scope(
    _served: contract._Env, world: _World, marks: slot._Marks, token: str
) -> None:
    """The MCP transport turns `attention_slot` off whatever the call sends: no ref is
    read and the answer carries no `out_of_date`, for a narrowed token and a
    namespace-wide one alike."""
    slot.three_users_memories(marks)

    out = slot._in_checkout(lambda: contract._mcp(PACK, _body(token), TOKENS[token]))

    assert out["result"]["isError"] is False, out
    assert marks.slot_reads == 0
    assert "out_of_date" not in json.dumps(out)
