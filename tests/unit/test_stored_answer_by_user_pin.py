"""A stored answer (`Idempotency-Key` over HTTP, `_idempotency_key` over MCP) is kept for
the caller's org, its subject and the end user its token is pinned to (`read_user_id`),
the op and the client's key.

Tokens of one org and subject pinned to two end users, or one pinned and one with no pin,
are two callers: under one key each runs its own call and is answered from its own stored
answer. A repeat by the same caller, under any token of the same org, subject and pin, is
answered as the first, over either transport. A token with no pin has the key the org, the
subject, the op and the client's key alone hash to."""

from __future__ import annotations

import ast
import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

import server
import server.auth.bearer as bearer_mod
import server.transport.mcp_call as mcp_call
from server.auth.context import current_auth
from server.auth.jwt import AuthInfo, TokenError
from server.identity.domain import read_scope
from server.operations.base import Operation, Role
from tests.unit.nesting_transports import IDENT, Transports, probe, tool, wire
from tests.unit.principals import principal

_SERVER = Path(server.__file__).parent


def _token(token_id: str = "t1", **claims: str) -> AuthInfo:
    return principal(
        Role.VIEWER, org="o", namespaces=("n",), subject="alice", token_id=token_id, **claims
    )


# Bearer -> the token it verifies as: one org and subject, pinned to `u1` (two tokens), to
# `u2`, and with no pin.
_TOKENS = {
    "u1": _token(read_user_id="u1"),
    "u1-second-token": _token("t2", read_user_id="u1"),
    "u2": _token(read_user_id="u2"),
    "no-pin": _token(),
}
# The end user each of them acts as, as the probe's answer names it.
_USER = {"u1": "u1", "u1-second-token": "u1", "u2": "u2", "no-pin": "-"}


class _Plain(BaseModel):
    org: str
    namespace: str
    agent: str = "-"
    text: str = ""


class _WithUser(_Plain):
    user_id: str | None = None


class _Out(BaseModel):
    user: str
    text: str


@dataclass
class _Callers:
    """Both transports around two probe writes, one whose input has a `user_id` and one
    whose input has none, and the end user each run of a handler acted as."""

    wired: Transports
    ops: dict[bool, Operation]
    ran: list[str]

    def send(
        self, transport: str, bearer: str, has_user: bool, key: str, text: str = "t"
    ) -> tuple[str, str]:
        """One call under `key`: whether its handler `ran`, a stored answer was served
        (`replay`) or the key was refused (`conflict`), and the end user the answer names."""
        op, arguments = self.ops[has_user], {**IDENT, "text": text}
        if transport == "http":
            headers = {"Authorization": f"Bearer {bearer}", "Idempotency-Key": key}
            answer = self.wired.http.post(f"/v1/{op.name}", json=arguments, headers=headers)
            if answer.status_code == 409:
                assert answer.json()["detail"]["code"] == "IDEMPOTENT_CONFLICT"
                return "conflict", ""
            assert answer.status_code == 200, answer.text
            replayed = answer.headers.get("X-Idempotent-Replay") == "true"
            return "replay" if replayed else "ran", answer.json()["user"]
        params = {"name": tool(op), "arguments": {**arguments, "_idempotency_key": key}}
        result = asyncio.run(mcp_call._call_tool(1, params, auth=_TOKENS[bearer]))["result"]
        if result["isError"]:
            assert result["structuredContent"]["code"] == "IDEMPOTENT_CONFLICT", result
            return "conflict", ""
        replayed = result.get("_meta", {}).get("idempotentReplay") is True
        return "replay" if replayed else "ran", result["structuredContent"]["user"]


@pytest.fixture
def callers(monkeypatch: pytest.MonkeyPatch) -> _Callers:
    """The two probes behind the real router, the real MCP tool call, the real read scope
    gate and the real idempotency decision, over a store stand-in keyed as the decision
    keys it. Each bearer verifies as its made-up token, and a token pinned to an end user
    may call both probes."""
    ran: list[str] = []

    async def _run(inp: Any) -> _Out:
        auth = current_auth()
        user = (auth.read_user_id if auth is not None else "") or "-"
        ran.append(user)
        return _Out(user=user, text=inp.text)

    def _verify(bearer: str) -> AuthInfo:
        if bearer not in _TOKENS:
            raise TokenError("bad token")
        return _TOKENS[bearer]

    ops = {
        False: probe("test.answer_plain", _Plain, _Out, _run),
        True: probe("test.answer_with_user", _WithUser, _Out, _run),
    }
    wired = wire(monkeypatch, list(ops.values()))
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(side_effect=_verify))
    for op in ops.values():
        monkeypatch.setitem(read_scope.NARROW_SAFE_OPS, op.name, "a probe: it reads no memory")
    return _Callers(wired, ops, ran)


_TRANSPORTS = pytest.mark.parametrize("transport", ["http", "mcp"])
_INPUTS = pytest.mark.parametrize(
    "has_user", [False, True], ids=["input-with-no-user", "input-with-a-user"]
)


@_TRANSPORTS
@_INPUTS
def test_a_second_end_users_call_with_the_same_key_and_body_runs(
    callers: _Callers, transport: str, has_user: bool
) -> None:
    """A call sent with a key under a token pinned to `u2` runs its handler and is answered
    with its own result, whatever a token of the same subject pinned to `u1` stored under
    that key and body, whether or not the op's input has a `user_id`. A key that holds no
    pin fails this at the second call."""
    assert callers.send(transport, "u1", has_user, "k") == ("ran", "u1")
    assert callers.send(transport, "u2", has_user, "k") == ("ran", "u2")
    assert callers.ran == ["u1", "u2"]


@_TRANSPORTS
@_INPUTS
def test_each_end_user_gets_its_own_stored_answer(
    callers: _Callers, transport: str, has_user: bool
) -> None:
    """After two end users of one subject each ran a call under one key, a repeat by either
    is answered from its own stored answer. Another body under a key is refused for the
    caller that used the key, and runs for the other. A key that holds no pin fails this at
    the second end user's first call."""
    for bearer in ("u1", "u2"):
        assert callers.send(transport, bearer, has_user, "k") == ("ran", bearer)
    for bearer in ("u1", "u2"):
        assert callers.send(transport, bearer, has_user, "k") == ("replay", bearer)
    assert callers.ran == ["u1", "u2"]

    assert callers.send(transport, "u1", has_user, "of-u1") == ("ran", "u1")
    assert callers.send(transport, "u1", has_user, "of-u1", text="other") == ("conflict", "")
    assert callers.send(transport, "u2", has_user, "of-u1", text="other") == ("ran", "u2")


@_TRANSPORTS
@_INPUTS
@pytest.mark.parametrize("first", ["no-pin", "u1"], ids=["no-pin-first", "pinned-first"])
def test_a_token_with_no_pin_and_a_pinned_token_share_no_stored_answer(
    callers: _Callers, transport: str, has_user: bool, first: str
) -> None:
    """A token with no pin and a token of the same subject pinned to an end user are two
    callers, in either order: each runs its own call under one key and is then answered from
    its own stored answer. A key that holds no pin fails this at the second caller's first
    call."""
    second = "u1" if first == "no-pin" else "no-pin"
    for bearer in (first, second):
        assert callers.send(transport, bearer, has_user, "k") == ("ran", _USER[bearer])
    for bearer in (first, second):
        assert callers.send(transport, bearer, has_user, "k") == ("replay", _USER[bearer])
    assert callers.ran == [_USER[first], _USER[second]]


@_INPUTS
@pytest.mark.parametrize("bearer", ["u1", "no-pin"])
def test_a_key_sent_over_one_transport_replays_over_the_other_for_the_same_end_user(
    callers: _Callers, has_user: bool, bearer: str
) -> None:
    """One caller is answered from its stored answer over either transport, and so is a
    second token of the same org, subject and pin."""
    assert callers.send("http", bearer, has_user, "k1") == ("ran", _USER[bearer])
    assert callers.send("mcp", bearer, has_user, "k1") == ("replay", _USER[bearer])
    assert callers.send("mcp", bearer, has_user, "k2") == ("ran", _USER[bearer])
    assert callers.send("http", bearer, has_user, "k2") == ("replay", _USER[bearer])
    assert callers.ran == [_USER[bearer]] * 2
    if bearer == "u1":
        for transport in ("http", "mcp"):
            assert callers.send(transport, "u1-second-token", has_user, "k1") == ("replay", "u1")


# ---------------------------------------------------------------- where the key is built

_CACHE = "server.core.idempotency"
# The functions of the cache that build a stored answer's key or read what it holds.
_KEYED = ("scoped_key", "scope", "check", "check_owned")


class _KeyCalls(ast.NodeVisitor):
    """The calls of the cache's `_KEYED` functions in one module: the enclosing function,
    the function called and whether the call passes a `pinned_user` that is not a constant.
    Inside the cache's own module a call is a bare name; elsewhere it is an attribute of a
    name the module binds to the cache. `by_name` holds the `_KEYED` functions a module
    imports from the cache by name."""

    def __init__(self, tree: ast.AST, own: bool) -> None:
        self.own, self.scope = own, ["<module>"]
        self.bound, self.calls, self.by_name = set[str](), list[Any](), list[str]()
        package, _, module = _CACHE.rpartition(".")
        # The imports first: a function imports the cache in its own body, which may follow
        # the place another function's call names it.
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.bound.update(a.asname or a.name for a in node.names if a.name == _CACHE)
            elif isinstance(node, ast.ImportFrom) and node.module == package:
                self.bound.update(a.asname or a.name for a in node.names if a.name == module)
            elif isinstance(node, ast.ImportFrom) and node.module == _CACHE:
                self.by_name.extend(a.name for a in node.names if a.name in _KEYED)
        self.visit(tree)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if self.own and isinstance(func, ast.Name):
            called = func.id
        elif isinstance(func, ast.Attribute) and ast.unparse(func.value) in self.bound:
            called = func.attr
        else:
            called = ""
        if called in _KEYED:
            pins = [keyword.value for keyword in node.keywords if keyword.arg == "pinned_user"]
            pinned = bool(pins) and not isinstance(pins[0], ast.Constant)
            self.calls.append((self.scope[-1], called, pinned))
        self.generic_visit(node)


def _key_calls_of(source: str, own: bool = False) -> _KeyCalls:
    return _KeyCalls(ast.parse(source), own)


def test_a_call_of_the_cache_is_found_however_the_module_names_it() -> None:
    """A call through the module's name, an alias or the dotted path is found, with whether
    it passes a pin; a function of the same name in another module is not."""
    found = _key_calls_of(
        "import server.core.idempotency\n"
        "import server.core.idempotency as idem\n"
        "from server.core.idempotency import Scope, check\n"
        "from server.llm.cache import scoped_key\n"
        "def one(k, auth):\n"
        "    from server.core import idempotency\n"
        "    return idempotency.scope(k, org='o', pinned_user=pinned_user(auth))\n"
        "def two(k):\n    return idem.scope(k, org='o', pinned_user='')\n"
        "def three(k):\n    return server.core.idempotency.scoped_key(k, org='o')\n"
        "async def four(k, h):\n    return await idem.check(k, h)\n"
        "def five(prompt):\n    return scoped_key(prompt, org='o')\n"
        "def six(k):\n    return other.scope(k)\n"
    )
    assert found.calls == [
        ("one", "scope", True),
        ("two", "scope", False),
        ("three", "scoped_key", False),
        ("four", "check", False),
    ]
    assert found.by_name == ["check"]
    own = _key_calls_of("def scope(k, pin):\n    return scoped_key(k, pinned_user=pin)\n", True)
    assert own.calls == [("scope", "scoped_key", True)]


def test_one_decision_builds_and_reads_a_stored_answers_key() -> None:
    """Under `server/` the key of a stored answer is hashed by `idempotency.scope` alone,
    which passes the pin on, and `gates.idempotency_check` is the one caller of `scope`, with
    the pin of its request, and of the two reads. No module imports one of those functions
    by name, which a call found by the module's name would miss."""
    calls: list[tuple[str, str, str, bool]] = []
    by_name: list[tuple[str, str]] = []
    for path in sorted(_SERVER.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "idempotency" not in source:
            continue
        module = path.relative_to(_SERVER).as_posix()
        found = _key_calls_of(source, own=module == "core/idempotency.py")
        calls.extend((module, *call) for call in found.calls)
        by_name.extend((module, name) for name in found.by_name)
    assert sorted(calls) == [
        ("core/idempotency.py", "scope", "scoped_key", True),
        ("transport/gates.py", "idempotency_check", "check", False),
        ("transport/gates.py", "idempotency_check", "check_owned", False),
        ("transport/gates.py", "idempotency_check", "scope", True),
    ]
    assert not by_name, f"a function of the cache is imported by name in: {by_name}"
