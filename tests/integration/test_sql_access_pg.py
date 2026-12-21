"""The SQL surface under the Postgres authority, on the deployment's ClickHouse and
Postgres: its views, tables and Postgres role, and what `loom doctor` and `loom migrate` say
of them. Skips without LOOM_CH_HOST or under ClickHouse-only."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from typing import Any

import asyncpg
import pytest

from server.cli.sql_access import _login_check
from server.core import pg, pg_code_repos, pg_mirrors, pg_profile, pg_registry
from server.core.ch import get_client
from server.core.ch_names import database
from server.insights.app import sql_access, sql_surface_pg
from server.insights.domain import sql_surface_pg as surface_pg
from server.insights.domain.sql_surface import Scope
from server.insights.store import sql_surface_pg as store
from server.settings import settings
from tests.integration._resources import ch_client_from_env, unique_org

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs("SQL access runs as separate ClickHouse users, which chDB lacks"),
    pytest.mark.skipif(
        settings.storage_authority != "postgres", reason="the SQL surface reads Postgres only there"
    ),
]

_MEMORY = ["org", "namespace", "agent", "user_id", "session_id", "memory_key", "memory_type"]
_MEMORY += ["value", "version", "status"]
_MEMORIES = "SELECT namespace, memory_key FROM loom.sql_v1_memories"
# What role_problem says before the entries beyond the setup's grants.
_BEYOND = "beyond the setup's grants: "
# The admin's step when the setup's revokes take back none of those entries.
_EVERY = "every entry beyond the setup's grants"
# How a line marks a grant a revoke by its grantor leaves, and how the admin's step says an
# admin and the object's owner remove such a grant (`_owners_step`).
_GRANTOR_LEAVES = ", which a revoke by its grantor leaves"
_ORPHAN_STEP = (
    "; to remove a grant its grantor's revoke leaves, an admin takes SUPERUSER from the grantor if "
    "it has it (Postgres runs a superuser's revoke as the owner) and may give it back afterwards, "
    "the object's owner grants the grantor the privilege on the same object WITH GRANT OPTION "
    "unless the grantor holds that option itself, the grantor revokes its grant, and, if the "
    "owner granted it the option, the owner takes back what that grant added: the privilege, or "
    "only its grant option (REVOKE GRANT OPTION FOR) when the owner had granted the grantor the "
    "privilege before"
)
# What a role holds itself on a relation: each privilege, `*` marking its grant option.
_HELD = """
SELECT coalesce(array_agg(a.privilege_type || CASE WHEN a.is_grantable THEN '*' ELSE '' END
                          ORDER BY a.privilege_type), '{}')
FROM pg_class c, aclexplode(c.relacl) a
WHERE c.oid = $1::regclass AND a.grantee = $2::regrole
"""
# Whether another session waits for a lock this session holds.
_WAITED_ON = """
SELECT EXISTS (
  SELECT FROM pg_locks WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
)
"""
# The versions of a relation's catalog row: a statement that rewrites the row and commits
# moves xmin, and one that rolls back leaves its transaction in xmax.
_ROW_VERSION = (
    "SELECT xmin::text AS xmin, xmax::text AS xmax FROM pg_class WHERE oid = $1::regclass"
)
# The grants a role made on schema loom, its relations and their columns.
_GRANTS_BY = """
SELECT count(*) FROM (
  SELECT nspacl AS acl FROM pg_namespace WHERE nspname = 'loom'
  UNION ALL SELECT c.relacl FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = 'loom'
  UNION ALL SELECT t.attacl FROM pg_attribute t JOIN pg_class c ON c.oid = t.attrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'loom'
) o, aclexplode(o.acl) a
WHERE a.grantor = (SELECT oid FROM pg_roles WHERE rolname = $1)
"""
# Every ACL of the database, and each role's limit and settings: what the setup's statements
# change, and `loom doctor` leaves as it found them.
_ACLS = """
SELECT (SELECT array_agg(relacl::text ORDER BY oid) FROM pg_class) AS relations,
       (SELECT array_agg(attacl::text ORDER BY attrelid, attnum) FROM pg_attribute
        WHERE attacl IS NOT NULL) AS columns,
       (SELECT array_agg(nspacl::text ORDER BY oid) FROM pg_namespace) AS schemas,
       (SELECT array_agg(datacl::text ORDER BY oid) FROM pg_database) AS databases,
       (SELECT array_agg(rolconnlimit || ' ' || coalesce(rolconfig::text, '') ORDER BY oid)
        FROM pg_roles) AS roles
"""


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    client = get_client()
    await client.connect()
    yield client
    await client.disconnect()


def _rows(client: Any, sql: str) -> list[tuple[Any, ...]]:
    return sorted(tuple(r) for r in client.query(sql).result_rows)


async def _unsent(org: str, seqs: list[int]) -> None:
    return None


async def test_a_grant_is_read_from_postgres_at_its_commit(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = ch_client_from_env()
    org, user = unique_org("sqlpg"), f"pg_reader_{uuid.uuid4().hex[:8]}"
    raw.insert(
        "loom.memory",
        [[org, ns, "a", "-", "-", f"k-{ns}", "fact", "v", 1, "active"] for ns in ("one", "two")],
        column_names=_MEMORY,
    )
    try:
        granted = await sql_access.grant(
            user, Scope(org, ("one",)), login_check=_login_check, ch=ch
        )
        assert granted.password
        reader = ch_client_from_env(username=user, password=granted.password)
        assert _rows(reader, _MEMORIES) == [("one", "k-one")]
        # The grant is Postgres's row alone.
        held = await pg.fetch_rows(
            "SELECT org, namespace, granted FROM loom.sql_access WHERE user_name = $1", user
        )
        assert held == [{"org": org, "namespace": "one", "granted": True}]
        mirrored = raw.query(
            "SELECT count() FROM loom.sql_access WHERE user_name = {u:String}",
            parameters={"u": user},
        ).result_rows
        assert mirrored == [(0,)]
        # A rescope narrows the views at its commit, on any replica.
        await sql_access.grant(user, Scope(org, ("two",)), login_check=_login_check, ch=ch)
        assert _rows(reader, _MEMORIES) == [("two", "k-two")]
        # So does a namespace the head classifies restricted, before its mirror row lands.
        monkeypatch.setattr(pg_mirrors, "landed", _unsent)
        await pg_registry.write([{"org": org, "namespace": "two", "classification": "restricted"}])
        assert _rows(reader, _MEMORIES) == []
    finally:
        await sql_access.revoke(user, ch=ch)
        raw.close()


async def test_a_repository_the_code_registry_restricts_leaves_the_views_at_its_commit(
    ch: Any,
) -> None:
    """The code registry's restricted repositories are read from its Postgres head, as the
    directory's namespaces are: the registry write waits for no mirror row."""
    raw = ch_client_from_env()
    org, user = unique_org("sqlpgrepo"), f"pg_repo_{uuid.uuid4().hex[:8]}"
    raw.insert(
        "loom.memory",
        [[org, ns, "a", "-", "-", f"k-{ns}", "fact", "v", 1, "active"] for ns in ("code", "notes")],
        column_names=_MEMORY,
    )
    try:
        granted = await sql_access.grant(
            user, Scope(org, ("code", "notes")), login_check=_login_check, ch=ch
        )
        reader = ch_client_from_env(username=user, password=granted.password)
        assert _rows(reader, _MEMORIES) == [("code", "k-code"), ("notes", "k-notes")]
        repo = {"org": org, "namespace": "code", "repo": "example/repo"}
        await pg_code_repos.put({**repo, "classification": "restricted"})
        assert _rows(reader, _MEMORIES) == [("notes", "k-notes")]
    finally:
        await sql_access.revoke(user, ch=ch)
        raw.close()


async def test_pointing_the_views_again_keeps_them_open(ch: Any) -> None:
    raw = ch_client_from_env()
    org, user = unique_org("sqlpgrot"), f"pg_rotated_{uuid.uuid4().hex[:8]}"
    raw.insert(
        "loom.memory",
        [[org, "one", "a", "-", "-", "k", "fact", "v", 1, "active"]],
        column_names=_MEMORY,
    )
    try:
        granted = await sql_access.grant(
            user, Scope(org, ("one",)), login_check=_login_check, ch=ch
        )
        reader = ch_client_from_env(username=user, password=granted.password)
        # A boot finds them pointed; `loom migrate` gives the role a new password.
        assert await sql_surface_pg.point(ch, rotate=False) == sql_surface_pg.Verdict()
        assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
        found = await store.read_surface(ch)
        assert found.pointed(surface_pg.collection(database()))
        assert _rows(reader, _MEMORIES) == [("one", "k")]
    finally:
        await sql_access.revoke(user, ch=ch)
        raw.close()


async def test_closed_views_answer_no_row_while_the_link_fails(ch: Any) -> None:
    """A closed surface reads no PostgreSQL table, so a granted user's query answers no row
    rather than the failed connection; `loom migrate`'s run opens it again."""
    raw = ch_client_from_env()
    org, user = unique_org("sqlpgclosed"), f"pg_closed_{uuid.uuid4().hex[:8]}"
    raw.insert(
        "loom.memory",
        [[org, "one", "a", "-", "-", "k", "fact", "v", 1, "active"]],
        column_names=_MEMORY,
    )
    name = surface_pg.collection(database())
    try:
        granted = await sql_access.grant(
            user, Scope(org, ("one",)), login_check=_login_check, ch=ch
        )
        reader = ch_client_from_env(username=user, password=granted.password)
        await store.close_views(ch)
        # Every table now logs in with a password the role does not have.
        await store.run(ch, [f"ALTER NAMED COLLECTION `{name}` SET password = 'wrong'"])
        await store.make_tables(
            ch, name, replace=True, split=surface_pg.Split(1, settings.sql_surface_pg_connections)
        )
        assert _rows(reader, _MEMORIES) == []
    finally:
        reopened = await sql_surface_pg.point(ch, rotate=True)
        await sql_access.revoke(user, ch=ch)
        raw.close()
    assert reopened == sql_surface_pg.Verdict()
    assert (await store.read_surface(ch)).pointed(name)


async def test_the_analyst_compute_reads_the_tables_on_a_client_of_its_own(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With LOOM_CH_ANALYST_HOST set, the setup reads the tables on that compute too; here it
    names the same server, so the surface opens as before."""
    other = "127.0.0.1" if settings.ch_host == "localhost" else settings.ch_host
    monkeypatch.setattr(settings, "ch_analyst_host", other)
    raw = ch_client_from_env()
    try:
        started = raw.command("SELECT toString(now64(3))")
        assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
        raw.command("SYSTEM FLUSH LOGS query_log")
        tables = raw.query(
            "SELECT DISTINCT extract(query, 'sql_surface_[a-z]+_pg') FROM system.query_log "
            "WHERE type = 'QueryFinish' AND event_time_microseconds >= toDateTime64({t:String}, 3) "
            "AND position(http_user_agent, ' analyst') > 0",
            parameters={"t": started},
        ).result_rows
    finally:
        raw.close()
    assert sorted(t for (t,) in tables if t) == sorted(surface_pg.TABLES)


async def test_the_tables_record_their_split_and_the_doctor_checks_it(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each table's comment records the replicas `loom migrate` counted and the role's limit.
    A doctor run that counts more replicas than that, or finds the comment changed, fails
    and asks for `loom migrate`, which records the split again."""
    db = database()
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    _, counted = await store.replicas(ch)
    rows = await ch.query_all(
        "SELECT name, comment FROM system.tables "
        "WHERE database = {db:String} AND name IN {names:Array(String)}",
        params={"db": db, "names": list(surface_pg.TABLES)},
    )
    limit = settings.sql_surface_pg_connections
    recorded = surface_pg.split_comment(surface_pg.Split(len(counted), limit))
    assert sorted((r["name"], r["comment"]) for r in rows) == [
        (t, recorded) for t in sorted(surface_pg.TABLES)
    ]

    real = store.replicas

    async def added(client: Any) -> tuple[bool, dict[str, str]]:
        replicated, storage = await real(client)
        return replicated, {**storage, **{f"added-{i}": "keeper" for i in range(5)}}

    monkeypatch.setattr(store, "replicas", added)
    pool = surface_pg.pool_size(limit, len(counted))
    sessions = len(surface_pg.TABLES) * (len(counted) + 5) * pool
    name, grade, text = await _doctor(ch)
    assert (name, grade) == ("sql_surface", "FAIL")
    assert (
        f"split for {len(counted)} replica(s) under the role's limit of {limit}, and the "
        f"{len(counted) + 5} that read them could open {sessions} sessions, past it: "
        "run `loom migrate`"
    ) in text
    monkeypatch.setattr(store, "replicas", real)

    try:
        await store.run(ch, [f"ALTER TABLE {db}.{t} MODIFY COMMENT ''" for t in surface_pg.TABLES])
        name, grade, text = await _doctor(ch)
        assert (name, grade) == ("sql_surface", "FAIL")
        assert "the source tables record no split, or differing ones: run `loom migrate`" in text
    finally:
        reopened = await sql_surface_pg.point(ch, rotate=True)
    assert reopened == sql_surface_pg.Verdict()
    assert (await store.read_surface(ch)).split() == (len(counted), limit)
    name, grade, text = await _doctor(ch)
    assert "source tables" not in text


async def _names() -> tuple[str, str]:
    """The surface's role and Loom's own Postgres role, which owns schema loom, as SQL
    spells them."""
    role = surface_pg.role_name(await pg_profile.deployment_id())
    async with pg.dedicated() as conn:
        return role, str(await conn.fetchval("SELECT quote_ident(current_user)"))


def _found(role: str, lines: list[str], left: list[str]) -> str:
    """What the setup and the doctor say of a role Loom owns with `lines` beyond the setup's
    grants, of which an admin removes `left`, the lines the setup's statements leave."""
    found = f"the Postgres role {role}: {_BEYOND}{'; '.join(sorted(lines))}"
    if not left:
        return f"{found}: run `loom migrate`"
    removes = _EVERY if sorted(left) == sorted(lines) else "; ".join(sorted(left))
    orphan = _ORPHAN_STEP if any(line.endswith(_GRANTOR_LEAVES) for line in left) else ""
    return f"{found}: an admin removes {removes}{orphan}, then run `loom migrate`"


async def _owners_step(privilege: str, grantor: str, grantee: str, held: str = "") -> None:
    """The refusal's step for a grant of `privilege` (`SELECT ON <relation>`) that `grantor`
    made to `grantee` and a revoke by `grantor` leaves, where `grantor` held `held` of
    `privilege` itself before: "", "the privilege" or "the option". Postgres runs a
    superuser's GRANT and REVOKE as the owner."""
    async with pg.dedicated() as conn:
        await conn.execute(f"ALTER ROLE {grantor} NOSUPERUSER")
        if held != "the option":
            await conn.execute(f"GRANT {privilege} TO {grantor} WITH GRANT OPTION")
        async with conn.transaction():
            await conn.execute(f"SET LOCAL ROLE {grantor}")
            await conn.execute(f"REVOKE {privilege} FROM {grantee}")
        if held == "the privilege":
            await conn.execute(f"REVOKE GRANT OPTION FOR {privilege} FROM {grantor}")
        elif not held:
            await conn.execute(f"REVOKE {privilege} FROM {grantor}")


async def _waited_on(conn: Any) -> None:
    """Until another session waits for a lock `conn`'s session holds."""
    while not await conn.fetchval(_WAITED_ON):  # noqa: ASYNC110 — Postgres holds the state
        await asyncio.sleep(0.01)


async def _waits_for_another(conn: Any, pid: int) -> None:
    """Until the session `pid` waits for a lock another session holds, as `conn` sees it."""
    blocked = "SELECT cardinality(pg_blocking_pids($1)) > 0"
    while not await conn.fetchval(blocked, pid):  # noqa: ASYNC110 — Postgres holds the state
        await asyncio.sleep(0.01)


async def _doctor(ch: Any) -> tuple[str, str, str]:
    """`loom doctor`'s line for the surface, which leaves every ACL, limit and setting as it
    found them: the setup's statements it runs roll back."""
    async with pg.dedicated() as conn:
        before = await conn.fetchrow(_ACLS)
    line = (await sql_surface_pg.doctor_checks(ch))[0]
    async with pg.dedicated() as conn:
        assert await conn.fetchrow(_ACLS) == before
    return line


async def test_the_doctor_reads_the_role_as_postgres_holds_it(ch: Any) -> None:
    """A limit or a grant changed in Postgres since `loom migrate` fails the doctor, which
    reads the role as it is now. Loom owns the role here, so the doctor names `loom migrate`
    for the limit and for a grant in schema loom that the owner made, on a sequence, a
    column or the schema, or the grant option on its USAGE, which it resets, and an admin
    for a membership, which it leaves and the setup refuses."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role, me = await _names()
    limit = settings.sql_surface_pg_connections
    reset = [
        (
            f"ALTER ROLE {role} CONNECTION LIMIT {limit + 1}",
            f"the Postgres role {role}: its connection limit is {limit + 1}, not "
            f"LOOM_SQL_SURFACE_PG_CONNECTIONS {limit}: run `loom migrate`",
        ),
        (
            f"GRANT USAGE ON SEQUENCE loom.lease_tokens TO {role}",
            _found(role, [f"sequence loom.lease_tokens: USAGE to {role} granted by {me}"], []),
        ),
        # The owner's revoke on a table takes back its grants on the table's columns too.
        (
            f"GRANT SELECT (org) ON loom.sql_access TO {role}",
            _found(
                role, [f"table column loom.sql_access.org: SELECT to {role} granted by {me}"], []
            ),
        ),
        (
            f"GRANT CREATE ON SCHEMA loom TO {role}",
            _found(role, [f"schema loom: CREATE to {role} granted by {me}"], []),
        ),
        (
            f"GRANT USAGE ON SCHEMA loom TO {role} WITH GRANT OPTION",
            _found(role, [f"schema loom: USAGE WITH GRANT OPTION to {role} granted by {me}"], []),
        ),
    ]
    try:
        for change, found in reset:
            async with pg.dedicated() as conn:
                await conn.execute(change)
            name, grade, text = await _doctor(ch)
            assert (name, grade) == ("sql_surface", "FAIL")
            assert found in text
            assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
        async with pg.dedicated() as conn:
            await conn.execute(f"GRANT pg_read_all_data TO {role}")
            grantor = await conn.fetchval(
                "SELECT quote_ident(pg_get_userbyid(grantor)) FROM pg_auth_members "
                "WHERE member = $1::regrole AND roleid = 'pg_read_all_data'::regrole",
                role,
            )
        member = f"role pg_read_all_data: membership to {role} granted by {grantor}"
        text = (await _doctor(ch))[2]
        assert _found(role, [member], [member]) in text
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(f"ALTER ROLE {role} CONNECTION LIMIT {limit}")
            await conn.execute(f"REVOKE ALL ON SEQUENCE loom.lease_tokens FROM {role}")
            await conn.execute(f"REVOKE SELECT (org) ON loom.sql_access FROM {role}")
            await conn.execute(f"REVOKE CREATE ON SCHEMA loom FROM {role}")
            await conn.execute(f"REVOKE GRANT OPTION FOR USAGE ON SCHEMA loom FROM {role}")
            await conn.execute(f"REVOKE pg_read_all_data FROM {role}")
    text = (await _doctor(ch))[2]
    assert "the Postgres role" not in text


@pytest.mark.parametrize("kind", ["TABLE", "SEQUENCE"])
async def test_the_setup_and_the_doctor_leave_a_relation_the_role_holds_nothing_on(
    ch: Any, kind: str
) -> None:
    """A revoke rewrites its relation's catalog row, which DDL on the relation waits for and
    every session's cache of it drops. The setup's revokes run only on the relations whose
    ACLs name the role, so a relation of schema loom it holds nothing on keeps its row
    through the doctor's statements, run while the role holds a grant beyond the setup's,
    and through `loom migrate`'s, which commit."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role, me = await _names()
    relation = f"loom.loom_test_scratch_{uuid.uuid4().hex[:12]}"
    held = f"table loom.sql_access: SELECT to {role} granted by {me}"
    async with pg.dedicated() as conn:
        await conn.execute(f"CREATE {kind} {relation}" + (" ()" if kind == "TABLE" else ""))
        await conn.execute(f"GRANT SELECT ON loom.sql_access TO {role}")
        before = await conn.fetchrow(_ROW_VERSION, relation)
    try:
        name, grade, text = await _doctor(ch)
        assert (name, grade) == ("sql_surface", "FAIL")
        assert _found(role, [held], []) in text
        async with pg.dedicated() as conn:
            assert await conn.fetchrow(_ROW_VERSION, relation) == before
        assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
        async with pg.dedicated() as conn:
            assert await conn.fetchrow(_ROW_VERSION, relation) == before
            assert await conn.fetchval(_HELD, "loom.sql_access", role) == []
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(f"REVOKE ALL ON loom.sql_access FROM {role}")
            await conn.execute(f"DROP {kind} {relation}")
    text = (await _doctor(ch))[2]
    assert "the Postgres role" not in text


async def test_the_doctor_gives_way_to_ddl_in_schema_loom(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The setup's statements the doctor runs and rolls back change the catalog rows of the
    relations the role holds grants on, in name order, which DDL there changes too. A
    migration holds the row of loom.sql_access while the doctor holds that of
    loom.namespaces and waits for it, then changes loom.namespaces: each waits on the other.
    The doctor stops waiting first, reports the role as not checked and rolls back, so the
    migration goes on rather than failing as a deadlock. The doctor's bound is raised from
    100 ms to 400 ms, still under half of the default deadlock_timeout, so that the
    migration's second change starts while the doctor waits."""
    monkeypatch.setattr(surface_pg, "LOCK_WAIT_MS", 400)
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role, _ = await _names()
    tables = ["loom.namespaces", "loom.sql_access"]
    async with pg.dedicated() as conn:
        for table in tables:
            await conn.execute(f"GRANT SELECT ON {table} TO {role}")
    migration = await asyncpg.connect(settings.pg_dsn)
    observer = await asyncpg.connect(settings.pg_dsn)
    tx = migration.transaction()
    await tx.start()
    try:
        await migration.execute("SET LOCAL lock_timeout = '5s'")
        await migration.execute("ALTER TABLE loom.sql_access SET (fillfactor = 100)")
        doctor = asyncio.create_task(_doctor(ch))
        await asyncio.wait_for(_waited_on(migration), 10)
        ddl = asyncio.create_task(
            migration.execute("ALTER TABLE loom.namespaces SET (fillfactor = 100)")
        )
        # The migration now waits on the doctor's row of loom.namespaces.
        await asyncio.wait_for(_waits_for_another(observer, migration.get_server_pid()), 10)
        await asyncio.wait_for(ddl, 10)
        name, grade, text = await asyncio.wait_for(doctor, 60)
    finally:
        await tx.rollback()
        await migration.close()
        await observer.close()
        async with pg.dedicated() as conn:
            for table in tables:
                await conn.execute(f"REVOKE SELECT ON {table} FROM {role}")
    assert (name, grade) == ("sql_surface", "FAIL")
    assert f"the Postgres role {role} was not checked: canceling statement due to lock " in text
    text = (await _doctor(ch))[2]
    assert "the Postgres role" not in text


async def test_the_setup_gives_way_to_ddl_in_schema_loom_and_tries_again(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The setup's transaction changes the same catalog rows as the doctor's, here that of
    loom.sql_access, which the role holds a grant on. While a migration holds it, each try
    stops waiting for it before deadlock_timeout, after which Postgres's deadlock check
    would cancel DDL waiting on the setup in turn; once the migration ends, a later try
    commits, taking the grant, and the surface opens."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role, _ = await _names()
    async with pg.dedicated() as conn:
        await conn.execute(f"GRANT SELECT ON loom.sql_access TO {role}")
    naps: list[float] = []
    started: list[float] = []
    tried_twice = asyncio.Event()

    async def nap(seconds: float) -> None:
        naps.append(seconds)
        started.append(time.monotonic())
        if len(naps) == 2:
            tried_twice.set()
        await asyncio.sleep(seconds)

    monkeypatch.setattr(pg, "sleep", nap)
    migration = await asyncpg.connect(settings.pg_dsn)
    deadlock_s = await migration.fetchval(store._DEADLOCK_TIMEOUT_MS) / 1000
    tx = migration.transaction()
    await tx.start()
    try:
        await migration.execute("SET LOCAL lock_timeout = '5s'")
        await migration.execute("ALTER TABLE loom.sql_access SET (fillfactor = 100)")
        setup = asyncio.create_task(sql_surface_pg.point(ch, rotate=True))
        await asyncio.wait_for(tried_twice.wait(), 20)
        assert not setup.done()
    finally:
        await tx.rollback()
        await migration.close()
    try:
        assert await asyncio.wait_for(setup, 60) == sql_surface_pg.Verdict()
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(f"REVOKE SELECT ON loom.sql_access FROM {role}")
    assert naps == [1, 2]
    # The second try ran between the two naps, and most of it was its wait.
    assert started[1] - started[0] - naps[0] < deadlock_s
    text = (await _doctor(ch))[2]
    assert "the Postgres role" not in text


@pytest.mark.parametrize("ddl", ["ALTER TABLE {} RESET (fillfactor)", "DROP TABLE {}"])
async def test_the_setup_tries_again_when_ddl_in_schema_loom_commits_while_it_waits(
    ch: Any, monkeypatch: pytest.MonkeyPatch, ddl: str
) -> None:
    """DDL in schema loom that commits while the setup waits for a relation it revokes on,
    such as a drop of a relation the role holds a grant on, ends the wait in an internal
    error, or for a drop, on Postgres 18, in a relation that does not exist, rather than a
    lock timeout. The setup tries again after it too, and the next try, which reads the
    relations to revoke on again, commits."""
    table = f"loom.loom_test_scratch_{uuid.uuid4().hex[:12]}"
    async with pg.dedicated() as conn:
        await conn.execute(f"CREATE TABLE {table} ()")
    naps: list[float] = []

    async def nap(seconds: float) -> None:
        naps.append(seconds)

    monkeypatch.setattr(pg, "sleep", nap)
    # The setup is still waiting when the migration commits.
    monkeypatch.setattr(surface_pg, "lock_wait_ms", lambda _: 30_000)
    try:
        assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
        role, _ = await _names()
        async with pg.dedicated() as conn:
            await conn.execute(f"GRANT SELECT ON {table} TO {role}")
        migration = await asyncpg.connect(settings.pg_dsn)
        try:
            async with migration.transaction():
                await migration.execute("SET LOCAL lock_timeout = '5s'")
                await migration.execute(ddl.format(table))
                setup = asyncio.create_task(sql_surface_pg.point(ch, rotate=True))
                await asyncio.wait_for(_waited_on(migration), 10)
        finally:
            await migration.close()
        assert await asyncio.wait_for(setup, 60) == sql_surface_pg.Verdict()
        assert naps == [1]
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(f"DROP TABLE IF EXISTS {table}")


@pytest.mark.parametrize(
    ("privilege", "lines", "to"),
    [
        (
            "USAGE ON SCHEMA loom",
            [
                "schema loom: USAGE WITH GRANT OPTION to {role} granted by {me}",
                "schema loom: USAGE to {grantee} granted by {role}",
            ],
            "another role",
        ),
        (
            "SELECT ON loom.sql_surface_scope",
            [
                "view loom.sql_surface_scope: SELECT WITH GRANT OPTION to {role} granted by {me}",
                "view loom.sql_surface_scope: SELECT to {grantee} granted by {role}",
            ],
            "another role",
        ),
        # A grant the role made to itself goes with the option it was made through.
        (
            "SELECT ON loom.sql_access",
            [
                "table loom.sql_access: SELECT WITH GRANT OPTION to {role} granted by {me}",
                "table loom.sql_access: SELECT to {role} granted by {role}",
            ],
            "itself",
        ),
    ],
)
async def test_migrate_takes_a_grant_the_role_made_through_the_owners_option(
    ch: Any, privilege: str, lines: list[str], to: str
) -> None:
    """A grant the role made through a grant option the owner gave it depends on that
    option, so the setup's revokes cascade to it: the doctor names `loom migrate`, which
    opens the surface and leaves no grant the role made."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role, me = await _names()
    created = f"loom_test_grantee_{uuid.uuid4().hex[:12]}"
    grantee = {"another role": created, "itself": role}[to]
    async with pg.dedicated() as conn:
        if grantee == created:
            await conn.execute(f"CREATE ROLE {grantee} NOLOGIN")
        await conn.execute(f"GRANT {privilege} TO {role} WITH GRANT OPTION")
        async with conn.transaction():
            await conn.execute(f"SET LOCAL ROLE {role}")
            await conn.execute(f"GRANT {privilege} TO {grantee}")
    try:
        name, grade, text = await _doctor(ch)
        assert (name, grade) == ("sql_surface", "FAIL")
        held = [line.format(role=role, me=me, grantee=grantee) for line in lines]
        assert _found(role, held, []) in text
        assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
        async with pg.dedicated() as conn:
            assert await conn.fetchval(_GRANTS_BY, role) == 0
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(f"REVOKE GRANT OPTION FOR {privilege} FROM {role} CASCADE")
            if grantee == created:
                await conn.execute(f"DROP ROLE {grantee}")
    text = (await _doctor(ch))[2]
    assert "the Postgres role" not in text


@pytest.mark.parametrize("to", ["another role", "PUBLIC", "itself"])
async def test_a_column_grant_the_role_made_is_left_to_an_admin(ch: Any, to: str) -> None:
    """A column grant the role made through the owner's grant option on the table sits in
    the column's ACL, which the setup's cascading revoke of that option does not reach: the
    setup's statements, run by the doctor and by the setup, leave the grant with no option
    behind it, so the doctor names it for an admin with the owner's step, and the setup
    rolls back and refuses the role. That step clears the grant, one the role made to itself
    too, also once a revoke of the option has left it."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role, me = await _names()
    created = f"loom_test_grantee_{uuid.uuid4().hex[:12]}"
    grantee = {"another role": created, "PUBLIC": "PUBLIC", "itself": role}[to]
    scope = f"loom.{surface_pg.SCOPE}"
    option = f"view {scope}: SELECT WITH GRANT OPTION to {role} granted by {me}"
    made = f"view column {scope}.user_name: SELECT to {grantee} granted by {role}"
    orphan = f"{made}{_GRANTOR_LEAVES}"
    found = _found(role, [option, made], [orphan])
    column = f"SELECT (user_name) ON {scope}"
    # Takes what the test left: the cascade of a column option the owner gives the role.
    cleanup = [
        f"GRANT {column} TO {role} WITH GRANT OPTION",
        f"REVOKE {column} FROM {role} CASCADE",
    ]
    async with pg.dedicated() as conn:
        if grantee == created:
            await conn.execute(f"CREATE ROLE {grantee} NOLOGIN")
        await conn.execute(f"GRANT SELECT ON {scope} TO {role} WITH GRANT OPTION")
        async with conn.transaction():
            await conn.execute(f"SET LOCAL ROLE {role}")
            await conn.execute(f"GRANT {column} TO {grantee}")
    try:
        name, grade, text = await _doctor(ch)
        assert (name, grade) == ("sql_surface", "FAIL")
        assert found in text
        assert (await sql_surface_pg.point(ch, rotate=True)).closed == found
        async with pg.dedicated() as conn:
            await conn.execute(f"REVOKE GRANT OPTION FOR SELECT ON {scope} FROM {role} CASCADE")
        closed = (await sql_surface_pg.point(ch, rotate=True)).closed
        assert closed == _found(role, [orphan], [orphan])
        await _owners_step(column, role, grantee)
        assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
        async with pg.dedicated() as conn:
            assert await conn.fetchval(_GRANTS_BY, role) == 0
    finally:
        async with pg.dedicated() as conn:
            for sql in cleanup:
                await conn.execute(sql)
            await conn.execute(f"REVOKE GRANT OPTION FOR SELECT ON {scope} FROM {role} CASCADE")
            if grantee == created:
                await conn.execute(f"DROP ROLE {grantee}")
    text = (await _doctor(ch))[2]
    assert "the Postgres role" not in text


async def test_a_column_option_another_role_gave_is_named_with_its_grantor(ch: Any) -> None:
    """A column grant the role made through the column option a second role gave it stays
    through the owner's revokes: the refusal names the second role's grant of the option,
    whose revoke with CASCADE takes the role's grant too."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role, _ = await _names()
    grantor = f"loom_test_grantor_{uuid.uuid4().hex[:12]}"
    scope = f"loom.{surface_pg.SCOPE}"
    column = f"SELECT (user_name) ON {scope}"
    on = f"view column {scope}.user_name"
    lines = [
        f"{on}: SELECT WITH GRANT OPTION to {role} granted by {grantor}",
        f"{on}: SELECT to PUBLIC granted by {role}",
    ]
    # Takes what the test left: the cascade of a column option the owner gives the role.
    cleanup = [
        f"GRANT {column} TO {role} WITH GRANT OPTION",
        f"REVOKE {column} FROM {role} CASCADE",
    ]
    async with pg.dedicated() as conn:
        await conn.execute(f"CREATE ROLE {grantor} NOLOGIN")
    try:
        async with pg.dedicated() as conn:
            await conn.execute(f"GRANT USAGE ON SCHEMA loom TO {grantor}")
            await conn.execute(f"GRANT {column} TO {grantor} WITH GRANT OPTION")
            async with conn.transaction():
                await conn.execute(f"SET LOCAL ROLE {grantor}")
                await conn.execute(f"GRANT {column} TO {role} WITH GRANT OPTION")
            async with conn.transaction():
                await conn.execute(f"SET LOCAL ROLE {role}")
                await conn.execute(f"GRANT {column} TO PUBLIC")
        found = _found(role, lines, lines)
        name, grade, text = await _doctor(ch)
        assert (name, grade) == ("sql_surface", "FAIL")
        assert found in text
        assert (await sql_surface_pg.point(ch, rotate=True)).closed == found
        async with pg.dedicated() as conn:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL ROLE {grantor}")
                await conn.execute(f"REVOKE {column} FROM {role} CASCADE")
            assert await conn.fetchval(_GRANTS_BY, role) == 0
            await conn.execute(f"REVOKE {column} FROM {grantor} CASCADE")
        assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(f"REVOKE {column} FROM {grantor} CASCADE")
            for sql in cleanup:
                await conn.execute(sql)
            await conn.execute(f"REVOKE USAGE ON SCHEMA loom FROM {grantor}")
            await conn.execute(f"DROP ROLE {grantor}")
    text = (await _doctor(ch))[2]
    assert "the Postgres role" not in text


@pytest.mark.parametrize(
    ("privilege", "option", "held"),
    [
        (
            "SELECT ON loom.sql_access",
            "",
            "table loom.sql_access: SELECT to {role} granted by {grantor}",
        ),
        (
            "SELECT (org) ON loom.sql_access",
            "",
            "table column loom.sql_access.org: SELECT to {role} granted by {grantor}",
        ),
        ("CREATE ON SCHEMA loom", "", "schema loom: CREATE to {role} granted by {grantor}"),
        # With the grant option the role could grant the view on, to PUBLIC too.
        (
            "SELECT ON loom.sql_surface_scope",
            " WITH GRANT OPTION",
            "view loom.sql_surface_scope: SELECT WITH GRANT OPTION to {role} granted by {grantor}",
        ),
        (
            "TEMPORARY ON DATABASE {db}",
            "",
            "database {db}: TEMPORARY to {role} granted by {grantor}",
        ),
    ],
)
async def test_a_grant_another_role_made_is_left_to_an_admin(
    ch: Any, privilege: str, option: str, held: str
) -> None:
    """The owner's revoke leaves another grantor's grant, so a privilege on a table, a
    column, schema loom or the database, or the grant option on a view, that a second role
    holding the grant option gave the surface's role survives `loom migrate`, which refuses
    the role and closes the surface: the doctor names the grantor, whose revoke takes the
    grant back, and an admin, not `loom migrate`. The owner's grant of that option to the
    second role is an admin's grant to a named role, which the setup leaves alone."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role, _ = await _names()
    grantor = f"loom_test_grantor_{uuid.uuid4().hex[:12]}"
    async with pg.dedicated() as conn:
        db = await conn.fetchval("SELECT current_database()")
    names = {"role": role, "grantor": grantor, "db": db}
    privilege, held = privilege.format(**names), held.format(**names)
    found = _found(role, [held], [held])
    async with pg.dedicated() as conn:
        await conn.execute(f"CREATE ROLE {grantor} NOLOGIN")
    try:
        async with pg.dedicated() as conn:
            await conn.execute(f"GRANT USAGE ON SCHEMA loom TO {grantor}")
            await conn.execute(f"GRANT {privilege} TO {grantor} WITH GRANT OPTION")
            async with conn.transaction():
                await conn.execute(f"SET LOCAL ROLE {grantor}")
                await conn.execute(f"GRANT {privilege} TO {role}{option}")
        name, grade, text = await _doctor(ch)
        assert (name, grade) == ("sql_surface", "FAIL")
        assert found in text
        assert (await sql_surface_pg.point(ch, rotate=True)).closed == found
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(f"REVOKE {privilege} FROM {grantor} CASCADE")
            await conn.execute(f"REVOKE USAGE ON SCHEMA loom FROM {grantor}")
            await conn.execute(f"DROP ROLE {grantor}")
        reopened = await sql_surface_pg.point(ch, rotate=True)
    assert reopened == sql_surface_pg.Verdict()
    text = (await _doctor(ch))[2]
    assert "the Postgres role" not in text


@pytest.mark.parametrize(
    "hops", ["direct", "two hops", "two hops, held", "two hops, held through a role"]
)
async def test_a_grant_to_public_on_a_surface_view_is_left_to_an_admin(ch: Any, hops: str) -> None:
    """A surface view's ACL names no one but its owner and the role. A direct grant to
    PUBLIC stays through the setup's statements, and so does a grant to PUBLIC by a second
    role that holds the option the role passed on: on a column, where the cascade leaves it
    with no option behind it, or on the view when that role, or a role it inherits, holds
    the owner's option too. The setup refuses each and the doctor names it with its grantor:
    on the column, and when the second role holds the owner's option only through a role it
    inherits, as one a revoke by its grantor leaves after the cascade. Before the cascade
    the grantor still holds the option the role passed on, so its revoke takes the grant,
    and `loom migrate` then takes the rest of the chain and opens."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role, me = await _names()
    suffix = uuid.uuid4().hex[:12]
    other, via = f"loom_test_grantee_{suffix}", f"loom_test_via_{suffix}"
    scope = f"loom.{surface_pg.SCOPE}"
    if hops == "direct":
        public = f"view {scope}: SELECT to PUBLIC granted by {me}"
        lines, left, grantor = [public], [public], me
        revoke = f"REVOKE SELECT ON {scope} FROM PUBLIC"
        async with pg.dedicated() as conn:
            # Unused here: `_drop_chain` revokes from these two roles and drops them.
            await conn.execute(f"CREATE ROLE {other} NOLOGIN")
            await conn.execute(f"CREATE ROLE {via} NOLOGIN")
            await conn.execute(f"GRANT SELECT ON {scope} TO PUBLIC")
    else:
        columns = " (user_name)" if hops == "two hops" else ""
        on = f"view column {scope}.user_name" if columns else f"view {scope}"
        public = f"{on}: SELECT to PUBLIC granted by {other}"
        lines = [
            f"view {scope}: SELECT WITH GRANT OPTION to {role} granted by {me}",
            f"view {scope}: SELECT WITH GRANT OPTION to {other} granted by {role}",
            public,
        ]
        left = [public if hops == "two hops, held" else f"{public}{_GRANTOR_LEAVES}"]
        grantor = other
        revoke = f"REVOKE SELECT{columns} ON {scope} FROM PUBLIC"
        owners = {
            "two hops": [],
            "two hops, held": [f"GRANT SELECT ON {scope} TO {other} WITH GRANT OPTION"],
            "two hops, held through a role": _through(scope, other, via),
        }[hops]
        await _chain(scope, role, other, via, owners=owners, columns=columns)
    found = _found(role, lines, left)
    try:
        name, grade, text = await _doctor(ch)
        assert (name, grade) == ("sql_surface", "FAIL")
        assert found in text
        assert (await sql_surface_pg.point(ch, rotate=True)).closed == found
        async with pg.dedicated() as conn:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL ROLE {grantor}")
                await conn.execute(revoke)
        assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
        async with pg.dedicated() as conn:
            assert await conn.fetchval(_GRANTS_BY, role) == 0
    finally:
        await _drop_chain(scope, "user_name", role, other, via)
        reopened = await sql_surface_pg.point(ch, rotate=True)
    assert reopened == sql_surface_pg.Verdict()
    text = (await _doctor(ch))[2]
    assert "the Postgres role" not in text


async def test_a_grant_to_public_on_a_surface_view_is_named_while_the_role_is_missing(
    ch: Any,
) -> None:
    """With no surface role, a grant to PUBLIC on a surface view is still the rule's entry:
    the doctor names it for an admin, and so does the setup, before any statement: revokes
    from a role that does not exist cannot take the grant. Once the grant goes,
    `loom migrate` makes the role and opens the surface."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role, me = await _names()
    scope = f"loom.{surface_pg.SCOPE}"
    found = (
        f"the Postgres role {role}: {_BEYOND}view {scope}: SELECT to PUBLIC granted by {me}; "
        f"it does not exist: an admin removes {_EVERY}, then run `loom migrate`"
    )
    exists = "SELECT count(*) FROM pg_roles WHERE rolname = $1"
    async with pg.dedicated() as conn:
        await conn.execute(f"DROP OWNED BY {role}")
        await conn.execute(f"DROP ROLE {role}")
        await conn.execute(f"GRANT SELECT ON {scope} TO PUBLIC")
    try:
        name, grade, text = await _doctor(ch)
        assert (name, grade) == ("sql_surface", "FAIL")
        assert found in text
        assert (await sql_surface_pg.point(ch, rotate=True)).closed == found
        async with pg.dedicated() as conn:
            assert await conn.fetchval(exists, role) == 0
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(f"REVOKE SELECT ON {scope} FROM PUBLIC")
        reopened = await sql_surface_pg.point(ch, rotate=True)
    assert reopened == sql_surface_pg.Verdict()
    text = (await _doctor(ch))[2]
    assert "the Postgres role" not in text


def _through(relation: str, other: str, via: str) -> list[str]:
    """The owner's statements by which `other` holds the owner's option on `relation` only
    through `via`, a role it inherits."""
    return [f"GRANT SELECT ON {relation} TO {via} WITH GRANT OPTION", f"GRANT {via} TO {other}"]


async def _chain(
    relation: str,
    role: str,
    other: str,
    via: str,
    *,
    owners: Sequence[str] = (),
    grantees: Sequence[str] = (),
    columns: str = "",
) -> None:
    """Make the roles `other` and `via`, give `other` USAGE on schema loom and run the
    owner's `owners` statements. Then the owner gives the role its option on `relation`, the
    role passes the option to `grantees` in turn (`other` alone by default), and `other`
    grants SELECT on `relation`, or on its `columns`, to PUBLIC. `_drop_chain` undoes it."""
    async with pg.dedicated() as conn:
        await conn.execute(f"CREATE ROLE {other} NOLOGIN")
        await conn.execute(f"CREATE ROLE {via} NOLOGIN")
        await conn.execute(f"GRANT USAGE ON SCHEMA loom TO {other}")
        for statement in owners:
            await conn.execute(statement)
        await conn.execute(f"GRANT SELECT ON {relation} TO {role} WITH GRANT OPTION")
        async with conn.transaction():
            await conn.execute(f"SET LOCAL ROLE {role}")
            for grantee in grantees or [other]:
                await conn.execute(f"GRANT SELECT ON {relation} TO {grantee} WITH GRANT OPTION")
        async with conn.transaction():
            await conn.execute(f"SET LOCAL ROLE {other}")
            await conn.execute(f"GRANT SELECT{columns} ON {relation} TO PUBLIC")


async def _drop_chain(relation: str, column: str, role: str, other: str, via: str) -> None:
    """Take back what a chain test granted on `relation` and its `column`, and drop its two
    roles."""
    async with pg.dedicated() as conn:
        # The cascades below take nothing of a superuser's grants.
        await conn.execute(f"ALTER ROLE {other} NOSUPERUSER")
        await conn.execute(f"REVOKE SELECT ON {relation} FROM PUBLIC")
        await conn.execute(f"REVOKE GRANT OPTION FOR SELECT ON {relation} FROM {role} CASCADE")
        await conn.execute(f"REVOKE ALL ON {relation} FROM {via} CASCADE")
        # A grant the cascade above left goes with an option the owner gives its grantor and
        # revokes, now that `via` holds none, on the relation and the column.
        await conn.execute(f"GRANT SELECT ON {relation} TO {other} WITH GRANT OPTION")
        await conn.execute(f"REVOKE ALL ON {relation} FROM {other} CASCADE")
        await conn.execute(f"GRANT SELECT ({column}) ON {relation} TO {other} WITH GRANT OPTION")
        await conn.execute(f"REVOKE SELECT ({column}) ON {relation} FROM {other} CASCADE")
        await conn.execute(f"REVOKE ALL ON SCHEMA loom FROM {other}")
        await conn.execute(f"DROP ROLE {other}")
        await conn.execute(f"DROP ROLE {via}")


@pytest.mark.parametrize("first", ["via", "other"])
async def test_the_acls_order_decides_what_migrate_leaves(ch: Any, first: str) -> None:
    """The role passed its option on a surface view to two roles, and one of them, which has
    the privileges of the other, granted the view to PUBLIC. Postgres's cascade takes the
    grantees in the ACL's order. With the other role first, the granting role has lost its
    option when the cascade reaches it, so its grant goes too: the doctor names
    `loom migrate`, which opens the surface. With the granting role first, the other still
    holds the option then, so the grant stays with no option behind it: the doctor names it
    for an admin with the owner's step, and the setup rolls back and refuses. An admin who
    revokes the role's option first leaves the grant so too, and the owner's step takes
    it."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role, me = await _names()
    suffix = uuid.uuid4().hex[:12]
    other, via = f"loom_test_grantee_{suffix}", f"loom_test_via_{suffix}"
    scope = f"loom.{surface_pg.SCOPE}"
    public = f"view {scope}: SELECT to PUBLIC granted by {other}"
    lines = [
        f"view {scope}: SELECT WITH GRANT OPTION to {role} granted by {me}",
        f"view {scope}: SELECT WITH GRANT OPTION to {other} granted by {role}",
        f"view {scope}: SELECT WITH GRANT OPTION to {via} granted by {role}",
        public,
    ]
    grantees = [via, other] if first == "via" else [other, via]
    await _chain(scope, role, other, via, owners=[f"GRANT {via} TO {other}"], grantees=grantees)
    try:
        name, grade, text = await _doctor(ch)
        assert (name, grade) == ("sql_surface", "FAIL")
        if first == "via":
            assert _found(role, lines, []) in text
            assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
            async with pg.dedicated() as conn:
                assert await conn.fetchval(_GRANTS_BY, role) == 0
                assert await conn.fetchval(_GRANTS_BY, other) == 0
        else:
            orphan = f"{public}{_GRANTOR_LEAVES}"
            found = _found(role, lines, [orphan])
            assert found in text
            # The setup's transaction rolled back: every ACL stays as it was.
            async with pg.dedicated() as conn:
                before = await conn.fetchrow(_ACLS)
            assert (await sql_surface_pg.point(ch, rotate=True)).closed == found
            async with pg.dedicated() as conn:
                assert await conn.fetchrow(_ACLS) == before
                await conn.execute(f"REVOKE GRANT OPTION FOR SELECT ON {scope} FROM {role} CASCADE")
            closed = (await sql_surface_pg.point(ch, rotate=True)).closed
            assert closed == _found(role, [orphan], [orphan])
            await _owners_step(f"SELECT ON {scope}", other, "PUBLIC")
            assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
            async with pg.dedicated() as conn:
                assert await conn.fetchval(_GRANTS_BY, other) == 0
    finally:
        await _drop_chain(scope, "user_name", role, other, via)
        reopened = await sql_surface_pg.point(ch, rotate=True)
    assert reopened == sql_surface_pg.Verdict()
    text = (await _doctor(ch))[2]
    assert "the Postgres role" not in text


@pytest.mark.parametrize(
    ("held", "itself"),
    [
        ("through a role", ""),
        ("through a role", "the privilege"),
        ("by a superuser", "the option"),
    ],
)
async def test_a_grant_its_grantors_revoke_leaves_is_given_the_owners_step(
    ch: Any, held: str, itself: str
) -> None:
    """A grantor that holds a grant option only through a role it inherits revokes as that
    role, and a superuser revokes as the owner: neither revoke takes the grantor's own
    grant. Once an admin's revoke of the surface role's option leaves a grant to PUBLIC so,
    the doctor and the setup name it as one a revoke by its grantor leaves, and the
    refusal's step takes it: SUPERUSER goes, then the owner's statements run, and the
    grantor keeps the privilege or the option the owner had granted it itself."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role, _ = await _names()
    suffix = uuid.uuid4().hex[:12]
    other, via = f"loom_test_grantee_{suffix}", f"loom_test_via_{suffix}"
    scope = f"loom.{surface_pg.SCOPE}"
    orphan = f"view {scope}: SELECT to PUBLIC granted by {other}{_GRANTOR_LEAVES}"
    owners = {
        "": _through(scope, other, via),
        "the privilege": [*_through(scope, other, via), f"GRANT SELECT ON {scope} TO {other}"],
        "the option": [f"GRANT SELECT ON {scope} TO {other} WITH GRANT OPTION"],
    }[itself]
    await _chain(scope, role, other, via, owners=owners)
    async with pg.dedicated() as conn:
        if held == "by a superuser":
            await conn.execute(f"ALTER ROLE {other} SUPERUSER")
        await conn.execute(f"REVOKE GRANT OPTION FOR SELECT ON {scope} FROM {role} CASCADE")
        kept = await conn.fetchval(_HELD, scope, other)
    assert kept == {"": [], "the privilege": ["SELECT"], "the option": ["SELECT*"]}[itself]
    try:
        found = _found(role, [orphan], [orphan])
        name, grade, text = await _doctor(ch)
        assert (name, grade) == ("sql_surface", "FAIL")
        assert found in text
        assert (await sql_surface_pg.point(ch, rotate=True)).closed == found
        async with pg.dedicated() as conn:
            before = await conn.fetchrow(_ACLS)
            async with conn.transaction():
                await conn.execute(f"SET LOCAL ROLE {other}")
                await conn.execute(f"REVOKE SELECT ON {scope} FROM PUBLIC")
            assert await conn.fetchrow(_ACLS) == before
        await _owners_step(f"SELECT ON {scope}", other, "PUBLIC", itself)
        assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
        async with pg.dedicated() as conn:
            assert await conn.fetchval(_GRANTS_BY, other) == 0
            assert await conn.fetchval(_HELD, scope, other) == kept
    finally:
        await _drop_chain(scope, "user_name", role, other, via)
        reopened = await sql_surface_pg.point(ch, rotate=True)
    assert reopened == sql_surface_pg.Verdict()
    text = (await _doctor(ch))[2]
    assert "the Postgres role" not in text


@pytest.mark.parametrize(
    ("through", "kept"),
    [
        pytest.param(False, 0, id="through the role's option alone"),
        pytest.param(True, 1, id="through the owner's option too, held through a role it inherits"),
    ],
)
async def test_a_grant_down_the_chain_outside_the_surface_is_the_grantors(
    ch: Any, through: bool, kept: int
) -> None:
    """On a relation outside the surface's, a grant a second role made through the option
    the role passed it is the second role's: the doctor names the role's own grants and
    `loom migrate`, which opens the surface. Its cascade takes the second role's grant when
    the role's option was that role's only one, and leaves it when the second role holds the
    owner's option too."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role, me = await _names()
    suffix = uuid.uuid4().hex[:12]
    other, via = f"loom_test_grantee_{suffix}", f"loom_test_via_{suffix}"
    table = "loom.namespaces"
    lines = [
        f"table {table}: SELECT WITH GRANT OPTION to {role} granted by {me}",
        f"table {table}: SELECT WITH GRANT OPTION to {other} granted by {role}",
    ]
    owners = _through(table, other, via) if through else []
    await _chain(table, role, other, via, owners=owners)
    try:
        name, grade, text = await _doctor(ch)
        assert (name, grade) == ("sql_surface", "FAIL")
        assert _found(role, lines, []) in text
        assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
        async with pg.dedicated() as conn:
            assert await conn.fetchval(_GRANTS_BY, role) == 0
            assert await conn.fetchval(_GRANTS_BY, other) == kept
    finally:
        await _drop_chain(table, "org", role, other, via)
    text = (await _doctor(ch))[2]
    assert "the Postgres role" not in text


async def test_migrate_takes_a_column_grant_made_through_the_owners_column_option(
    ch: Any,
) -> None:
    """The owner's revoke on the table reaches the role's option on each column, and its
    cascade the grants the role made there, PUBLIC's too: the doctor names `loom migrate`,
    which opens the surface and leaves no grant the role made."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role, me = await _names()
    scope = f"loom.{surface_pg.SCOPE}"
    on = f"view column {scope}.user_name"
    lines = [
        f"{on}: SELECT WITH GRANT OPTION to {role} granted by {me}",
        f"{on}: SELECT to PUBLIC granted by {role}",
    ]
    async with pg.dedicated() as conn:
        await conn.execute(f"GRANT SELECT (user_name) ON {scope} TO {role} WITH GRANT OPTION")
        async with conn.transaction():
            await conn.execute(f"SET LOCAL ROLE {role}")
            await conn.execute(f"GRANT SELECT (user_name) ON {scope} TO PUBLIC")
    try:
        name, grade, text = await _doctor(ch)
        assert (name, grade) == ("sql_surface", "FAIL")
        assert _found(role, lines, []) in text
        assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
        async with pg.dedicated() as conn:
            assert await conn.fetchval(_GRANTS_BY, role) == 0
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(f"REVOKE SELECT (user_name) ON {scope} FROM {role} CASCADE")
    text = (await _doctor(ch))[2]
    assert "the Postgres role" not in text


@pytest.mark.parametrize(
    ("options", "named"),
    [
        ("", True),
        (" WITH INHERIT FALSE", True),
        (" WITH SET FALSE", True),
        # What `loom migrate` asks an admin to give Loom's role: it reads nothing.
        (" WITH ADMIN OPTION, INHERIT FALSE, SET FALSE", False),
    ],
)
async def test_a_member_of_the_role_is_left_to_an_admin(ch: Any, options: str, named: bool) -> None:
    """A role that inherits the surface's role, or may SET it, reads every user's rows of
    the surface's views: the doctor names the membership with its grantor, and the setup
    refuses the role until it is revoked."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role, _ = await _names()
    member = f"loom_test_member_{uuid.uuid4().hex[:12]}"
    async with pg.dedicated() as conn:
        await conn.execute(f"CREATE ROLE {member} NOLOGIN")
        await conn.execute(f"GRANT {role} TO {member}{options}")
        grantor = await conn.fetchval(
            "SELECT quote_ident(pg_get_userbyid(grantor)) FROM pg_auth_members "
            "WHERE member = $1::regrole AND roleid = $2::regrole",
            member,
            role,
        )
    line = f"role {role}: membership to {member} granted by {grantor}"
    try:
        name, grade, text = await _doctor(ch)
        if named:
            assert (name, grade) == ("sql_surface", "FAIL")
            assert _found(role, [line], [line]) in text
            assert (await sql_surface_pg.point(ch, rotate=True)).closed == _found(
                role, [line], [line]
            )
        else:
            assert "the Postgres role" not in text
            assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(f"DROP ROLE {member}")
        reopened = await sql_surface_pg.point(ch, rotate=True)
    assert reopened == sql_surface_pg.Verdict()


async def test_an_owners_grant_to_another_role_is_left_in_place(ch: Any) -> None:
    """A grant the owner made to a named role on the surface's relations, as an admin's
    SELECT on every table of schema loom for a backup role does, is an admin's own: the
    doctor passes, and `loom migrate` opens the surface and keeps the grant."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    drill = f"loom_test_drill_{uuid.uuid4().hex[:12]}"
    async with pg.dedicated() as conn:
        await conn.execute(f"CREATE ROLE {drill} NOLOGIN")
        await conn.execute(f"GRANT USAGE ON SCHEMA loom TO {drill}")
        await conn.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA loom TO {drill}")
    try:
        text = (await _doctor(ch))[2]
        assert "the Postgres role" not in text
        assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
        async with pg.dedicated() as conn:
            assert await conn.fetchval(
                "SELECT has_table_privilege($1, $2, 'SELECT')", drill, f"loom.{surface_pg.SCOPE}"
            )
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA loom FROM {drill}")
            await conn.execute(f"REVOKE ALL ON SCHEMA loom FROM {drill}")
            await conn.execute(f"DROP ROLE {drill}")


async def test_every_entry_beyond_the_setup_is_named_in_one_run(ch: Any) -> None:
    """A membership, an attribute and a privilege: the doctor and the setup name all three
    at once, and the admin's step the two `loom migrate` leaves."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role, me = await _names()
    async with pg.dedicated() as conn:
        await conn.execute(f"GRANT pg_read_all_data TO {role}")
        await conn.execute(f"ALTER ROLE {role} CREATEDB")
        await conn.execute(f"GRANT SELECT ON loom.sql_access TO {role}")
        grantor = await conn.fetchval(
            "SELECT quote_ident(pg_get_userbyid(grantor)) FROM pg_auth_members "
            "WHERE member = $1::regrole AND roleid = 'pg_read_all_data'::regrole",
            role,
        )
    member = f"role pg_read_all_data: membership to {role} granted by {grantor}"
    attribute = f"role {role}: CREATEDB"
    held = f"table loom.sql_access: SELECT to {role} granted by {me}"
    found = _found(role, [member, attribute, held], [member, attribute])
    try:
        name, grade, text = await _doctor(ch)
        assert (name, grade) == ("sql_surface", "FAIL")
        assert found in text
        assert (await sql_surface_pg.point(ch, rotate=True)).closed == found
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(f"REVOKE pg_read_all_data FROM {role}")
            await conn.execute(f"ALTER ROLE {role} NOCREATEDB")
        reopened = await sql_surface_pg.point(ch, rotate=True)
    assert reopened == sql_surface_pg.Verdict()
    text = (await _doctor(ch))[2]
    assert "the Postgres role" not in text


@pytest.mark.parametrize(
    ("make", "held", "undo"),
    [
        (
            "CREATE SCHEMA {name} AUTHORIZATION {role}",
            "schema {name}: owned by {role}",
            "DROP SCHEMA {name}",
        ),
        (
            "GRANT TEMPORARY ON DATABASE {db} TO {role}",
            "database {db}: TEMPORARY to {role} granted by {me}",
            "REVOKE TEMPORARY ON DATABASE {db} FROM {role}",
        ),
        (
            "GRANT CONNECT ON DATABASE {db} TO {role} WITH GRANT OPTION",
            "database {db}: CONNECT WITH GRANT OPTION to {role} granted by {me}",
            "REVOKE CONNECT ON DATABASE {db} FROM {role}",
        ),
        # An object whose ACL the role's checks do not read: Postgres's shared dependencies
        # name it, with no grantor.
        (
            "CREATE FUNCTION public.{name}() RETURNS int LANGUAGE sql AS 'SELECT 1'; "
            "GRANT EXECUTE ON FUNCTION public.{name}() TO {role}",
            "function public.{name}(): privileges to {role} granted by unknown",
            "DROP FUNCTION public.{name}()",
        ),
        # CONNECT alone, which an admin grants when PUBLIC lacks it, is the role's to hold.
        (
            "GRANT CONNECT ON DATABASE {db} TO {role}",
            "",
            "REVOKE CONNECT ON DATABASE {db} FROM {role}",
        ),
    ],
)
async def test_what_the_role_owns_or_holds_beyond_schema_loom_is_left_to_an_admin(
    ch: Any, make: str, held: str, undo: str
) -> None:
    """An object the role owns, whose ACL may name no one, and an object of a kind whose ACL
    the check does not read are read from Postgres's shared dependencies, and a privilege on
    the database from the database's ACL, which names it: `loom migrate` resets none, so
    the doctor names an admin and the setup refuses the role before it alters it."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role, me = await _names()
    async with pg.dedicated() as conn:
        db = await conn.fetchval("SELECT current_database()")
    names = {"role": role, "me": me, "db": db, "name": f"loom_test_owned_{uuid.uuid4().hex[:12]}"}
    async with pg.dedicated() as conn:
        await conn.execute(make.format(**names))
    try:
        name, grade, text = await _doctor(ch)
        if held:
            line = held.format(**names)
            found = _found(role, [line], [line])
            assert (name, grade) == ("sql_surface", "FAIL")
            assert found in text
            assert (await sql_surface_pg.point(ch, rotate=True)).closed == found
        else:
            assert "the Postgres role" not in text
            assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(undo.format(**names))
        reopened = await sql_surface_pg.point(ch, rotate=True)
    assert reopened == sql_surface_pg.Verdict()
    text = (await _doctor(ch))[2]
    assert "the Postgres role" not in text


async def _setup_problem_as(conn: Any, as_role: str, name: str) -> tuple[str, str]:
    """`_setup_problem` for the role `name`, with Loom's session set to `as_role`."""
    async with conn.transaction():
        await conn.execute(f"SET LOCAL ROLE {as_role}")
        state = await store.role_state(conn, name)
        version = await store.version_num(conn)
        limit = settings.sql_surface_pg_connections
        return await sql_surface_pg._setup_problem(conn, name, state, limit, version)


async def test_loom_sets_the_role_up_as_postgres_lets_it(ch: Any) -> None:
    """Set to each of two roles in turn, Loom's session finds what Postgres allows: with
    CREATEROLE it may create a role but alter one only with the ADMIN option on it, which
    the grant in the admin's steps gives, and as a superuser it may do both without
    CREATEROLE."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role = surface_pg.role_name(await pg_profile.deployment_id())
    suffix = uuid.uuid4().hex[:12]
    creator, root = f"loom_test_creator_{suffix}", f"loom_test_root_{suffix}"
    missing = f"loom_test_missing_{suffix}"
    async with pg.dedicated() as conn:
        me = await conn.fetchval("SELECT quote_ident(current_user)")
        await conn.execute(f"CREATE ROLE {creator} NOLOGIN CREATEROLE")
        # It stands for Loom's role, which owns schema loom and its relations.
        await conn.execute(f"GRANT {me} TO {creator} WITH SET FALSE")
        await conn.execute(f"CREATE ROLE {root} NOLOGIN SUPERUSER NOCREATEROLE")
    try:
        async with pg.dedicated() as conn:
            assert await _setup_problem_as(conn, creator, missing) == ("", "")
            why, steps = await _setup_problem_as(conn, creator, role)
            assert why == "Loom's Postgres role lacks the ADMIN option on the surface's role"
            grant = surface_pg.admin_option_sql(role, creator)
            assert steps.startswith(f"an admin runs {grant}, then run `loom migrate`; or ")
            assert await _setup_problem_as(conn, root, role) == ("", "")
            assert await _setup_problem_as(conn, root, missing) == ("", "")
            await conn.execute(grant)
            assert await _setup_problem_as(conn, creator, role) == ("", "")
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(f"DROP ROLE {creator}")
            await conn.execute(f"DROP ROLE {root}")


async def test_loom_reads_the_relations_its_revokes_cannot_run_on() -> None:
    """Postgres refuses a revoke on a relation to a role that neither acts as its owner nor
    holds a privilege on it, so the setup's revokes would fail on such a relation whose ACL
    names the surface's role: Loom's role reads it as one, until it holds a privilege on it
    or acts as its owner. A relation whose ACL does not name the role, nor a live column's,
    gets no revoke and is not read, even when a dropped column's ACL, which Postgres 16
    keeps, names the role. All in one transaction, rolled back, so no other session sees the
    relations."""
    suffix = uuid.uuid4().hex[:12]
    creator, stranger = f"loom_test_creator_{suffix}", f"loom_test_stranger_{suffix}"
    role = f"loom_test_role_{suffix}"
    table, other = f"loom.loom_test_{suffix}", f"loom.loom_test_other_{suffix}"
    revoke = f"REVOKE ALL ON {table} FROM {role}"
    async with pg.dedicated() as conn:
        me = await conn.fetchval("SELECT quote_ident(current_user)")
        tx = conn.transaction()
        await tx.start()
        try:
            for sql in [
                f"CREATE ROLE {creator} NOLOGIN CREATEROLE",
                f"CREATE ROLE {stranger} NOLOGIN",
                f"CREATE ROLE {role} NOLOGIN",
                # It stands for Loom's role, which owns schema loom and its relations.
                f"GRANT {me} TO {creator} WITH SET FALSE",
                f"CREATE TABLE {table} (a int)",
                f"CREATE TABLE {other} (a int, b int)",
                f"GRANT SELECT ON {table} TO {role}",
                f"GRANT SELECT (b) ON {other} TO {role}",
                f"ALTER TABLE {other} DROP COLUMN b",
                f"ALTER TABLE {table} OWNER TO {stranger}",
                f"ALTER TABLE {other} OWNER TO {stranger}",
                f"SET LOCAL ROLE {creator}",
            ]:
                await conn.execute(sql)
            assert (await store.loom_role(conn, role))[3] == [table]
            assert f"TABLE {other}" not in await store.revoke_targets(conn, role)
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with conn.transaction():
                    await conn.execute(revoke)
            # A privilege PUBLIC holds is enough.
            await conn.execute("RESET ROLE")
            await conn.execute(f"GRANT SELECT ON {table} TO PUBLIC")
            await conn.execute(f"SET LOCAL ROLE {creator}")
            assert (await store.loom_role(conn, role))[3] == []
            await conn.execute(revoke)
            # So is acting as the owner.
            await conn.execute("RESET ROLE")
            await conn.execute(f"REVOKE SELECT ON {table} FROM PUBLIC")
            await conn.execute(f"GRANT {stranger} TO {creator}")
            await conn.execute(f"SET LOCAL ROLE {creator}")
            assert (await store.loom_role(conn, role))[3] == []
        finally:
            await tx.rollback()
