"""The store-write totals of one namespace's coding sessions, for memory.health.

Each closed run of a coding plugin carries `metadata.store_writes` (`server.tasks.app.
run_privacy`): the agent's saves to Loom, its saves to the client's native memory, and
the native files new or changed during the session that no edit of its agent names, each
a count or null where it was not known.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from server.core.repo_base import _CHClient, _default_client

# FINAL: a resumed session's run is closed again, and its last close holds the counts.
# The primary key's (org, namespace) prefix bounds the read to one namespace; one
# result row. A sum over nulls only is null: no session measured that count. The inner
# names differ from the outer aliases, which would otherwise shadow them.
STORE_WRITE_TOTALS_SQL = """
    SELECT count() AS sessions,
           sum(l) AS loom, sum(n) AS native, sum(h) AS harness,
           sumIf(l, isNotNull(l) AND isNotNull(n)) AS loom_paired,
           sumIf(n, isNotNull(l) AND isNotNull(n)) AS native_paired
    FROM (
        SELECT JSONExtract(metadata, 'store_writes', 'loom', 'Nullable(UInt32)') AS l,
               JSONExtract(metadata, 'store_writes', 'native', 'Nullable(UInt32)') AS n,
               JSONExtract(metadata, 'store_writes', 'harness', 'Nullable(UInt32)') AS h
        FROM loom.agent_runs FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND completed_at >= {since:DateTime64(3)}
          AND JSONHas(metadata, 'store_writes')
    )
"""


async def store_write_totals(
    org: str, namespace: str, since: datetime, *, ch: _CHClient | None = None
) -> dict[str, Any]:
    """The sessions closed since `since` whose run carries counts, each count's sum
    (None when no session measured it), and the Loom and native sums over the sessions
    that measured both (`loom_paired`, `native_paired`)."""
    row = await (ch or _default_client()).query_one(
        STORE_WRITE_TOTALS_SQL, params={"org": org, "ns": namespace, "since": since}
    )
    assert row is not None  # an aggregate with no GROUP BY answers one row
    return row
