"""The purge of old tombstones from a ReplacingMergeTree table: every version of a key
whose newest row is a tombstone older than `TOMBSTONE_DAYS` is deleted, up to that
tombstone. The tombstone alone would bring the versions under it back, so both go.

The planes keep their tables' sort keys and pass them in as (column, type) pairs; this
module knows no table.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core.ch_params import chunks
from server.core.repo_base import _CHClient, query_all_sliced

# days a tombstone is kept before every version of its key is deleted
# not a setting: `_REVIVE_WITHIN` (server/knowledge/app/anchoring.py) is derived from it
TOMBSTONE_DAYS = 7


async def purge_tombstones(
    ch: _CHClient, table: str, key: Sequence[tuple[str, str]], keys: list[tuple[Any, ...]]
) -> int:
    """Delete every version of those of `keys` (rows of `table` by its sort key `key`, as
    (column, ClickHouse type) pairs such as ("edge_id", "UUID") or an enum column with
    every value its table declares, as `document_purge._CAUSE` binds `cause`) whose newest
    row is a tombstone older than TOMBSTONE_DAYS, up to that tombstone; a row written
    since the read stays. Returns the keys purged."""
    if not keys:
        return 0
    names = [c for c, _ in key]
    columns = ", ".join(names)
    types = ", ".join(t for _, t in key)
    key_tuples = f"Array(Tuple({types}))"
    row_tuples = f"Array(Tuple({types}, UInt64))"
    old = await query_all_sliced(
        ch,
        f"SELECT {columns}, version FROM {table} FINAL WHERE ({columns}) IN "
        f"{{keys:{key_tuples}}} AND tombstoned_at < now() - INTERVAL {{days:UInt32}} DAY",
        {"keys": keys, "days": TOMBSTONE_DAYS},
        "keys",
    )
    last = {tuple(r[c] for c in names): r["version"] for r in old}
    if not last:
        return 0
    rows = await query_all_sliced(
        ch,
        f"SELECT {columns}, version FROM {table} WHERE ({columns}) IN {{keys:{key_tuples}}}",
        {"keys": list(last)},
        "keys",
    )
    under = [
        (*k, r["version"]) for r in rows if r["version"] <= last[k := tuple(r[c] for c in names)]
    ]
    for part in chunks(under):
        await ch.execute(
            f"DELETE FROM {table} WHERE ({columns}, version) IN {{rows:{row_tuples}}} "
            "SETTINGS lightweight_deletes_sync = 2",
            params={"rows": part},
        )
    return len(last)
