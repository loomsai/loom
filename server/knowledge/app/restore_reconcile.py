"""The knowledge plane's part of `loom reconcile` (`server/cli/restore.py`): after a
ClickHouse restore, every document head ClickHouse lost is owed again, held parked until
the erasures ran, then released for publication. After a Postgres restore, each source a
person changed past the point is asked for a full listing. After a restore of either
store, every document vector index is built again."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from server.core.ch import sequential_reads
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.sources import is_assigned, is_worker_source
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import pg_datasets, pg_documents
from server.knowledge.store import sources as source_store
from server.memory.domain.provenance import cli_actor

log = logging.getLogger(__name__)


async def hold(after: datetime) -> int:
    """Owe again every knowledge head committed after `after`, held parked; returns how
    many."""
    return await pg_documents.hold_for_republish(after)


async def hold_documents_behind(ch: Any, *, page: int = 2000) -> int:
    """Every Postgres document head ClickHouse holds at an older version, or not at all,
    owed again and held, a page at a time; returns how many."""
    held = 0
    after: tuple[str, str, str] | None = None
    while True:
        heads = await pg_documents.head_page(after, page)
        if not heads:
            return held
        keys = [(h["org"], h["namespace"], h["source_uri"]) for h in heads]
        rows = await ch.query_all(
            "SELECT org, namespace, source_uri, max(version) AS v FROM loom.documents "
            "WHERE (org, namespace, source_uri) IN {keys:Array(Tuple(String, String, String))} "
            "GROUP BY org, namespace, source_uri",
            params={"keys": keys},
        )
        published = {(r["org"], r["namespace"], r["source_uri"]): int(r["v"]) for r in rows}
        behind = [
            k for h, k in zip(heads, keys, strict=True) if published.get(k, -1) < int(h["version"])
        ]
        held += await pg_documents.hold_heads(behind)
        after = keys[-1]


async def count_document_indexes() -> int:
    """How many document vector indexes `reset_document_indexes` asks to be built again: the
    namespaces whose method is `hnsw`."""
    states = await index_state.build_states(DOCUMENT_INDEX)
    return sum(state.method == vi.HNSW for state in states)


async def reset_document_indexes() -> None:
    """Ask every document vector index to be built again, once the erasures ran again. Under
    the Postgres authority the index's state is in Postgres and its partitions in
    ClickHouse, so a restore of either leaves `ready` rows that vouch for partitions they no
    longer describe. The reset is written over an erasure's pending drop too
    (`pg_state.WRITE_RESTORE_RESET` says why); an open erasure's resumed drop still finds
    the user's namespaces by the user's rows in `loom.chunk_vectors`."""
    await index_state.request_restore_reset(DOCUMENT_INDEX, actor=cli_actor("reconcile"))


async def held_sources() -> list[dict[str, Any]]:
    """The held live heads (org, namespace, source_uri, and `uploaded` with the
    `original_filename` for a file knowledge.ingest stored): their documents are published
    again, but their chunks lived in ClickHouse alone, so those written after the point
    are gone until the source is re-chunked (`loom rechunk`), or an uploaded file, which
    the command skips, is ingested again."""
    return await pg_documents.held_sources()


async def dataset_sources_lost(after: datetime) -> list[dict[str, Any]]:
    """The sources (org, namespace, source_uri) whose Postgres catalog rows were written
    after `after`: a dataset's rows live in ClickHouse alone, so after a ClickHouse
    restore to before then some may be missing until the source's file is uploaded and
    ingested again."""
    return await pg_datasets.sources_written_since(int(after.timestamp() * 1e9))


async def publish_held(*, batch: int = 200, passes: int = 1000) -> int:
    """Release what the holds held and publish every knowledge delivery due, as the
    delivery worker would; returns the documents published (see the memory plane's)."""
    from server.knowledge.app.pg_delivery import publish_due

    await pg_documents.release_held()
    published = 0
    for _ in range(passes):
        claimed, sent, _failed = await publish_due(batch)
        published += sent
        if not claimed:
            return published
    log.warning("loom reconcile: knowledge deliveries still due after %d passes", passes)
    return published


async def request_full_listings(after: datetime, *, apply: bool, ch: Any) -> int:
    """After a Postgres restore, a full sync request for each active native or assigned
    source a ClickHouse row written at or after `after` names
    (`source_store.sources_changed_since`): what the row recorded survives in ClickHouse,
    while the full request recorded with it went with the restore. A request that
    already waits is kept. With `apply` False only counts them. The sources found, or
    with `apply` those asked: a source removed or added again since is not."""
    found = [
        src
        for src in await source_store.sources_changed_since(after, ch=ch)
        if not is_worker_source(src) or is_assigned(src)
    ]
    if not apply:
        return len(found)
    asked = 0
    for src in found:
        async with source_ops.sources_lease(src.org, src.namespace, ch=ch):
            with sequential_reads():
                fresh = await source_store.get_source(src.org, src.namespace, src.name, ch=ch)
            if fresh is not None and fresh.source_id == src.source_id:
                await source_ops.request_full_turn(fresh)
                asked += 1
    return asked
