"""A stored answer is served to a repeat of its key while the caller holds each role the
first call's handler was admitted at on a namespace. Where one is not held the call runs
as one sent with no key: its handler answers, and the stored answer stays as it is.

The cases run on the transports of `tests.unit.test_restricted_access_row_by_id`: probe
ops behind the real router and MCP dispatch, the real role gate, `gates.admitted` and
`authz.row_in_scope`; `blacklist.sweep` and `skill.fork` run there with their own
handlers over stand-in stores. The grant read, the classification and the idempotency
store are stand-ins. The token names `n`, `sealed` and `home` of org `o`; `n`, `sealed`
and `vault` are restricted."""

from __future__ import annotations

import ast
import asyncio
import dataclasses
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

import server.auth.context as auth_context
import server.identity.app.namespace_classification as nc
import server.observability.budgets as budgets
import tests.unit.test_restricted_access_row_by_id as by_id_cases
from server.auth import authz
from server.auth.jwt import AuthInfo
from server.core import idempotency, request_work
from server.core.diagnostics import private_work
from server.identity.api.models_skills import SkillForkedFrom, SkillSaveOutput
from server.identity.app import namespace as namespace_app
from server.identity.app import skill_fork
from server.memory.app import blacklist as blacklist_app
from server.memory.app.blacklist_sweep import SweepResult
from server.operations import registry
from server.operations.base import Operation, Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.tracker.app import sources as tracker_sources
from server.transport import gates, post_rows
from tests.unit.nesting_transports import probe
from tests.unit.test_replay_by_id_row_namespace import _answer, _key_refusal
from tests.unit.test_restricted_access_row_by_id import (
    _RESTRICTED,
    _SWEEP,
    _Env,
    _Out,
    _serve,
    _sign_in,
    _token,
)

_FOUND = {"found": True}
_MISSING = {"found": False}
_TRANSPORTS = pytest.mark.parametrize("transport", ["http", "mcp"])
_SERVER = Path(__file__).resolve().parents[2] / "server"
# Without the op's own audit row, which is written to a store.
_FORK = dataclasses.replace(OPERATIONS_BY_NAME["skill.fork"], audit=False)


class _Asks(BaseModel):
    """Names the namespace the role gate checks; the handler asks `role` on `other`."""

    org: str = ""
    namespace: str
    agent: str = "-"
    other: str = "n"
    role: str = "VIEWER"


@dataclasses.dataclass
class _Served:
    env: _Env
    rows: list[Any]  # each ledger row a call left
    reach: list[tuple[str, str]]  # each (namespace, role) `authz.row_in_scope` was asked
    grants: dict[str, Role | None]  # the direct grant on a namespace, where it is not admin
    handled: list[str]  # the namespace each run of a probe handler asked
    asks: Operation  # a viewer op whose handler asks a role on another namespace
    writes: Operation  # the same handler behind a writer op
    registers: Operation  # the flags of `namespace.register`, and its admin check


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> _Served:
    rows: list[Any] = []
    reach: list[tuple[str, str]] = []
    grants: dict[str, Role | None] = {}
    handled: list[str] = []

    async def _asks(inp: Any) -> _Out:
        handled.append(inp.other)
        return _Out(found=await authz.row_in_scope("o", inp.other, Role[inp.role]))

    async def _registers(inp: Any) -> _Out:
        handled.append(inp.other)
        existing = {"classification": "standard", "tags": [], "owner_email": ""}
        await namespace_app.require_admin_of_existing(
            existing, "o", inp.other, "alice", visibility=None
        )
        return _Out()

    asks = probe("test.asks_elsewhere", _Asks, _Out, _asks)
    writes = dataclasses.replace(
        probe("test.writes_elsewhere", _Asks, _Out, _asks), required_role=Role.WRITER
    )
    registers = dataclasses.replace(
        probe("test.registers", _Asks, _Out, _registers), skip_namespace_authz=True
    )
    env = _serve(monkeypatch, rows=rows, also=[asks, writes, registers, _FORK])

    async def _grant(_org: str, namespace: str, _subject: str) -> Role | None:
        return grants.get(namespace, Role.ADMIN)

    row_in_scope = authz.row_in_scope

    async def _row_in_scope(
        org: str, namespace: str, role: Role = Role.VIEWER, *args: Any, **kw: Any
    ) -> bool:
        reach.append((namespace, role.name))
        return await row_in_scope(org, namespace, role, *args, **kw)

    monkeypatch.setattr(authz, "grant_role_for", _grant)
    monkeypatch.setattr(authz, "row_in_scope", _row_in_scope)
    for op in (asks, writes, registers):
        monkeypatch.setitem(registry.OPERATIONS_BY_NAME, op.name, op)
    return _Served(env, rows, reach, grants, handled, asks, writes, registers)


def _the_grant_is_gone(served: _Served, _monkeypatch: pytest.MonkeyPatch, namespace: str) -> None:
    served.grants[namespace] = None


def _the_token_no_longer_names_it(
    served: _Served, monkeypatch: pytest.MonkeyPatch, namespace: str
) -> None:
    kept = tuple(ns for ns in served.env.wired.auth.namespaces if ns != namespace)
    _sign_in(served.env, monkeypatch, dataclasses.replace(served.env.wired.auth, namespaces=kept))


def _it_is_restricted_since(
    served: _Served, monkeypatch: pytest.MonkeyPatch, namespace: str
) -> None:
    monkeypatch.setattr(by_id_cases, "_RESTRICTED", (*_RESTRICTED, namespace))
    served.grants[namespace] = None


_LOSSES = pytest.mark.parametrize(
    ("gated", "other", "lost"),
    [
        ("home", "n", _the_grant_is_gone),
        ("home", "n", _the_token_no_longer_names_it),
        ("n", "home", _it_is_restricted_since),
    ],
)


@_TRANSPORTS
@_LOSSES
def test_a_repeat_whose_caller_lost_a_namespace_its_handler_checked_runs_as_with_no_key(
    served: _Served,
    monkeypatch: pytest.MonkeyPatch,
    gated: str,
    other: str,
    lost: Any,
    transport: str,
) -> None:
    """Fails when a keyed call whose handler asked viewer on another namespace than the
    one the role gate checked is answered the stored body, or the replay marker, after
    the caller's direct grant there is gone, its token stopped naming it, or it became
    restricted with no direct grant: when the repeat runs no handler, is answered
    otherwise than the same call with no key, changes the stored answer, or files its
    ledger row outside the namespace the gate checked."""
    key = f"key-{transport}"
    body = {"org": "o", "namespace": gated, "other": other}
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, False)
    assert list(served.env.wired.checks.values()) == [{other: "VIEWER"}]
    lost(served, monkeypatch, other)
    stored, runs, rows = dict(served.env.wired.stored), len(served.handled), len(served.rows)
    assert _answer(served, served.asks, body, transport, key) == (_MISSING, False)
    assert served.handled[runs:] == [other]
    (row,) = served.rows[rows:]
    assert (row.success, row.org, row.namespace) == (True, "o", gated)
    assert served.env.wired.stored == stored
    assert list(served.env.wired.checks.values()) == [{other: "VIEWER"}]
    assert _answer(served, served.asks, body, transport) == (_MISSING, False)


def _status(served: _Served, op: Operation, body: dict[str, Any], transport: str, key: str) -> Any:
    """What a call is answered: its status and code where it is refused, else its body
    and whether it is marked a replay."""
    nc._cache.clear()
    if transport == "http":
        response = served.env.wired.post(op, body, key)
        if response.status_code != 200:
            return response.status_code, response.json()["detail"]["code"]
        return response.json(), response.headers.get("X-Idempotent-Replay") == "true"
    answer = served.env.wired.call(op, body, key)
    if answer["isError"]:
        return answer["structuredContent"]["code"]
    return answer["structuredContent"], answer.get("_meta") == {"idempotentReplay": True}


def test_a_sweep_repeat_is_answered_by_its_handler(
    served: _Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `blacklist.sweep` with a pattern of another namespace than the one the
    call names, repeated with its key by a caller whose grant on the pattern's namespace
    is gone, is answered the stored counts or the replay marker: its handler answers 404,
    as for a pattern id nobody holds, sweeps nothing and stores nothing. The op is served
    over HTTP alone."""
    swept: list[str] = []

    async def _pattern(pattern_id: str, **_: Any) -> dict[str, Any] | None:
        held = {"org": "o", "namespace": "n", "scope": "namespace"}
        return {**held, "pattern": "text", "pattern_type": "substring"} if pattern_id else None

    async def _sweep(*, namespace: str, pattern_id: str, **_: Any) -> SweepResult:
        swept.append(namespace)
        return SweepResult(pattern_id, 7, 7, False)

    monkeypatch.setattr(blacklist_app.blacklist_repo, "find_active_pattern", _pattern)
    monkeypatch.setattr("server.memory.app.blacklist_sweep.sweep_pattern", _sweep)
    _sign_in(served.env, monkeypatch, _token(role=Role.WRITER))
    body = {"org": "o", "namespace": "home", "pattern_id": "p1"}
    first, replayed = _status(served, _SWEEP, body, "http", "key")
    assert (first["matched"], first["tombstoned"], replayed) == (7, 7, False)
    assert list(served.env.wired.checks.values()) == [{"n": "WRITER"}]
    assert _status(served, _SWEEP, body, "http", "key") == (first, True)
    served.grants["n"] = None
    stored = dict(served.env.wired.stored)
    assert _status(served, _SWEEP, body, "http", "key") == (404, "NOT_FOUND")
    assert _status(served, _SWEEP, body, "http", "") == (404, "NOT_FOUND")
    assert (swept, served.env.wired.stored) == (["n"], stored)


@_TRANSPORTS
def test_a_fork_repeat_is_answered_by_its_handler(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when `skill.fork`, repeated with its key by a caller whose grant on the
    original's namespace is gone, is answered the stored `forked_from` or the replay
    marker: its handler answers 404, as for a skill that does not exist, and saves
    nothing."""
    saved: list[str] = []

    async def _original(inp: Any) -> tuple[SkillForkedFrom, list[tuple[str, str]]]:
        original = SkillForkedFrom(
            namespace=inp.from_namespace, name=inp.name, revision=3, content_sha256="h"
        )
        return original, [("SKILL.md", "text")]

    async def _save(_org: str, namespace: str, *_a: Any, **_k: Any) -> SkillSaveOutput:
        saved.append(namespace)
        return SkillSaveOutput(
            written=True, namespace=namespace, name="s", revision=1, content_sha256="h"
        )

    monkeypatch.setattr(skill_fork, "_original", _original)
    monkeypatch.setattr(skill_fork, "save_files", _save)
    _sign_in(served.env, monkeypatch, _token(role=Role.WRITER))
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "home", "from_namespace": "n", "name": "s"}
    first, replayed = _status(served, _FORK, body, transport, key)
    assert (first["forked_from"]["revision"], first["written"], replayed) == (3, True, False)
    assert list(served.env.wired.checks.values()) == [{"n": "VIEWER"}]
    assert _status(served, _FORK, body, transport, key) == (first, True)
    served.grants["n"] = None
    stored = dict(served.env.wired.stored)
    missing = (404, "RESOURCE_NOT_FOUND") if transport == "http" else "RESOURCE_NOT_FOUND"
    assert _status(served, _FORK, body, transport, key) == missing
    assert _status(served, _FORK, body, transport, "") == missing
    assert (saved, served.env.wired.stored) == (["home"], stored)


@_TRANSPORTS
def test_a_register_repeat_is_answered_by_its_handler(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when a keyed call to an op with the flags of `namespace.register`, which
    names a namespace the role gate does not check and whose handler asks the op's own
    admin check on it, is answered the stored body after the caller's admin grant there
    is gone: its handler answers 403 AUTH_INSUFFICIENT, the answer of the same call with
    no key."""
    _sign_in(served.env, monkeypatch, _token(role=Role.ADMIN))
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "n", "other": "n"}
    assert _status(served, served.registers, body, transport, key) == (_FOUND, False)
    assert list(served.env.wired.checks.values()) == [{"n": "ADMIN"}]
    assert _status(served, served.registers, body, transport, key) == (_FOUND, True)
    served.grants["n"] = Role.WRITER
    refused = (403, "AUTH_INSUFFICIENT") if transport == "http" else "AUTH_INSUFFICIENT"
    runs = len(served.handled)
    assert _status(served, served.registers, body, transport, key) == refused
    assert _status(served, served.registers, body, transport, "") == refused
    assert served.handled[runs:] == ["n", "n"]


@_TRANSPORTS
def test_a_served_repeat_asks_each_recorded_check_and_runs_no_handler(
    served: _Served, transport: str
) -> None:
    """Fails when the repeat of a keyed call, by a caller who holds what the first call's
    handler asked, is not the stored body with the replay marker; when it runs a handler
    or asks another check than the recorded one; or when it leaves another
    restricted-access row than the role gate's for the namespace the call names, or a
    ledger row filed elsewhere: the namespace only the handler checked gets neither."""
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "sealed", "other": "n"}
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, False)
    (first,) = served.env.audit
    assert (first["namespace"], first["op"]) == ("sealed", served.asks.name)
    runs, reach, rows = len(served.handled), len(served.reach), len(served.rows)
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, True)
    assert served.handled[runs:] == []
    assert served.reach[reach:] == [("n", "VIEWER")]
    assert served.env.audit == [first, first]
    (row,) = served.rows[rows:]
    assert (row.success, row.org, row.namespace) == (True, "o", "sealed")


@_TRANSPORTS
def test_a_check_the_role_gate_asks_again_is_not_recorded(served: _Served, transport: str) -> None:
    """Fails when a handler's check of the namespace the role gate checked, at the op's
    role, is recorded with the stored answer, or is asked again at the repeat: the role
    gate asks it before the stored answer is read."""
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "n", "other": "n"}
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, False)
    assert list(served.env.wired.checks.values()) == [{}]
    reach = len(served.reach)
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, True)
    assert served.reach[reach:] == []


@_TRANSPORTS
def test_a_higher_role_on_the_gates_namespace_is_recorded(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when the stored answer of a writer op whose handler asked admin on the
    namespace the role gate checked is served to a caller whose grant there was lowered
    to writer, which the role gate still admits: the repeat runs and its handler
    answers."""
    _sign_in(served.env, monkeypatch, _token(role=Role.ADMIN))
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "n", "other": "n", "role": "ADMIN"}
    assert _answer(served, served.writes, body, transport, key) == (_FOUND, False)
    assert list(served.env.wired.checks.values()) == [{"n": "ADMIN"}]
    assert _answer(served, served.writes, body, transport, key) == (_FOUND, True)
    served.grants["n"] = Role.WRITER
    runs = len(served.handled)
    assert _answer(served, served.writes, body, transport, key) == (_MISSING, False)
    assert served.handled[runs:] == ["n"]


def _caller() -> AuthInfo:
    return AuthInfo(
        subject="alice", org="o", namespaces=("*",), roles=(Role.ADMIN,), is_service_account=False
    )


def test_a_refused_check_another_principals_check_and_a_check_outside_the_handler_record_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a check is kept that refused, that judged another principal than the
    request's, that named no namespace, or that ran before or after the handler; when a
    lower role replaces a higher one kept for the same namespace, or a higher one does
    not replace a lower one; or when a check made while diagnostics are hidden is lost."""

    async def _claims(_auth: Any, _role: Role, _org: Any = None, namespace: Any = None, **_: Any):
        if namespace == "refused":
            raise PermissionError("refused")

    async def _checks() -> dict[tuple[str, str], tuple[str, int]]:
        caller, another = _caller(), dataclasses.replace(_caller(), subject="bob")
        request_work.begin()
        auth_context.current_auth_var.set(caller)
        await authz.check_authorized(caller, Role.VIEWER, "o", "before")
        with request_work.handler_checks_noted():
            await authz.check_authorized(caller, Role.WRITER, "o", "held")
            await authz.check_authorized(caller, Role.VIEWER, "o", "held")
            await authz.check_authorized(caller, Role.VIEWER, "o", "raised")
            await authz.check_authorized(caller, Role.ADMIN, "o", "raised")
            await authz.check_authorized(dataclasses.replace(caller), Role.VIEWER, "o", "equal")
            await authz.check_authorized(another, Role.ADMIN, "o", "anothers")
            await authz.check_authorized(caller, Role.ADMIN, "o", None)
            with pytest.raises(PermissionError):
                await authz.check_authorized(caller, Role.VIEWER, "o", "refused")
            with private_work():
                await authz.check_authorized(caller, Role.ADMIN, "o", "hidden")
        await authz.check_authorized(caller, Role.ADMIN, "o", "after")
        return request_work.handler_checks()

    monkeypatch.setattr(authz, "_check_authorized_claims", _claims)
    assert asyncio.run(_checks()) == {
        ("o", "held"): ("WRITER", int(Role.WRITER)),
        ("o", "raised"): ("ADMIN", int(Role.ADMIN)),
        ("o", "equal"): ("VIEWER", int(Role.VIEWER)),
        ("o", "hidden"): ("ADMIN", int(Role.ADMIN)),
    }
    assert request_work.handler_checks() == {}  # outside a request


def test_the_tracker_source_handlers_keep_their_verdict_on_a_restricted_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `sources._admits`, which decides a restricted namespace of a tracker
    source by its own rule and not by the gate, keeps no check for the caller it admits
    there, or another one than admin: the stored answer of `tracker.source.remove` or
    `tracker.source.set_mapping` would record nothing of that verdict. Fails also when it
    keeps a check for a caller whose grant there is below admin, whom it refuses."""
    grant = [Role.ADMIN]

    async def _restricted(_org: str, _namespace: str) -> bool:
        return True

    async def _grant(_org: str, _namespace: str, _subject: str) -> Role | None:
        return grant[0]

    async def _verdict() -> tuple[bool, dict[tuple[str, str], tuple[str, int]]]:
        caller = _caller()
        request_work.begin()
        auth_context.current_auth_var.set(caller)
        with request_work.handler_checks_noted():
            admitted = await tracker_sources._admits(caller, "o", "vault", flagged=False)
        return admitted, request_work.handler_checks()

    monkeypatch.setattr(settings, "restricted_serve", True)
    monkeypatch.setattr(
        "server.auth.directory.directory", lambda: SimpleNamespace(is_restricted=_restricted)
    )
    monkeypatch.setattr(authz, "grant_role_for", _grant)
    assert asyncio.run(_verdict()) == (True, {("o", "vault"): ("ADMIN", int(Role.ADMIN))})
    grant[0] = Role.WRITER
    assert asyncio.run(_verdict()) == (False, {})


def _stored_with(
    monkeypatch: pytest.MonkeyPatch, noted: list[tuple[str, str, Role]], **flags: Any
) -> list[dict[str, str]]:
    """The checks each stored answer of one served keyed call records, for a writer op
    the gate admitted on `o`/`gated`, whose handler was admitted on each of `noted`."""
    recorded: list[dict[str, str]] = []
    op = SimpleNamespace(
        name="memory.set",
        budget_p99_ms=10,
        audit=False,
        idempotent=True,
        required_role=Role.WRITER,
        **{"row_scoped": False, **flags},
    )

    async def _store(**kw: Any) -> None:
        recorded.append(kw["handler_checks"])

    async def _call() -> None:
        bag = request_work.begin()
        bag.admitted = ("o", "gated")
        with request_work.handler_checks_noted():
            for org, namespace, role in noted:
                request_work.note_handler_check(org, namespace, role.name, int(role))
        await post_rows.post_handler_rows(
            op,  # type: ignore[arg-type]
            transport="http",
            request_id="r",
            org="o",
            namespace="gated",
            agent="-",
            actor="human:x",
            input_obj=SimpleNamespace(model_dump=lambda mode: {"org": "o"}),
            elapsed_ms=1,
            response_body={"found": True},
            idem=(idempotency.Scope(key="k", org="o", subject="x"), "h"),
            replay_headers={},
        )

    monkeypatch.setattr(budgets, "effective_budget_ms", lambda op, b: b)
    monkeypatch.setattr(idempotency, "store", _store)
    asyncio.run(_call())
    return recorded


def test_more_pairs_than_the_bound_and_a_pair_of_another_org_store_no_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a served keyed call stores an answer though its handler was admitted on
    more namespaces than `MAX_HANDLER_CHECKS` beside the one the role gate checked, or on
    a namespace of another org than the one the call is admitted in; when a call at the
    bound stores none; or when the pair the role gate asks again counts toward the bound
    or is recorded at the op's role or a lower one, or is left out at a higher one."""
    bound = post_rows.MAX_HANDLER_CHECKS
    assert bound == 32
    gated = [("o", "gated", Role.WRITER), ("o", "gated", Role.VIEWER)]
    at_bound = [("o", f"ns-{i}", Role.VIEWER) for i in range(bound)]
    assert _stored_with(monkeypatch, [*gated, *at_bound]) == [
        {f"ns-{i}": "VIEWER" for i in range(bound)}
    ]
    assert _stored_with(monkeypatch, [*at_bound, ("o", "one-more", Role.VIEWER)]) == []
    assert _stored_with(monkeypatch, [("another", "n", Role.VIEWER)]) == []
    assert _stored_with(monkeypatch, [("another", "gated", Role.VIEWER)]) == []
    assert _stored_with(monkeypatch, gated) == [{}]
    assert _stored_with(monkeypatch, [("o", "gated", Role.ADMIN)]) == [{"gated": "ADMIN"}]
    assert _stored_with(monkeypatch, []) == [{}]


def test_the_rows_namespace_is_recorded_only_above_the_ops_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the stored answer of an op addressed by a row's id records, as a check,
    the namespace it records as holding the row at the op's role or a lower one, which
    the repeat asks anyway, or leaves out a higher role its handler asked there."""
    held = ("o", "held")

    def _noting_the_row(role: Role) -> list[dict[str, str]]:
        note = request_work.note_handler_check

        def _note(org: str, namespace: str, name: str, rank: int) -> None:
            request_work.note_row_namespace(*held)
            note(org, namespace, name, rank)

        monkeypatch.setattr(request_work, "note_handler_check", _note)
        try:
            return _stored_with(monkeypatch, [(*held, role)], row_scoped=True)
        finally:
            monkeypatch.setattr(request_work, "note_handler_check", note)

    assert _noting_the_row(Role.WRITER) == [{}]
    assert _noting_the_row(Role.ADMIN) == [{"held": "ADMIN"}]


@_TRANSPORTS
def test_an_answer_that_records_no_check_is_served_and_an_unknown_role_is_not(
    served: _Served, transport: str
) -> None:
    """Fails when a stored answer that records no check is not served as the role gate
    admits the call, with no check asked; when one that records a role name this build
    does not know is served, or asked as any role: its repeat runs; or when one that
    records a check is held by a call admitted in no org, or a check is asked for it."""
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "home", "other": "n"}
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, False)
    (row_key,) = served.env.wired.checks
    served.env.wired.checks[row_key] = {}
    served.grants["n"] = None
    runs, reach = len(served.handled), len(served.reach)
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, True)
    assert (served.handled[runs:], served.reach[reach:]) == ([], [])
    served.grants.clear()
    served.env.wired.checks[row_key] = {"n": "OWNER"}
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, False)
    assert served.handled[runs:] == ["n"]
    assert served.reach[reach:] == [("n", "VIEWER")]  # the handler's own check
    in_no_org = gates.Target(None, None, None, None)
    recorded = idempotency.CacheHit(200, _FOUND, {}, handler_checks={"n": "VIEWER"})
    assert asyncio.run(gates._handler_checks_held(in_no_org, recorded)) is False
    assert served.reach[reach:] == [("n", "VIEWER")]


@_TRANSPORTS
def test_a_repeat_whose_check_cannot_be_verified_is_not_served_and_is_the_servers(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when a stored answer is served although a recorded check could not be
    verified (a read it needs failed), or when that call, which runs as one sent with no
    key, is not filed as the server's."""
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "home", "other": "n"}
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, False)
    row_reach, asked = authz.row_reach, []

    async def _unreadable_at_first(org: str, namespace: str, *args: Any) -> bool | None:
        asked.append(namespace)
        return None if len(asked) == 1 else await row_reach(org, namespace, *args)

    monkeypatch.setattr(authz, "row_reach", _unreadable_at_first)
    runs, rows = len(served.handled), len(served.rows)
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, False)
    assert (asked, served.handled[runs:]) == (["n", "n"], ["n"])
    (row,) = served.rows[rows:]
    assert (row.success, row.status_class, row.namespace) == (True, "server", "home")


@_TRANSPORTS
def test_a_key_in_use_is_answered_before_the_recorded_checks(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Fails when a caller who no longer holds what the stored answer of its key records
    is not answered 409 IDEMPOTENT_CONFLICT for another body under the key, or 503
    IDEMPOTENT_IN_PROGRESS while a request with the key still runs: when either call
    asks a recorded check, runs a handler or changes the stored answer."""
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "home", "other": "n"}
    assert _answer(served, served.asks, body, transport, key) == (_FOUND, False)
    served.grants["n"] = None
    stored = dict(served.env.wired.stored)
    runs, reach = len(served.handled), len(served.reach)
    status = {"http": (409, 503), "mcp": (None, None)}[transport]
    another = {**body, "other": "sealed"}
    assert _key_refusal(served, served.asks, another, transport, key) == (  # type: ignore[arg-type]
        status[0],
        "IDEMPOTENT_CONFLICT",
    )

    async def _still_running(_key: str, _body_hash: str) -> idempotency.CacheResult:
        return idempotency.CacheResult(hit=None, conflict=True, in_progress=True)

    monkeypatch.setattr(idempotency, "check", _still_running)
    assert _key_refusal(served, served.asks, body, transport, key) == (  # type: ignore[arg-type]
        status[1],
        "IDEMPOTENT_IN_PROGRESS",
    )
    assert (served.handled[runs:], served.reach[reach:]) == ([], [])
    assert served.env.wired.stored == stored


@_TRANSPORTS
@pytest.mark.parametrize(
    ("token_org", "role"),
    [("o", Role.VIEWER), ("*", Role.VIEWER), ("another", Role.PLATFORM_ADMIN)],
)
def test_a_stored_answer_is_filed_under_the_org_the_call_acted_in(
    served: _Served, monkeypatch: pytest.MonkeyPatch, token_org: str, role: Role, transport: str
) -> None:
    """Fails when the stored answer of a call made in org `o` by a token of `o`, a token
    of every org or a platform admin of another org is filed under another org than `o`,
    when its key is hashed over another org than the token's, or when the repeat, whose
    key is hashed the same way, is not served it."""
    filed: list[str] = []
    hashed: list[str] = []
    store, scoped_key = idempotency.store, idempotency.scoped_key

    async def _store(*args: Any, **kw: Any) -> None:
        filed.append(kw["org"])
        await store(*args, **kw)

    def _scoped_key(client_key: str, **kw: Any) -> str:
        hashed.append(kw["org"])
        return scoped_key(client_key, **kw)

    monkeypatch.setattr(idempotency, "store", _store)
    monkeypatch.setattr(idempotency, "scoped_key", _scoped_key)
    _sign_in(served.env, monkeypatch, dataclasses.replace(_token(), org=token_org, roles=(role,)))
    key = f"key-{transport}"
    body = {"org": "o", "namespace": "home"}
    assert _answer(served, served.env.by_key, body, transport, key) == (_FOUND, False)
    assert (filed, hashed) == (["o"], [token_org])
    assert _answer(served, served.env.by_key, body, transport, key) == (_FOUND, True)
    assert (filed, hashed) == (["o"], [token_org, token_org])


# The names of `authz.__all__` that answer for a principal and keep no check, with why.
_NOTES_NOTHING = {
    "restricted_allows": "the listing filter built on it would keep every restricted name",
    "restricted_refusal": "a handler that decides with it asks `row_in_scope` at admin next",
    "restricted_verdict": "the listing filter built on it would keep every restricted name",
    "claims_reach": "judges claims no request carries",
    "platform_reach": "reads the token's own flat role, which a stored answer does not record",
    "org_reach": "reads the token's own flat role, which a stored answer does not record",
    "org_admin_of": "reads the token's own flat role, which a stored answer does not record",
    "own_reach": "reads the token's own flat role, which a stored answer does not record",
    "names_namespace": "reads the token's claim alone and admits nobody",
    "wielding_admits": "words a refusal",
    "wielding_admits_read": "words a refusal",
    "scope_refusal": "words a refusal",
    "unwielded_note": "words a refusal",
    "claim_cap": "a grant reader",
    "live_claims": "a grant reader",
    "grant_role_for": "a grant reader",
    "read_grant_role": "a grant reader",
    "may_be_restricted": "reads the classification",
    "grant_rank": "maps a role name",
    "grant_role": "maps a role name",
    "scope_flags": "reads an op's flags",
    "note_admitted": "the note itself",
    "GRANT_ROLES": "a constant",
    "Role": "the role type",
}
# The functions above that judge a principal on a namespace or in an org, or read its
# grant there, and three of `authz` that `__all__` does not name and that read a grant
# (`subject_grant_role`, `_lookup_grant`, `delegated_role`). A handler that decides with
# one notes its check (`authz.note_admitted`), sets `replays=False` on its op, or is
# listed in `_UNNOTED_CALLERS`, by file and function, with why its stored answer records
# no check of it.
_DECIDES_UNNOTED = {
    "restricted_allows",
    "restricted_refusal",
    "restricted_verdict",
    "claims_reach",
    "platform_reach",
    "org_reach",
    "org_admin_of",
    "own_reach",
    "grant_role_for",
    "read_grant_role",
    "subject_grant_role",
    "_lookup_grant",
    "delegated_role",
    "claim_cap",
    "live_claims",
    "names_namespace",
}


def _held(monkeypatch: pytest.MonkeyPatch, check: Any) -> dict[tuple[str, str], tuple[str, int]]:
    """What a true verdict of `check`, asked inside a handler, keeps."""

    async def _admits(*_a: Any, **_k: Any) -> None:
        return None

    async def _run() -> dict[tuple[str, str], tuple[str, int]]:
        request_work.begin()
        auth_context.current_auth_var.set(_caller())
        with request_work.handler_checks_noted():
            assert await check() is not False
        return request_work.handler_checks()

    monkeypatch.setattr(authz, "_check_authorized_claims", _admits)
    return asyncio.run(_run())


def test_every_function_that_decides_the_callers_role_on_a_namespace_notes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a name of `authz.__all__` that answers whether the calling principal
    holds a role on a namespace keeps no check for a true verdict and is not listed with
    its reason: a stored answer its verdict decided would be served with no check. Fails
    also when `CachedGate.admits_without_reach` keeps a check for a platform admin: it
    asks for a token lowered to writer, which no request carries."""
    kept = {("o", "n"): ("WRITER", int(Role.WRITER))}

    async def _no_grants(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(rank=lambda _namespace: 0)

    async def _nobody(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr("server.core.grant_cache.grant_map", _no_grants)
    monkeypatch.setattr("server.auth.service_accounts.inheriting_creator", _nobody)
    monkeypatch.setattr("server.auth.tenancy.acted_for_and_held", _nobody)
    notes = {
        "check_authorized": lambda: authz.check_authorized(_caller(), Role.WRITER, "o", "n"),
        "row_in_scope": lambda: authz.row_in_scope("o", "n", Role.WRITER),
        "row_reach": lambda: authz.row_reach("o", "n", Role.WRITER),
        "CachedGate": lambda: authz.CachedGate(_caller(), "o").admits("n", Role.WRITER),
    }
    assert set(notes) | set(_NOTES_NOTHING) == set(authz.__all__)
    for name, check in notes.items():
        assert _held(monkeypatch, check) == kept, name
    lowered = authz.CachedGate(_caller(), "o").admits_without_reach
    assert _held(monkeypatch, lambda: lowered("n", Role.WRITER)) == kept
    platform = dataclasses.replace(_caller(), roles=(Role.PLATFORM_ADMIN,))
    monkeypatch.setattr(auth_context, "current_auth", lambda: platform)
    unlowered = authz.CachedGate(platform, "o").admits_without_reach
    assert _held(monkeypatch, lambda: unlowered("n", Role.WRITER)) == {}


# Each function of a handler package that calls a name of `_DECIDES_UNNOTED`, with why a
# stored answer records no check of it.
_UNNOTED_CALLERS = {
    ("server/code/app/member_writes.py", "is_member"): (
        "asked by the role gate (`authorize_op`), which runs before a stored answer is read"
    ),
    ("server/code/app/repos.py", "_my_role"): (
        "words `my_role` of a read-only listing, which stores no answer"
    ),
    ("server/identity/app/caller_home.py", "search_home"): (
        "picks the namespace of an unaddressed search, a read-only op, which stores no answer"
    ),
    ("server/identity/app/invites.py", "_maker_admin"): (
        "judges the maker of an invitation link: `grants.invite`, where the maker is the "
        "caller, and `grants.accept_invite` store no answer; in `grants.list_invites` it "
        "words `stopped` of a listed link and admits nobody"
    ),
    ("server/identity/app/namespace.py", "_delegated_role"): (
        "words `my_role` of a read-only listing, which stores no answer"
    ),
    ("server/identity/app/namespace.py", "_is_admin"): (
        "reads the grant only with auth off; with auth on it asks `row_in_scope` at admin"
    ),
    ("server/identity/app/namespace.py", "require_admin_of_existing"): (
        "asks `row_in_scope` at admin after the restricted gate"
    ),
    ("server/identity/app/org_admin.py", "own_authority"): (
        "admits by the token's own flat role, which a stored answer does not record"
    ),
    ("server/memory/app/blacklist.py", "_require_scope_authority"): (
        "admits by the token's own flat role, which a stored answer does not record"
    ),
    ("server/identity/app/scim_groups.py", "_caller"): (
        "authenticates the group routes, which are no op and store no answer"
    ),
    ("server/tracker/app/sources.py", "_held"): (
        "words `held_role` of a read-only listing, which stores no answer"
    ),
    ("server/identity/app/namespace_classification.py", "may_administer"): (
        "decides the claim release and adoption routes, which are no op and store no answer"
    ),
    ("server/insights/app/admin_routes.py", "hidden_namespaces"): (
        "filters the listings of admin routes, which store no answer"
    ),
    ("server/insights/app/admin_routes.py", "hidden_in"): (
        "filters the listings of admin routes, which store no answer"
    ),
    ("server/memory/app/copy_rule_standing.py", "_decided"): (
        "judges the kept claims of a rule's owner, not the caller"
    ),
    ("server/identity/app/grants.py", "_claim_names"): (
        "scopes a listing's statement by the token's own claim"
    ),
    ("server/tracker/app/sources.py", "_holds_admin"): "its verdict is noted by `_admits`",
    ("server/tracker/app/sources.py", "_administers_restricted"): (
        "its verdict is noted by `_admits`"
    ),
    ("server/identity/app/registration.py", "namespace_claimable"): (
        "reads the grant only with auth off; with auth on it asks `row_reach` at admin"
    ),
    ("server/knowledge/app/connected_accounts.py", "owner_writes"): (
        "judges a source's owner; where that is the caller, `row_in_scope` is asked at writer first"
    ),
    ("server/knowledge/app/connected_accounts.py", "team_owner_standing"): (
        "judges a source's owner, not the caller"
    ),
    ("server/identity/app/namespace_membership.py", "_inherited_role"): (
        "reads the role a join would replace, which an inheriting account holds through "
        "its creator; the answer is the caller's own standing"
    ),
    ("server/identity/app/namespace_membership.py", "handle_namespace_list_mine"): (
        "lists the namespaces the token names, for a read-only op, which stores no answer"
    ),
    ("server/identity/app/namespace_membership.py", "taken_up"): (
        "narrows a list its callers' own gates decide to what the token names"
    ),
    ("server/code/app/repos.py", "_unreadable_reason"): (
        "words why a row of a read-only listing is not readable, which stores no answer"
    ),
    ("server/knowledge/app/originals.py", "deletes_namespace"): (
        "calls `scopes.names_namespace` of the erasure domain, which shares only its name "
        "with `authz.names_namespace` and judges no caller"
    ),
    ("server/code/app/repo_admin.py", "handle_code_repo_remove"): (
        "calls `scopes.names_namespace` of the erasure domain, which shares only its name "
        "with `authz.names_namespace` and judges no caller"
    ),
}


def _unnoted_callers() -> set[tuple[str, str]]:
    """Each (file, function) under a handler package (`server/*/app/`) that calls one of
    `_DECIDES_UNNOTED` by its name."""
    found: set[tuple[str, str]] = set()
    for path in sorted(_SERVER.glob("*/app/**/*.py")):
        tree = ast.parse(path.read_text())
        for func in ast.walk(tree):
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(func):
                if not isinstance(node, ast.Call):
                    continue
                called = node.func
                name = (
                    called.attr if isinstance(called, ast.Attribute) else getattr(called, "id", "")
                )
                if name in _DECIDES_UNNOTED:
                    found.add((f"server/{path.relative_to(_SERVER).as_posix()}", func.name))
    return found


def test_every_handler_that_decides_with_a_check_that_keeps_nothing_is_listed() -> None:
    """Fails when a function of a handler package decides with a check of the caller that
    keeps nothing for the stored answer (`_DECIDES_UNNOTED`) and is not listed with why,
    or when a listed one is gone. Whoever adds such a call notes the check
    (`authz.note_admitted`), sets `replays=False` on the op, or lists it here with the
    reason its stored answer records no check of it.

    The scan reads the calls a function of a handler package (`server/*/app/`) makes by
    name. It does not see a handler that admits by a flat org-wide or platform role read
    off the token (`authz.org_wide_admin`, `authz.is_platform_admin`,
    `authz.require_platform_admin`), by the sharing reads (`sharing.readable`,
    `sharing.roles`) or by `agents.owns`, nor a call a function outside the handler
    packages makes."""
    assert _unnoted_callers() == set(_UNNOTED_CALLERS)
