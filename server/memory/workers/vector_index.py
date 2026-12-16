"""Select the namespaces whose memory vectors get an HNSW index, then build, verify and
drop each namespace's index. A pass with the index turned off and no namespace left to
drop is one read of the state table."""

from server.core.ch import set_query_tag
from server.core.vectors.index.build import MAX_PASS_SECONDS as MAX_PASS_SECONDS
from server.memory.app.vector_index_build import WORKER, run_once
from server.workers import pass_context
from server.workers.status import record_pass


async def run_pass() -> dict[str, int]:
    set_query_tag(f"worker.{WORKER}")
    with record_pass(WORKER, trace_pass=False) as rec:
        outcome = await run_once()
        rec.outcome = dict(outcome)
    if not outcome:
        pass_context.mark_idle()
    return outcome
