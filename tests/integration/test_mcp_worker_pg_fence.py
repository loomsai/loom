"""Check the source worker's frame handoff against real Postgres revocations."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org
from tests.integration.test_pg_authority import pg_authority as pg_authority
from tests.integration.test_pg_authority import pg_conn as pg_conn
from tests.integration.test_pg_authority import process_ch as process_ch

if TYPE_CHECKING:
    from asyncpg import Connection

    from server.knowledge.app.mcp_worker_read import WorkerReadScope
    from server.knowledge.store import pg_mcp_worker_approvals as approvals
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts
    from server.knowledge.store import pg_mcp_worker_readers as readers


@dataclass(frozen=True)
class _Case:
    scope: WorkerReadScope
    approval_key: approvals.ApprovalKey
    origin: accounts.WriteOrigin
    reader: accounts.AccountKey
    link_key: readers.LinkKey
    link: readers.Link
    realm: str


async def _account(
    conn: Connection, account: accounts.AccountKey
) -> tuple[str, accounts.AccountState] | None:
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

    return await accounts.reader_account_on(
        conn,
        account.org,
        account.namespace,
        account.requester,
        account.worker_id,
        account.connection_id,
    )


async def _seed_accounts(
    conn: Connection,
    owner: accounts.AccountKey,
    reader: accounts.AccountKey,
    origin: accounts.WriteOrigin,
    realm: str,
) -> None:
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

    issued_at = await conn.fetchval(
        "SELECT floor(extract(epoch FROM statement_timestamp()))::bigint"
    )
    for account in (owner, reader):
        challenge = accounts.Challenge(account, 1, uuid4(), issued_at, issued_at + 60)
        assert await accounts.issue_challenge(conn, challenge, origin)
        assert await accounts.consume_challenge(conn, challenge, resource_space=realm)
        assert await _account(conn, account) == (
            account.profile_digest,
            accounts.AccountState(1, True, realm),
        )


async def _seed_source(org: str) -> _Case:
    from server.knowledge.app.mcp_worker_read import WorkerReadScope
    from server.knowledge.domain.mcp_worker_source import ReaderConnection
    from server.knowledge.store import pg_mcp_worker_approvals as approvals
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts
    from server.knowledge.store import pg_mcp_worker_readers as readers

    namespace, worker_id, source_id = "team", uuid4(), uuid4()
    profile, realm = "a" * 64, "b" * 64
    key = approvals.ApprovalKey(org, namespace, worker_id, profile)
    owner = accounts.AccountKey(org, namespace, "owner", worker_id, profile, uuid4())
    reader = accounts.AccountKey(org, namespace, "reader", worker_id, profile, uuid4())
    link_key = readers.LinkKey(org, namespace, source_id, reader.requester)
    origin = accounts.WriteOrigin("pg-fence", "-", "pg-fence", "asserted")
    async with approvals.scope_transaction(key) as conn:
        approval = await approvals.replace_on(
            conn, key, expected_generation=0, modes=approvals.LIVE, team_access=True, origin=origin
        )
        assert approval is not None
        assert approval == approvals.WorkerApproval(approval.generation, approvals.LIVE, True, True)
        await _seed_accounts(conn, owner, reader, origin, realm)
        link_gen = await readers.set_on(
            conn,
            link_key,
            selection_generation=1,
            connection_id=reader.connection_id,
            connection_generation=1,
            expected_link_generation=0,
            origin=origin,
        )
        assert link_gen is not None
        link = readers.Link(1, reader.connection_id, 1, link_gen, True)
        assert await readers.current_on(conn, link_key) == link
    scope = WorkerReadScope(
        worker_id=worker_id,
        org=org,
        namespace=namespace,
        source_id=source_id,
        selection_generation=1,
        requester=reader.requester,
        connection_id=reader.connection_id,
        connection_generation=1,
        profile_digest=profile,
        approval_generation=approval.generation,
        resource_id="synthetic-resource",
        enrollment_generation=link_gen,
        source_owner=ReaderConnection(owner.requester, worker_id, owner.connection_id, 1, profile),
    )
    return _Case(scope, key, origin, reader, link_key, link, realm)


async def _apply_revocation(conn: Connection, case: _Case, revocation: str) -> None:
    from server.knowledge.store import pg_mcp_worker_approvals as approvals
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts
    from server.knowledge.store import pg_mcp_worker_readers as readers

    if revocation == "unlink":
        assert await readers.revoke_on(
            conn,
            case.link_key,
            expected_link_generation=case.link.link_generation,
            origin=case.origin,
        )
    elif revocation == "account":
        assert await accounts.revoke_account(conn, case.reader, generation=1, origin=case.origin)
    else:
        generation = case.scope.approval_generation
        retired = await approvals.replace_on(
            conn,
            case.approval_key,
            expected_generation=generation,
            modes=0,
            team_access=False,
            origin=case.origin,
        )
        assert retired is not None and retired.generation > generation
        assert retired == approvals.WorkerApproval(retired.generation, 0, False, False)


async def _assert_revoked(pg_conn: Connection, case: _Case, revocation: str) -> None:
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts
    from server.knowledge.store import pg_mcp_worker_readers as readers

    if revocation == "unlink":
        unlinked = await readers.current_on(pg_conn, case.link_key)
        assert unlinked is not None and unlinked.link_generation > case.link.link_generation
        assert unlinked == replace(
            case.link, active=False, link_generation=unlinked.link_generation
        )
    elif revocation == "account":
        assert await _account(pg_conn, case.reader) == (
            case.reader.profile_digest,
            accounts.AccountState(1, False, case.realm),
        )


async def _assert_publication_order(pg_conn: Connection, case: _Case, revocation: str) -> None:
    from server.knowledge.app.mcp_worker_pg_directory import fence_live_delivery
    from server.knowledge.app.mcp_worker_read import WorkerReadRefused
    from server.knowledge.store import pg_mcp_worker_approvals as approvals

    loop = asyncio.get_running_loop()
    frame_entered, release_frame = asyncio.Event(), asyncio.Event()
    revoker_ready: asyncio.Future[int] = loop.create_future()
    order: list[str] = []

    async def deliver() -> None:
        frame_entered.set()
        await release_frame.wait()
        order.append("frame")

    async def revoke() -> None:
        async with approvals.scope_transaction(case.approval_key) as conn:
            revoker_ready.set_result(conn.get_server_pid())
            await frame_entered.wait()
            await _apply_revocation(conn, case, revocation)
        order.append("revoked")

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(revoke())
        revoker_pid = await revoker_ready

        async def revoker_blocked() -> bool:
            return await pg_conn.fetchval(
                "SELECT cardinality(pg_blocking_pids($1)) > 0", revoker_pid
            )

        tasks.create_task(fence_live_delivery(case.scope, deliver, loop.time() + 5, _current))
        await frame_entered.wait()
        await eventually(
            revoker_blocked,
            max_wait=1,
            interval=0.01,
            description="Postgres blocks revocation behind the held frame",
        )
        release_frame.set()
    assert order == ["frame", "revoked"]
    await _assert_revoked(pg_conn, case, revocation)
    with pytest.raises(WorkerReadRefused, match="^denied$"):
        await fence_live_delivery(case.scope, deliver, loop.time() + 5, _current)
    assert order == ["frame", "revoked"]


class _RollBack(Exception):
    """Leaves the uncommitted revocation unapplied."""


async def _assert_busy_row_withholds_the_frame(case: _Case, revocation: str) -> None:
    from server.knowledge.app.mcp_worker_pg_directory import fence_live_delivery
    from server.knowledge.app.mcp_worker_read import WorkerReadRefused
    from server.knowledge.store import pg_mcp_worker_approvals as approvals

    loop = asyncio.get_running_loop()
    delivered: list[str] = []

    async def deliver() -> None:
        delivered.append("frame")

    with pytest.raises(_RollBack):
        async with approvals.scope_transaction(case.approval_key) as conn:
            await _apply_revocation(conn, case, revocation)
            # The row is locked by the uncommitted revocation: NOWAIT refuses the frame,
            # where a waiting lock would end in TimeoutError at the deadline.
            with pytest.raises(WorkerReadRefused, match="^denied$"):
                await fence_live_delivery(case.scope, deliver, loop.time() + 5, _current)
            raise _RollBack
    assert delivered == []


async def _current() -> None:
    """The source row is unchanged; these tests change Postgres authority alone."""


async def _assert_writer_waits_for_running_frames_only(pg_conn: Connection, case: _Case) -> None:
    from server.core import pg
    from server.knowledge.app.mcp_worker_pg_directory import fence_live_delivery
    from server.knowledge.store import pg_source_lock

    loop = asyncio.get_running_loop()
    first_entered, release_first = asyncio.Event(), asyncio.Event()
    order: list[str] = []

    async def first() -> None:
        first_entered.set()
        await release_first.wait()
        order.append("first frame")

    async def later() -> None:
        order.append("later frame")

    async def write() -> None:
        async with pg_source_lock.exclusive(case.scope.org, case.scope.namespace, wait_s=5):
            order.append("write")

    async def waiting(count: int) -> bool:
        # Waiters on this namespace's source lock alone (a bigint advisory key).
        return await pg_conn.fetchval(
            f"WITH k AS (SELECT {pg.SOURCES_LOCK_KEY} AS key) "
            "SELECT count(*) = $3 FROM pg_locks, k WHERE locktype = 'advisory' "
            "AND NOT granted AND objsubid = 1 "
            "AND classid::bigint = (k.key >> 32) & 4294967295 "
            "AND objid::bigint = k.key & 4294967295",
            case.scope.org,
            case.scope.namespace,
            count,
        )

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(fence_live_delivery(case.scope, first, loop.time() + 5, _current))
        await first_entered.wait()
        tasks.create_task(write())
        await eventually(
            lambda: waiting(1), max_wait=1, interval=0.01, description="the write waits"
        )
        # A frame that starts after the write queued waits behind it, not ahead of it.
        tasks.create_task(fence_live_delivery(case.scope, later, loop.time() + 5, _current))
        await eventually(
            lambda: waiting(2), max_wait=1, interval=0.01, description="the later frame waits"
        )
        release_first.set()
    assert order == ["first frame", "write", "later frame"]


async def _cleanup(pg_conn: Connection, org: str) -> None:
    from server.core import pg

    try:
        async with asyncio.timeout(10), pg_conn.transaction():
            for statement in (
                "DELETE FROM loom.mcp_worker_source_readers WHERE org = $1",
                "DELETE FROM loom.mcp_worker_enrollment_challenges WHERE org = $1",
                "DELETE FROM loom.mcp_worker_accounts WHERE org = $1",
                "DELETE FROM loom.mcp_worker_approvals WHERE org = $1",
                "DELETE FROM loom.erasure_ledger WHERE org = $1",
            ):
                await pg_conn.execute(statement, org)
    finally:
        async with asyncio.timeout(10):
            await pg.close_pool()


@pytest.mark.asyncio
@pytest.mark.parametrize("revocation", ["unlink", "account", "approval"])
async def test_live_delivery_serializes_with_revocation(
    pg_conn: Connection, revocation: str
) -> None:
    org = unique_org("worker-pg-fence")
    try:
        async with asyncio.timeout(15):
            await _assert_publication_order(pg_conn, await _seed_source(org), revocation)
    finally:
        await _cleanup(pg_conn, org)


@pytest.mark.asyncio
async def test_source_write_waits_for_running_frames_only(pg_conn: Connection) -> None:
    org = unique_org("worker-pg-source-lock")
    try:
        async with asyncio.timeout(15):
            await _assert_writer_waits_for_running_frames_only(pg_conn, await _seed_source(org))
    finally:
        await _cleanup(pg_conn, org)


@pytest.mark.asyncio
@pytest.mark.parametrize("revocation", ["unlink", "account", "approval"])
async def test_a_busy_authority_row_withholds_the_frame(
    pg_conn: Connection, revocation: str
) -> None:
    org = unique_org("worker-pg-busy-row")
    try:
        async with asyncio.timeout(15):
            await _assert_busy_row_withholds_the_frame(await _seed_source(org), revocation)
    finally:
        await _cleanup(pg_conn, org)


async def _assert_accounts_stay_in_their_collection(case: _Case) -> None:
    from server.knowledge.store import pg_mcp_worker_approvals as approvals
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

    reader, scope = case.reader, case.scope
    elsewhere = accounts.AccountKey(
        scope.org, "elsewhere", reader.requester, reader.worker_id, reader.profile_digest, uuid4()
    )
    other = approvals.ApprovalKey(scope.org, "elsewhere", reader.worker_id, reader.profile_digest)
    async with approvals.scope_transaction(other) as conn:
        # As Loom's own flow requires, the other collection has a current approval first.
        approval = await approvals.replace_on(
            conn,
            other,
            expected_generation=0,
            modes=approvals.LIVE,
            team_access=True,
            origin=case.origin,
        )
        assert approval is not None
        issued_at = await conn.fetchval(
            "SELECT floor(extract(epoch FROM statement_timestamp()))::bigint"
        )
        challenge = accounts.Challenge(elsewhere, 1, uuid4(), issued_at, issued_at + 60)
        assert await accounts.issue_challenge(conn, challenge, case.origin)
        assert await accounts.consume_challenge(conn, challenge, resource_space=case.realm)
        # The team reader's own connection cannot be enrolled here as well.
        rebind = accounts.AccountKey(
            scope.org,
            "elsewhere",
            reader.requester,
            reader.worker_id,
            reader.profile_digest,
            reader.connection_id,
        )
        second = accounts.Challenge(rebind, 2, uuid4(), issued_at, issued_at + 60)
        # Issuing succeeds; the (org, connection_id) key refuses the second collection.
        assert await accounts.issue_challenge(conn, second, case.origin)
        assert not await accounts.consume_challenge(conn, second, resource_space=case.realm)
    args = (reader.requester, reader.worker_id)
    team = await accounts.current_reader_account(scope.org, "team", *args, reader.connection_id)
    assert team is not None and team[1].generation == 1 and team[1].active
    # Each collection's account answers only there.
    assert not await accounts.current_reader_account(
        scope.org, "elsewhere", *args, reader.connection_id
    )
    assert not await accounts.current_reader_account(
        scope.org, "team", *args, elsewhere.connection_id
    )
    assert await accounts.current_reader_account(
        scope.org, "elsewhere", *args, elsewhere.connection_id
    )


async def _assert_links_found_by_spelling(case: _Case) -> None:
    """A reader's active links are found by any spelling in any case, within one
    collection's source only, and an unlinked or another subject's link never is."""
    from server.knowledge.store import pg_mcp_worker_approvals as approvals
    from server.knowledge.store import pg_mcp_worker_readers as readers

    scope = case.scope
    origin = case.origin
    other_source = uuid4()
    links = [
        (scope.source_id, "Erin@Corp.Example"),
        (scope.source_id, "frank@corp.example"),
        (scope.source_id, "erin.personal@example.org"),
        # Two subjects that differ only in a capital beyond ASCII: two people.
        (scope.source_id, "ÉLODIE@corp.example"),
        (scope.source_id, "élodie@corp.example"),
        # The same reader's link to another source of the collection.
        (other_source, "erin@corp.example"),
    ]
    async with approvals.scope_transaction(case.approval_key) as conn:
        for source_id, subject in links:
            assert await readers.set_on(
                conn,
                readers.LinkKey(scope.org, scope.namespace, source_id, subject),
                selection_generation=1,
                connection_id=case.reader.connection_id,
                connection_generation=1,
                expected_link_generation=0,
                origin=origin,
            )
        alias = readers.LinkKey(
            scope.org, scope.namespace, scope.source_id, "erin.personal@example.org"
        )
        current = await readers.current_on(conn, alias)
        assert current is not None
        assert await readers.revoke_on(
            conn, alias, expected_link_generation=current.link_generation, origin=origin
        )
        found = await readers.active_spelled_on(
            conn,
            scope.org,
            scope.namespace,
            scope.source_id,
            ["erin@corp.example", "Erin.Personal@Example.org"],
        )
        assert set(found) == {"Erin@Corp.Example"}
        assert found["Erin@Corp.Example"].active
        # Only ASCII letters fold, as in the directory: the accented capital never
        # matches its lower case, whatever the database's locale.
        accented = await readers.active_spelled_on(
            conn, scope.org, scope.namespace, scope.source_id, ["Élodie@Corp.Example"]
        )
        assert set(accented) == {"ÉLODIE@corp.example"}
        assert not await readers.active_spelled_on(
            conn, scope.org, "elsewhere", scope.source_id, ["erin@corp.example"]
        )


@pytest.mark.asyncio
async def test_a_readers_links_are_found_by_every_spelling(pg_conn: Connection) -> None:
    org = unique_org("worker-pg-spellings")
    try:
        async with asyncio.timeout(15):
            await _assert_links_found_by_spelling(await _seed_source(org))
    finally:
        await _cleanup(pg_conn, org)


@pytest.mark.asyncio
async def test_a_worker_account_serves_only_its_own_collection(pg_conn: Connection) -> None:
    org = unique_org("worker-pg-collection")
    try:
        async with asyncio.timeout(15):
            await _assert_accounts_stay_in_their_collection(await _seed_source(org))
    finally:
        await _cleanup(pg_conn, org)


@pytest.mark.asyncio
async def test_a_spent_challenge_frees_its_connection_and_cannot_be_consumed(
    pg_conn: Connection,
) -> None:
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

    org = unique_org("worker-pg-spend")
    account = accounts.AccountKey(org, "team", "owner", uuid4(), "a" * 64, uuid4())
    origin = accounts.WriteOrigin("pg-spend", "-", "pg-spend", "asserted")
    try:
        async with asyncio.timeout(15):
            issued_at = await pg_conn.fetchval(
                "SELECT floor(extract(epoch FROM statement_timestamp()))::bigint"
            )
            first = accounts.Challenge(account, 1, uuid4(), issued_at, issued_at + 60)
            retry = replace(first, nonce=uuid4())
            async with accounts.owner_transaction(account) as conn:
                assert await accounts.issue_challenge(conn, first, origin)
            async with accounts.owner_transaction(account) as conn:
                # A live challenge refuses the next issue until it is spent, and spending the
                # refused retry's nonce, never inserted, matches nothing.
                assert not await accounts.issue_challenge(conn, retry, origin)
                assert not await accounts.spend_challenge(conn, retry)
                # The refusal is retryable only for the account itself: another subject,
                # collection or profile holding the same connection ID sees no live one.
                assert await accounts.challenge_live(conn, account)
                for other in (
                    replace(account, requester="someone-else"),
                    replace(account, namespace="elsewhere"),
                    replace(account, profile_digest="b" * 64),
                ):
                    assert not await accounts.challenge_live(conn, other)
                live = await conn.fetchval(
                    "SELECT NOT consumed FROM loom.mcp_worker_enrollment_challenges"
                    " WHERE org = $1 AND nonce = $2",
                    org,
                    first.nonce,
                )
                assert live is True
                assert await accounts.spend_challenge(conn, first)
                assert not await accounts.spend_challenge(conn, first)
                assert not await accounts.consume_challenge(conn, first, resource_space=None)
            async with accounts.owner_transaction(account) as conn:
                assert await accounts.issue_challenge(conn, retry, origin)
                assert await accounts.consume_challenge(conn, retry, resource_space=None)
                assert await _account(conn, account) == (
                    account.profile_digest,
                    accounts.AccountState(1, True, None),
                )
    finally:
        await _cleanup(pg_conn, org)


async def _link_until(conn: Connection, account: accounts.AccountKey) -> int | None:
    return await conn.fetchval(
        "SELECT link_until FROM loom.mcp_worker_accounts WHERE org = $1 AND connection_id = $2",
        account.org,
        account.connection_id,
    )


async def _enrolled(
    conn: Connection,
    account: accounts.AccountKey,
    origin: accounts.WriteOrigin,
    generation: int,
    realm: str,
) -> bool:
    """Whether a fresh challenge of `account` at `generation` is consumed into its row."""
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

    issued_at = await conn.fetchval(
        "SELECT floor(extract(epoch FROM statement_timestamp()))::bigint"
    )
    challenge = accounts.Challenge(account, generation, uuid4(), issued_at, issued_at + 60)
    assert await accounts.issue_challenge(conn, challenge, origin)
    return await accounts.consume_challenge(conn, challenge, resource_space=realm)


@pytest.mark.asyncio
async def test_a_link_in_flight_is_activated_by_its_own_generation_alone(
    pg_conn: Connection,
) -> None:
    import asyncpg

    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

    org = unique_org("worker-pg-link")
    account = accounts.AccountKey(org, "team", "owner", uuid4(), "a" * 64, uuid4())
    origin = accounts.WriteOrigin("pg-link", "session-owner", "human:owner", "asserted")
    digest, realm = account.profile_digest, "b" * 64
    try:
        async with asyncio.timeout(15):
            async with accounts.owner_transaction(account) as conn:
                assert await accounts.open_link(conn, account, origin, seconds=120)
            # Generation 1, inactive, no resource space, the caller's provenance and a
            # deadline 120 seconds ahead on the Postgres clock.
            row = await pg_conn.fetchrow(
                "SELECT namespace, agent, user_id, subject, session_id, actor, source_class,"
                " worker_id, profile_digest, generation, resource_space, active,"
                " (link_until - extract(epoch FROM statement_timestamp()))::int AS left"
                " FROM loom.mcp_worker_accounts WHERE org = $1 AND connection_id = $2",
                org,
                account.connection_id,
            )
            assert tuple(row)[:-1] == (
                "team",
                "pg-link",
                "-",
                "owner",
                "session-owner",
                "human:owner",
                "asserted",
                account.worker_id,
                digest,
                1,
                None,
                False,
            )
            assert 0 < row["left"] <= 120
            opened = await _link_until(pg_conn, account)
            # A statement that leaves the deadline set cannot activate the row.
            with pytest.raises(asyncpg.CheckViolationError):
                await pg_conn.execute(
                    "UPDATE loom.mcp_worker_accounts SET active = true"
                    " WHERE org = $1 AND connection_id = $2",
                    org,
                    account.connection_id,
                )
            async with accounts.owner_transaction(account) as conn:
                # A second attempt of the same link finds its row and keeps its deadline.
                assert await accounts.open_link(conn, account, origin, seconds=60)
                assert await _link_until(conn, account) == opened
                # An enrollment at a higher generation does not activate it.
                assert not await _enrolled(conn, account, origin, 2, realm)
                assert await _account(conn, account) == (
                    digest,
                    accounts.AccountState(1, False, None),
                )
                assert await _link_until(conn, account) == opened
                # Its own generation does, with the verified resource space.
                assert await _enrolled(conn, account, origin, 1, realm)
                assert await _account(conn, account) == (
                    digest,
                    accounts.AccountState(1, True, realm),
                )
                assert await _link_until(conn, account) is None
                # A linked account is no link to open or to drop.
                assert not await accounts.open_link(conn, account, origin, seconds=120)
                assert not await accounts.drop_link(conn, account)
                assert await accounts.revoke_account(conn, account, generation=1, origin=origin)
                # Nor is a disconnected one, which still refuses its own generation.
                assert not await accounts.open_link(conn, account, origin, seconds=120)
                assert not await accounts.drop_link(conn, account)
                assert not await _enrolled(conn, account, origin, 1, realm)
                assert await _account(conn, account) == (
                    digest,
                    accounts.AccountState(1, False, realm),
                )
    finally:
        await _cleanup(pg_conn, org)


@pytest.mark.asyncio
async def test_a_link_past_its_deadline_is_refused_and_read_as_expired(
    pg_conn: Connection,
) -> None:
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

    org = unique_org("worker-pg-link-late")
    account = accounts.AccountKey(org, "team", "owner", uuid4(), "a" * 64, uuid4())
    origin = accounts.WriteOrigin("pg-link", "session-owner", "human:owner", "asserted")
    inactive = (account.profile_digest, accounts.AccountState(1, False, None))

    async def expired() -> list[tuple[accounts.AccountKey, accounts.WriteOrigin]]:
        # The read is of every org: this test's own rows.
        return [link for link in await accounts.expired_links(limit=32) if link[0].org == org]

    try:
        async with asyncio.timeout(15):
            async with accounts.owner_transaction(account) as conn:
                assert await accounts.open_link(conn, account, origin, seconds=120)
            assert await expired() == []
            await pg_conn.execute(
                "UPDATE loom.mcp_worker_accounts SET link_until = 0 WHERE org = $1", org
            )
            async with accounts.owner_transaction(account) as conn:
                # Past the deadline neither the link's own consume nor a second attempt
                # of the link takes the row.
                assert not await _enrolled(conn, account, origin, 1, "b" * 64)
                assert not await accounts.open_link(conn, account, origin, seconds=120)
                assert await _account(conn, account) == inactive
                assert await _link_until(conn, account) == 0
            assert await expired() == [(account, origin)]
            async with accounts.owner_transaction(account) as conn:
                assert await accounts.drop_link(conn, account)
                assert not await accounts.drop_link(conn, account)
            assert await _account(pg_conn, account) is None and await expired() == []
    finally:
        await _cleanup(pg_conn, org)


class _RolledBack(Exception):
    """Ends a transaction whose rows no other session may see."""


# One ledger row each: (scope type, scope value, end state) and whether it fences "team".
_LEDGER_CASES = {
    "this_namespace": ("namespace", "team", None, True),
    "other_namespace": ("namespace", "other", None, False),
    "list_naming_it": ("namespace_list", '["other", "team"]', None, True),
    "list_not_naming_it": ("namespace_list", '["other"]', None, False),
    "unreadable_list": ("namespace_list", "not json", None, True),
    "user": ("user_id", "alice", None, False),
    "unknown_scope": ("organization", "org", None, True),
    "completed": ("namespace", "team", "completed_at", False),
    "abandoned": ("namespace", "team", "abandoned_at", False),
}


async def _fences(org: str, scope_type: str, scope_value: str, ended: str | None) -> bool:
    """The erasure check on an approval's own transaction, with one ledger row inserted on
    it and rolled back, so no erasure worker ever sees the row."""
    from server.erasure.app import ledger_reads
    from server.knowledge.store import pg_mcp_worker_approvals as approvals

    key = approvals.ApprovalKey(org, "team", uuid4(), "a" * 64)
    answer = None
    try:
        async with approvals.scope_transaction(key) as conn:
            assert not await ledger_reads.namespace_erasure_open_on(conn, org, "team")
            end = f", {ended}" if ended else ""
            await conn.execute(
                "INSERT INTO loom.erasure_ledger (org, id, scope_type, scope_value, "
                f"requested_at{end}) VALUES ($1, $2, $3, $4, now(){', now()' if ended else ''})",
                org,
                uuid4(),
                scope_type,
                scope_value,
            )
            answer = await ledger_reads.namespace_erasure_open_on(conn, org, "team")
            raise _RolledBack
    except _RolledBack:
        pass
    assert answer is not None
    return answer


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(_LEDGER_CASES))
async def test_an_approval_is_fenced_by_unfinished_erasures_of_its_namespace(
    pg_conn: Connection, case: str
) -> None:
    scope_type, scope_value, ended, fences = _LEDGER_CASES[case]
    org = unique_org("worker-pg-erasure")
    try:
        async with asyncio.timeout(15):
            assert await _fences(org, scope_type, scope_value, ended) is fences
            left = await pg_conn.fetchval(
                "SELECT count(*) FROM loom.erasure_ledger WHERE org = $1", org
            )
            assert left == 0
    finally:
        await _cleanup(pg_conn, org)


@pytest.mark.asyncio
async def test_an_approval_page_reads_stored_rows_in_key_order(pg_conn: Connection) -> None:
    from uuid import UUID

    from server.knowledge.store import pg_mcp_worker_approvals as approvals
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

    org = unique_org("worker-pg-page")
    origin = accounts.WriteOrigin("pg-page", "-", "pg-page", "asserted")
    first, second, missing, revoked = ((UUID(int=n), format(n, "064x")) for n in (1, 2, 3, 4))
    try:
        async with asyncio.timeout(15):
            saved = {}
            for key in (first, second, revoked):
                scope = approvals.ApprovalKey(org, "team", *key)
                async with approvals.scope_transaction(scope) as conn:
                    saved[key] = await approvals.replace_on(
                        conn,
                        scope,
                        expected_generation=0,
                        modes=approvals.LIVE,
                        team_access=False,
                        origin=origin,
                    )
            scope = approvals.ApprovalKey(org, "team", *revoked)
            async with approvals.scope_transaction(scope) as conn:
                saved[revoked] = await approvals.replace_on(
                    conn,
                    scope,
                    expected_generation=saved[revoked].generation,
                    modes=0,
                    team_access=False,
                    origin=origin,
                )
            assert not saved[revoked].active

            async def page(after, provisioned, limit=50):
                return await approvals.page_after(
                    org, "team", after=after, provisioned=provisioned, limit=limit
                )

            # Active rows are read whether or not they are provisioned; a revoked one only
            # when it is, and a key with no row is absent.
            found = await page(None, (first, missing))
            assert list(found) == [first, second] and found[first] == saved[first]
            found = await page(None, (first, missing, revoked))
            assert list(found) == [first, second, revoked] and found[revoked] == saved[revoked]
            assert list(await page(first, (missing,))) == [second]
            assert list(await page(None, (), limit=1)) == [first, second]  # limit + 1 rows
            assert await page(None, (), limit=1) == await page(None, (missing,), limit=1)
            assert not await approvals.page_after(
                org, "elsewhere", after=None, provisioned=(first,), limit=50
            )

            # Postgres orders (uuid, text) keys as Python's sorted() does, which the
            # handler's merge and cursor rely on: high uuid bits, digits before letters.
            mixed = [
                (UUID(int=1 << 120), "0" + "f" * 63),
                (UUID(int=5), "a" * 64),
                (UUID(int=5), "9" * 64),
                (UUID(int=5), "9" * 63 + "a"),
            ]
            for key in mixed:
                scope = approvals.ApprovalKey(org, "order", *key)
                async with approvals.scope_transaction(scope) as conn:
                    await approvals.replace_on(
                        conn,
                        scope,
                        expected_generation=0,
                        modes=approvals.LIVE,
                        team_access=False,
                        origin=origin,
                    )
            ordered = await approvals.page_after(org, "order", after=None, provisioned=(), limit=50)
            assert list(ordered) == sorted(mixed)
    finally:
        await _cleanup(pg_conn, org)


@pytest.mark.asyncio
@pytest.mark.usefixtures("ch_target_required")  # the source lease is a ClickHouse claim
async def test_owner_erasure_waits_for_a_registration_holding_the_account(
    pg_conn: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registration reads the owner's account locked and keeps the lock until its row
    lands; owner erasure's account delete waits for it, and a registration after that
    delete finds no account."""
    org = unique_org("worker-register")
    try:
        async with asyncio.timeout(15):
            await _assert_registration_fence(await _seed_source(org), monkeypatch)
    finally:
        await _cleanup(pg_conn, org)


async def _assert_registration_fence(case: _Case, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from server.core.ch import get_client
    from server.knowledge.api.models_worker_setup import WorkerPreviewInput
    from server.knowledge.app import mcp_worker_setup_source as setup_source
    from server.knowledge.app.sources import sources_lease
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

    owner = case.scope.source_owner
    routes = SimpleNamespace(permits=lambda *args: True)
    monkeypatch.setattr(setup_source, "current_routes", lambda: routes)
    setup = WorkerPreviewInput(
        org=case.scope.org,
        namespace=case.scope.namespace,
        name="handbook",
        worker_id=owner.worker_id,
        profile_digest=owner.profile_digest,
        connection_id=owner.connection_id,
        mode="live",
        selection=[{"type": "resource", "id": "synthetic-resource"}],
    )

    await get_client().connect()
    org, namespace = case.scope.org, case.scope.namespace
    # Under the source lease registration holds, so the fence's idle allowance runs too.
    async with sources_lease(org, namespace):
        async with setup_source.account_fence(setup, owner.owner, routes) as authority:
            assert authority.account.connection == owner
            erasure = asyncio.create_task(accounts.erase_subject(org, owner.owner))
            await asyncio.sleep(1)
            assert not erasure.done()
    assert await erasure >= 1
    with pytest.raises(setup_source.SetupRefused, match="denied"):
        async with sources_lease(org, namespace):
            async with setup_source.account_fence(setup, owner.owner, routes):
                pass


async def _lock_holder(pg_conn: Connection, org: str, namespace: str) -> int | None:
    """The backend that holds this namespace's source lock."""
    from server.core import pg

    return await pg_conn.fetchval(
        f"WITH k AS (SELECT {pg.SOURCES_LOCK_KEY} AS key) "
        "SELECT pid FROM pg_locks, k WHERE locktype = 'advisory' AND granted "
        "AND objsubid = 1 AND classid::bigint = (k.key >> 32) & 4294967295 "
        "AND objid::bigint = k.key & 4294967295",
        org,
        namespace,
    )


async def _assert_unlocked(pg_conn: Connection, pid: int, org: str, namespace: str) -> None:
    """The session holds no advisory lock, and a frame's shared lock is free at once."""
    from server.core import pg

    held = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = $1"
    assert await pg_conn.fetchval(held, pid) == 0
    async with pg_conn.transaction():
        assert await pg_conn.fetchval(
            f"SELECT pg_try_advisory_xact_lock_shared({pg.SOURCES_LOCK_KEY})", org, namespace
        )


async def _write_on(pg_conn: Connection, org: str, namespace: str) -> int:
    """One source write; the backend that held its lock."""
    from server.knowledge.app.sources import sources_lease

    async with sources_lease(org, namespace):
        pid = await _lock_holder(pg_conn, org, namespace)
    assert pid is not None
    await _assert_unlocked(pg_conn, pid, org, namespace)
    return pid


@pytest.mark.asyncio
@pytest.mark.usefixtures("process_ch")  # the source lease is a ClickHouse claim
async def test_source_writes_reuse_an_unlocked_session(pg_conn: Connection) -> None:
    from server.core import pg

    org = unique_org("source-lock-reuse")
    try:
        async with asyncio.timeout(15):
            first = await _write_on(pg_conn, org, "docs")
            assert await _write_on(pg_conn, org, "docs") == first
            assert await _write_on(pg_conn, org, "other") == first
    finally:
        async with asyncio.timeout(10):
            await pg.close_pool()


@pytest.mark.asyncio
@pytest.mark.usefixtures("process_ch")
async def test_a_write_that_raises_releases_its_lock_and_keeps_its_session(
    pg_conn: Connection,
) -> None:
    from server.core import pg
    from server.knowledge.app.sources import sources_lease

    org = unique_org("source-lock-raise")
    pid = None
    try:
        async with asyncio.timeout(15):
            with pytest.raises(ValueError, match="in the write"):
                async with sources_lease(org, "docs"):
                    pid = await _lock_holder(pg_conn, org, "docs")
                    raise ValueError("in the write")
            assert pid is not None
            await _assert_unlocked(pg_conn, pid, org, "docs")
            assert await _write_on(pg_conn, org, "docs") == pid
    finally:
        async with asyncio.timeout(10):
            await pg.close_pool()


@pytest.mark.asyncio
@pytest.mark.usefixtures("process_ch")
async def test_a_terminated_backend_is_replaced(pg_conn: Connection) -> None:
    from server.core import pg

    org = unique_org("source-lock-ended")

    def idle_locks() -> int:
        return pg.pool_reading()["dedicated"]["short"]["idle_locks"]

    async def none_idle() -> bool:
        return idle_locks() == 0

    try:
        async with asyncio.timeout(15):
            pid = await _write_on(pg_conn, org, "docs")
            assert idle_locks() == 1
            assert await pg_conn.fetchval("SELECT pg_terminate_backend($1)", pid)
            # No further write needed: the session leaves the stack when the server ends it.
            await eventually(
                none_idle, max_wait=5, interval=0.05, description="the ended session leaves"
            )
            assert await _write_on(pg_conn, org, "docs") != pid
    finally:
        async with asyncio.timeout(10):
            await pg.close_pool()
