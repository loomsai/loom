"""Every statement that makes a chunk live writes its index row first.

A namespace whose document vector search method is `hnsw` has a row in
`loom.chunk_vectors` for each live chunk of the serving model. A live chunk with no
index row is a chunk no index search finds, so the order is fixed here, for the three
ways a chunk becomes live: a batch insert, a copy (a move's, a re-flag's or a tag
rewrite's) and a restore. The index row goes in first and its failure is the write's
failure, before `loom.chunks` holds anything. A chunk statement that fails after it
leaves an index row with no live chunk, which no read returns.

An index row has the width the table's index is declared for. Where the serving model
has another width, as on a plain deployment whose model was chosen at another width
than the configured one until its next embedding rebuild, a write takes no index row:
a part that holds a vector of another width cannot be merged into a part with a graph.

A namespace with no method row costs one cached lookup and the chunk statement alone.
A tag rewrite copies many documents' chunks in one statement (`copy_revisions`), and
their index rows in one more. Retiring and deleting chunks write nothing to the index
table.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from server.core.error_summary import error_summary
from server.core.errors import BackendUnavailableError
from server.core.logging_config import log_value
from server.core.vectors.index import domain as index_domain
from server.core.vectors.index import state as index_state
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.knowledge.domain import vector_index
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import restore as restore_repo
from server.knowledge.store import vector_index as vector_index_repo
from server.memory.app.provenance import writer_actor

if TYPE_CHECKING:
    from server.knowledge.store.chunks import ChunkInsertRow

log = logging.getLogger(__name__)


@asynccontextmanager
async def _index_write(namespace: str) -> AsyncIterator[None]:
    """A failed index statement answers a retryable 503 that names the remedy."""
    try:
        yield
    except Exception as e:
        log.warning(
            "knowledge write: the vector index of %s was not written: %s",
            log_value(namespace),
            error_summary(e),
        )
        raise BackendUnavailableError(
            vector_index.INDEX_NOT_WRITTEN, operation="knowledge.vector_index"
        ) from e


async def insert_chunks(rows: list[ChunkInsertRow]) -> int:
    """Insert a chunk batch: first the index rows of its namespaces whose method is
    `hnsw` (the rows of the serving document model, at the width the index is declared
    for), then the chunks."""
    if not rows:
        return 0
    index_rows: list[dict[str, Any]] = []
    # The org and namespace of the batch's own rows, never a caller's value.
    for org in sorted({r["org"] for r in rows}):
        namespaces = await index_state.indexed_namespaces(DOCUMENT_INDEX, org)
        if not namespaces:
            continue
        index_rows += vector_index.index_rows(
            # A hidden chunk takes no index row (`vector_index._INDEXABLE`).
            (cast("dict[str, Any]", r) for r in rows if r["org"] == org and not r.get("hidden")),
            namespaces=namespaces,
            model=get_embedder().model_name,
            width=await index_state.index_width(DOCUMENT_INDEX, org),
        )
    if index_rows:
        async with _index_write(index_rows[0]["namespace"]):
            await vector_index_repo.insert_index_rows(index_rows)
    return await chunks_repo.insert_chunks(rows)


async def copy_revision(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    revision: int,
    upto_version: int,
    to_namespace: str,
    to_version: int,
    to_revision: int,
    flags: chunks_repo.ChunkFlags | None = None,
) -> bool:
    """A move's copy of a document's chunks into `to_namespace`, or a revision's chunks
    re-flagged with `flags` (`chunks.copy_revision`), its index rows first when that
    namespace's method is `hnsw`. Whether every chunk landed."""
    width = await _width_of_index(org, to_namespace)
    if width:
        shown = (
            None
            if flags is None
            else [i for i, h in zip(flags.idx, flags.hidden, strict=True) if not h]
        )
        async with _index_write(to_namespace):
            await vector_index_repo.copy_revision_rows(
                org,
                namespace,
                source_uri,
                revision=revision,
                upto_version=upto_version,
                to_namespace=to_namespace,
                to_version=to_version,
                model=get_embedder().model_name,
                dim=width,
                shown=shown,
            )
    from server.identity.app import retention_stamp

    stamp = (await retention_stamp.stamps({(org, to_namespace)}))[(org, to_namespace)]
    return await chunks_repo.copy_revision(
        org,
        namespace,
        source_uri,
        revision=revision,
        upto_version=upto_version,
        to_namespace=to_namespace,
        to_version=to_version,
        to_revision=to_revision,
        stamp=(stamp.retention_days, stamp.org_retention_days, stamp.warm_days),
        flags=flags,
    )


async def copy_revisions(
    org: str, namespace: str, moves: Sequence[chunks_repo.RevisionMove]
) -> bool:
    """A tag rewrite's copy of many documents' chunks to their new versions with their new
    tags (`chunks.copy_revisions`), their index rows first when the namespace's method is
    `hnsw`. Whether every chunk landed."""
    if not moves:
        return True
    width = await _width_of_index(org, namespace)
    if width:
        async with _index_write(namespace):
            await vector_index_repo.copy_revisions_rows(
                org, namespace, moves, model=get_embedder().model_name, dim=width
            )
    from server.identity.app import retention_stamp

    stamp = (await retention_stamp.stamps({(org, namespace)}))[(org, namespace)]
    return await chunks_repo.copy_revisions(
        org,
        namespace,
        moves,
        stamp=(stamp.retention_days, stamp.org_retention_days, stamp.warm_days),
    )


async def unretire(
    org: str, namespace: str, source_uri: str, versions: Sequence[int], at: datetime
) -> None:
    """A restore's un-retirement of a document's ingestions (`restore.unretire`), their
    index rows filled first when the namespace's method is `hnsw`."""
    width = await _width_of_index(org, namespace)
    if width:
        async with _index_write(namespace):
            await vector_index_repo.fill_versions(
                org, namespace, source_uri, versions, model=get_embedder().model_name, dim=width
            )
    await restore_repo.unretire(org, namespace, source_uri, versions, at)


async def _width_of_index(org: str, namespace: str) -> int:
    """The vector width the namespace's index rows have; 0 when the namespace takes
    none: its method is not `hnsw`, or the table holds no index."""
    if namespace not in await index_state.indexed_namespaces(DOCUMENT_INDEX, org):
        return 0
    return await index_state.index_width(DOCUMENT_INDEX, org)


async def _state_without_index(org: str, namespace: str) -> list[dict[str, Any]] | None:
    """The org's state rows, read now, when they show no `hnsw` method for the
    namespace. None when they show one or cannot be read: only a state that was read
    says a namespace has no index."""
    rows = await index_state.state_rows(DOCUMENT_INDEX, org, fresh=True)
    if rows is None or namespace in index_domain.indexed_namespaces(rows):
        return None
    return rows


async def reset_after_erasure(org: str, namespace: str) -> None:
    """Remove the vector a write that raced an erasure put in the index table, which
    the erasure's own step may have run too early to remove. The state is read now,
    not from the cache the write used. A namespace whose method is `hnsw` is asked to
    build its index again, and so is one whose state cannot be read. A namespace with
    no index (the erasure deleted its state, or its method was turned off and the
    build has dropped the index) loses its partitions of the index table: no search
    reads them, and no build would empty them. The state is read once more after that
    drop: a method turned on while it ran makes what it removed the rows of an index,
    which is then asked to be built again. A namespace whose method was turned off and
    whose index the build has still to drop keeps its rows for that drop: a search
    that read the method as `hnsw` may still read the index, and the build drops it
    once none does. It is asked to be built again all the same: a method turned on
    again before that drop would leave the build a `ready` row to vouch for, and the
    reset makes it begin from an empty partition. Never raises: the write it follows
    has its own answer, and the erasure's step resets the index too."""
    try:
        rows = await _state_without_index(org, namespace)
        if rows is not None and not index_domain.drop_to_come(rows, namespace):
            await saga_steps.drop_chunk_vectors_without_index(org, namespace)
            if await _state_without_index(org, namespace) is not None:
                return
        await index_state.request_reset(
            DOCUMENT_INDEX,
            org,
            [namespace],
            index_domain.RESET_ERASURE,
            actor=writer_actor("process:knowledge-write"),
        )
    except Exception as e:  # noqa: BLE001 — the write's own answer stands, not this
        log.error(
            "knowledge write: the index rows of an erased write stay in %s: %s",
            log_value(namespace),
            error_summary(e),
        )
