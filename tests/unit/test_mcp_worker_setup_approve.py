from dataclasses import replace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pydantic
import pytest

from server.erasure.app import ledger_reads
from server.knowledge.api.models_worker_setup import WorkerApproveInput
from server.knowledge.app import mcp_worker_setup_approve as approve
from server.knowledge.app.mcp_worker_approval import namespace_erasing
from server.knowledge.store.pg_mcp_worker_approvals import (
    LIVE,
    SNAPSHOT,
    ApprovalKey,
    WorkerApproval,
)

_WORKER = UUID(int=3)


def _input(**fields) -> WorkerApproveInput:
    body = {
        "org": "org",
        "namespace": "team",
        "worker_id": _WORKER,
        "profile_digest": "b" * 64,
        "modes": ["live", "snapshot"],
        "expected_generation": "9007199254740993",
    }
    return WorkerApproveInput(**(body | fields))


def _apply(monkeypatch, **behaviour) -> AsyncMock:
    routes = Mock()
    monkeypatch.setattr(approve, "current_routes", lambda: routes)
    apply = AsyncMock(**behaviour)
    monkeypatch.setattr(approve, "apply_worker_approval", apply)
    return apply


@pytest.mark.asyncio
async def test_an_approval_answers_its_new_exact_generation(monkeypatch) -> None:
    apply = _apply(monkeypatch, return_value=WorkerApproval(2**53 + 3, LIVE, True, True))
    result = await approve.handle_worker_approve(_input(team_access=True))
    assert result.status == "ok" and result.approval_generation == "9007199254740995"
    (change,) = apply.await_args.args
    assert change.key == ApprovalKey("org", "team", _WORKER, "b" * 64)
    assert change.expected_generation == 2**53 + 1
    assert change.modes == LIVE | SNAPSHOT and change.team_access
    assert apply.await_args.kwargs["routes"] is approve.current_routes()


@pytest.mark.asyncio
async def test_a_stale_generation_is_told_apart_from_a_refusal(monkeypatch) -> None:
    _apply(monkeypatch, side_effect=approve.WorkerApprovalStale())
    assert (await approve.handle_worker_approve(_input())).status == "stale"
    _apply(monkeypatch, side_effect=approve.WorkerSetupRefused())
    result = await approve.handle_worker_approve(_input())
    assert result.status == "denied" and result.approval_generation is None


@pytest.mark.asyncio
async def test_without_worker_routes_only_an_administrator_hears_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(approve, "current_routes", lambda: None)
    apply = AsyncMock(side_effect=approve.WorkerSetupUnavailable())
    monkeypatch.setattr(approve, "apply_worker_approval", apply)
    assert (await approve.handle_worker_approve(_input())).status == "unavailable"
    # The approval layer decides, after its administrator check, with no routes at all.
    assert apply.await_args.kwargs["routes"] is None


@pytest.mark.asyncio
async def test_an_empty_mode_list_revokes(monkeypatch) -> None:
    apply = _apply(monkeypatch, return_value=WorkerApproval(9, 0, False, False))
    result = await approve.handle_worker_approve(_input(modes=[], expected_generation="8"))
    assert result.status == "ok" and result.approval_generation == "9"
    (change,) = apply.await_args.args
    assert change.modes == 0 and change.expected_generation == 8


def test_a_generation_past_the_bigint_range_is_invalid() -> None:
    assert _input(expected_generation=str(2**63 - 1)).expected_generation == str(2**63 - 1)
    with pytest.raises(pydantic.ValidationError):
        _input(expected_generation=str(2**63))


@pytest.mark.parametrize(
    "generation", ["", "-1", "01", "1.0", " 1", "1" * 20, 5], ids=lambda value: repr(value)
)
def test_a_generation_is_exact_decimal_text(generation) -> None:
    with pytest.raises(ValueError):
        _input(expected_generation=generation)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rows", "erasing"),
    [
        ([], False),
        ([{"scope_type": "namespace", "scope_value": "team"}], True),
        ([{"scope_type": "namespace_list", "scope_value": '["other"]'}], False),
        ([{"scope_type": "namespace_list", "scope_value": '["other","team"]'}], True),
        ([{"scope_type": "namespace_list", "scope_value": "not json"}], True),
        ([{"scope_type": "unknown", "scope_value": ""}], True),
        ([{"scope_type": "namespace_list", "scope_value": '["other"]'}] * 100, True),
    ],
)
async def test_an_unfinished_namespace_erasure_fences_the_approval(
    monkeypatch, rows, erasing
) -> None:
    scopes = AsyncMock(return_value=rows)
    monkeypatch.setattr(ledger_reads.pg_ledger, "open_namespace_scopes_on", scopes)
    conn = object()
    assert await namespace_erasing(conn, "org", "team") is erasing
    scopes.assert_awaited_once_with(conn, "org", "team", 100)


@pytest.mark.asyncio
async def test_the_erasure_read_runs_on_the_approval_transaction() -> None:
    conn = Mock(fetch=AsyncMock(return_value=[]))
    assert not await ledger_reads.namespace_erasure_open_on(conn, "org", "team")
    query, *args = conn.fetch.await_args.args
    assert "completed_at IS NULL AND abandoned_at IS NULL" in query
    assert "scope_type NOT IN ('user_id', 'session', 'speaker')" in query
    assert args == ["org", "team", 100]


@pytest.mark.parametrize(
    "token",
    [
        {"read_user_id": "u1"},
        {"read_scope": "own_user"},
        {"read_user_id": "u1", "read_scope": "own_session"},
    ],
    ids=["pinned_user", "own_user", "own_session"],
)
@pytest.mark.parametrize(
    "name", ["knowledge.source.worker_profiles", "knowledge.source.worker_approve"]
)
def test_a_token_bounded_below_the_namespace_is_refused(token, name) -> None:
    from types import SimpleNamespace

    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core.errors import AuthInsufficientError
    from server.identity.domain.read_scope import WHOLE_NAMESPACE, bind_request_read_filters
    from server.operations.base import Role
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    auth = AuthInfo(
        subject="alice",
        org="org",
        namespaces=("team",),
        roles=(Role.ADMIN,),
        is_service_account=False,
        session_id="s1",
        **token,
    )
    body = SimpleNamespace(user_id="-", session_id="-")
    try:
        with pytest.raises(AuthInsufficientError, match="namespace-scoped token"):
            gates.read_scope(OPERATIONS_BY_NAME[name], auth, body)
        # The same administrator with a namespace-scoped token passes this gate.
        gates.read_scope(
            OPERATIONS_BY_NAME[name], replace(auth, read_user_id="", read_scope=""), body
        )
    finally:
        set_current_auth(None)
        bind_request_read_filters(None, WHOLE_NAMESPACE)
