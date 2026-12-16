import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from server.knowledge.app import mcp_worker_pg_directory as directory
from server.knowledge.app.mcp_worker_read import WorkerReadRefused, WorkerReadScope
from server.knowledge.domain.mcp_worker_source import ReaderConnection

_WORKER, _SOURCE, _ALICE, _BOB = uuid4(), uuid4(), uuid4(), uuid4()
_PROFILE = "a" * 64
_SCOPE = WorkerReadScope(
    _WORKER,
    "org",
    "team",
    _SOURCE,
    9,
    "bob",
    _BOB,
    4,
    _PROFILE,
    2,
    "urn:resource:selected",
    ReaderConnection("alice", _WORKER, _ALICE, 5, _PROFILE),
    3,
)


async def recheck() -> None:
    """The source is still the one the frame checked."""


@pytest.fixture
def authority(monkeypatch):
    conn = object()
    open_transaction = False

    @asynccontextmanager
    async def transaction(key, *, sources=False):
        nonlocal open_transaction
        assert key == directory.approvals.ApprovalKey("org", "team", _WORKER, _PROFILE)
        # A live frame holds the source lock with the knowledge lock.
        assert sources
        open_transaction = True
        try:
            yield conn
        finally:
            open_transaction = False

    async def deliver():
        assert open_transaction

    approve = AsyncMock(return_value=directory.approvals.WorkerApproval(2, 1, True, True))
    link = AsyncMock(return_value=directory.readers.Link(9, _BOB, 4, 3, True))
    account = AsyncMock(
        side_effect=[
            (_PROFILE, directory.accounts.AccountState(5, True, "realm")),
            (_PROFILE, directory.accounts.AccountState(4, True, "realm")),
        ]
    )
    monkeypatch.setattr(directory.approvals, "scope_transaction", transaction)
    monkeypatch.setattr(directory.approvals, "current_on", approve)
    monkeypatch.setattr(directory.readers, "current_on", link)
    monkeypatch.setattr(directory.accounts, "reader_account_on", account)
    return conn, approve, link, account, AsyncMock(side_effect=deliver)


@pytest.mark.asyncio
async def test_protected_send_uses_current_locked_approval_link_and_exact_accounts(authority):
    conn, approve, link, account, deliver = authority
    await directory.fence_live_delivery(
        _SCOPE, deliver, asyncio.get_running_loop().time() + 2, recheck
    )
    approve.assert_awaited_once_with(
        conn, directory.approvals.ApprovalKey("org", "team", _WORKER, _PROFILE), lock=True
    )
    link.assert_awaited_once_with(
        conn, directory.readers.LinkKey("org", "team", _SOURCE, "bob"), lock=True
    )
    assert [c.args for c in account.await_args_list] == [
        (conn, "org", "team", "alice", _WORKER, _ALICE),
        (conn, "org", "team", "bob", _WORKER, _BOB),
    ]
    assert all(c.kwargs == {"lock": True} for c in account.await_args_list)
    deliver.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_source_change_seen_under_the_source_lock_withholds_the_frame(authority):
    _, approve, _, _, deliver = authority
    changed = AsyncMock(side_effect=WorkerReadRefused("denied"))
    with pytest.raises(WorkerReadRefused, match="^denied$"):
        await directory.fence_live_delivery(
            _SCOPE, deliver, asyncio.get_running_loop().time() + 2, changed
        )
    changed.assert_awaited_once()
    approve.assert_not_awaited()
    deliver.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", ["approval", "link", "account"])
async def test_a_busy_locked_row_withholds_the_frame(authority, busy):
    from server.knowledge.store.pg_worker_row_lock import WorkerRowBusy

    _, approve, link, account, deliver = authority
    {"approval": approve, "link": link, "account": account}[busy].side_effect = WorkerRowBusy
    with pytest.raises(WorkerReadRefused, match="^denied$"):
        await directory.fence_live_delivery(
            _SCOPE, deliver, asyncio.get_running_loop().time() + 2, recheck
        )
    deliver.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", ["approval", "team_access", "link", "account", "realm"])
async def test_final_send_is_refused_after_prior_authority_changes(authority, revoked):
    _, approve, link, account, deliver = authority
    if revoked == "approval":
        approve.return_value = replace(approve.return_value, generation=3)
    elif revoked == "team_access":
        approve.return_value = replace(approve.return_value, team_access=False)
    elif revoked == "link":
        link.return_value = replace(link.return_value, active=False)
    else:
        account.side_effect = [
            (_PROFILE, directory.accounts.AccountState(5, revoked != "account", "realm")),
            (_PROFILE, directory.accounts.AccountState(4, True, "different realm")),
        ]
    with pytest.raises(WorkerReadRefused, match="^denied$"):
        await directory.fence_live_delivery(
            _SCOPE, deliver, asyncio.get_running_loop().time() + 2, recheck
        )
    deliver.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", [False, True])
async def test_a_large_live_body_rechecks_authority_for_each_chunk_within_the_budget(
    monkeypatch, revoked
):
    from types import SimpleNamespace

    from starlette.responses import Response

    from server.core import request_tail
    from server.knowledge.app import mcp_worker_protected as protected

    body = b"x" * (16 * 1024 * 1024)
    sent = 0
    elapsed_ms = 0
    checks = 0
    transactions = 0
    source_locked = False

    async def check():
        nonlocal elapsed_ms, checks
        # Simulate the elapsed budget without waiting for a wall clock.
        elapsed_ms += 20
        if elapsed_ms >= 2000:
            raise TimeoutError
        assert not source_locked
        checks += 1
        if revoked and sent:
            raise WorkerReadRefused("denied")

    async def fence(scope, deliver, deadline, recheck_source):
        nonlocal elapsed_ms, transactions, source_locked
        assert scope == _SCOPE
        elapsed_ms += 10
        if elapsed_ms >= 2000:
            raise TimeoutError
        # The fence transaction holds the source lock shared while it sends.
        source_locked = True
        try:
            transactions += 1
            await deliver()
        finally:
            source_locked = False

    async def live_read(*, resolve, worker, retain, deadline):
        await check()  # The read already verifies current authority before retention.
        await retain(_SCOPE, check, deadline)

    async def app(scope, receive, send):
        await protected.protected_live_read(
            SimpleNamespace(org=_SCOPE.org),
            SimpleNamespace(
                fence_delivery=fence,
                source=None,
                connection=None,
                enrollment=None,
                worker=None,
                worker_approval=None,
                owner_standing=None,
            ),
            deadline=asyncio.get_running_loop().time() + 5,
        )
        await Response(body)(scope, receive, send)

    async def send(message):
        nonlocal sent
        assert source_locked
        sent += len(message.get("body", b""))

    auth = SimpleNamespace(org=_SCOPE.org)
    monkeypatch.setattr(protected, "current_auth", lambda: auth)
    monkeypatch.setattr(protected, "_require_context", lambda org, auth: None)
    monkeypatch.setattr(protected, "read_selected_live", live_read)
    monkeypatch.setattr(protected.request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(protected.session_admission, "require", AsyncMock())
    response = request_tail.RequestTailMiddleware(app)({"type": "http"}, None, send)
    if revoked:
        with pytest.raises(request_tail.RequiredTailError):
            await response
        assert 0 < sent < len(body)
        assert checks == transactions + 2
    else:
        await response
        assert sent == len(body)
        assert checks == transactions + 1


@pytest.mark.asyncio
async def test_the_fence_tags_its_checks_as_the_live_fence(monkeypatch):
    from types import SimpleNamespace

    from starlette.responses import Response

    from server.core import request_tail
    from server.core.ch import current_query_tag
    from server.knowledge.app import mcp_worker_protected as protected

    tags: list[tuple[str, str]] = []
    retained = False

    async def check():
        if retained:
            tags.append(("check", current_query_tag()))

    async def fence(scope, deliver, deadline, recheck_source):
        tags.append(("fence", current_query_tag()))
        await deliver()

    async def live_read(*, resolve, worker, retain, deadline):
        nonlocal retained
        retained = True
        await retain(_SCOPE, check, deadline)

    async def app(scope, receive, send):
        await protected.protected_live_read(
            SimpleNamespace(org=_SCOPE.org),
            SimpleNamespace(
                fence_delivery=fence,
                source=None,
                connection=None,
                enrollment=None,
                worker=None,
                worker_approval=None,
                owner_standing=None,
            ),
            deadline=asyncio.get_running_loop().time() + 5,
        )
        await Response(b"body")(scope, receive, send)

    async def send(message):
        return None

    auth = SimpleNamespace(org=_SCOPE.org)
    monkeypatch.setattr(protected, "current_auth", lambda: auth)
    monkeypatch.setattr(protected, "_require_context", lambda org, auth: None)
    monkeypatch.setattr(protected, "read_selected_live", live_read)
    monkeypatch.setattr(protected.request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(protected.session_admission, "require", AsyncMock())
    await request_tail.RequestTailMiddleware(app)({"type": "http"}, None, send)
    assert tags and {tag for _, tag in tags} == {"knowledge.source.live.fence"}
    assert {kind for kind, _ in tags} == {"check", "fence"}
