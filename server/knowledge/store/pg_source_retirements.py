"""The document sources' retirement queue under the Postgres authority:
loom.knowledge_source_retirements, one row per pending retirement of a removed source's
copies (`server/knowledge/store/source_retirements.py` branches here). A finished
retirement deletes its row, so every row is pending.

Rows come back in ClickHouse's shape, so `source_retirements.from_row` reads either store's:
the home as `namespace` (the table's column too), the source id under the queue's key prefix
as `state_key`, the entry's other fields as the JSON text of `detail`, and `org_cursor`. A
read binding text Postgres cannot store answers as for no row; a write refuses it with 422
before any statement.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

from server.core import pg
from server.core.datetimes import as_aware_utc
from server.knowledge.store.pg_sources import org_cursor

if TYPE_CHECKING:
    from server.knowledge.store.source_retirements import Retirement

TABLE = "loom.knowledge_source_retirements"
# Each column an entry fills, with its type, in the order `values_of` gives them.
_COLUMNS = {
    "org": "text",
    "namespace": "text",
    "source_id": "text",
    "source_namespace": "text",
    "name": "text",
    "kind": "text",
    "reason": "text",
    "queued_at": "timestamptz",
    "org_cursor": "text",
}
_KEY = "org = $1 AND namespace = $2 AND source_id = $3"
_PUT = (
    f"INSERT INTO {TABLE} ({', '.join(_COLUMNS)}) "
    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) "
    "ON CONFLICT (org, namespace, source_id) DO UPDATE SET "
    "source_namespace = EXCLUDED.source_namespace, name = EXCLUDED.name, "
    "kind = EXCLUDED.kind, reason = EXCLUDED.reason, queued_at = EXCLUDED.queued_at"
)


def values_of(item: Retirement) -> list[Any]:
    """`item`'s column values, in `_COLUMNS`' order: 422 for text Postgres cannot store,
    ValueError for a queue time that is no ISO time."""
    texts = {
        "org": item.org,
        "namespace": item.home,
        "source_id": item.source_id,
        "source_namespace": item.namespace,
        "name": item.name,
        "kind": item.kind,
        "reason": item.reason,
    }
    pg.refuse_unstorable(texts)
    queued_at = as_aware_utc(datetime.fromisoformat(item.queued_at)) if item.queued_at else None
    values = {**texts, "queued_at": queued_at, "org_cursor": org_cursor(item.org)}
    return [values[c] for c in _COLUMNS]


async def put(item: Retirement, *, conn: Any = None) -> None:
    """Queue `item`, over a pending entry of its key: on `conn`, inside its transaction,
    when given."""
    values = values_of(item)
    if conn is None:
        await pg.execute(_PUT, *values)
    else:
        await conn.execute(_PUT, *values)


async def finish(item: Retirement) -> None:
    if pg.unstorable([item.org, item.home, item.source_id]):
        return
    await pg.execute(f"DELETE FROM {TABLE} WHERE {_KEY}", item.org, item.home, item.source_id)


async def pending(item: Retirement) -> bool:
    if pg.unstorable([item.org, item.home, item.source_id]):
        return False
    found = await pg.fetchval(
        f"SELECT 1 FROM {TABLE} WHERE {_KEY}", item.org, item.home, item.source_id
    )
    return found is not None


async def switched_in(org: str, namespaces: Sequence[str], *, limit: int) -> set[tuple[str, str]]:
    """`(home, source id)` of the rows of `org` under one of `namespaces` for `reason`
    `access_changed`, `limit` at most: one statement."""
    names = pg.storable(sorted(set(namespaces)))
    if not names or pg.unstorable(org):
        return set()
    rows = await pg.fetch(
        f"SELECT namespace, source_id FROM {TABLE} WHERE org = $1 "
        "AND namespace = ANY($2::text[]) AND reason = 'access_changed' LIMIT $3",
        org,
        names,
        limit,
    )
    return {(str(r["namespace"]), str(r["source_id"])) for r in rows}


def _ch_row(record: Any) -> dict[str, Any]:
    queued_at = record["queued_at"]
    detail = {
        "namespace": record["source_namespace"],
        "name": record["name"],
        "source_id": record["source_id"],
        "kind": record["kind"],
        "reason": record["reason"],
        "queued_at": queued_at.isoformat() if queued_at else "",
    }
    return {
        "org": record["org"],
        "namespace": record["namespace"],
        "state_key": record["state_key"],
        "detail": json.dumps(detail, sort_keys=True),
        "org_cursor": record["org_cursor"],
    }


async def page(prefix: str, after: tuple[str, str], limit: int) -> list[dict[str, Any]]:
    """The entries past `after` (a state key and an org hash, the ClickHouse walk's
    position), in that walk's order: by source id, then by the org's hash."""
    key, org_hash = after
    if key.startswith(prefix):
        key = key.removeprefix(prefix)
    elif key > prefix:
        return []  # past every key of the queue
    else:
        key, org_hash = "", ""  # before every key of the queue
    if pg.unstorable([key, org_hash]):
        return []
    rows = await pg.fetch(
        f"SELECT {', '.join(_COLUMNS)}, $1 || source_id AS state_key FROM {TABLE} "
        "WHERE (source_id, org_cursor) > ($2, $3) "
        "ORDER BY source_id, org_cursor LIMIT $4",
        prefix,
        key,
        org_hash,
        limit,
    )
    return [_ch_row(r) for r in rows]


async def copy(conn: Any, values: Sequence[list[Any]]) -> int:
    """Entries Postgres does not hold yet, each as the column values `values_of` gives."""
    if not values:
        return 0
    unnest = ", ".join(f"${n}::{t}[]" for n, t in enumerate(_COLUMNS.values(), start=1))
    inserted = await conn.fetch(
        f"INSERT INTO {TABLE} ({', '.join(_COLUMNS)}) SELECT * FROM unnest({unnest}) "
        "ON CONFLICT (org, namespace, source_id) DO NOTHING RETURNING 1",
        *(list(c) for c in zip(*values, strict=True)),
    )
    return len(inserted)


__all__ = ["TABLE", "copy", "finish", "page", "pending", "put", "switched_in", "values_of"]
