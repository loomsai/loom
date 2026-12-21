"""The model provider configurations under the Postgres authority:
`loom.provider_configuration` is a Postgres table (`provider_configuration` branches on
`pg.enabled()`). A write applies only above the stored row's version, the rule
ReplacingMergeTree(version) keeps, and bumps the deployment's `providers` generation, which
every process polls (why: docs/architecture/storage-layout.md#cache-generations). The
upgrade's one-time step copies the ClickHouse table of the same name, which then stays as
it was.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from server.core import pg, pg_generations

_ROWS = (
    "SELECT config_id, parent_id, state, envelope, progress, error_code, created_at, version "
    "FROM loom.provider_configuration ORDER BY version DESC"
)
_UPSERT = (
    "INSERT INTO loom.provider_configuration AS c "
    "(config_id, parent_id, state, envelope, progress, error_code, created_at, version) "
    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8) "
    "ON CONFLICT (config_id) DO UPDATE SET parent_id = EXCLUDED.parent_id, "
    "state = EXCLUDED.state, envelope = EXCLUDED.envelope, progress = EXCLUDED.progress, "
    "error_code = EXCLUDED.error_code, created_at = EXCLUDED.created_at, "
    "version = EXCLUDED.version WHERE EXCLUDED.version > c.version"
)
_COPY = (
    "INSERT INTO loom.provider_configuration "
    "(config_id, parent_id, state, envelope, progress, error_code, created_at, version) "
    "SELECT * FROM unnest($1::uuid[], $2::uuid[], $3::text[], $4::text[], $5::text[], "
    "$6::text[], $7::timestamptz[], $8::bigint[]) "
    "ON CONFLICT (config_id) DO NOTHING"
)


def _values(row: dict[str, Any]) -> tuple[Any, ...]:
    """A row as the statements bind it; a naive time is UTC, as ClickHouse returns it."""
    created: datetime = row["created_at"]
    return (
        UUID(str(row["config_id"])),
        UUID(str(row["parent_id"])),
        str(row["state"]),
        str(row["envelope"]),
        str(row["progress"]),
        str(row["error_code"]),
        created if created.tzinfo else created.replace(tzinfo=UTC),
        int(row["version"]),
    )


async def rows() -> list[dict[str, Any]]:
    """Every configuration, newest version first, times naive UTC as ClickHouse's."""
    return await pg.fetch_rows(_ROWS)


async def write(row: dict[str, Any]) -> None:
    """Store `row` unless the stored one has its version or a higher one, and bump
    `providers` in the same transaction when it was stored."""
    async with pg.transaction() as conn:
        status = await conn.execute(_UPSERT, *_values(row))
        if status.split()[-1] != "0":
            await pg_generations.bump(conn, "", [pg_generations.PROVIDERS])


async def generation() -> int:
    return await pg_generations.current(pg_generations.PROVIDERS)


async def copy_rows(conn: Any, found: list[dict[str, Any]]) -> int:
    """Insert a page of the upgrade's copy (`provider_configuration.copy_step`), each row
    not stored yet, and bump `providers` when it added one, so a process that read the
    table before the copy reads it again. A row Postgres cannot store fails the step:
    leaving one out could change the model the deployment serves."""
    if not found:
        return 0
    columns = zip(*(_values(r) for r in found), strict=True)
    status = await conn.execute(_COPY, *(list(c) for c in columns))
    copied = int(status.split()[-1])
    if copied:
        await pg_generations.bump(conn, "", [pg_generations.PROVIDERS])
    return copied
