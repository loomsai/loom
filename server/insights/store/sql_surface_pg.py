"""Every statement that points the SQL surface's source views at Postgres
(`server.insights.app.sql_surface_pg`): ClickHouse's catalog reads, its PostgreSQL-engine
tables and named collection, and the Postgres role's catalog reads and writes."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Callable
from typing import Any

from server.core import pg
from server.core.ch_names import database
from server.insights.domain import sql_surface as surface
from server.insights.domain import sql_surface_pg as surface_pg
from server.insights.store import sql_access
from server.settings import settings

_LOCK_KEY = "hashtextextended('loom.sql_surface', 0)"
# Postgres's deadlock_timeout in milliseconds, the unit pg_settings gives it in.
_DEADLOCK_TIMEOUT_MS = "SELECT setting::int FROM pg_settings WHERE name = 'deadlock_timeout'"
_ROLE = """
SELECT rolconnlimit AS conn_limit, coalesce(rolconfig, '{}') AS config,
  pg_has_role(current_user, oid, 'USAGE WITH ADMIN OPTION') AS admin_option
FROM pg_roles WHERE rolname = $1
"""
# `RoleState.entries` for the role $1, the surface's relations named in $2: the entries
# `Entry` describes, those of the surface's relations too when the role does not exist. An
# object is named by pg_identify_object's identity, which qualifies a name whatever the
# search_path. `orphan` follows how Postgres picks the role a grantor's revoke runs as: the
# owner for a superuser, else the grantor only when an item grants it the option, in the
# object's ACL or a column's table's.
_ENTRIES = """
WITH me AS (
  SELECT oid, rolname, rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls
  FROM pg_roles WHERE rolname = $1
), here AS (
  SELECT oid FROM pg_database WHERE datname = current_database()
), objects AS (
  SELECT 'pg_class'::regclass AS classid, c.oid AS objid, 0 AS objsubid, c.relowner AS owner,
         c.relacl AS acl, NULL::aclitem[] AS table_acl,
         n.nspname = 'loom' AND c.relname = ANY($2::text[]) AS surface
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  UNION ALL
  SELECT 'pg_class'::regclass, c.oid, t.attnum, c.relowner, t.attacl, c.relacl,
         n.nspname = 'loom' AND c.relname = ANY($2::text[])
  FROM pg_attribute t JOIN pg_class c ON c.oid = t.attrelid
       JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE t.attacl IS NOT NULL AND NOT t.attisdropped
  UNION ALL
  SELECT 'pg_namespace'::regclass, oid, 0, nspowner, nspacl, NULL, false FROM pg_namespace
  UNION ALL
  SELECT 'pg_database'::regclass, oid, 0, datdba, datacl, NULL, false FROM pg_database
), acl AS (
  SELECT o.*, a.privilege_type, a.is_grantable, a.grantee, a.grantor
  FROM objects o, aclexplode(o.acl) a WHERE a.grantee <> o.owner
)
SELECT (SELECT type || ' ' || identity FROM pg_identify_object(classid, objid, objsubid))
         AS object,
       privilege_type || CASE WHEN is_grantable THEN ' WITH GRANT OPTION' ELSE '' END
         AS privilege,
       CASE grantee WHEN 0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(grantee)) END
         AS grantee,
       quote_ident(pg_get_userbyid(grantor)) AS grantor,
       e.grantor <> e.owner AND (
         EXISTS (SELECT FROM pg_roles WHERE oid = e.grantor AND rolsuper)
         OR NOT EXISTS (
           SELECT FROM aclexplode(e.acl || e.table_acl) held
           WHERE held.grantee = e.grantor AND held.privilege_type = e.privilege_type
             AND held.is_grantable)) AS orphan
FROM acl e CROSS JOIN here LEFT JOIN me ON true
WHERE (me.oid IN (grantee, grantor) OR (surface AND (grantee = 0 OR grantor <> owner)))
  AND NOT (classid = 'pg_database'::regclass AND objid = here.oid
           AND grantee = me.oid AND privilege_type = 'CONNECT' AND NOT is_grantable)
UNION ALL
SELECT 'role ' || quote_ident(g.rolname), 'membership', quote_ident(me.rolname),
       quote_ident(pg_get_userbyid(m.grantor)), false
FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid JOIN me ON me.oid = m.member
UNION ALL
SELECT 'role ' || quote_ident(me.rolname), 'membership', quote_ident(pg_get_userbyid(m.member)),
       quote_ident(pg_get_userbyid(m.grantor)), false
FROM pg_auth_members m JOIN me ON me.oid = m.roleid
WHERE (m.inherit_option OR m.set_option)
  AND m.member <> (SELECT oid FROM pg_roles WHERE rolname = current_user)
UNION ALL
SELECT CASE WHEN s.dbid IN (0, here.oid) THEN (
           SELECT type || ' ' || identity FROM pg_identify_object(s.classid, s.objid, s.objsubid))
         ELSE 'an object in database '
           || (SELECT quote_ident(datname) FROM pg_database WHERE oid = s.dbid) END,
       CASE s.deptype WHEN 'o' THEN 'owned by ' || quote_ident(me.rolname) ELSE 'privileges' END,
       CASE s.deptype WHEN 'o' THEN '' ELSE quote_ident(me.rolname) END,
       CASE s.deptype WHEN 'o' THEN '' ELSE 'unknown' END, false
FROM pg_shdepend s, me, here
WHERE s.refclassid = 'pg_authid'::regclass AND s.refobjid = me.oid AND s.deptype IN ('o', 'a')
  AND NOT (s.deptype = 'a' AND (s.classid = 'pg_database'::regclass
           OR s.dbid = here.oid AND s.classid IN ('pg_class'::regclass, 'pg_namespace'::regclass)))
UNION ALL
SELECT 'role ' || quote_ident(me.rolname), a, '', '', false
FROM me, unnest(ARRAY[
  CASE WHEN me.rolsuper THEN 'SUPERUSER' END, CASE WHEN me.rolcreaterole THEN 'CREATEROLE' END,
  CASE WHEN me.rolcreatedb THEN 'CREATEDB' END, CASE WHEN me.rolreplication THEN 'REPLICATION' END,
  CASE WHEN me.rolbypassrls THEN 'BYPASSRLS' END]) a
WHERE a IS NOT NULL
"""
# The relations of schema loom, as `c`, that the setup's revokes from the role $1 run on:
# the surface's views ($2), and each relation whose ACL, or a live column's, names the role
# as grantee or grantor. Postgres 16 keeps a dropped column's ACL, which no revoke clears.
_TARGETED = """
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'loom' AND c.relkind IN ('r', 'v', 'm', 'f', 'p', 'S') AND (
  c.relname = ANY($2::text[])
  OR EXISTS (SELECT FROM aclexplode(c.relacl) a
             WHERE (SELECT oid FROM pg_roles WHERE rolname = $1) IN (a.grantee, a.grantor))
  OR EXISTS (SELECT FROM pg_attribute t, aclexplode(t.attacl) a
             WHERE t.attrelid = c.oid AND t.attacl IS NOT NULL AND NOT t.attisdropped
               AND (SELECT oid FROM pg_roles WHERE rolname = $1) IN (a.grantee, a.grantor)))
"""
# Each of them as a revoke names it.
_TARGETS = f"""
SELECT CASE c.relkind WHEN 'S' THEN 'SEQUENCE ' ELSE 'TABLE ' END
         || 'loom.' || quote_ident(c.relname) AS target
{_TARGETED}
ORDER BY c.relname
"""
# Loom's own Postgres role: its name as SQL spells it, its attributes, and the relations
# the setup's revokes from the role $1 cannot run on. Postgres refuses a revoke on a
# relation to a role that neither acts as its owner nor holds a privilege on the relation,
# by its own grants or PUBLIC's; a privilege on a column is not enough.
_LOOM_ROLE = f"""
SELECT quote_ident(current_user) AS name, rolsuper, rolcreaterole, ARRAY(
  SELECT 'loom.' || quote_ident(c.relname)
  {_TARGETED}
    AND NOT pg_has_role(current_user, c.relowner, 'USAGE')
    AND NOT EXISTS (SELECT FROM aclexplode(c.relacl) a
                    WHERE a.grantee = 0 OR pg_has_role(current_user, a.grantee, 'USAGE'))
  ORDER BY 1) AS unreachable
FROM pg_roles WHERE rolname = current_user
"""


def _db() -> str:
    return sql_access.target_database()


async def read_surface(ch: Any) -> surface_pg.Surface:
    """The source views' bodies and the tables' engines and comments, in one catalog
    read."""
    rows = await ch.query_all(
        "SELECT name, engine_full, as_select, comment FROM system.tables "
        "WHERE database = {db:String} AND name IN {names:Array(String)}",
        params={
            "db": database(),
            "names": [surface_pg.SCOPE, surface_pg.RESTRICTED, *surface_pg.TABLES],
        },
    )
    found = {str(r["name"]): r for r in rows}

    def body(name: str) -> str:
        return str(found[name]["as_select"]) if name in found else ""

    tables = {t: str(found[t]["engine_full"]) for t in surface_pg.TABLES if t in found}
    comments = {t: str(found[t]["comment"]) for t in surface_pg.TABLES if t in found}
    return surface_pg.Surface(body(surface_pg.SCOPE), body(surface_pg.RESTRICTED), tables, comments)


async def replicas(ch: Any) -> tuple[bool, dict[str, str]]:
    """Whether the schema's database is replicated, and each replica's named collection
    storage (system.server_settings) by host: a single server answers for itself."""
    engine = await ch.query_one(
        "SELECT engine FROM system.databases WHERE name = {db:String}", params={"db": database()}
    )
    replicated = bool(settings.ch_replicated_mergetree) or (
        engine is not None and str(engine["engine"]) in ("Replicated", "Shared")
    )
    source = "system.server_settings"
    if replicated:
        source = f"clusterAllReplicas('{settings.ch_cluster}', {source})"
    rows = await ch.query_all(
        f"SELECT hostName() AS host, any(value) AS storage FROM {source} "
        "WHERE name = 'named_collections_storage.type' GROUP BY host ORDER BY host"
    )
    return replicated, {str(r["host"]): str(r["storage"]) for r in rows}


async def run(ch: Any, statements: list[str]) -> None:
    """Statements that may carry the role's password: out of system.query_log and of the
    statement capture file."""
    await sql_access.run(statements, ch=ch)


async def make_tables(ch: Any, name: str, *, replace: bool, split: surface_pg.Split) -> None:
    """The three tables, each recording the replica count and the limit its pool was split
    for."""
    await run(
        ch,
        [
            surface_pg.table_sql(_db(), t, name, replace=replace, split=split)
            for t in surface_pg.TABLES
        ],
    )


async def read_tables(ch: Any, everywhere: bool) -> None:
    """Read each table once, as this process's ClickHouse user, so that each connects,
    checks Postgres's certificate and logs in; with `everywhere`, on every replica."""
    db = _db()
    no_row = f" WHERE user_name = '{surface_pg.NO_USER}'"
    for table in surface_pg.TABLES:
        where = "" if table == surface_pg.LINK_TABLE else no_row
        source = f"{db}.{table}"
        if everywhere:
            source = f"clusterAllReplicas('{settings.ch_cluster}', {source})"
        await ch.query_all(f"SELECT count() AS n FROM {source}{where}")


async def point_views(ch: Any) -> None:
    """The restricted view first: the scope view opens the surface once both read
    Postgres."""
    await run(ch, [surface_pg.restricted_sql(_db()), surface_pg.scope_sql(_db())])


async def close_views(ch: Any) -> None:
    await run(ch, surface_pg.closed_sql(_db()))


def view_counts(client: Any) -> list[tuple[str, int]]:
    """Each sql_v1 view's rows as `client`'s user reads them, in one statement, so the
    client's one timeout bounds the read."""
    db = _db()
    sql = " UNION ALL ".join(
        f"SELECT '{view}' AS view, count() AS n FROM {db}.`{view}`" for view in surface.VIEWS
    )
    return [(str(view), int(n)) for view, n in client.query(sql).result_rows]


async def source_counts(ch: Any, everywhere: bool) -> list[dict[str, Any]]:
    """Each replica's read of the two source views (`loom doctor`): an error names the
    replica that cannot load a table, reach Postgres or log in."""
    db = _db()
    rows: list[dict[str, Any]] = []
    for view in (surface_pg.SCOPE, surface_pg.RESTRICTED):
        source = f"{db}.{view}"
        if everywhere:
            source = f"clusterAllReplicas('{settings.ch_cluster}', {source})"
        rows += await ch.query_all(
            f"SELECT '{view}' AS view, hostName() AS host, count() AS n FROM {source} GROUP BY host"
        )
    return rows


async def link_rows(ch: Any, everywhere: bool) -> list[dict[str, Any]]:
    """The session each replica opens to Postgres, as Postgres reports it."""
    sql = f"SELECT hostName() AS host, * FROM {_db()}.{surface_pg.LINK_TABLE}"
    if everywhere:
        sql = f"SELECT * FROM clusterAllReplicas('{settings.ch_cluster}', view({sql}))"
    rows: list[dict[str, Any]] = await ch.query_all(sql)
    return rows


async def lacking_grants(ch: Any, name: str) -> list[str]:
    """The grants the surface uses that this process's ClickHouse user lacks. Of NAMED
    COLLECTION ADMIN, which `loom ch-setup` grants, the step uses the collection's create,
    alter and use alone."""
    wanted = [
        f"CREATE NAMED COLLECTION, ALTER NAMED COLLECTION, NAMED COLLECTION ON `{name}`",
        "TABLE ENGINE ON PostgreSQL",
        "SELECT ON system.server_settings",
    ]
    out = []
    for grant in wanted:
        # Its one result column has no name, so it is read as text.
        if (await ch.raw_bytes(f"CHECK GRANT {grant}")).strip() != b"1":
            out.append(grant)
    return out


@contextlib.asynccontextmanager
async def locked(*, wait: bool) -> AsyncIterator[Any | None]:
    """A Postgres session holding the surface's advisory lock until the block ends, or with
    `wait` False None when another session holds it."""
    async with pg.migration_session() if wait else pg.dedicated(marked=False) as conn:
        if wait:
            await conn.execute(f"SELECT pg_advisory_lock({_LOCK_KEY})")
        elif not await conn.fetchval(f"SELECT pg_try_advisory_lock({_LOCK_KEY})"):
            yield None
            return
        yield conn


async def loom_role(conn: Any, role: str) -> tuple[str, bool, bool, list[str]]:
    """Loom's own Postgres role: its name as SQL spells it, whether it is a superuser,
    whether it holds CREATEROLE, and the relations the setup's revokes from `role` cannot
    run on."""
    row = await conn.fetchrow(_LOOM_ROLE, role, list(surface_pg.PG_VIEWS))
    unreachable = [str(name) for name in row["unreachable"]]
    return str(row["name"]), bool(row["rolsuper"]), bool(row["rolcreaterole"]), unreachable


async def version_num(conn: Any) -> int:
    return int(await conn.fetchval("SELECT current_setting('server_version_num')::int"))


async def role_state(conn: Any, role: str) -> surface_pg.RoleState:
    row = await conn.fetchrow(_ROLE, role)
    found = await conn.fetch(_ENTRIES, role, list(surface_pg.RELATIONS))
    entries = tuple(surface_pg.Entry(**dict(e)) for e in found)
    if row is None:
        return surface_pg.RoleState(False, entries=entries)
    return surface_pg.RoleState(
        True,
        int(row["conn_limit"]),
        tuple(row["config"]),
        entries,
        bool(row["admin_option"]),
    )


async def revoke_targets(conn: Any, role: str) -> list[str]:
    """The relations of schema loom the setup's revokes from `role` run on, as a revoke
    names each (`surface_pg.role_access_sql`)."""
    rows = await conn.fetch(_TARGETS, role, list(surface_pg.PG_VIEWS))
    return [str(r["target"]) for r in rows]


async def role_after(
    conn: Any,
    role: str,
    statements: Callable[[list[str]], list[str]],
    keep: Callable[[surface_pg.RoleState], bool],
) -> surface_pg.RoleState:
    """The role as `statements(targets)` leave it, sent in one transaction that first
    reads `targets` (`revoke_targets`). The transaction commits when `keep` holds of that
    state and rolls back otherwise, so no other session sees them. A password goes as its
    SCRAM verifier. Until then it holds the catalog rows they change, which DDL on those
    objects takes too, so each statement waits for a lock at most as long as
    `surface_pg.lock_wait_ms` derives from deadlock_timeout and fails past it: DDL it would
    otherwise deadlock with goes on."""
    wait_ms = surface_pg.lock_wait_ms(int(await conn.fetchval(_DEADLOCK_TIMEOUT_MS)))
    tx = conn.transaction()
    await tx.start()
    try:
        await conn.execute(f"SET LOCAL lock_timeout = '{wait_ms}ms'")
        for sql in statements(await revoke_targets(conn, role)):
            await conn.execute(sql)
        state = await role_state(conn, role)
        commit = keep(state)
    except BaseException:
        await tx.rollback()
        raise
    if commit:
        await tx.commit()
    else:
        await tx.rollback()
    return state


async def role_tried(
    conn: Any, role: str, statements: Callable[[list[str]], list[str]]
) -> surface_pg.RoleState:
    """The role as `statements` would leave it (`loom doctor`), as `role_after` sends them,
    in a transaction that always rolls back."""
    return await role_after(conn, role, statements, lambda _: False)
