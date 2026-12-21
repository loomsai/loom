"""Every statement on the governance outbox, in ClickHouse and in Postgres
(`server/core/governance_journal.py`). `committed_at` is never sent: the store's clock
stamps it (ClickHouse `DEFAULT now64(6)`, Postgres `DEFAULT clock_timestamp()`), so the
drainer reads one clock."""

from __future__ import annotations

from typing import Any, Final

from server.core import pg
from server.core.ch import CHClient, get_client

TABLE: Final = "loom.governance_outbox"
COLUMNS: Final = (
    "record_id",
    "org",
    "namespace",
    "kind",
    "effect",
    "filed_on",
    "change_id",
    "actor",
    "body",
    "agent",
    "user_id",
    "session_id",
)

# One row per record id: a record written again (a removal's commit retried, its
# fallback after a failed commit) keeps the first.
INSERT_PG: Final = f"""
INSERT INTO {TABLE} ({", ".join(COLUMNS)})
SELECT * FROM unnest($1::uuid[], $2::text[], $3::text[], $4::text[], $5::text[], $6::text[],
    $7::text[], $8::text[], $9::text[], $10::text[], $11::text[], $12::text[])
ON CONFLICT (org, record_id) DO NOTHING
"""


async def insert_ch(rows: list[dict[str, Any]], *, ch: CHClient | None = None) -> None:
    """The rows, one insert; the caller holds `ch.quorum_writes()`."""
    await (ch or get_client()).insert(TABLE, rows)


async def insert_pg(rows: list[dict[str, Any]], *, conn: Any | None) -> None:
    """The rows, one statement: on `conn`, in the caller's transaction, or else on a
    pooled connection, committed on its own."""
    args = [[r[c] for r in rows] for c in COLUMNS]
    if conn is None:
        await pg.execute(INSERT_PG, *args)
    else:
        await conn.execute(INSERT_PG, *args)
