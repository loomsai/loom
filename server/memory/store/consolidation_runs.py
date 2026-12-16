"""The read of the consolidation run ledger (`loom.consolidation_runs`) that follows a
memory a run merged to the summary the run wrote.

A run that wrote a summary names the rows it tombstoned in `source_memory_ids`, the
summary in `output_memory_id`, and holds in `ran_at` the time on those tombstones. A
tombstoned memory was merged, not deleted, when a `written` run names its id at its
tombstone's second.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from server.core.ch_params import chunks
from server.core.repo_base import _CHClient, _default_client
from server.memory.store.sql import _SEQUENTIAL, read_your_writes_enabled

# Point ranges of the ledger's key (org, namespace, ran_at), in the monthly partitions
# the times name. One row a (namespace, id): the lowest run id, so the row chosen does
# not depend on read order.
_MERGED_INTO_SQL = """
        SELECT namespace, toString(src) AS source_id, toString(output_memory_id) AS output_id
        FROM loom.consolidation_runs
        ARRAY JOIN source_memory_ids AS src
        WHERE org = {org:String}
          AND namespace IN {namespaces:Array(String)}
          AND ran_at IN {times:Array(DateTime)}
          AND status = 'written'
          AND output_memory_id IS NOT NULL
          AND (namespace, src, ran_at) IN {triples:Array(Tuple(String, UUID, DateTime))}
        ORDER BY namespace, src, run_id
        LIMIT 1 BY namespace, src
        LIMIT {cap:UInt32}
        """


async def merged_into(
    org: str,
    triples: Sequence[tuple[str, str, datetime]],
    *,
    strong: bool,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], str]:
    """For each `(namespace, memory id, tombstone time)`, the id of the summary a run
    wrote when it tombstoned that memory at that second, by `(namespace, memory id)`; a
    memory no `written` run names at that second is absent. `strong`: read with
    sequential consistency. The triples go a form field a statement, each statement
    with the namespaces and times of its own triples."""
    if not triples:
        return {}
    ch = ch or _default_client()
    sql = _MERGED_INTO_SQL + (_SEQUENTIAL if strong and read_your_writes_enabled() else "")
    merged: dict[tuple[str, str], str] = {}
    for part in chunks([tuple(t) for t in triples]):
        rows = await ch.query_all(
            sql,
            params={
                "org": org,
                "namespaces": sorted({ns for ns, _, _ in part}),
                "times": sorted({at for _, _, at in part}),
                "triples": part,
                "cap": len(part),
            },
        )
        for r in rows:
            merged.setdefault((str(r["namespace"]), str(r["source_id"])), str(r["output_id"]))
    return merged
