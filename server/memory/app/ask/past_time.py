"""memory.ask at a past record time or about a world time.

The ask answers from what a search at that time returns
(`server.memory.app.search.past_time.search_at`) and from nothing else: no knowledge
passage, whole-document or corpus route, record, precedent, cascade, reinforcement or
response cache takes part, and none is written. With no hit, or no hit served with its
text, it abstains without a model call. The model is given the hits served with their
text and the instant asked as its now.
"""

from __future__ import annotations

import logging
from typing import Any

from server.core.naming import named
from server.core.past_time import Instants, bound_time
from server.memory.api.models_ask import MemoryAskInput, MemoryAskOutput
from server.memory.app.read_receipts import cited_versions
from server.memory.app.search.past_time import search_at
from server.observability import degradations

log = logging.getLogger(__name__)


async def ask_at(input: MemoryAskInput, instants: Instants) -> MemoryAskOutput:
    """memory.ask at `instants`: the search's hits, its coverage, and an answer the
    strong model writes from those hits alone. A capped budget or a failed model
    answers `retrieval_only` with the hits; no hit answers `abstained`."""
    from server.memory.app.ask.handler import _ask_clients, _ask_search_input
    from server.memory.app.ask.synthesis import _synthesize
    from server.memory.domain.query_scaffold import split_answer_scaffold
    from server.settings import settings

    retrieval_query, scaffold = split_answer_scaffold(input.query)
    if not scaffold:
        retrieval_query = input.query
    search_input = _ask_search_input(
        input,
        retrieval_query,
        uid=named(input.user_id),
        rid=named(input.run_id),
        sid=named(input.session_id),
    ).model_copy(update={"stated_dates_only": input.stated_dates_only})
    found = await search_at(search_input, instants)
    keys = [h.memory_key for h in found.results]
    served: dict[str, Any] = {
        "results": found.results,
        "memory_keys": keys,
        "memory_key_versions": cited_versions(keys, found.results, input.namespace),
        "coverage": found.coverage,
    }
    if not found.results:
        return MemoryAskOutput(
            source="abstained", abstain=True, abstain_reason=found.abstain_reason, **served
        )
    if not input.allow_synthesis:
        return MemoryAskOutput(source="retrieval_only", **served)
    memories = [h for h in found.results if h.withheld is None]
    if not memories:
        # Every hit's text is withheld: the model has nothing to answer from.
        return MemoryAskOutput(
            source="abstained",
            abstain=True,
            abstain_reason="no hit at the time asked is served with its text",
            **served,
        )
    # The response cache holds answers written from today's memory: it is neither read
    # nor written.
    llm, _, _, _, capped, _ = await _ask_clients(
        input.model_copy(update={"llm_cache": False}), settings
    )
    if capped or llm is None:
        reason = "budget_capped" if capped else ""
        return MemoryAskOutput(source="retrieval_only", abstain_reason=reason, **served)
    now = instants.world or bound_time(instants.record_ns)
    try:
        answer = await _synthesize(llm, input.query, memories, input.max_answer_chars, as_of=now)
    except Exception as e:  # noqa: BLE001 — a failed model answers with the hits alone
        log.warning("past-time ask: synthesis failed, retrieval only: %s", type(e).__name__)
        degradations.partial("llm", "retrieval_only", e)
        return MemoryAskOutput(source="retrieval_only", **served)
    return MemoryAskOutput(
        answer=answer, source="synthesized", synth_model=str(llm.model or ""), **served
    )
