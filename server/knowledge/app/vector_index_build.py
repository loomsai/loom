"""The build of each namespace's document vector index: core's build
(`server/core/vectors/index/build.py`) over the chunk statements of
`server/knowledge/store/vector_index.py`, with the erasure steps, the embedder and the
worker's pass context as its hooks."""

from __future__ import annotations

from server.core.vectors.index import build
from server.embedding import get_embedder
from server.erasure.app import saga_steps
from server.knowledge.domain import vector_index as docs
from server.knowledge.store import vector_index as repo
from server.memory.domain.vector_index import INDEX_SPECS
from server.workers import pass_context

WORKER = docs.DOCUMENT_INDEX.worker


def _model() -> str:
    return get_embedder().model_name


HOOKS = build.BuildHooks(
    drop=saga_steps.drop_chunk_vectors_of_build,
    delete_build_row=saga_steps.delete_chunk_vector_build_row,
    model=_model,
    check_stop=pass_context.check_stop,
    note_failure=pass_context.note_failure,
    resume_cursor=pass_context.resume_cursor,
    set_cursor=pass_context.set_cursor,
)
DOCUMENTS = build.Plane(
    docs.DOCUMENT_INDEX,
    repo,
    HOOKS,
    batch_rows=docs.FILL_BATCH_ROWS,
    spare_keys=docs.CANDIDATE_SPARE_KEYS,
    parse_key=docs.parse_key,
    worn=docs.worn,
    indexes=INDEX_SPECS,
)


async def run_once() -> dict[str, int]:
    """One pass of the document index build over every namespace that holds a state
    row (`build.run_once`)."""
    return await build.run_once(DOCUMENTS)
