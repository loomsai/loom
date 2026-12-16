"""Verify the store's transaction and SQL contracts without a Postgres process."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID

import asyncpg
import pytest

from server.knowledge.store import pg_mcp_worker_enrollment as enrollment

_ORG = "example-org"
_NAMESPACE = "account-owner-scope"
_REQUESTER = "requester"
_WORKER = UUID(int=1)
_PROFILE = "a" * 64
_CONNECTION = UUID(int=2)
_NONCE = UUID(int=3)
_ORIGIN = enrollment.WriteOrigin("agent", "-", "actor", "direct")
_GENERATION = 3
_ISSUED = 1_000
_EXPIRY = _ISSUED + 120
_RESOURCE_SPACE = "b" * 64
_ACCOUNT_ARGS = (_ORG, _NAMESPACE, _REQUESTER, _WORKER, _PROFILE, _CONNECTION)
_ACCOUNT = enrollment.AccountKey(*_ACCOUNT_ARGS)
_CHALLENGE = enrollment.Challenge(_ACCOUNT, _GENERATION, _NONCE, _ISSUED, _EXPIRY)
_CHALLENGE_ARGS = (*_ACCOUNT_ARGS, _GENERATION, _NONCE, _ISSUED, _EXPIRY)
_ORIGIN_ARGS = ("agent", "-", "actor", "direct")


@pytest.fixture
def conn(monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(enrollment.pg, "enabled", lambda: True)
    return Mock(
        is_in_transaction=Mock(return_value=True),
        execute=AsyncMock(),
        fetchval=AsyncMock(return_value=True),
        fetchrow=AsyncMock(return_value=None),
    )


@pytest.mark.asyncio
async def test_issue_binds_fresh_nonce_and_origin(conn: Mock) -> None:
    assert await enrollment.issue_challenge(conn, _CHALLENGE, _ORIGIN)
    assert [c.args for c in conn.execute.await_args_list] == [
        (enrollment._LOCK, _ORG, _CONNECTION),
        (enrollment._PRUNE_STALE, _ORG, _CONNECTION),
    ]
    assert "consumed OR expires_at <=" in enrollment._PRUNE_STALE
    conn.fetchval.assert_awaited_once_with(enrollment._ISSUE, *_CHALLENGE_ARGS, *_ORIGIN_ARGS)
    sql = enrollment._ISSUE
    assert "$9::bigint <= extract(epoch FROM statement_timestamp())" in sql
    assert "$10::bigint > extract(epoch FROM statement_timestamp())" in sql
    assert "org = $1 AND connection_id = $6 AND NOT consumed" in sql
    assert "ON CONFLICT (org, nonce) DO NOTHING" in sql
    conn.fetchval.return_value = None
    assert not await enrollment.issue_challenge(conn, _CHALLENGE, _ORIGIN)


@pytest.mark.asyncio
async def test_a_live_challenge_counts_only_for_the_account_itself(conn: Mock) -> None:
    assert await enrollment.challenge_live(conn, _ACCOUNT)
    conn.fetchval.assert_awaited_once_with(enrollment._LIVE_CHALLENGE, *_ACCOUNT_ARGS)
    sql = enrollment._LIVE_CHALLENGE
    # The whole account scope, not the connection ID alone that `_ISSUE` refuses on.
    assert enrollment._ACCOUNT_SCOPE in sql
    assert "NOT consumed" in sql and "expires_at > extract(epoch FROM statement_timestamp())" in sql
    conn.fetchval.return_value = None
    assert not await enrollment.challenge_live(conn, _ACCOUNT)
    conn.is_in_transaction.return_value = False
    with pytest.raises(RuntimeError, match="requires an authority transaction"):
        await enrollment.challenge_live(conn, _ACCOUNT)


@pytest.mark.asyncio
@pytest.mark.parametrize("lifetime", [-1, 0, 121])
async def test_issue_rejects_out_of_range_lifetime(conn: Mock, lifetime: int) -> None:
    challenge = replace(_CHALLENGE, expires_at=_ISSUED + lifetime)
    assert not await enrollment.issue_challenge(conn, challenge, _ORIGIN)
    conn.fetchval.assert_not_awaited()


@pytest.mark.asyncio
async def test_writes_require_callers_transaction(conn: Mock) -> None:
    conn.is_in_transaction.return_value = False
    with pytest.raises(RuntimeError, match="requires an authority transaction"):
        await enrollment.issue_challenge(conn, _CHALLENGE, _ORIGIN)
    with pytest.raises(RuntimeError, match="requires an authority transaction"):
        await enrollment.consume_challenge(conn, _CHALLENGE, resource_space=None)
    with pytest.raises(RuntimeError, match="requires an authority transaction"):
        await enrollment.revoke_account(conn, _ACCOUNT, generation=_GENERATION, origin=_ORIGIN)
    with pytest.raises(RuntimeError, match="requires an authority transaction"):
        await enrollment.spend_challenge(conn, _CHALLENGE)
    with pytest.raises(RuntimeError, match="requires an authority transaction"):
        await enrollment.open_link(conn, _ACCOUNT, _ORIGIN, seconds=120)
    with pytest.raises(RuntimeError, match="requires an authority transaction"):
        await enrollment.drop_link(conn, _ACCOUNT)
    conn.fetchval.assert_not_awaited()
    conn.execute.assert_not_awaited()


def _statements(conn: Mock) -> list[object]:
    """The statements sent, in order, without the transaction guard's own check."""
    return [c for c in conn.mock_calls if c[0] != "is_in_transaction"]


@pytest.mark.asyncio
async def test_consume_serializes_and_binds_the_entire_expected_challenge(conn: Mock) -> None:
    assert await enrollment.consume_challenge(conn, _CHALLENGE, resource_space=_RESOURCE_SPACE)
    assert _statements(conn) == [
        call.execute(enrollment._LOCK, _ORG, _CONNECTION),
        call.fetchval(enrollment._CONSUME, *_CHALLENGE_ARGS, _RESOURCE_SPACE),
    ]
    sql = enrollment._CONSUME
    assert "pg_advisory_xact_lock" in enrollment._LOCK
    assert "SET consumed = true" in sql
    assert "generation = $7 AND nonce = $8" in sql
    assert "issued_at = $9 AND expires_at = $10 AND NOT consumed" in sql
    assert "expires_at > extract(epoch FROM statement_timestamp())" in sql
    assert "FROM claimed\n    ON CONFLICT (org, connection_id)" in sql
    assert "org = $1 AND namespace = $2 AND subject = $3 AND worker_id = $4 " in sql
    assert "AND profile_digest = $5 AND connection_id = $6" in sql


def test_account_write_requires_same_binding_and_a_strictly_newer_generation() -> None:
    sql = enrollment._CONSUME
    assert "account.namespace = EXCLUDED.namespace AND account.subject = EXCLUDED.subject" in sql
    assert "AND account.worker_id = EXCLUDED.worker_id" in sql
    assert "AND account.profile_digest = EXCLUDED.profile_digest" in sql
    # An account, linked or disconnected: the same resource space, a newer generation.
    assert (
        "((account.link_until IS NULL\n"
        "            AND account.resource_space IS NOT DISTINCT FROM EXCLUDED.resource_space\n"
        "            AND account.generation < EXCLUDED.generation)"
    ) in sql
    assert "generation = $7 AND active" in sql
    assert "resource_space IS NOT DISTINCT FROM $11 AND EXISTS (SELECT FROM claimed)" in sql


def test_a_link_in_flight_is_activated_only_at_its_own_generation_inside_its_deadline() -> None:
    sql = enrollment._CONSUME
    assert (
        "OR (account.link_until IS NOT NULL AND NOT account.active\n"
        "            AND account.generation = EXCLUDED.generation\n"
        "            AND account.link_until > extract(epoch FROM statement_timestamp())))"
    ) in sql
    # The activation installs the verified resource space and clears the deadline.
    assert "resource_space = EXCLUDED.resource_space, link_until = NULL" in sql
    # The answer for a row this statement did not write still needs an active account.
    answer = sql.partition("SELECT EXISTS (SELECT FROM written)")[2]
    assert "generation = $7 AND active" in answer and "link_until" not in answer


@pytest.mark.asyncio
async def test_opening_a_link_writes_an_inactive_row_with_its_deadline_under_the_lock(
    conn: Mock,
) -> None:
    assert await enrollment.open_link(conn, _ACCOUNT, _ORIGIN, seconds=120)
    assert _statements(conn) == [
        call.execute(enrollment._LOCK, _ORG, _CONNECTION),
        call.fetchval(enrollment._OPEN_LINK, *_ACCOUNT_ARGS, *_ORIGIN_ARGS, 120),
    ]
    sql = enrollment._OPEN_LINK
    assert "INSERT INTO loom.mcp_worker_accounts" in sql
    # Generation 1, inactive, no resource space, the deadline on the Postgres clock.
    assert "generation, agent, session_id, actor, source_class, active, link_until)" in sql
    assert "1, $7::text, $8::text, $9::text, $10::text, false," in sql
    assert "extract(epoch FROM statement_timestamp())::bigint + $11::bigint)" in sql
    assert "resource_space" not in sql
    # A row the connection already holds is never overwritten: only this link's own
    # row, with its deadline ahead, answers true.
    assert "ON CONFLICT (org, connection_id) DO NOTHING" in sql and "DO UPDATE" not in sql
    assert enrollment._ACCOUNT_SCOPE in sql
    assert "generation = 1 AND NOT active" in sql
    assert "link_until > extract(epoch FROM statement_timestamp())" in sql
    conn.fetchval.return_value = False
    assert not await enrollment.open_link(conn, _ACCOUNT, _ORIGIN, seconds=120)


@pytest.mark.asyncio
async def test_dropping_a_link_deletes_only_a_row_nothing_activated(conn: Mock) -> None:
    assert await enrollment.drop_link(conn, _ACCOUNT)
    assert _statements(conn) == [
        call.execute(enrollment._LOCK, _ORG, _CONNECTION),
        call.fetchval(enrollment._DROP_LINK, *_ACCOUNT_ARGS),
    ]
    sql = enrollment._DROP_LINK
    assert sql.startswith("\nDELETE FROM loom.mcp_worker_accounts\n")
    assert f"WHERE {enrollment._ACCOUNT_SCOPE} AND link_until IS NOT NULL AND NOT active" in sql
    conn.fetchval.return_value = None
    assert not await enrollment.drop_link(conn, _ACCOUNT)


@pytest.mark.asyncio
async def test_expired_links_are_read_oldest_first_with_their_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = {
        "org": _ORG,
        "namespace": _NAMESPACE,
        "subject": _REQUESTER,
        "worker_id": _WORKER,
        "profile_digest": _PROFILE,
        "connection_id": _CONNECTION,
        "agent": "agent",
        "session_id": "-",
        "actor": "actor",
        "source_class": "direct",
    }
    fetch = AsyncMock(return_value=[row])
    monkeypatch.setattr(enrollment.pg, "fetch", fetch)
    assert await enrollment.expired_links(limit=32) == [(_ACCOUNT, _ORIGIN)]
    fetch.assert_awaited_once_with(enrollment._EXPIRED_LINKS, 32)
    sql = enrollment._EXPIRED_LINKS
    # The partial index on (link_until) serves the filter and the order.
    assert "WHERE link_until IS NOT NULL" in sql
    assert "link_until <= extract(epoch FROM statement_timestamp())" in sql
    assert "ORDER BY link_until, org, connection_id LIMIT $1" in sql
    # Ids and provenance only.
    assert "resource_space" not in sql and "*" not in sql


def test_a_link_in_flight_is_no_account_to_its_owner_and_one_to_both_erasures() -> None:
    assert "AND link_until IS NULL" in enrollment._ACCOUNTS_OF
    for erasure in (
        enrollment._ACCOUNTS_OF_OWNER,
        enrollment._ACCOUNTS_IN,
        enrollment._DELETE_ACCOUNTS,
    ):
        assert "link_until" not in erasure
    # A read, a registration and a reader link see the row as any inactive account.
    assert "link_until" not in enrollment._CURRENT_READER
    assert "link_until" not in enrollment._REVOKE


@pytest.mark.asyncio
async def test_a_link_in_flight_is_an_account_row_to_a_restore_reconcile() -> None:
    """A reconcile after a restore reads and deletes the row of a link in flight, inside
    its deadline or past it, as it does a disconnected account's: the row answers as
    held for the connection, names its owner, and goes with its owner's other rows under
    the same cutoff. A statement that tested the deadline or the standing would skip it."""
    # After a ClickHouse restore: held or absent by organization and connection alone.
    absent = enrollment._ABSENT_ACCOUNTS
    assert "SELECT FROM loom.mcp_worker_accounts WHERE org = $1 AND connection_id = c" in absent
    # After a Postgres restore: the owners read, and the namespaces the delete locks.
    for read in (absent, enrollment._IDENTITIES, enrollment._SUBJECT_NAMESPACES):
        assert "loom.mcp_worker_accounts" in read
        assert "link_until" not in read and "active" not in read
    conn = _Erasing([set()])
    removed = await enrollment._delete_subject(conn, _ORG, _REQUESTER, 700)  # type: ignore[arg-type]
    assert removed == 2 * len(enrollment.SUBJECT_TABLES)
    deletes = {sql.split()[5]: (sql, args) for _, sql, args in conn.calls}
    assert deletes["loom.mcp_worker_accounts"] == (
        "WITH gone AS (DELETE FROM loom.mcp_worker_accounts WHERE org = $1 AND subject = $2"
        " AND ($3::bigint IS NULL OR extract(epoch FROM updated_at) < $3) RETURNING 1)"
        " SELECT count(*) FROM gone",
        (_ORG, _REQUESTER, 700),
    )


@pytest.mark.asyncio
async def test_revocation_uses_same_lock_and_preserves_the_generation(conn: Mock) -> None:
    conn.fetchval.return_value = None
    assert not await enrollment.revoke_account(
        conn, _ACCOUNT, generation=_GENERATION, origin=_ORIGIN
    )
    assert _statements(conn) == [
        call.execute(enrollment._LOCK, _ORG, _CONNECTION),
        call.fetchval(enrollment._REVOKE, *_ACCOUNT_ARGS, _GENERATION, *_ORIGIN_ARGS),
    ]
    sql = enrollment._REVOKE
    assert "SET active = false" in sql
    assert "generation = $7 AND active" in sql
    assert "DELETE" not in sql


@pytest.mark.asyncio
async def test_owner_transaction_takes_the_scope_lock_shared_first(
    conn: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def transaction() -> AsyncIterator[Mock]:
        yield conn

    monkeypatch.setattr(enrollment.pg, "transaction", transaction)
    async with enrollment.owner_transaction(_ACCOUNT) as held:
        assert held is conn
        assert _statements(conn) == [
            call.execute(
                f"SELECT pg_advisory_xact_lock_shared({enrollment.pg.KNOWLEDGE_LOCK_KEY})",
                _ORG,
                _NAMESPACE,
            )
        ]
    monkeypatch.setattr(enrollment.pg, "enabled", lambda: False)
    with pytest.raises(RuntimeError, match="requires Postgres authority"):
        async with enrollment.owner_transaction(_ACCOUNT):
            pytest.fail("an enrollment transaction opened without Postgres")


@pytest.mark.asyncio
async def test_spending_marks_only_that_unspent_challenge_under_the_account_lock(
    conn: Mock,
) -> None:
    assert await enrollment.spend_challenge(conn, _CHALLENGE)
    assert _statements(conn) == [
        call.execute(enrollment._LOCK, _ORG, _CONNECTION),
        call.fetchval(enrollment._SPEND, _ORG, _CONNECTION, _NONCE),
    ]
    sql = enrollment._SPEND
    assert "SET consumed = true" in sql
    assert "org = $1 AND connection_id = $2 AND nonce = $3 AND NOT consumed" in sql
    assert "mcp_worker_accounts" not in sql
    conn.fetchval.return_value = None
    assert not await enrollment.spend_challenge(conn, _CHALLENGE)


def test_migration_is_additive_and_stores_metadata_only() -> None:
    migration = (
        Path(__file__).resolve().parents[2] / "schemas/pg_migrations/015_mcp_worker_enrollment.sql"
    )
    ddl = migration.read_text(encoding="utf-8")
    assert ddl.count("CREATE TABLE IF NOT EXISTS") == 2
    assert "PRIMARY KEY (org, nonce)" in ddl
    assert "PRIMARY KEY (org, connection_id)" in ddl
    assert "CHECK (expires_at - issued_at BETWEEN 1 AND 120)" in ddl
    assert "resource_space ~ '^[0-9a-f]{64}$'" in ddl
    assert not any(
        field in ddl for field in ("credential", "token", "endpoint", "content", "jsonb", "bytea")
    )


def test_the_link_deadline_migration_is_additive_and_stores_no_credential() -> None:
    migration = (
        Path(__file__).resolve().parents[2]
        / "schemas/pg_migrations/032_mcp_worker_account_link.sql"
    )
    ddl = "\n".join(
        line for line in migration.read_text(encoding="utf-8").splitlines() if line[:2] != "--"
    )
    statements = [" ".join(part.split()) for part in ddl.split(";") if part.strip()]
    assert statements == [
        "ALTER TABLE loom.mcp_worker_accounts ADD COLUMN IF NOT EXISTS link_until bigint"
        " CHECK (link_until IS NULL OR NOT active)",
        "CREATE INDEX IF NOT EXISTS mcp_worker_accounts_linking"
        " ON loom.mcp_worker_accounts (link_until) WHERE link_until IS NOT NULL",
    ]
    assert not any(
        field in ddl for field in ("credential", "token", "endpoint", "content", "jsonb", "bytea")
    )


def test_owner_rows_key_the_sign_in_subject_never_an_end_user() -> None:
    """A user erasure deletes by `user_id`: these rows carry '-' there, and the owner's
    canonical subject in a column of its own that every key and lookup uses."""
    migrations = Path(__file__).resolve().parents[2] / "schemas/pg_migrations"
    tuple_user = """user_id text COLLATE "C" NOT NULL DEFAULT '-' CHECK (user_id = '-'),"""
    subject = (
        """subject text COLLATE "C" NOT NULL """
        """CHECK (length(subject) BETWEEN 1 AND 255 AND subject <> '-'),"""
    )
    for name, tables in (
        ("015_mcp_worker_enrollment.sql", 2),
        ("016_mcp_worker_approvals.sql", 1),
        ("017_mcp_worker_source_readers.sql", 1),
    ):
        ddl = (migrations / name).read_text(encoding="utf-8")
        assert ddl.count(tuple_user) == tables
        assert ddl.count(subject) == (0 if name.startswith("016") else tables)
        indexed = [line for line in ddl.splitlines() if line.lstrip().startswith("ON loom.")]
        assert not any("user_id" in line for line in indexed)
    readers = (migrations / "017_mcp_worker_source_readers.sql").read_text(encoding="utf-8")
    assert "PRIMARY KEY (org, namespace, source_id, subject)" in readers


class _Erasing:
    """A transaction whose subject holds rows in `held`, one more namespace per read."""

    def __init__(self, held: list[set[str]]) -> None:
        self.held, self.calls = held, []

    async def fetch(self, sql: str, *args: object) -> list[dict[str, str]]:
        self.calls.append(("fetch", sql, args))
        found = self.held.pop(0) if len(self.held) > 1 else self.held[0]
        return [{"namespace": ns} for ns in sorted(found)]

    async def execute(self, sql: str, *args: object) -> None:
        self.calls.append(("execute", sql, args))

    async def fetchval(self, sql: str, *args: object) -> int:
        self.calls.append(("fetchval", sql, args))
        return 2


@pytest.mark.asyncio
async def test_owner_erasure_locks_each_namespace_then_deletes_by_org_and_subject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _Erasing([{"b"}, {"a", "b"}])

    @asynccontextmanager
    async def transaction() -> AsyncIterator[_Erasing]:
        conn.calls.append(("begin", "", ()))
        yield conn

    monkeypatch.setattr(enrollment.pg, "transaction", transaction)
    assert await enrollment.erase_subject(_ORG, _REQUESTER) == 2 * len(enrollment.SUBJECT_TABLES)
    begins = [i for i, call in enumerate(conn.calls) if call[0] == "begin"]
    # A namespace that gained a row once "b" was locked sorts before it, so the
    # transaction starts again and takes every lock in sorted order.
    assert len(begins) == 2
    first, last = conn.calls[begins[0] : begins[1]], conn.calls[begins[1] :]
    assert [args for kind, _, args in first if kind == "execute"] == [(_ORG, "b")]
    assert not any(kind == "fetchval" for kind, _, _ in first)
    assert [args for kind, _, args in last if kind == "execute"] == [(_ORG, "a"), (_ORG, "b")]
    assert all(
        sql == f"SELECT pg_advisory_xact_lock({enrollment.pg.KNOWLEDGE_LOCK_KEY})"
        for kind, sql, _ in conn.calls
        if kind == "execute"
    )
    deletes = [(sql, args) for kind, sql, args in conn.calls if kind == "fetchval"]
    assert [sql.split()[5] for sql, _ in deletes] == list(enrollment.SUBJECT_TABLES)
    for sql, args in deletes:
        assert "WHERE org = $1 AND subject = $2 AND ($3::bigint IS NULL OR " in sql
        assert args == (_ORG, _REQUESTER, None)
    first_delete = next(i for i, c in enumerate(conn.calls) if c[0] == "fetchval")
    assert all(c[0] != "execute" for c in conn.calls[first_delete:])


@pytest.mark.asyncio
async def test_owner_discovery_reads_subjects_in_one_org_or_every_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetch = AsyncMock(return_value=[{"org": _ORG, "subject": _REQUESTER}])
    monkeypatch.setattr(enrollment.pg, "fetch", fetch)
    assert await enrollment.owners([_REQUESTER], org=_ORG) == [(_ORG, _REQUESTER)]
    sql, names, org = fetch.await_args.args
    assert names == [_REQUESTER] and org == _ORG
    assert sql.count("subject = ANY($1::text[]) AND ($2::text IS NULL OR org = $2)") == len(
        enrollment.SUBJECT_TABLES
    )
    await enrollment.owners([_REQUESTER])
    assert fetch.await_args.args[2] is None
    fetch.reset_mock()
    # A spelling Postgres cannot store holds no row; nothing is read for it.
    assert await enrollment.owners(["\x00"]) == []
    assert await enrollment.erase_subject(_ORG, "\x00") == 0
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_owner_listing_refuses_past_the_registry_scan_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetch = AsyncMock(return_value=[{"org": _ORG, "subject": f"s{n}"} for n in range(3)])
    monkeypatch.setattr(enrollment.pg, "fetch", fetch)
    monkeypatch.setattr(enrollment.settings, "knowledge_connected_registry_scan_limit", 2)
    with pytest.raises(RuntimeError, match="source_worker_owner_bound"):
        await enrollment.owner_identities(org=_ORG)
    assert fetch.await_args.args[1:] == (_ORG, 3)
    fetch.return_value = fetch.return_value[:2]
    assert await enrollment.owner_identities() == [(_ORG, "s0"), (_ORG, "s1")]
    assert fetch.await_args.args[1:] == (None, 3)


@pytest.mark.asyncio
async def test_locked_reader_account_read_refuses_rather_than_waits(conn: Mock) -> None:
    await enrollment.reader_account_on(
        conn, _ORG, _NAMESPACE, _REQUESTER, _WORKER, _CONNECTION, lock=True
    )
    query, *bound = conn.fetchrow.await_args.args
    assert query.endswith(" FOR SHARE NOWAIT")
    # A collection reads only its own account rows.
    assert "namespace = $2" in query
    assert tuple(bound) == (_ORG, _NAMESPACE, _REQUESTER, _WORKER, _CONNECTION)


@pytest.mark.asyncio
async def test_issue_outside_a_transaction_refuses_before_checking_its_lifetime(
    conn: Mock,
) -> None:
    conn.is_in_transaction.return_value = False
    challenge = replace(_CHALLENGE, expires_at=_ISSUED + 121)
    with pytest.raises(RuntimeError, match="requires an authority transaction"):
        await enrollment.issue_challenge(conn, challenge, _ORIGIN)


def _through_real_transaction(
    monkeypatch: pytest.MonkeyPatch, failures: int, error: type[Exception]
) -> _Erasing:
    """A connection under the real pg.transaction whose first `failures` lock statements
    raise `error`, which pg.transaction answers as a 503."""
    conn = _Erasing([{"a"}])
    left = [failures]
    original = conn.execute

    async def execute(sql: str, *args: object) -> None:
        await original(sql, *args)
        if left[0]:
            left[0] -= 1
            raise error("refused")

    conn.execute = execute  # type: ignore[method-assign]

    class _Tx:
        async def start(self) -> None:
            conn.calls.append(("begin", "", ()))

        async def commit(self) -> None:
            conn.calls.append(("commit", "", ()))

        async def rollback(self) -> None:
            conn.calls.append(("rollback", "", ()))

    conn.transaction = lambda: _Tx()  # type: ignore[attr-defined]
    conn.is_closed = lambda: False  # type: ignore[attr-defined]

    @asynccontextmanager
    async def connection() -> AsyncIterator[_Erasing]:
        yield conn

    monkeypatch.setattr(enrollment.pg, "connection", connection)
    return conn


@pytest.mark.asyncio
@pytest.mark.parametrize(("deadlocks", "erased"), [(2, True), (3, False)])
async def test_owner_erasure_runs_again_after_a_deadlock(
    monkeypatch: pytest.MonkeyPatch, deadlocks: int, erased: bool
) -> None:
    conn = _through_real_transaction(
        monkeypatch, deadlocks, asyncpg.exceptions.DeadlockDetectedError
    )
    if erased:
        assert await enrollment.erase_subject(_ORG, _REQUESTER) == 2 * len(
            enrollment.SUBJECT_TABLES
        )
        # Each failed attempt rolled back before its deletes; only the last commits them.
        kinds = [kind for kind, _, _ in conn.calls]
        assert kinds.count("rollback") == 2 and kinds.count("commit") == 1
        assert kinds.count("fetchval") == len(enrollment.SUBJECT_TABLES)
    else:
        with pytest.raises(enrollment.pg.PostgresUnavailableError) as raised:
            await enrollment.erase_subject(_ORG, _REQUESTER)
        assert isinstance(raised.value.__cause__, asyncpg.exceptions.DeadlockDetectedError)


@pytest.mark.asyncio
async def test_owner_erasure_raises_any_other_unavailable_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A statement timeout waiting on a document lock is a 503 too, but not a deadlock.
    conn = _through_real_transaction(monkeypatch, 1, asyncpg.exceptions.QueryCanceledError)
    with pytest.raises(enrollment.pg.PostgresUnavailableError) as raised:
        await enrollment.erase_subject(_ORG, _REQUESTER)
    assert isinstance(raised.value.__cause__, asyncpg.exceptions.QueryCanceledError)
    kinds = [kind for kind, _, _ in conn.calls]
    assert kinds.count("begin") == 1 and kinds.count("rollback") == 1
    assert "fetchval" not in kinds
