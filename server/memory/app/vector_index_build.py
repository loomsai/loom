"""The build of each namespace's memory vector index: the selection of the namespaces
that get one, then core's build (`server/core/vectors/index/build.py`) over the
statements of `server/memory/store/vector_index.py`, with the erasure steps, the
embedder and the worker's pass context as its hooks.

The selection is the one writer of the `method` slot. Hourly it counts every
namespace's `loom.memory_embeddings` rows, the rows a namespace-wide exact scan reads,
and gives the largest of each org by rows with no tombstone, at or above
`memory_vector_index_min_rows` of them, an index, up to
`memory_vector_index_max_namespaces_per_org` (`vector_index.select`). It writes a
`size` row with the counts for every namespace it indexes, which a search compares
with the floor. It writes nothing while a process below the index's migration is live
or the fleet cannot be read: such a process writes search documents with no index row
and erases without the drop. Nor does it write for an org that is not active on its
cell (`org_registry.work_refused`), or for any org while the cell gate is shut. Nothing
is selected while the cap is 0: the build then drops every partition. A selection that
fails is noted on the pass and tried again an hour later; the build runs either way.
"""

from __future__ import annotations

import json
import logging
import time

from server.core import instances, org_registry
from server.core.ch import get_client, own_write_reads
from server.core.error_summary import error_summary
from server.core.vectors.index import build
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.memory.domain import vector_index as memory_index
from server.memory.domain.vector_index import INDEX_SPECS, MEMORY_INDEX
from server.memory.store import vector_index as repo
from server.settings import settings
from server.workers import pass_context

WORKER = MEMORY_INDEX.worker
log = logging.getLogger(__name__)


def _model() -> str:
    return get_embedder().model_name


HOOKS = build.BuildHooks(
    drop=saga_steps.drop_memory_vectors_of_build,
    delete_build_row=saga_steps.delete_memory_vector_build_row,
    model=_model,
    check_stop=pass_context.check_stop,
    note_failure=pass_context.note_failure,
    resume_cursor=pass_context.resume_cursor,
    set_cursor=pass_context.set_cursor,
)
MEMORY = build.Plane(
    MEMORY_INDEX,
    repo,
    HOOKS,
    batch_rows=memory_index.FILL_BATCH_ROWS,
    spare_keys=memory_index.CANDIDATE_SPARE_KEYS,
    parse_key=memory_index.parse_key,
    worn=memory_index.worn,
    indexes=INDEX_SPECS,
)

# When this process last ran the selection, by its monotonic clock. The worker runs in
# one process at a time; another that takes it over selects at its first pass, which is
# safe at any time.
_selected_at: float | None = None


def _selection_due() -> bool:
    return _selected_at is None or time.monotonic() - _selected_at >= vi.AUDIT_SECONDS


async def select() -> dict[str, int]:
    """One selection pass: what it set to `hnsw` and to `brute_force`, and the `size`
    rows it wrote; nothing while a process below the migration is live."""
    _below_age_ms, below_live = await instances.read_below(get_client(), MEMORY_INDEX.migration)
    if below_live:
        return {"held": 1}
    refused = await org_registry.work_refused()
    if refused is None:
        return {}
    min_rows = settings.memory_vector_index_min_rows
    all_sizes = await repo.sizes(min_rows=min_rows)
    with own_write_reads():
        states = await index_state.build_states(MEMORY_INDEX)
    # Admit each org once, after both reads, so its sizes and its states agree.
    orgs = {s.org for s in all_sizes} | {s.org for s in states}
    admitted = {org for org in orgs if org_registry.takes_work(org, refused)}
    sizes = [s for s in all_sizes if s.org in admitted]
    indexed = {(s.org, s.namespace) for s in states if s.method == vi.HNSW and s.org in admitted}
    chosen = memory_index.select(sizes, indexed=indexed, cap=MEMORY_INDEX.cap(), min_rows=min_rows)
    actor = MEMORY_INDEX.actor
    outcome = {"hnsw": 0, "brute_force": 0, "size": 0}
    for org, namespace in sorted(chosen - indexed):
        await index_state.request_reset(MEMORY_INDEX, org, [namespace], vi.RESET_SET, actor=actor)
        await index_state.write_method(MEMORY_INDEX, org, namespace, vi.HNSW, actor=actor)
        outcome["hnsw"] += 1
    for org, namespace in sorted(indexed - chosen):
        await index_state.write_method(MEMORY_INDEX, org, namespace, vi.BRUTE_FORCE, actor=actor)
        outcome["brute_force"] += 1
    for size in sizes:
        if (size.org, size.namespace) in chosen:
            detail = json.dumps({"rows": size.rows, "shared_rows": size.shared_rows})
            await index_state.write_size(
                MEMORY_INDEX, size.org, size.namespace, detail=detail, actor=actor
            )
            outcome["size"] += 1
    for org in {org for org, _ in (chosen ^ indexed)}:
        index_state.forget(MEMORY_INDEX, org)
    return outcome


async def run_once() -> dict[str, int]:
    """One pass: the selection when an hour has passed since this process last tried
    it and the index is turned on, then the build over every namespace that holds a
    state row (`build.run_once`)."""
    global _selected_at
    outcome: dict[str, int] = {}
    if not index_state.disabled(MEMORY_INDEX) and _selection_due():
        # Paced on the attempt: a count that times out must not take every pass's time.
        _selected_at = time.monotonic()
        try:
            outcome = {f"selected_{k}": v for k, v in (await select()).items() if v}
        except Exception as e:  # noqa: BLE001 — the build of the indexes chosen before must still run
            pass_context.note_failure(e, "memory vector index selection")
            log.warning("memory vector index selection failed: %s", error_summary(e))
            outcome = {"selection_errors": 1}
    return {**outcome, **await build.run_once(MEMORY)}
