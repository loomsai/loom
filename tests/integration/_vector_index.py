"""A namespace's document vector index for an integration test: its method row, written
straight into `loom.chunk_vector_state` for a test that needs an index on a namespace
below the size `knowledge.vector_search_set` offers one from, and the build's turns for
that one namespace, run in the test's process against the test's ClickHouse. Each is
called inside `tests.integration._in_process`, which connects the client. `audit_due`
makes the ready index's hourly audit due at its next turn.
"""

from __future__ import annotations

import json

from server.core import instances
from server.core.ch import get_client
from server.core.vectors.index import build as engine
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.app import vector_index_build as build
from server.knowledge.domain.vector_index import DOCUMENT_INDEX

_SET_METHOD = (
    "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value, actor, written_at) "
    "SELECT {org:String}, {ns:String}, 'method', {value:String}, 'test', "
    "greatest(now64(3), newest + toIntervalMillisecond(1)) FROM ("
    "SELECT max(written_at) AS newest FROM loom.chunk_vector_state FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND slot = 'method')"
)


async def set_method(org: str, namespace: str, value: str = vi.HNSW) -> None:
    """Write the namespace's `method` row."""
    await get_client().execute(_SET_METHOD, {"org": org, "ns": namespace, "value": value})


async def build_until_ready(org: str, namespace: str, *, model: str) -> vi.IndexState:
    """The build's turns for the namespace until its index is `ready`: one that begins
    and one that builds an index of this size, and a few more for a merge or a second
    catch-up walk. The test is the namespace's only writer and no search holds an
    older state, so neither the drop nor the catch-up waits."""
    ch = get_client()
    whole_after_ms, engine.whole_after_ms = engine.whole_after_ms, lambda: 0
    unread_after_ms, engine.unread_after_ms = engine.unread_after_ms, lambda: 0
    try:
        outcomes: list[str] = []
        while vi.READY not in outcomes[-1:] and len(outcomes) < 8:
            below_age_ms, below_live = await instances.read_below(ch, DOCUMENT_INDEX.migration)
            env = engine.Pass(
                plane=build.DOCUMENTS,
                model=model,
                width=await index_state.declared_width(DOCUMENT_INDEX),
                below_age_ms=below_age_ms,
                below_live=below_live,
            )
            state = await index_state.build_state(DOCUMENT_INDEX, org, namespace)
            outcomes.append(await engine.advance(state, env))
        assert outcomes[-1] == vi.READY, outcomes
        return await index_state.build_state(DOCUMENT_INDEX, org, namespace)
    finally:
        engine.whole_after_ms = whole_after_ms
        engine.unread_after_ms = unread_after_ms


async def audit_due(org: str, namespace: str) -> None:
    """Write the namespace's ready row again as it reads two hours on: its audit is due,
    and no fill statement of the build can still commit."""
    state = await index_state.build_state(DOCUMENT_INDEX, org, namespace)
    assert state.build == vi.READY
    row = await get_client().query_one("SELECT toString(now64(3, 'UTC') - toIntervalHour(2)) AS t")
    assert row is not None
    old = row["t"]
    await index_state.write_build(
        DOCUMENT_INDEX,
        org,
        namespace,
        vi.READY,
        detail=json.dumps({**state.detail, vi.AUDITED_AT: old, vi.FILL_STARTED_AT: old}),
        actor="test",
    )
