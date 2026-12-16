"""Read a collection member's approved worker profiles and own accounts from real Postgres."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import pytest

from tests.integration._resources import unique_org
from tests.integration.test_pg_authority import pg_authority as pg_authority
from tests.integration.test_pg_authority import pg_conn as pg_conn

if TYPE_CHECKING:
    from asyncpg import Connection

    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

# The statement reads every active approval; the handler drops those the routes file
# does not provision with one of their modes.
_IN_FORCE = (UUID(int=1), "a" * 64)  # active, with accounts
_REVOKED = (UUID(int=2), "b" * 64)  # approved, then revoked
_DORMANT = (UUID(int=3), "c" * 64)  # active on snapshot alone, with a linked account
_WIDER = (UUID(int=4), "d" * 64)  # active on live and snapshot; revoked accounts only
_UNLISTED = (UUID(int=5), "e" * 64)  # active, with no account


def _connection(n: int) -> UUID:
    return UUID(int=100 + n)


async def _approve(conn: Connection, org: str, key: tuple[UUID, str], modes: int) -> int:
    from server.knowledge.store import pg_mcp_worker_approvals as approvals

    origin = _origin()
    approval_key = approvals.ApprovalKey(org, "team", *key)
    saved = await approvals.replace_on(
        conn, approval_key, expected_generation=0, modes=modes, team_access=True, origin=origin
    )
    assert saved is not None and saved.active
    return saved.generation


async def _enroll(
    conn: Connection, account: accounts.AccountKey, generation: int, *, revoke: bool = False
) -> None:
    """Link the account as an enrollment does, and revoke it after when asked."""
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

    issued_at = await conn.fetchval(
        "SELECT floor(extract(epoch FROM statement_timestamp()))::bigint"
    )
    challenge = accounts.Challenge(account, generation, uuid4(), issued_at, issued_at + 60)
    assert await accounts.issue_challenge(conn, challenge, _origin())
    assert await accounts.consume_challenge(conn, challenge, resource_space=None)
    if revoke:
        assert await accounts.revoke_account(conn, account, generation=generation, origin=_origin())


def _origin() -> accounts.WriteOrigin:
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

    return accounts.WriteOrigin("pg-member-page", "-", "pg-member-page", "asserted")


async def _seed(org: str) -> None:
    from server.knowledge.store import pg_mcp_worker_approvals as approvals
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

    def account(namespace: str, subject: str, key: tuple[UUID, str], n: int):
        return accounts.AccountKey(org, namespace, subject, *key, _connection(n))

    team = approvals.ApprovalKey(org, "team", *_IN_FORCE)
    async with approvals.scope_transaction(team) as conn:
        await _approve(conn, org, _IN_FORCE, approvals.LIVE)
        revoked = await _approve(conn, org, _REVOKED, approvals.LIVE)
        retired = await approvals.replace_on(
            conn,
            approvals.ApprovalKey(org, "team", *_REVOKED),
            expected_generation=revoked,
            modes=0,
            team_access=False,
            origin=_origin(),
        )
        assert retired is not None and not retired.active
        await _approve(conn, org, _DORMANT, approvals.SNAPSHOT)
        await _approve(conn, org, _WIDER, approvals.LIVE | approvals.SNAPSHOT)
        await _approve(conn, org, _UNLISTED, approvals.LIVE)
        # Each write stamps clock_timestamp(), so the later write here is the later row.
        await _enroll(conn, account("team", "alice", _IN_FORCE, 1), 3)
        await _enroll(conn, account("team", "alice", _IN_FORCE, 2), 5, revoke=True)
        await _enroll(conn, account("team", "bob", _IN_FORCE, 3), 7)
        await _enroll(conn, account("team", "alice", _DORMANT, 4), 2)
        await _enroll(conn, account("team", "alice", _WIDER, 5), 4, revoke=True)
        await _enroll(conn, account("team", "alice", _WIDER, 6), 6, revoke=True)
    other = approvals.ApprovalKey(org, "other", *_IN_FORCE)
    async with approvals.scope_transaction(other) as conn:
        # Linked and written last, but in another collection.
        await _enroll(conn, account("other", "alice", _IN_FORCE, 7), 9)


async def _cleanup(pg_conn: Connection, org: str) -> None:
    from server.core import pg

    try:
        async with asyncio.timeout(10), pg_conn.transaction():
            for statement in (
                "DELETE FROM loom.mcp_worker_enrollment_challenges WHERE org = $1",
                "DELETE FROM loom.mcp_worker_accounts WHERE org = $1",
                "DELETE FROM loom.mcp_worker_approvals WHERE org = $1",
            ):
                await pg_conn.execute(statement, org)
    finally:
        async with asyncio.timeout(10):
            await pg.close_pool()


@pytest.mark.asyncio
async def test_a_member_page_reads_approved_profiles_and_only_the_callers_own_accounts(
    pg_conn: Connection,
) -> None:
    from server.knowledge.store import pg_mcp_worker_approvals as approvals

    org = unique_org("worker-pg-member-page")
    live, snapshot = approvals.LIVE, approvals.SNAPSHOT
    account = approvals.MemberAccount
    member = approvals.MemberApproval
    try:
        async with asyncio.timeout(15):
            await _seed(org)
            alice = await approvals.member_page(org, "team", "alice", after=None, limit=50)
            assert list(alice) == [_IN_FORCE, _DORMANT, _WIDER, _UNLISTED]
            assert alice == {
                # The linked account, though a revoked one was written after it.
                _IN_FORCE: member(live, True, account(_connection(1), 3, True)),
                _DORMANT: member(snapshot, True, account(_connection(4), 2, True)),
                # No linked account: the one written last.
                _WIDER: member(live | snapshot, True, account(_connection(6), 6, False)),
                _UNLISTED: member(live, True, None),
            }
            bob = await approvals.member_page(org, "team", "bob", after=None, limit=50)
            assert bob == {
                _IN_FORCE: member(live, True, account(_connection(3), 7, True)),
                _DORMANT: member(snapshot, True, None),
                _WIDER: member(live | snapshot, True, None),
                _UNLISTED: member(live, True, None),
            }
            cut = await approvals.member_page(org, "team", "alice", after=None, limit=1)
            assert cut == {_IN_FORCE: alice[_IN_FORCE]}
            later = await approvals.member_page(org, "team", "alice", after=_IN_FORCE, limit=2)
            assert later == {key: alice[key] for key in (_DORMANT, _WIDER)}
            # The other collection approves nothing, so its own account lists no profile.
            assert await approvals.member_page(org, "other", "alice", after=None, limit=50) == {}
    finally:
        await _cleanup(pg_conn, org)
