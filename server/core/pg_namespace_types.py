"""The memory types each namespace declares, under the Postgres authority:
`loom.namespace_types` is a Postgres table (`server.memory.app.namespace_types` and the
writers branch on `pg.enabled()`). The upgrade's one-time step copies the ClickHouse table
of the same name into it, and that table stays as it was: no Postgres-mode statement reads
it again.

A register or a restore writes a row whole, as its insert replaces it in ClickHouse; an
import and the copy insert only a type not stored yet. No generation guards the reads: a
write reads its own type by primary key, which a generation read would not make cheaper.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from server.core import boot_copies, pg

COLUMNS = (
    "org",
    "namespace",
    "memory_type",
    "retention_days",
    "dedup_threshold",
    "hot_quota",
    "conflict_policy",
    "created_at",
    "updated_at",
)
_UNNEST = (
    "SELECT * FROM unnest($1::text[], $2::text[], $3::text[], $4::bigint[], $5::real[], "
    "$6::bigint[], $7::text[], $8::timestamptz[], $9::timestamptz[])"
)
_INSERT = f"INSERT INTO loom.namespace_types ({', '.join(COLUMNS)}) {_UNNEST} "
_PUT = (
    _INSERT
    + "ON CONFLICT (org, namespace, memory_type) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in COLUMNS[3:])
)
_ADD = _INSERT + "ON CONFLICT (org, namespace, memory_type) DO NOTHING"
_ROW = (
    "SELECT retention_days, dedup_threshold, hot_quota, conflict_policy "
    "FROM loom.namespace_types WHERE org = $1 AND namespace = $2 AND memory_type = $3"
)
_LIST = (
    "SELECT memory_type, retention_days, dedup_threshold, hot_quota, conflict_policy "
    "FROM loom.namespace_types WHERE org = $1 AND namespace = $2 ORDER BY memory_type"
)
_IN_ORGS = (
    f"SELECT {', '.join(COLUMNS)} FROM loom.namespace_types "
    "WHERE org = ANY($1::text[]) ORDER BY org, namespace, memory_type"
)


def _utc(at: datetime | str) -> datetime:
    """A time as Postgres stores it: ISO text as a bundle carries it, a naive time as UTC,
    as ClickHouse returns it and the handlers build it."""
    when = datetime.fromisoformat(at) if isinstance(at, str) else at
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _columns(rows: Sequence[Mapping[str, Any]]) -> list[list[Any]]:
    """`rows` as the unnest's arrays, one per column."""
    values = [
        (
            str(r["org"]),
            str(r["namespace"]),
            str(r["memory_type"]),
            int(r.get("retention_days") or 0),
            None if r.get("dedup_threshold") is None else float(r["dedup_threshold"]),
            int(r.get("hot_quota") or 0),
            str(r.get("conflict_policy") or ""),
            _utc(r["created_at"]),
            _utc(r["updated_at"]),
        )
        for r in rows
    ]
    return [list(c) for c in zip(*values, strict=True)]


def refuse(rows: Sequence[Mapping[str, Any]]) -> None:
    """ValidationError (422) for a type holding text Postgres cannot store. `put` and `add`
    run it, and `namespace.register` runs it before `governed_write`."""
    for r in rows:
        pg.refuse_unstorable({k: r.get(k) or "" for k in ("memory_type", "conflict_policy")})


async def put(conn: Any, rows: Sequence[Mapping[str, Any]]) -> None:
    """Write `rows` whole on `conn`, in its transaction (`namespace.register` commits them
    with the namespace's row). Of two rows of one type the last is kept, as ClickHouse keeps
    the last of one insert; text Postgres cannot store is refused (422) first."""
    last = {(r["org"], r["namespace"], r["memory_type"]): r for r in rows}
    refuse(list(last.values()))
    if last:
        await conn.execute(_PUT, *_columns(list(last.values())))


async def write(rows: Sequence[Mapping[str, Any]]) -> None:
    """`put` in a transaction of its own (snapshot restore)."""
    async with pg.transaction() as conn:
        await put(conn, rows)


async def add(rows: Sequence[Mapping[str, Any]]) -> int:
    """Insert each of `rows` whose type is not stored yet, in a transaction of its own, and
    return how many it inserted: an instance import leaves a type the target holds as it
    is, one registered during the import too. Text Postgres cannot store is refused (422)
    first."""
    if not rows:
        return 0
    refuse(rows)
    async with pg.transaction() as conn:
        return await _add(conn, rows)


async def _add(conn: Any, rows: Sequence[Mapping[str, Any]]) -> int:
    if not rows:
        return 0
    status = await conn.execute(_ADD, *_columns(rows))
    return int(status.split()[-1])


async def row(org: str, namespace: str, memory_type: str) -> dict[str, Any] | None:
    """The type's settings, None when the namespace declares no such type."""
    found = await pg.fetch_rows(_ROW, org, namespace, memory_type)
    return found[0] if found else None


async def listed(org: str, namespace: str) -> list[dict[str, Any]]:
    """Every type the namespace declares, by name."""
    return await pg.fetch_rows(_LIST, org, namespace)


async def in_orgs(orgs: Sequence[str]) -> list[dict[str, Any]]:
    """Every row of `orgs`, whole, its times naive UTC as a ClickHouse read returns them."""
    return await pg.fetch_rows(_IN_ORGS, list(orgs))


async def copy_rows(conn: Any, rows: Sequence[Mapping[str, Any]]) -> int:
    """Insert a page of the upgrade's copy, each type not stored yet. Text Postgres cannot
    store is copied with U+FFFD in its place (`boot_copies.storable_text`), not left out."""
    stored = [
        {
            **r,
            "memory_type": boot_copies.storable_text(str(r["memory_type"])),
            "conflict_policy": boot_copies.storable_text(str(r["conflict_policy"])),
        }
        for r in rows
    ]
    return await _add(conn, stored)
