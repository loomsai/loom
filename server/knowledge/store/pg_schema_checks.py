"""The schema checks' definitions under the Postgres authority: loom.knowledge_schema_checks
in Postgres, one row per attached target holding its definition, beside the ClickHouse
table of the same name, which keeps every run's `result` row
(`server/knowledge/store/schema_checks.py` branches here). A detach deletes the row.

A set decides and writes in one transaction holding the namespace's lock and the org's
schema-check lock shared (`turn`); an erasure takes the org's lock exclusive, so a set
commits before it or after it, never across it. A set that finds either lock held answers
503 rather than wait on a pooled connection. A read binding text Postgres cannot store
answers as for no row, since no row holds it, and a write refuses it with 422 before its
transaction (`refuse_unstorable`).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any

from server.core import governance_journal, pg
from server.core.datetimes import as_aware_utc
from server.core.errors import OverloadedError, ValidationError

TABLE = "loom.knowledge_schema_checks"
# A row's columns, in the order the upsert binds them; the key first.
KEY = ("org", "namespace", "target_kind", "target_key", "agent")
_COLUMNS = (
    *KEY,
    "user_id",
    "session_id",
    "definition_id",
    "at",
    "target_sha256",
    "target_version",
    "source_name",
    "objects",
    "actor",
    "source_class",
)
_PUT = (
    f"INSERT INTO {TABLE} ({', '.join(_COLUMNS)}) "
    f"VALUES ({', '.join(f'${i}' for i in range(1, len(_COLUMNS) + 1))}) "
    f"ON CONFLICT ({', '.join(KEY)}) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in _COLUMNS if c not in KEY)
)
# Every row is a `define`, which is its own event, so the read answers `event` and
# `event_id` as the ClickHouse read of an attached target does.
_NEWEST = (
    "SELECT 'define' AS event, definition_id AS event_id, definition_id, at, target_sha256, "
    f"target_version, source_name, objects, actor FROM {TABLE} WHERE org = $1 AND namespace = $2 "
    "AND target_kind = $3 AND target_key = $4 AND agent = $5"
)
_ATTACHED = (
    "SELECT target_kind, target_key, agent, definition_id, at, target_sha256, target_version, "
    f"source_name FROM {TABLE} WHERE org = $1 AND namespace = $2 "
    "ORDER BY target_kind, target_key, agent LIMIT $3"
)
_ATTACHED_COUNT = (
    f"SELECT count(*) FROM (SELECT 1 FROM {TABLE} "
    "WHERE org = $1 AND namespace = $2 LIMIT $3) AS attached"
)
_DROP = (
    f"DELETE FROM {TABLE} WHERE org = $1 AND namespace = $2 AND target_kind = $3 "
    "AND target_key = $4 AND agent = $5"
)


def refuse_unstorable(row: Mapping[str, Any]) -> None:
    """ValidationError (422) when a text value of `row` is one Postgres cannot store."""
    for col, val in row.items():
        if pg.unstorable(val):
            raise ValidationError(
                f"{col} holds a NUL character or a lone surrogate, which Postgres cannot store"
            )


def storable(row: Mapping[str, Any]) -> bool:
    return not any(pg.unstorable(row.get(c)) for c in _COLUMNS)


def _key(org: str, namespace: str, target: tuple[str, str, str]) -> tuple[str, ...]:
    return (org, namespace, *target)


def _values(row: Mapping[str, Any]) -> tuple[Any, ...]:
    # A row's naive time is UTC; asyncpg would read it as the host's local time.
    return tuple(as_aware_utc(row[c]) if c == "at" else row[c] for c in _COLUMNS)


@asynccontextmanager
async def turn(org: str, namespace: str) -> AsyncIterator[Any]:
    """One transaction holding the namespace's set lock and the org's schema-check lock
    shared, committed when the block ends; 503 when another set of the namespace or an
    erasure of the org holds either. Neither lock is waited for, so no request holds a
    pooled connection while it waits."""
    async with pg.transaction() as conn:
        if not await pg.try_schema_check_set_locks(conn, org, namespace):
            raise OverloadedError(
                "schema checks of this namespace are being changed", retry_after_s=1
            )
        yield conn


async def newest(
    org: str, namespace: str, target: tuple[str, str, str], *, conn: Any = None
) -> dict[str, Any] | None:
    """The target's definition, as the ClickHouse read answers its newest `define`; None
    for a target with no check attached."""
    key = _key(org, namespace, target)
    if pg.unstorable(key):
        return None
    row = await (conn.fetchrow(_NEWEST, *key) if conn is not None else pg.fetchrow(_NEWEST, *key))
    return None if row is None else dict(row)


async def attached(org: str, namespace: str, cap: int) -> list[dict[str, Any]]:
    """The definition of each attached target of the namespace, in (target_kind,
    target_key, agent) order, at most `cap`."""
    if pg.unstorable((org, namespace)):
        return []
    return [dict(r) for r in await pg.fetch(_ATTACHED, org, namespace, cap)]


async def attached_count(conn: Any, org: str, namespace: str, cap: int) -> int:
    """How many targets of the namespace have a check attached, counted up to `cap`."""
    return int(await conn.fetchval(_ATTACHED_COUNT, org, namespace, cap))


async def put(conn: Any, row: Mapping[str, Any]) -> None:
    """Make `row`, a `define` row, its target's definition."""
    await conn.execute(_PUT, *_values(row))


async def drop(conn: Any, org: str, namespace: str, target: tuple[str, str, str]) -> bool:
    """Delete the target's definition; whether there was one."""
    with governance_journal.not_journalled("schema_check.detach"):
        status = await conn.execute(_DROP, *_key(org, namespace, target))
    return bool(int(status.split()[-1]))


async def copy(conn: Any, rows: Sequence[Mapping[str, Any]], dropped: Sequence[Any]) -> int:
    """The boot's copy of one page: each row its target's newest definition so far, and no
    row for a target in `dropped` (each key `(org, namespace, target_kind, target_key,
    agent)`), detached or whose definition Postgres cannot store. The rows written."""
    if rows:
        await conn.executemany(_PUT, [_values(r) for r in rows])
    if dropped:
        with governance_journal.not_journalled("pg.boot_copy"):
            await conn.executemany(_DROP, [tuple(k) for k in dropped])
    return len(rows)
