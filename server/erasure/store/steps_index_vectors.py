"""The erasure steps of the index tables, `loom.chunk_vectors` and
`loom.memory_vectors`: whole partitions, never rows.

Each table has one partition per (org, namespace, embedding_model), and the memory
table one per scope as well. ClickHouse does not search the graph of a part that holds
a deleted row, so no row leaves these tables one by one: an erasure drops every
partition of each namespace in scope. The rows are derived from `loom.chunks` and
`loom.memory_embeddings`, which keep every row the erasure did not reach.

A partition is addressed by its id. The id is read from `_partition_id` under the
scope's own (org, namespace) predicate, checked to be hexadecimal and bound as a
parameter: ClickHouse derives it as a hash of the partition tuple, so no org or
namespace name reaches the statement. The drop carries
`max_partition_size_to_drop = 0`: ClickHouse refuses a drop above its size limit
otherwise, and an erasure must not wait for an operator to lift it.

The saga steps that call these (`server/erasure/app/saga_steps.py`) ask for the index
to be built again before and after the drop, and wait out a fill statement that may
still commit.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.mutations import ns_list_predicate
from server.erasure.store.predicates import ORG_NS, ORG_UID

CHUNK_TABLE = "loom.chunk_vectors"
MEMORY_TABLE = "loom.memory_vectors"


# Every namespace of the org that holds a row of the user.
USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.chunk_vectors WHERE {ORG_UID} ORDER BY namespace"
)
# A summary or a shared copy built from the user's memories is a search document of
# another identity in the namespace of those memories, so the namespaces of the user's
# memory rows are dropped too.
MEMORY_USER_NAMESPACES = (
    "SELECT DISTINCT namespace FROM loom.memory_vectors WHERE org = {org:String} "
    f"AND (user_id = {{uid:String}} OR namespace IN (SELECT namespace FROM loom.memory "
    f"WHERE {ORG_UID})) ORDER BY namespace"
)
# Each spelled out, so the mutation inventory test sees it.
DROP_PARTITION = (
    "ALTER TABLE loom.chunk_vectors DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
MEMORY_DROP_PARTITION = (
    "ALTER TABLE loom.memory_vectors DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
_STATEMENTS = {
    CHUNK_TABLE: (USER_NAMESPACES, DROP_PARTITION),
    MEMORY_TABLE: (MEMORY_USER_NAMESPACES, MEMORY_DROP_PARTITION),
}
_PARTITIONS = (
    "SELECT _partition_id AS partition_id, count() AS n FROM {table} "
    "WHERE {where} GROUP BY _partition_id ORDER BY _partition_id"
)
_HEX = re.compile(r"[0-9a-f]+")


async def _drop_partitions(
    table: str, where: str, params: dict[str, Any], ch: _CHClient | None
) -> int:
    """Drop every partition of `table` that holds a row under `where`; the rows they
    held. With no row in scope it issues no `ALTER`, so a step that runs again costs one
    read."""
    ch = ch or _default_client()
    rows = await ch.query_all(_PARTITIONS.format(table=table, where=where), params=params)
    partitions = [(str(row["partition_id"]), int(row["n"])) for row in rows]
    for partition_id, _ in partitions:
        if not _HEX.fullmatch(partition_id):
            # Refused before any drop: an id of another shape is not one this step read.
            raise ValueError(f"{table} returned a partition id that is not hexadecimal")
    for partition_id, _ in partitions:
        await ch.execute(_STATEMENTS[table][1], params={"partition_id": partition_id})
    return sum(n for _, n in partitions)


async def drop_partitions_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    table: str = CHUNK_TABLE,
    ch: _CHClient | None = None,
) -> int:
    """Every partition of `table` of the namespace, or of each namespace of a list."""
    if isinstance(namespace, str):
        return await _drop_partitions(table, ORG_NS, {"org": org, "ns": namespace}, ch)
    return await _drop_partitions(
        table, ns_list_predicate(ORG_NS), {"org": org, "ns": [str(ns) for ns in namespace]}, ch
    )


async def namespaces_of_user(
    org: str, user_id: str, *, table: str = CHUNK_TABLE, ch: _CHClient | None = None
) -> list[str]:
    """Every namespace of the org whose index in `table` holds a row of the user: the
    namespaces a user erasure drops. The other rows of their partitions leave too: they
    are copies of rows the source table still holds."""
    rows = await (ch or _default_client()).query_all(
        _STATEMENTS[table][0], params={"org": org, "uid": user_id}
    )
    return [str(row["namespace"]) for row in rows]
