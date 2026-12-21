"""Every statement of `loom sql-access` and of `insights.sql_access`: the scope rows in
`loom.sql_access` and the SQL users of the surface (server.insights.domain.sql_surface).
Under the Postgres authority the scope rows are a Postgres table, copied once from the
ClickHouse table of the same name (`copy_step`), which then stays as it was: no
Postgres-mode statement reads it again but org deletion's."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Literal

from server.core import mode_steps, pg, pg_code_repos
from server.core.ch import sequential_reads, uncaptured
from server.core.ch_names import database, quote
from server.core.repo_base import _CHClient, _default_client
from server.insights.domain import analysis as boundary
from server.insights.domain import sql_surface as surface
from server.insights.store import pg_sql_access

UserKind = Literal["", "surface", "other"]
# A replica sees a user just made within a few seconds; a login waits that out.
LOGIN_ATTEMPTS = 5  # not a setting: covers a user's arrival at a replica, not a load
LOGIN_WITHIN_S = 30.0  # not a setting: doctor's 60 s bound on its probe sits above it
# The scope rows `rows_for` makes from what a user holds (`rescope`).
RowsFor = Callable[[set[tuple[str, str]], datetime | None], list[dict[str, object]]]

_KEY = ("user_name", "org", "namespace")  # the ClickHouse table's sort key


def target_database() -> str:
    return quote(database())


async def held(
    user: str, *, ch: _CHClient | None = None
) -> tuple[set[tuple[str, str]], datetime | None]:
    """The (org, namespace) pairs `user` reads now, and the newest version any
    of its rows carries (None for none), read past every replica's lag so a
    rescope right after a grant sees it."""
    ch = ch or _default_client()
    with sequential_reads():
        rows = await ch.query_all(
            "SELECT org, namespace, granted, updated_at FROM loom.sql_access FINAL "
            "WHERE user_name = {u:String}",
            params={"u": user},
        )
    return _held(rows)


def _held(rows: list[Any]) -> tuple[set[tuple[str, str]], datetime | None]:
    pairs = {(str(r["org"]), str(r["namespace"])) for r in rows if r["granted"]}
    return pairs, max((r["updated_at"] for r in rows), default=None)


async def grants(*, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """Every granted scope row, by user."""
    if pg.enabled():
        return await pg_sql_access.grants()
    ch = ch or _default_client()
    return await ch.query_all(
        "SELECT user_name, org, namespace, updated_at FROM loom.sql_access FINAL "
        "WHERE granted ORDER BY user_name, org, namespace"
    )


async def covering(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The SQL users a granted scope row lets read `namespace` of `org`, by
    name, each once: `scope` is the widest of its covering rows (the row names
    the namespace, every namespace of the org, or the whole deployment) and
    `at` when that row was written. A row whose org is `*` covers it whatever
    namespace the row names, as the views admit it. One user more than an
    answer lists, so the caller can say the list stops. No other namespace of
    a user is read."""
    if pg.enabled():
        return await pg_sql_access.covering(org, namespace, surface.LISTED_USERS + 1)
    ch = ch or _default_client()
    return await ch.query_all(
        "SELECT user_name, multiIf(max(org = '*'), 'deployment', "
        "max(namespace = '*'), 'organization', 'namespace') AS scope, "
        "argMax(updated_at, (org = '*', namespace = '*')) AS at "
        "FROM loom.sql_access FINAL "
        "WHERE granted AND (org = '*' OR (org = {org:String} AND namespace IN ({ns:String}, '*'))) "
        "GROUP BY user_name ORDER BY user_name LIMIT {n:UInt32}",
        params={"org": org, "ns": namespace, "n": surface.LISTED_USERS + 1},
    )


_RESTRICTED_NAMESPACES = (
    "SELECT org, namespace FROM loom.namespaces FINAL "
    "WHERE classification = 'restricted' AND {org:String} IN ('*', org)"
)
_RESTRICTED_REPOS = (
    "SELECT org, namespace FROM loom.code_repos FINAL "
    "WHERE classification = 'restricted' AND {org:String} IN ('*', org)"
)


async def restricted(org: str, *, ch: _CHClient | None = None) -> set[tuple[str, str]]:
    """The namespaces of `org` (every org for ALL) the directory or the code
    registry classifies restricted; the views leave out the same. Under the Postgres
    authority both are read from their heads, as the views read them: a restriction
    committed and not yet delivered to a mirror counts."""
    if pg.enabled():
        rows = await pg_sql_access.restricted(org)
        found = {(str(r["org"]), str(r["namespace"])) for r in rows}
        return found | await pg_code_repos.restricted(org)
    ch = ch or _default_client()
    sql = f"{_RESTRICTED_NAMESPACES} UNION ALL {_RESTRICTED_REPOS}"
    rows = await ch.query_all(sql, params={"org": org})
    return {(str(r["org"]), str(r["namespace"])) for r in rows}


async def rescope(
    user: str, rows_for: RowsFor, *, ch: _CHClient | None = None
) -> set[tuple[str, str]]:
    """Write the scope rows `rows_for(held, last)` makes from the pairs `user` reads now
    and the newest version its rows carry, and return those pairs. Under Postgres the read
    and the write are one transaction under a lock on the user's name, so a grant and a
    revocation of one user never interleave."""
    if not pg.enabled():
        pairs, last = await held(user, ch=ch)
        if rows := rows_for(pairs, last):
            await write_rows(rows, ch=ch)
        return pairs
    found = await pg_sql_access.rescope(user, lambda rows: rows_for(*_held(rows)))
    return _held(found)[0]


async def write_rows(rows: list[dict[str, object]], *, ch: _CHClient | None = None) -> None:
    ch = ch or _default_client()
    await ch.insert("loom.sql_access", rows)


async def user_kind(user: str, *, ch: _CHClient | None = None) -> UserKind:
    """Whether a ClickHouse user named `user` exists, and if so whether it is
    a SQL user of the surface (it carries one of the surface's profiles)."""
    ch = ch or _default_client()
    row = await ch.query_one(
        "SELECT count() AS n FROM system.users WHERE name = {u:String}", params={"u": user}
    )
    if not row or not int(row["n"]):
        return ""
    own = await ch.query_one(
        "SELECT count() AS n FROM system.settings_profile_elements "
        "WHERE user_name = {u:String} AND inherit_profile IN {p:Array(String)}",
        params={"u": user, "p": list(surface.PROFILES)},
    )
    return "surface" if own and int(own["n"]) else "other"


async def views_of(users: list[str], *, ch: _CHClient | None = None) -> dict[str, tuple[str, ...]]:
    """The views each of `users` holds SELECT on, in the surface's order: an
    empty tuple for a user that holds none. ClickHouse's refusal of the read
    is raised as it is."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        "SELECT user_name, table FROM system.grants "
        "WHERE user_name IN {users:Array(String)} AND access_type = 'SELECT' "
        "AND database = {db:String} AND table IN {views:Array(String)} AND NOT is_partial_revoke",
        params={"users": users, "db": database(), "views": list(surface.VIEWS)},
    )
    held = {(str(r["user_name"]), str(r["table"])) for r in rows}
    return {u: tuple(v for v in surface.VIEWS if (u, v) in held) for u in users}


def log_in(user: str, password: str, host: str = "") -> Any:
    """A ClickHouse client logged in as `user`, at `host` ('' for LOOM_CH_HOST) on
    LOOM_CH_PORT. Its connection and each of its requests are bounded by what is left of
    LOGIN_WITHIN_S at the login. A replica that has not seen a user just made refuses its
    login, so a refusal is tried again, a second apart, while LOGIN_WITHIN_S leaves time for
    another try; any other failure, or the last refusal, is raised."""
    import time

    import clickhouse_connect

    from server.core.ch_errors import error_code
    from server.core.ch_target import connection_kwargs
    from server.core.schema.preflight import AUTH_FAILED

    target = {**connection_kwargs(), "username": user, "password": password}
    if host:
        target["host"] = host
    deadline = time.monotonic() + LOGIN_WITHIN_S
    for attempt in range(1, LOGIN_ATTEMPTS + 1):
        left = max(1.0, deadline - time.monotonic())
        try:
            return clickhouse_connect.get_client(
                **target,
                connect_timeout=min(10.0, left),
                send_receive_timeout=left,
            )
        except Exception as e:  # re-raised past the replicas' grace
            # Another try needs the second's wait and a second of its own.
            late = deadline - time.monotonic() < 2
            if error_code(e) not in AUTH_FAILED or attempt == LOGIN_ATTEMPTS or late:
                raise
        time.sleep(1)
    raise AssertionError("the last try returns or raises")


async def run(statements: list[str], *, ch: _CHClient | None = None) -> None:
    """Send access statements in order; the first refusal stops them. A
    statement may carry a password, so its text stays out of system.query_log
    and out of the statement capture file."""
    ch = ch or _default_client()
    with uncaptured():
        for sql in statements:
            await ch.execute(sql, settings=boundary.LOG_TEXT_CUT)


def copy_step(ch: Any, retired: Callable[[list[str]], Awaitable[list[str]]]) -> mode_steps.Step:
    """Under the Postgres authority, the upgrade's one-time step that copies the scope rows
    into the Postgres table in the ClickHouse sort key's order (`mode_steps.org_copy_step`).
    A row naming a namespace Postgres cannot store is left out (`pg_sql_access.copy_rows`).
    The ClickHouse table is left as it was.

    It refuses while the SQL surface's scope view still reads that table and the table
    holds a grant: from the copy on a grant or revoke writes Postgres alone, which such a
    view would not see (`server.insights.app.sql_surface_pg.point` runs first)."""
    copy = mode_steps.org_copy_step(
        ch,
        "loom.sql_access",
        _KEY,
        (*_KEY, "granted", "updated_at"),
        pg_sql_access.copy_rows,
        retired,
    )

    async def page(after: Any) -> mode_steps.Page:
        if after is None:
            await _require_moved(ch)
        return await copy.page(after)

    return mode_steps.Step(page)


async def _require_moved(ch: Any) -> None:
    """Refuse while the scope view reads this table and the table holds a grant: a revoke
    written to Postgres alone would leave that grant open. A table with no grant admits no
    one through such a view, and the first boot points it before serving."""
    from server.insights.store import sql_surface_pg

    view = await sql_surface_pg.read_surface(ch)
    if view.made and not view.on_clickhouse():
        return
    granted = await ch.query_one("SELECT 1 AS one FROM loom.sql_access FINAL WHERE granted LIMIT 1")
    if granted:
        raise RuntimeError(
            "the SQL surface's scope view still reads loom.sql_access in ClickHouse: run "
            "`loom migrate`, which points it at Postgres before the grants are copied"
        )
