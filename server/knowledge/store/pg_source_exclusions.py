"""The document sources' exclusion lists under the Postgres authority:
loom.knowledge_source_exclusions, one row per source name of a namespace
(`server/knowledge/store/source_exclusions.py` branches here), holding the id of the source
the list was written for and the list's encoded text, read and written whole. A read
binding text Postgres cannot store answers as for no row; a write refuses it with 422
before any statement."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.core import pg
from server.core.datetimes import as_aware_utc

TABLE = "loom.knowledge_source_exclusions"
_COLUMNS = ("org", "namespace", "name", "source_id", "detail")


async def read(org: str, namespace: str, names: Sequence[str]) -> list[Any]:
    """The rows (name, source_id, detail) of `names` that have one."""
    held = [n for n in names if not pg.unstorable(n)]
    if pg.unstorable([org, namespace]) or not held:
        return []
    return await pg.fetch(
        f"SELECT name, source_id, detail FROM {TABLE} "
        "WHERE org = $1 AND namespace = $2 AND name = ANY($3::text[])",
        org,
        namespace,
        held,
    )


async def write(org: str, namespace: str, name: str, *, source_id: str, detail: str) -> None:
    values = (org, namespace, name, source_id, detail)
    pg.refuse_unstorable(dict(zip(_COLUMNS, values, strict=True)))
    await pg.execute(
        f"INSERT INTO {TABLE} ({', '.join(_COLUMNS)}) VALUES ($1, $2, $3, $4, $5) "
        "ON CONFLICT (org, namespace, name) DO UPDATE SET source_id = EXCLUDED.source_id, "
        "detail = EXCLUDED.detail, updated_at = now()",
        *values,
    )


async def copy(conn: Any, found: Sequence[tuple[str, str, str, str, str, datetime]]) -> int:
    """Rows (org, namespace, name, source_id, detail, updated_at) Postgres does not hold
    yet."""
    if not found:
        return 0
    columns = [list(c) for c in zip(*found, strict=True)]
    columns[-1] = [as_aware_utc(at) for at in columns[-1]]
    inserted = await conn.fetch(
        f"INSERT INTO {TABLE} ({', '.join(_COLUMNS)}, updated_at) SELECT * FROM unnest("
        "$1::text[], $2::text[], $3::text[], $4::text[], $5::text[], $6::timestamptz[]) "
        "ON CONFLICT (org, namespace, name) DO NOTHING RETURNING 1",
        *columns,
    )
    return len(inserted)


__all__ = ["TABLE", "copy", "read", "write"]
