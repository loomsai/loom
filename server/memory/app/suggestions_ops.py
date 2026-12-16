"""Handler for memory.suggestions."""

from __future__ import annotations

from server.memory.api.models_suggestions import MemorySuggestionsInput, MemorySuggestionsOutput
from server.memory.app import link_suggestions
from server.observability.budget_shape import note_budget_shape


async def handle_memory_suggestions(input: MemorySuggestionsInput) -> MemorySuggestionsOutput:
    if input.count_only:
        note_budget_shape("count_only")
    return await link_suggestions.list_page(input.org, input.namespace, input)
