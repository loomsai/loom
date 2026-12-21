"""The SQL surface's scope rows under the Postgres authority: `loom.sql_access` is a
Postgres table (`server.insights.store.sql_access` branches on `pg.enabled()`). The
upgrade's one-time step copies the ClickHouse table of the same name into it, and that table
stays as it was: no Postgres-mode statement reads it again but org deletion's.

The surface's views read the rows through the Postgres view `loom.sql_surface_scope`
(`server.insights.domain.sql_surface_pg`), so a write answers at its commit.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from server.core import pg

log = logging.getLogger(__name__)

_HELD = "SELECT org, namespace, granted, updated_at FROM loom.sql_access WHERE user_name = $1"
# Two rescopes of one user, or a rescope and a revocation, run one after the other: the lock
# covers a user with no row yet, which FOR UPDATE would not.
_USER_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('loom.sql_access/' || $1, 0))"
_ROWS = (
    "INSERT INTO loom.sql_access (org, namespace, user_name, granted, updated_at) "
    "SELECT * FROM unnest($1::text[], $2::text[], $3::text[], $4::boolean[], "
    "$5::timestamptz[]) ON CONFLICT (org, namespace, user_name) "
)
_UPSERT = _ROWS + "DO UPDATE SET granted = EXCLUDED.granted, updated_at = EXCLUDED.updated_at"
_COPY = _ROWS + "DO NOTHING"
_GRANTS = (
    "SELECT user_name, org, namespace, updated_at FROM loom.sql_access "
    "WHERE granted ORDER BY user_name, org, namespace"
)
_COVERING = (
    "SELECT user_name, CASE WHEN bool_or(org = '*') THEN 'deployment' "
    "WHEN bool_or(namespace = '*') THEN 'organization' ELSE 'namespace' END AS scope, "
    "(array_agg(updated_at ORDER BY org = '*' DESC, namespace = '*' DESC))[1] AS at "
    "FROM loom.sql_access WHERE granted AND (org = '*' OR (org = $1 AND namespace IN ($2, '*'))) "
    "GROUP BY user_name ORDER BY user_name LIMIT $3"
)
_RESTRICTED = (
    "SELECT org, namespace FROM loom.namespaces "
    "WHERE classification = 'restricted' AND $1 IN ('*', org)"
)


def _columns(rows: Sequence[dict[str, Any]]) -> list[list[Any]]:
    """The rows as the arrays `unnest` takes; a naive time is UTC, as ClickHouse returns
    it."""

    def at(value: datetime) -> datetime:
        return value if value.tzinfo else value.replace(tzinfo=UTC)

    return [
        [str(r["org"]) for r in rows],
        [str(r["namespace"]) for r in rows],
        [str(r["user_name"]) for r in rows],
        [bool(r["granted"]) for r in rows],
        [at(r["updated_at"]) for r in rows],
    ]


async def grants() -> list[dict[str, Any]]:
    return await pg.fetch_rows(_GRANTS)


async def covering(org: str, namespace: str, limit: int) -> list[dict[str, Any]]:
    return await pg.fetch_rows(_COVERING, org, namespace, limit)


async def restricted(org: str) -> list[dict[str, Any]]:
    """The namespaces of `org` (every org for '*') the head classifies restricted."""
    return await pg.fetch_rows(_RESTRICTED, org)


async def rescope(
    user: str, rows_for: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """Read `user`'s rows and store the ones `rows_for` makes from them, in one transaction
    under a lock on the name; return the rows read. Text Postgres cannot store is refused
    (422) before the write."""
    async with pg.transaction() as conn:
        await conn.execute(_USER_LOCK, user)
        found = [dict(r) for r in await conn.fetch(_HELD, user)]
        if rows := rows_for(found):
            pg.refuse_unstorable({k: [str(r[k]) for r in rows] for k in ("org", "namespace")})
            await conn.execute(_UPSERT, *_columns(rows))
    return found


async def copy_rows(conn: Any, rows: Sequence[dict[str, Any]]) -> int:
    """Insert a page of the upgrade's copy (`sql_access.copy_step`), each row not stored
    yet. A row naming a namespace Postgres cannot store is left out and logged: a grant left
    out narrows what a SQL user reads, where one stored without its NUL would name another
    namespace."""
    kept = []
    for r in rows:
        if pg.unstorable(r["namespace"]):
            log.warning("a scope row of %s Postgres cannot store is left out", r["user_name"])
        else:
            kept.append(r)
    if not kept:
        return 0
    status = await conn.execute(_COPY, *_columns(kept))
    return int(status.split()[-1])
