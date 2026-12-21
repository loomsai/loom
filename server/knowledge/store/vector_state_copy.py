"""The ClickHouse read that copies into Postgres the document vector index and postings
state a ClickHouse-only deployment left in `loom.chunk_vector_state`, before a process
serves under the Postgres authority (`server/knowledge/app/vector_state_boot.py`). The
copy's Postgres statement is `pg_state`'s."""

from __future__ import annotations

from typing import Any

from server.core.repo_base import _CHClient, _default_client

# A page of the table in key order after `(org, ns, slot)`, each version in epoch
# milliseconds, each row with its vector class. The step reads it under
# `sequential_reads`, so no acknowledged row is missed.
PAGE = (
    "SELECT org, namespace, slot, value, detail, actor, vector_class, "
    "toUnixTimestamp64Milli(written_at) AS written_ms FROM loom.chunk_vector_state FINAL "
    "WHERE (org, namespace, slot) > ({org:String}, {ns:String}, {slot:String}) "
    "ORDER BY org, namespace, slot LIMIT {n:UInt32}"
)


async def page(
    after: tuple[str, str, str], limit: int, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """At most `limit` rows of the table after the key `after`, in key order."""
    return await (ch or _default_client()).query_all(
        PAGE, params={"org": after[0], "ns": after[1], "slot": after[2], "n": limit}
    )
