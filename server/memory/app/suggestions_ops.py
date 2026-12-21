"""Handlers for memory.suggestions and memory.suggestion_decide."""

from __future__ import annotations

from contextlib import nullcontext

from server.core.ch import sequential_reads
from server.memory.api.models_suggestions import (
    MemorySuggestionDecideInput,
    MemorySuggestionDecideOutput,
    MemorySuggestionsInput,
    MemorySuggestionsOutput,
)
from server.memory.app import link_suggestions


async def handle_memory_suggestions(input: MemorySuggestionsInput) -> MemorySuggestionsOutput:
    # A read asked right after a decision (`fresh`) reads sequentially, so whichever
    # replica answers holds the decision.
    with sequential_reads() if input.fresh else nullcontext():
        return await link_suggestions.list_page(input.org, input.namespace, input)


async def handle_memory_suggestion_decide(
    input: MemorySuggestionDecideInput,
) -> MemorySuggestionDecideOutput:
    return MemorySuggestionDecideOutput(
        results=await link_suggestions.decide(input.org, input.namespace, input)
    )
