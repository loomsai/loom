"""Nothing starts a namespace of another alphabet than the rule's (lowercase letters,
digits and hyphens, starting with a letter or digit).

`namespace.register`, a restore into a fresh target, a grant, a copy into it, a saved
default and a first write that would register the name answer 422 VALIDATION_FAILED for
such a name when no registry row holds it and neither rows nor a live grant are stored
under it. An open erasure names a namespace and stores nothing, so it does not make the
name writable. A name already in use stays writable. A name that fits reads nothing more.
"""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.auth.bearer as bearer_mod
import server.transport.mcp_call as mcp_call
import server.transport.mcp_outcome as mcp_outcome
from server.auth.jwt import AuthInfo, TokenError
from server.core.naming import NEW_NAME_REFUSED, fits_rule
from server.identity.app import namespace_autoregister as ar
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

BAD = "Team_X"
# A person's own token, reaching every namespace of its org.
ALICE = AuthInfo(
    subject="alice", org="o", namespaces=("*",), roles=(Role.WRITER,), is_service_account=False
)


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    ar.forget_all()


def _ch(*, registered: bool = False, stored_in: str = "") -> RecordingCH:
    """Answers the registry read (a row when `registered`) and the in-use read (a row
    when its statement reads the table `stored_in`, the one table holding the name)."""
    ch = RecordingCH(strict=False)
    ch.on("FROM loom.namespaces\n", [{"present": 1}] if registered else [])
    if stored_in:
        ch.on(stored_in, [{"in_use": 1}])
    return ch


def _reads(ch: RecordingCH) -> list[str]:
    return [c.sql for c in ch.calls if c.kind != "insert"]


def _register(ch: RecordingCH, namespace: str = BAD, auth: AuthInfo = ALICE) -> bool:
    return asyncio.run(ar.ensure_registered("o", namespace, auth=auth, op_name="memory.set", ch=ch))


@pytest.mark.parametrize(
    ("name", "fits"),
    [("team-alpha", True), ("a1", True), ("x-", True), (BAD, False), ("My App", False)]
    + [("-x", False), ("", False), ("*", False), ("Team", False)],
)
def test_the_rule_takes_lowercase_letters_digits_and_hyphens(name: str, fits: bool) -> None:
    assert fits_rule(name) is fits


def test_a_first_write_into_a_new_name_of_another_alphabet_is_refused() -> None:
    ch = _ch()
    with pytest.raises(ar.NewNameRefused) as e:
        _register(ch)
    assert e.value.code == "VALIDATION_FAILED" and e.value.message == NEW_NAME_REFUSED
    assert ch.inserted("loom.namespaces") == []


def test_a_refused_name_is_refused_again_with_no_read_for_a_while() -> None:
    ch = _ch()
    with pytest.raises(ar.NewNameRefused):
        _register(ch)
    first = len(ch.calls)
    with pytest.raises(ar.NewNameRefused):
        _register(ch)
    assert len(ch.calls) == first, "the second refusal read again"
    ar._known.evict(("o", BAD))  # the refusal's time ran out
    with pytest.raises(ar.NewNameRefused):
        _register(ch)
    assert len(ch.calls) > first


def test_a_name_that_fits_reads_nothing_more_than_before() -> None:
    """A service account's first write names no owner: one registry read, one insert."""
    sa = dataclasses.replace(ALICE, subject="sa:bot", is_service_account=True)
    ch = _ch()
    assert _register(ch, "team-x", auth=sa) is True
    assert len(_reads(ch)) == 1
    assert len(ch.inserted("loom.namespaces")) == 1


def test_a_registered_name_of_another_alphabet_is_written_and_read_once() -> None:
    ch = _ch(registered=True)
    assert _register(ch) is False
    assert _register(ch) is False
    assert len(_reads(ch)) == 1
    asyncio.run(ar.refuse_new_name("o", BAD, ch=ch))  # a grant on it: no read either
    assert len(_reads(ch)) == 1


@pytest.mark.parametrize("table", ["loom.memory", "loom.namespace_grants"])
def test_a_name_holding_rows_or_a_live_grant_is_registered_with_no_owner(table: str) -> None:
    """A name already in use keeps working: one that holds rows, or that was shared, is
    registered on its first write."""
    ch = _ch(stored_in=table)
    assert _register(ch) is True
    (row,) = ch.inserted("loom.namespaces")
    assert row["namespace"] == BAD and row["owner_email"] == ""


def test_an_open_erasure_alone_does_not_make_the_name_stored() -> None:
    ch = _ch(stored_in="loom.erasure_requests")
    with pytest.raises(ar.NewNameRefused):
        _register(ch)
    (census,) = [sql for sql in _reads(ch) if "in_use" in sql]
    assert "loom.erasure_requests" not in census


def test_a_registry_read_that_fails_leaves_the_write_to_go_on() -> None:
    class _Down(RecordingCH):
        async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
            raise RuntimeError("ch down")

    assert _register(_Down(strict=False)) is False


def test_with_auth_off_or_autoregistration_off_a_write_is_not_judged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = OPERATIONS_BY_NAME["memory.set"]
    ch = _ch()
    ch.install(monkeypatch)

    def _write(auth: Any, *, op: Any = op) -> bool:
        return asyncio.run(ar.maybe_autoregister(op, org="o", namespace=BAD, auth=auth))

    assert _write(None) is False
    # A plane `namespace_autoregister_skip_prefixes` names registers nothing.
    assert _write(ALICE, op=OPERATIONS_BY_NAME["grants.share_agent"]) is False
    monkeypatch.setattr(settings, "namespace_autoregister_enabled", False)
    assert _write(ALICE) is False
    assert ch.calls == []


def test_registering_or_restoring_into_a_new_name_of_another_alphabet_is_refused() -> None:
    """`refuse_taken_name` is the check `namespace.register` and a restore into a fresh
    target make before writing the row."""
    from server.identity.app.namespace import refuse_taken_name

    ch = _ch()
    with pytest.raises(ar.NewNameRefused):
        asyncio.run(refuse_taken_name("o", BAD, "alice", ch))
    asyncio.run(refuse_taken_name("o", "team-x", "alice", ch))  # a name that fits
    ar.forget_all()  # the refusal above is kept for a while
    stored = _ch(stored_in="loom.memory")
    asyncio.run(refuse_taken_name("o", BAD, "alice", stored))


def test_a_grant_on_a_new_name_of_another_alphabet_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.identity.api.models_grants import GrantsCreateInput
    from server.identity.app import grants

    async def _nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def _write(*_a: Any, **_k: Any) -> Any:
        return "now", "bob"

    _ch().install(monkeypatch)
    monkeypatch.setattr(grants, "_enforce_code_ceiling", _nothing)
    monkeypatch.setattr(grants, "_create_grant", _write)
    inp = GrantsCreateInput(org="o", namespace=BAD, subject="bob", role="viewer")
    with pytest.raises(ar.NewNameRefused):
        asyncio.run(grants.store_grant(inp))
    asyncio.run(grants.store_grant(inp.model_copy(update={"namespace": "team-x"})))


@pytest.mark.parametrize("op_name", ["memory.copy_to", "memory.cross_promote"])
@pytest.mark.parametrize("stored_in", ["", "loom.memory"])
def test_a_copy_into_a_new_name_of_another_alphabet_is_refused(
    monkeypatch: pytest.MonkeyPatch, op_name: str, stored_in: str
) -> None:
    """A copy starts its target as a first write does, judged after the caller's role on
    it; one into a name in use goes on."""

    class _Checked(Exception):
        pass

    async def _scope(*_a: Any, **_k: Any) -> bool:
        return True

    async def _gate(*_a: Any, **_k: Any) -> None:
        raise _Checked

    ch = _ch(stored_in=stored_in).install(monkeypatch)
    monkeypatch.setattr("server.auth.authz.row_in_scope", _scope)
    monkeypatch.setattr("server.memory.app.copy_ops.gate_row", _gate)
    monkeypatch.setattr("server.memory.app.copy_ops._resolve_subject_local", lambda: "alice")
    op = OPERATIONS_BY_NAME[op_name]
    source = {"memory_key": "k"} if op_name == "memory.copy_to" else {"from_memory_id": "m"}
    inp = op.input_model(from_org="o", from_namespace="team", to_namespace=BAD, **source)
    with pytest.raises(_Checked if stored_in else ar.NewNameRefused):
        asyncio.run(op.handler(inp))  # type: ignore[arg-type]
    assert [c for c in ch.calls if c.kind == "insert"] == []


@pytest.mark.parametrize("op_name", ["memory.copy_to", "memory.cross_promote"])
def test_a_caller_who_cannot_write_the_copy_target_is_refused_for_that_first(
    monkeypatch: pytest.MonkeyPatch, op_name: str
) -> None:
    """The role check on the target comes before the name's: a token that may not write a
    new name of another alphabet is refused as for any namespace it may not write, so the
    answer does not tell it whether the name is in use."""
    from server.auth.context import set_current_auth
    from server.core.errors import AuthInsufficientError

    admin_of_a = dataclasses.replace(ALICE, namespaces=("team-a",), roles=(Role.ADMIN,))
    ch = _ch().install(monkeypatch)
    monkeypatch.setattr("server.memory.app.copy_ops._resolve_subject_local", lambda: "alice")
    op = OPERATIONS_BY_NAME[op_name]
    source = {"memory_key": "k"} if op_name == "memory.copy_to" else {"from_memory_id": "m"}
    inp = op.input_model(from_org="o", from_namespace="team-a", to_namespace=BAD, **source)

    async def _copy() -> None:
        set_current_auth(admin_of_a)
        await op.handler(inp)

    with pytest.raises(AuthInsufficientError):
        asyncio.run(_copy())
    assert not [c for c in ch.calls if BAD in str(c.params or "") and "in_use" in c.sql]


def test_a_knowledge_move_into_a_new_name_of_another_alphabet_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth.context import set_current_auth
    from server.knowledge.api.models_knowledge import KnowledgeMoveInput
    from server.knowledge.app.move import handle_knowledge_move

    ch = _ch().install(monkeypatch)
    inp = KnowledgeMoveInput(org="o", namespace="team-a", to_namespace=BAD, source_uris=["a.md"])

    async def _move() -> None:
        set_current_auth(ALICE)
        await handle_knowledge_move(inp)

    with pytest.raises(ar.NewNameRefused):
        asyncio.run(_move())
    assert ch.inserted("loom.namespaces") == []


# A token scoped to `team-a` alone.
TEAM_A = dataclasses.replace(ALICE, namespaces=("team-a",))


@pytest.mark.parametrize(
    ("token", "stored_in", "saved"),
    [(ALICE, "", False), (ALICE, "loom.memory", True)]
    + [(TEAM_A, "", False), (TEAM_A, "loom.memory", False)],
)
def test_a_new_name_of_another_alphabet_is_never_saved_as_a_default(
    monkeypatch: pytest.MonkeyPatch, token: AuthInfo, stored_in: str, saved: bool
) -> None:
    """The picker saves a name already in use that the token reaches by its claims and
    grants, and refuses one no first write could start. A token that does not reach the
    name gets that refusal whether the name is in use or not, with no read of it."""
    from server.identity.app import me_callers, me_routes

    async def _caller(_request: Any) -> tuple[str, str]:
        return "alice", "o"

    async def _bearer(*_a: Any, **_k: Any) -> AuthInfo:
        return token

    ch = _ch(stored_in=stored_in).install(monkeypatch)
    monkeypatch.setattr(me_callers, "caller_identity", _caller)
    monkeypatch.setattr(bearer_mod, "verify_bearer_header", _bearer)
    app = FastAPI()
    me_routes.attach(app)
    r = TestClient(app).post("/v1/me/set-default-namespace", json={"namespace": BAD})
    assert r.status_code == (200 if saved else 422), r.text
    if not saved:
        assert r.json()["detail"] == {"code": "VALIDATION_FAILED", "message": NEW_NAME_REFUSED}
    assert len(ch.inserted("loom.user_state")) == int(saved)
    if token is TEAM_A:  # nothing is read of the name: only of the token's own namespaces
        assert not [c for c in ch.calls if BAD in str(c.params or "")]


def _verify(token: str, *, secret: str | None = None) -> AuthInfo:
    if token != "alice":
        raise TokenError("bad token")
    return ALICE


@pytest.fixture
def transports(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`memory.set` on both transports with the real gate and first-write registration
    over a ClickHouse where nothing names `BAD`. The handler records each
    namespace it ran in; `rows` holds each refusal's ledger error code."""
    from server.transport import http as http_mod

    ran: list[str] = []
    rows: list[str] = []

    async def _handler(inp: Any) -> Any:
        ran.append(inp.namespace)
        raise RuntimeError("the probe answers nothing")

    async def _noop(*_a: Any, **_k: Any) -> Any:
        return None

    async def _defaults(auth: Any, client_name: Any = None) -> dict[str, Any]:
        return {"org": "o", "namespace": "", "agent": "a"}

    def _row(*_a: Any, **kw: Any) -> None:
        rows.append(kw.get("error_code") or "")

    op = dataclasses.replace(OPERATIONS_BY_NAME["memory.set"], handler=_handler)
    _ch().install(monkeypatch)
    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", _noop)
    monkeypatch.setattr("server.identity.app.restricted_access.note_restricted_access", AsyncMock())
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "identity_provider", "", raising=False)
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(side_effect=_verify))
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [op])
    monkeypatch.setattr(http_mod, "_emit_event", _row)
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, "loom_probe_memory_set", op)
    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    monkeypatch.setattr(mcp_call, "_emit_mcp_event", _row)
    monkeypatch.setattr(mcp_outcome, "_emit_mcp_event", lambda *a, **k: None)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    return {"http": TestClient(app, raise_server_exceptions=False), "ran": ran, "rows": rows}


BODY = {"org": "o", "agent": "a", "memory_key": "k", "value": "v"}


def test_a_first_write_into_a_new_name_is_refused_over_http_with_its_ledger_row(
    transports: dict[str, Any],
) -> None:
    r = transports["http"].post(
        "/v1/memory.set", json={**BODY, "namespace": BAD}, headers={"Authorization": "Bearer alice"}
    )
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"code": "VALIDATION_FAILED", "message": NEW_NAME_REFUSED}
    assert transports["ran"] == []
    assert transports["rows"] == ["VALIDATION_FAILED"]


def test_a_first_write_into_a_new_name_is_refused_over_mcp_in_the_batch(
    transports: dict[str, Any],
) -> None:
    params = {"name": "loom_probe_memory_set", "arguments": {**BODY, "namespace": BAD}}
    result = asyncio.run(mcp_call._call_tool(1, params, auth=ALICE))["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "VALIDATION_FAILED"
    assert transports["ran"] == []
    assert transports["rows"] == ["VALIDATION_FAILED"]


def test_a_write_to_a_name_that_fits_reaches_its_handler(transports: dict[str, Any]) -> None:
    r = transports["http"].post(
        "/v1/memory.set",
        json={**BODY, "namespace": "team-x"},
        headers={"Authorization": "Bearer alice"},
    )
    assert r.status_code == 500  # the probe answers nothing
    assert transports["ran"] == ["team-x"]


def test_an_upload_into_a_new_name_of_another_alphabet_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import upload_routes

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    _ch().install(monkeypatch)
    monkeypatch.setattr(upload_routes, "verify_bearer_header", AsyncMock(return_value=ALICE))
    monkeypatch.setattr(upload_routes, "check_authorized", _noop)
    monkeypatch.setattr(upload_routes, "check_acted_for", _noop)
    monkeypatch.setattr(upload_routes, "note_restricted_access", _noop)
    monkeypatch.setattr(upload_routes, "_admit", lambda *_a: None)
    app = FastAPI()
    upload_routes.attach(app)
    r = TestClient(app).post(
        "/v1/knowledge.upload",
        params={"org": "o", "namespace": BAD, "filename": "a.md"},
        content=b"# a\n",
    )
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"code": "VALIDATION_FAILED", "message": NEW_NAME_REFUSED}
