"""namespace.summary — at-a-glance rollup.

Pure compose endpoint: aggregates over existing tables, the tested top entities
(`memory.app.graph_entities`) and the served figure, run concurrently.
No new storage. Read-only.
"""

from __future__ import annotations

import asyncio
import functools
from typing import Any

from server.core.ch import get_client
from server.identity.api.models_namespace_catalog import (
    NamespaceSummaryInput,
    NamespaceSummaryOutput,
    _NamespaceTopEntity,
    _NamespaceTypeCount,
)
from server.memory.app import graph_entities, served_reads
from server.memory.domain.graph_quality import is_lexical_junk_entity
from server.observability.consumer import INSPECTOR_CONSUMERS
from server.observability.store.event_reads import MASKED_EVENTS


@functools.cache
def state_change_ops() -> tuple[str, ...]:
    """The ops that change stored state (a memory write, a setting, a grant): not read_only,
    and called by a writer or audited. An inspector's call to anything else (a read, the
    dashboard's page-view vitals) only looks at the namespace."""
    # Imported here: the registry imports the op modules, which import this one.
    from server.operations.base import Role
    from server.operations.registry import ALL_OPERATIONS

    return tuple(
        sorted(
            op.name
            for op in ALL_OPERATIONS
            if not op.read_only and (op.audit or op.required_role == Role.WRITER)
        )
    )


@functools.cache
def _memory_changes() -> tuple[str, ...]:
    """The state changes to a memory row: an inspector's call to one is a person using the
    namespace."""
    return tuple(op for op in state_change_ops() if op.startswith("memory."))


async def handle_namespace_summary(input: NamespaceSummaryInput) -> NamespaceSummaryOutput:
    ch = get_client()
    params = {"org": input.org, "ns": input.namespace}

    async def _types() -> list[dict[str, Any]]:
        return await ch.query_all(
            """
            SELECT memory_type, count() AS n
            FROM loom.memory FINAL
            WHERE org = {org:String}
              AND namespace = {ns:String}
              AND tombstoned_at IS NULL
            GROUP BY memory_type
            ORDER BY n DESC
            """,
            params=params,
        )

    async def _entities() -> list[dict[str, Any]]:
        if input.top_entities_limit <= 0:
            return []
        # Ranked by the pairs that were not retired; an entity is listed only while a
        # live row names it in a pair (`graph_entities`). Lexical junk is no entity.
        return await graph_entities.top_entities(
            ch,
            org=input.org,
            namespace=input.namespace,
            limit=int(input.top_entities_limit),
            keep=lambda entity: not is_lexical_junk_entity(entity),
        )

    async def _activity() -> dict[str, Any] | None:
        return await ch.query_one(
            (
                """
            SELECT
                countIf(operation IN ('memory.set', 'memory.append_batch', 'memory.bulk_set',
                                       'memory.set_from_messages',
                                       'memory.update_by_id',
                                       'memory.touch'))   AS writes,
                countIf(operation = 'memory.search')      AS recalls,
                uniqExact(agent)                          AS agents,
                max(ts)                                   AS last_at
            FROM {masked_events}
            WHERE org = {org:String}
              AND namespace = {ns:String}
              AND ts >= now() - INTERVAL {win:UInt32} SECOND
              -- the dashboard's and the assistant's reads inspect the namespace, not use it;
              -- a change to a memory from the dashboard (a set, a delete, a pin) uses it
              AND (operation IN {memory_changes:Array(String)}
                   OR consumer NOT IN {inspectors:Array(String)})
            """
            ).replace("{masked_events}", MASKED_EVENTS),
            params={
                **params,
                "win": int(input.activity_seconds),
                "inspectors": list(INSPECTOR_CONSUMERS),
                "memory_changes": list(_memory_changes()),
            },
        )

    type_rows, entity_rows, activity_row, served = await asyncio.gather(
        _types(), _entities(), _activity(), served_reads.served_7d(input.org, input.namespace)
    )
    type_counts = [
        _NamespaceTypeCount(memory_type=str(r["memory_type"]), n=int(r["n"])) for r in type_rows
    ]
    total_memories = sum(t.n for t in type_counts)
    top_entities = [
        _NamespaceTopEntity(entity=str(r["entity"]), degree=int(r["degree"])) for r in entity_rows
    ]
    if activity_row is None:
        activity_row = {"writes": 0, "recalls": 0, "agents": 0, "last_at": None}

    return NamespaceSummaryOutput(
        org=input.org,
        namespace=input.namespace,
        total_memories=total_memories,
        type_counts=type_counts,
        top_entities=top_entities,
        recent_writes=int(activity_row["writes"]),
        recent_recalls=int(activity_row["recalls"]),
        distinct_agents=int(activity_row["agents"]),
        last_activity_at=activity_row.get("last_at") or None,
        served_7d=served,
    )
