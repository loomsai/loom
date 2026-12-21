"""A namespace's rate-limit budget belongs to its own org.

Keyed on the name alone, a namespace bucket would let any verified token from
any org name `namespace="prod"` and drain another tenant's bucket — every one of
its requests refused 403, the tenant's own callers answered 429. Buckets key on
(verified token org, namespace): another org's requests spend that org's
bucket, never the target's.

A draw that names no namespace draws a slot keyed on its kind and its caller, in a tier
of its own: no namespace's name reaches a slot and no slot spends a namespace's bucket.
"""

from __future__ import annotations

import ast
import dataclasses
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import server.auth.bearer as bearer_mod
from server.auth.jwt import AuthInfo, TokenError
from server.core import runtime_overrides
from server.core.paths import REPO_ROOT
from server.core.ratelimit import DEFAULT_LIMITS, Limit, Limiter, Slot, caller_slot
from server.operations.base import Role

BODY = {"org": "o", "namespace": "prod", "agent": "a", "memory_key": "k", "reason": "t"}


def _principal(subject: str, org: str) -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org=org,
        namespaces=("prod",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, Limiter, list[str]]:
    from server.operations.registry import ALL_OPERATIONS
    from server.settings import settings
    from server.transport import http as http_mod

    base = next(o for o in ALL_OPERATIONS if o.name == "memory.unlock")

    async def _handler(inp: Any) -> Any:
        return base.output_model.model_construct(unlocked=True)

    tokens = {"alice": _principal("alice", "o"), "eve": _principal("eve", "p")}

    def _verify(token: str) -> AuthInfo:
        if token not in tokens:
            raise TokenError("bad token")
        return tokens[token]

    authorized: list[str] = []

    async def _authorize(op: Any, response: Any, call: Any, payload: Any) -> Any:
        # The gate: a token reaches only its own org, read off the validated input.
        from server.transport import gates

        authorized.append(call.auth.subject)
        if call.auth.org != payload.org:
            raise HTTPException(status_code=403, detail={"code": "AUTH_INSUFFICIENT"})
        target = gates.authz_target(
            op, org=payload.org, namespace=payload.namespace, auth=call.auth
        )
        # As `http._authorize` fills them.
        call.identity.update(org=target.org or "-", namespace=target.register_namespace or "-")
        return target

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    limiter = Limiter()
    op = dataclasses.replace(base, handler=_handler)
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [op])
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(side_effect=_verify))
    monkeypatch.setattr(http_mod, "_authorize", _authorize)
    import server.core.ratelimit as ratelimit_mod

    monkeypatch.setattr(ratelimit_mod, "get_limiter", lambda: limiter)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    monkeypatch.setattr("server.transport._common.emit_op_audit", _noop)
    monkeypatch.setattr("server.transport._common.emit_budget_violation", _noop)
    fastapi_app = FastAPI()
    fastapi_app.include_router(http_mod.build_router())
    return TestClient(fastapi_app), limiter, authorized


def _post(c: TestClient, token: str) -> Any:
    return c.post("/v1/memory.unlock", json=BODY, headers={"Authorization": f"Bearer {token}"})


def test_another_orgs_requests_never_spend_the_target_namespace_bucket(app) -> None:
    c, limiter, _ = app
    limiter.set_namespace_limit("prod", "memory", Limit(capacity=2, rate=0))
    for _ in range(10):  # another org's token names o/prod: refused, from its own bucket
        assert _post(c, "eve").status_code in (403, 429)
    for _ in range(2):  # o/prod's own caller still has its whole budget
        r = _post(c, "alice")
        assert r.status_code == 200, r.text
    r = _post(c, "alice")
    assert r.status_code == 429 and r.json()["detail"]["code"] == "RATE_LIMITED"
    assert int(r.headers["Retry-After"]) >= 1


def test_two_orgs_same_namespace_name_have_separate_buckets() -> None:
    lim = Limiter()
    lim.set_namespace_limit("prod", "memory", Limit(capacity=1, rate=0))
    assert lim.check("prod", "memory.set", org="a").allowed
    assert not lim.check("prod", "memory.set", org="a").allowed
    assert lim.check("prod", "memory.set", org="b").allowed


def test_two_orgs_same_namespace_name_have_separate_shared_buckets(
    settings_override, tmp_path: Path
) -> None:
    path = str(tmp_path / "rl.buckets")
    settings_override(ratelimit_shared="on", ratelimit_shared_path=path, ratelimit_shared_slots=256)
    lim = Limiter()
    assert lim.shared_active
    lim.set_namespace_limit("prod", "memory", Limit(capacity=1, rate=0))
    assert lim.check("prod", "memory.set", org="a").allowed
    r = lim.check("prod", "memory.set", org="a")
    assert not r.allowed and r.limit == 1  # the namespace tier refused
    assert lim.check("prod", "memory.set", org="b").allowed
    lim._store().close()  # type: ignore[union-attr]


# ------------------------------------------------------------------ slots


@pytest.fixture(params=["per-process", "shared"])
def lim(
    request: pytest.FixtureRequest, settings_override: Callable[..., None], tmp_path: Path
) -> Iterator[Limiter]:
    """A limiter on a clock that does not move, on each backend: buckets in the process,
    and buckets in the host-shared table."""
    shared = request.param == "shared"
    settings_override(
        ratelimit_shared="on" if shared else "off",
        ratelimit_shared_path=str(tmp_path / "rl.buckets"),
        ratelimit_shared_slots=256,
        web_workers=1,
        replica_count=1,
    )
    limiter = Limiter(clock=lambda: 0.0)
    assert limiter.shared_active is shared
    yield limiter
    if limiter._shared is not None:
        limiter._shared.close()


def _admitted(lim: Limiter, target: str | Slot, op: str, org: str, n: int) -> int:
    """How many of `n` draws of `target`'s bucket alone are admitted (`org_tier=False`:
    the org's bucket is left out, so what refuses is the bucket under test)."""
    return sum(lim.check(target, op, org=org, org_tier=False).allowed for _ in range(n))


# Namespace names that spell a slot's kind, its caller's subject and org, the two joined
# by a colon, the tier's own name, and the fields of a slot's key in the host-shared
# table's form.
_NAMES = (
    "mcp-session-end:alice",
    "mcp-session-end",
    "alice",
    "acme",
    "slot",
    "mcp-session-end\0acme\0alice",
)


@pytest.mark.parametrize("name", _NAMES)
def test_a_namespace_of_any_name_and_a_slot_have_separate_buckets(lim: Limiter, name: str) -> None:
    """Fails when a namespace and a slot share a bucket, whatever the namespace's
    name."""
    slot = Slot("mcp-session-end", "acme", "alice")
    assert DEFAULT_LIMITS["default"].capacity == 50 and DEFAULT_LIMITS["code"].capacity == 60
    assert _admitted(lim, name, "run.complete", "acme", 51) == 50  # the namespace is empty
    assert _admitted(lim, slot, "run.complete", "acme", 51) == 50  # the slot was whole
    assert _admitted(lim, slot, "code.repos", "acme", 61) == 60  # the slot is empty
    assert _admitted(lim, name, "code.repos", "acme", 61) == 60  # the namespace was whole


def _token(subject: str, org: str, **claims: Any) -> AuthInfo:
    return AuthInfo(
        subject=subject, org=org, namespaces=(), roles=(), is_service_account=False, **claims
    )


def test_callers_that_differ_in_org_claim_or_subject_have_separate_slots(lim: Limiter) -> None:
    """Fails when two callers share a slot, or one token's pins have a slot each: a slot
    is keyed on the token's org claim and subject, in the org the draw is charged in."""
    alice = caller_slot("kind", _token("alice", "acme"))
    assert alice == Slot("kind", "acme", "alice")
    assert _admitted(lim, alice, "run.complete", "acme", 51) == 50
    for pin in ({"read_user_id": "u1"}, {"read_user_id": "u2"}, {"impersonated_by": "gateway"}):
        pinned = caller_slot("kind", _token("alice", "acme", **pin))
        assert _admitted(lim, pinned, "run.complete", "acme", 1) == 0  # the token's one slot
    others = (
        caller_slot("kind", _token("alice", "*")),  # the subject under a token of every org
        caller_slot("kind", _token("bob", "acme")),
        caller_slot("kind", None),  # the callers with no token
        caller_slot("another-kind", _token("alice", "acme")),
    )
    assert len({alice, *others}) == 5
    for other in others:
        assert _admitted(lim, other, "run.complete", "acme", 51) == 50
    # One token has a slot in each org it acts in: another org's draw is another bucket.
    assert _admitted(lim, alice, "run.complete", "elsewhere", 51) == 50


@pytest.mark.parametrize("stored", [False, True], ids=["set", "adopted"])
def test_a_namespace_limit_sizes_no_slot_and_the_orgs_limit_bounds_it(
    lim: Limiter, stored: bool
) -> None:
    """Fails when a namespace limit, set or adopted from a stored row, sizes a slot: it
    applies to calls that name the namespace, the slot keeps its class default, and the
    org's limit is what bounds the slot's draws."""
    name, slot = "mcp-session-end:alice", Slot("mcp-session-end", "acme", "alice")
    if stored:
        one, three = {"capacity": 1, "rate": 0}, {"capacity": 3, "rate": 0}
        lim.adopt(
            {
                runtime_overrides.RATELIMIT_NAMESPACE: {(name, "default"): one},
                runtime_overrides.RATELIMIT_ORG: {("acme", "default"): three},
            }
        )
    else:
        lim.set_namespace_limit(name, "default", Limit(capacity=1, rate=0))
        lim.set_org_limit("acme", "default", Limit(capacity=3, rate=0))
    assert _admitted(lim, name, "run.complete", "acme", 2) == 1  # the namespace's own limit
    drawn = [lim.check(slot, "run.complete", org="acme") for _ in range(4)]
    assert [r.allowed for r in drawn] == [True, True, True, False]
    assert drawn[3].limit == 3  # the org's bucket refused
    assert _admitted(lim, slot, "run.complete", "acme", 48) == 47  # 50, less the three drawn


def test_a_slot_drawn_with_an_actor_has_no_actor_bucket(
    lim: Limiter, settings_override: Callable[..., None]
) -> None:
    """Fails when a slot's draw draws an actor bucket: with an actor share of half, a
    slot drawn with an actor holds its class's twenty."""
    settings_override(ratelimit_actor_fraction=0.5)
    slot = Slot("source-worker-poll", "acme", "sa:x")
    assert DEFAULT_LIMITS["source.worker.poll"].capacity == 20
    drawn = [
        lim.check(slot, "knowledge.source.worker.claim", org="acme", actor="sa:x", org_tier=False)
        for _ in range(21)
    ]
    assert sum(r.allowed for r in drawn) == 20


def test_reset_and_reset_all_empty_the_slot_tier(lim: Limiter) -> None:
    slot = Slot("mcp-session-end", "acme", "alice")
    for reset in (lim.reset, lim.reset_all):
        assert _admitted(lim, slot, "run.complete", "acme", 51) == 50
        reset()
        assert lim._slot_buckets == {}
    assert _admitted(lim, slot, "run.complete", "acme", 51) == 50


def _named(call: ast.Call, name: str) -> bool:
    func = call.func
    return (isinstance(func, ast.Name) and func.id == name) or (
        isinstance(func, ast.Attribute) and func.attr == name
    )


def _namespace_arguments_in(source: str) -> list[tuple[int, ast.expr]]:
    """(line, expression) of the namespace argument of every limiter draw in `source`:
    the first argument of `get_limiter().check(...)` and the second of
    `admit_route(...)`, by position or as `namespace=`."""
    found: list[tuple[int, ast.expr]] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        if _named(node, "admit_route"):
            at = 1
        elif (
            _named(node, "check")
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Call)
            and _named(node.func.value, "get_limiter")
        ):
            at = 0
        else:
            continue
        named = [kw.value for kw in node.keywords if kw.arg == "namespace"]
        found.append((node.lineno, node.args[at] if len(node.args) > at else named[0]))
    return found


def _namespace_arguments() -> list[tuple[str, int, ast.expr]]:
    """(file, line, expression) of the namespace argument of every limiter draw under
    `server/`."""
    found: list[tuple[str, int, ast.expr]] = []
    for path in sorted((REPO_ROOT / "server").rglob("*.py")):
        file = path.relative_to(REPO_ROOT).as_posix()
        for line, argument in _namespace_arguments_in(path.read_text(encoding="utf-8")):
            found.append((file, line, argument))
    return found


def _is_text(node: ast.expr) -> bool:
    return isinstance(node, ast.JoinedStr) or (
        isinstance(node, ast.Constant) and isinstance(node.value, str)
    )


def _writes_a_text(argument: ast.expr) -> bool:
    """Whether a namespace argument holds a text written at the call site: a string
    literal or an f-string, as the whole argument or as an operand of its `or` or `and`,
    its conditional expression or its binary operation. One level: an operand that is
    itself such an expression is not opened."""
    operands: list[ast.expr]
    if isinstance(argument, ast.BoolOp):
        operands = argument.values
    elif isinstance(argument, ast.IfExp):
        operands = [argument.body, argument.orelse]
    elif isinstance(argument, ast.BinOp):
        operands = [argument.left, argument.right]
    else:
        operands = [argument]
    return any(_is_text(operand) for operand in operands)


@pytest.mark.parametrize(
    ("argument", "text"),
    [
        # A text at the call site, in each form the guard flags.
        ('"kind"', True),
        ('f"kind:{subject}"', True),
        ('home or "kind"', True),
        ('f"kind:{subject}" if subject else home', True),
        ('"kind:" + subject', True),
        # What the draws under `server/` pass.
        ("namespace", False),
        ("target.named_namespace", False),
        ('row["owner_namespace"]', False),
        ('Slot("kind")', False),
        ('caller_slot("kind", auth)', False),
        ("home or _poll_slot()", False),
    ],
)
def test_the_guard_flags_a_text_in_each_form_and_passes_what_the_draws_pass(
    argument: str, text: bool
) -> None:
    """The guard's matcher on made-up sources: it finds the namespace argument of each
    spelling of a draw, by position and as `namespace=`, and flags it when it holds a
    text."""
    sources = (
        f"admit_route('an.op', {argument}, org=org, actor=None, label='x')\n",
        f"admit_route('an.op', namespace={argument}, org=org)\n",
        f"ratelimit.get_limiter().check({argument}, 'an.op', org=org)\n",
        f"get_limiter().check(namespace={argument}, op_name='an.op')\n",
    )
    for source in sources:
        [(line, found)] = _namespace_arguments_in(source)
        assert line == 1 and _writes_a_text(found) is text, source


def test_no_draw_under_server_passes_a_text_as_its_namespace() -> None:
    """Fails when a draw builds its first bucket from a text written at the call site: a
    string literal or an f-string where the namespace goes, as the whole argument or as
    an operand of its `or` or `and`, its conditional expression or its binary operation
    (one level: an operand that is itself such an expression is not opened). A draw that
    names no namespace passes a `Slot`. The guard reads the argument as written at a
    call of `admit_route(...)` or `get_limiter().check(...)`. It does not see a text
    held in a local name, a text a helper returns, or a draw through a limiter held in a
    variable: the case of each draw that names no namespace holds those."""
    arguments = _namespace_arguments()
    # The sentinel: every draw was found. A draw added under `server/` changes the count.
    assert len(arguments) == 11
    texts = [f"{file}:{line}" for file, line, argument in arguments if _writes_a_text(argument)]
    assert texts == []
