"""knowledge.vector_search_set and knowledge.vector_search_status: a namespace's
document vector search method, `brute_force` or `hnsw`, and the status of its index.

The choice is the namespace's `method` row of `loom.chunk_vector_state`, and this
module is that slot's only writer. A row that says `hnsw` is written after a `reset` of
the namespace, never before it and never without one: the index build then finds no
`ready` row that names the newest reset, and builds the index from an empty partition.
`brute_force` writes the `method` row alone; searches stop reading the index within
the state cache period, and the index build drops the partitions.

`hnsw` is refused, with one sentence and no row written, while the deployment cannot
serve an index of the namespace (`server/knowledge/domain/vector_search_option.py`),
among them while the index's loaded bytes would pass the vector index memory budget or
the org's share of it (`budget.refusal`, which reads three sums of the ready graphs'
figures). A build that would wait for a build slot is no refusal, so neither op reads
the builds in flight: the set succeeds and the build starts on its own. A fact that
cannot be read refuses it. `brute_force` is never refused.

The status says whether a search of the namespace that sets only its query reads the
index now by asking the read path's own plan (`vector_index_read.default_search_skip`).
It reports the graphs' loaded bytes the namespace's `build` row records as its own,
else the block model of the namespace's parts: a row the release before this one wrote
as failed for the index cache sums every org's graphs. It also reports the default
method of every vector class (`class_defaults`), which no namespace's rows enter.

A set compares the request with the method the row stores, whatever it says: a
`brute_force` set over a row that holds another value (a method a newer build wrote)
writes `brute_force`.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable
from datetime import UTC, datetime
from typing import Any

from server.auth.machines import fleet_at
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import as_aware_utc
from server.core.error_summary import error_summary
from server.core.errors import PreconditionFailedError
from server.core.naming import is_reserved_name
from server.core.schema import preflight, vector_index_ddl
from server.core.vectors.index import budget, classes, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.embedding import get_embedder
from server.identity.app.registration import namespace_retention_days
from server.knowledge.api.models_vector_search import (
    VectorClassDefault,
    VectorSearchEstimate,
    VectorSearchReference,
    VectorSearchSetInput,
    VectorSearchSetOutput,
    VectorSearchStatusInput,
    VectorSearchStatusOutput,
)
from server.knowledge.app import vector_index_read
from server.knowledge.domain import vector_method_reference as reference
from server.knowledge.domain import vector_search_option as rules
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_index as repo
from server.memory.app.provenance import writer_actor
from server.memory.domain.vector_index import INDEX_SPECS
from server.settings import settings

log = logging.getLogger(__name__)


async def _read[T](what: str, reading: Awaitable[T]) -> T | None:
    """A fact the eligibility decision reads; None when it cannot be read, which
    refuses `hnsw`."""
    try:
        return await reading
    except Exception as e:  # noqa: BLE001 — an unreadable fact refuses the index, never fails the status
        log.warning("vector search option: %s unreadable: %s", what, error_summary(e))
        return None


async def _facts(
    org: str, namespace: str, *, chunks_live: int, dims: int, memory_bytes: int
) -> rules.Facts:
    """What decides whether `hnsw` may be set for the namespace now."""
    retention = settings.retention_chunks_days > 0 or (
        await namespace_retention_days(org, namespace) > 0
    )
    version = await _read("ClickHouse version", preflight.oldest_replica_version(get_client()))
    off = budget.switched_off()
    refused = None
    if not off:
        build = budget.BuildRequest(org, namespace, "documents", rows=chunks_live, dim=dims)
        refused = await _read("vector index budget", budget.refusal(build, specs=INDEX_SPECS))
    return rules.Facts(
        namespace_is_reserved=is_reserved_name(namespace),
        switched_off=off,
        min_chunks=settings.knowledge_vector_index_min_chunks,
        fleet_ready=await fleet_at(get_client(), DOCUMENT_INDEX.migration),
        clickhouse_version=version,
        clickhouse_refusal="" if version is None else preflight.floor_refusal(version),
        chunks_live=chunks_live,
        retention=retention,
        memory_bytes=memory_bytes,
        budget_refusal=refused,
    )


def _built_at(index: vi.IndexState) -> datetime | None:
    """When the build was first ready, as ClickHouse stamped it into the row."""
    try:
        return datetime.fromisoformat(str(index.detail[vi.READY_AT])).replace(tzinfo=UTC)
    except (KeyError, ValueError):
        return None


def _loaded(index: vi.IndexState, part_rows: list[int], dims: int) -> tuple[int, str]:
    """The namespace's graphs' loaded bytes and how they were counted: the figure its
    build row records as its own, else the block model of its parts at the index's
    declared width `dims`. A row the release before this one wrote records none of its
    own (`IndexState.loaded_bytes`), so its figure, which can sum every org's graphs,
    is never reported."""
    recorded = index.loaded_bytes()
    if recorded is None:
        return budget.graph_model_bytes(part_rows, dims), budget.BLOCK_CAPACITY
    observed = index.detail.get(vi.LOADED_BY) == budget.OBSERVED
    return recorded, budget.OBSERVED if observed else budget.BLOCK_CAPACITY


async def _index(
    org: str,
    namespace: str,
    index: vi.IndexState,
    *,
    model: str,
    width: int,
    dims: int,
    fleet_ready: bool,
) -> dict[str, Any]:
    """The status fields of a namespace whose method is `hnsw`: what the build holds,
    and whether a search reads it. `width` is the serving embedder's, the width of a
    search's query vector: an index declared for another width is read by no search.
    `dims` is the width the index table declares, its graphs' width."""
    disabled = budget.switched_off()
    parts = await repo.parts(org, namespace, model=str(index.detail.get("model") or model))
    skip, below_age_ms = "", None
    if not disabled:
        skip = await vector_index_read.default_search_skip(
            org, namespace, model=model, width=width, ch=get_client()
        )
        verified = await index_state.verified_states(DOCUMENT_INDEX, org)
        below_age_ms = None if verified is None else verified.below_age_ms
    reason = rules.not_serving(
        index, skip, disabled=disabled, fleet_ready=fleet_ready, below_age_ms=below_age_ms
    )
    ready = rules.state(index, model=model, width=width, disabled=disabled) == vi.READY
    recall = index.detail.get("checked_recall")
    memory_bytes, counted_by = _loaded(index, parts["part_rows"], dims)
    # A row the release before this one wrote as failed for the index cache names none.
    limit = str(index.detail.get(vi.LIMIT) or "") if reason in (vi.QUEUED, vi.HELD) else ""
    return {
        "serving": not reason,
        "reason": reason,
        "detail": rules.detail(reason, limit),
        "chunks_indexed": parts["n"],
        "dead_share": int(index.detail.get("dead") or 0) / parts["n"] if parts["n"] else 0.0,
        "parts": parts["parts"],
        "checked_recall": float(recall) if isinstance(recall, int | float) else None,
        "built_at": _built_at(index),
        "verified_at": (
            as_aware_utc(index.build_written_at) if ready and index.build_written_at else None
        ),
        "index_bytes": parts["disk_bytes"],
        "memory_bytes": memory_bytes,
        "memory_counted_by": counted_by,
        "budget_limit": limit,
    }


def _class_defaults() -> list[VectorClassDefault]:
    """Every vector class's default method. A `codes_first` default names the class's
    tables it reads exactly: their vector column carries no Quantized codec."""
    out = []
    for cls in classes.VECTOR_CLASSES:
        method = methods.class_default(cls)
        exact = {t for t, col in classes.columns_of(cls) if methods.scan_method(t, col) == "exact"}
        listed = sorted(exact) if method == "codes_first" else []
        out.append(VectorClassDefault(vector_class=cls, method=method, exact_tables=listed))
    return out


async def _status(org: str, namespace: str, index: vi.IndexState) -> dict[str, Any]:
    """The status object of a namespace whose state rows are `index`."""
    embedder = get_embedder()
    model = embedder.model_name
    dims = await index_state.declared_width(DOCUMENT_INDEX) or settings.embedding_dim
    chunks_live = await repo.live_chunks(org, namespace, model=model)
    cost = reference.estimate(
        chunks=chunks_live,
        dims=dims,
        quantization=vector_index_ddl.quantization(dims),
        connections=vector_index_ddl.MAX_CONNECTIONS,
    )
    facts = await _facts(
        org, namespace, chunks_live=chunks_live, dims=dims, memory_bytes=cost.memory_bytes
    )
    refusal = rules.refusal(facts)
    row = reference.reference(chunks=chunks_live, dims=dims)
    indexed = index.method == vi.HNSW
    status: dict[str, Any] = {
        "method": vi.HNSW if indexed else vi.BRUTE_FORCE,
        "state": rules.state(index, model=model, width=embedder.dim, disabled=facts.switched_off),
        "serving": False,
        "embedding_model": str(index.detail.get("model") or model) if indexed else model,
        "embedding_dim": int(index.detail.get("width") or dims) if indexed else dims,
        "chunks_live": chunks_live,
        "estimate": VectorSearchEstimate(**cost._asdict()),
        "reference": None if row is None else VectorSearchReference(**row._asdict()),
        "eligible": not refusal,
        "refusal": refusal,
        "class_defaults": _class_defaults(),
    }
    if indexed:
        status.update(
            await _index(
                org,
                namespace,
                index,
                model=model,
                width=embedder.dim,
                dims=dims,
                fleet_ready=facts.fleet_ready,
            )
        )
    return status


async def _held(org: str, namespace: str) -> vi.IndexState:
    """The namespace's state rows, read now: a row another replica wrote is in them."""
    with own_write_reads():
        return await index_state.build_state(DOCUMENT_INDEX, org, namespace)


async def handle_vector_search_status(input: VectorSearchStatusInput) -> VectorSearchStatusOutput:
    index = await _held(input.org, input.namespace)
    return VectorSearchStatusOutput(**await _status(input.org, input.namespace, index))


async def handle_vector_search_set(input: VectorSearchSetInput) -> VectorSearchSetOutput:
    """Set the namespace's method. The method it holds changes nothing, except `hnsw`
    on a failed build, which writes a reset. A dry run answers the status alone."""
    org, namespace = input.org, input.namespace
    index = await _held(org, namespace)
    status = await _status(org, namespace, index)
    held = index.method or vi.BRUTE_FORCE
    again = input.method == held == vi.HNSW and status["state"] == vi.FAILED
    if input.dry_run or (input.method == held and not again):
        return VectorSearchSetOutput(**status, changed=False)
    actor = writer_actor() or "-"
    if input.method == vi.HNSW:
        if status["refusal"]:
            raise PreconditionFailedError(status["refusal"], reason="not_eligible")
        # The reset first: no pass may find the method `hnsw` beside a `ready` row.
        await index_state.request_reset(DOCUMENT_INDEX, org, [namespace], vi.RESET_SET, actor=actor)
    if not again:
        await index_state.write_method(DOCUMENT_INDEX, org, namespace, input.method, actor=actor)
    # The answer and this process's next search read the rows.
    index_state.forget(DOCUMENT_INDEX, org)
    index = await _held(org, namespace)
    return VectorSearchSetOutput(**await _status(org, namespace, index), changed=True)
