"""The runtime overrides under the Postgres authority: `loom.runtime_overrides` is a Postgres
table (`server.core.runtime_overrides` branches on `pg.enabled()`), and a write bumps the
deployment's `config` generation, which every process polls (why:
docs/architecture/storage-layout.md#cache-generations). The first boot copies the
ClickHouse table of the same name, which then stays as it was.
"""

from __future__ import annotations

from typing import Any

from server.core import pg, pg_generations

# A copied row's version is the floor of its next write, which takes Postgres's clock in
# nanoseconds, the unit of the ClickHouse versions.
_UPSERT = (
    "INSERT INTO loom.runtime_overrides AS o (kind, key, value, deleted, version) "
    "VALUES ($1, $2, $3, $4, (extract(epoch FROM clock_timestamp()) * 1e9)::bigint) "
    "ON CONFLICT (kind, key) DO UPDATE SET value = EXCLUDED.value, "
    "deleted = EXCLUDED.deleted, version = GREATEST(o.version + 1, EXCLUDED.version) "
    "RETURNING version"
)
_ROWS = "SELECT kind, key, value, deleted, version FROM loom.runtime_overrides"
_COPY = (
    "INSERT INTO loom.runtime_overrides (kind, key, value, deleted, version) "
    "SELECT * FROM unnest($1::text[], $2::text[], $3::text[], $4::boolean[], $5::bigint[]) "
    "ON CONFLICT (kind, key) DO NOTHING"
)


async def write(kind: str, key: str, value: str, *, deleted: bool) -> int:
    """Store one row and bump `config` in one transaction; returns the row's version."""
    async with pg.transaction() as conn:
        version = await conn.fetchval(_UPSERT, kind, key, value, deleted)
        await pg_generations.bump(conn, "", [pg_generations.CONFIG])
    return int(version)


async def rows() -> list[dict[str, Any]]:
    return [dict(r) for r in await pg.fetch(_ROWS)]


async def copy_rows(conn: Any, found: list[dict[str, Any]]) -> int:
    """Insert a page of the first boot's copy (`runtime_overrides.copy_step`), each row
    not stored yet, and bump `config` when it added one: a process that read the table
    before the copy (a command started before the first boot) reads it again."""
    status = await conn.execute(
        _COPY,
        [str(r["kind"]) for r in found],
        [str(r["key"]) for r in found],
        [str(r["value"]) for r in found],
        [bool(int(r["deleted"])) for r in found],
        [int(r["version"]) for r in found],
    )
    copied = int(status.split()[-1])
    if copied:
        await pg_generations.bump(conn, "", [pg_generations.CONFIG])
    return copied
