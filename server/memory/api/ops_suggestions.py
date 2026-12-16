"""Operations over the wire models in `server.memory.api.models_suggestions`."""

from __future__ import annotations

from server.memory.api.models_suggestions import MemorySuggestionsInput, MemorySuggestionsOutput
from server.memory.app.suggestions_ops import handle_memory_suggestions
from server.operations.base import Operation, Role

memory_suggestions = Operation(
    name="memory.suggestions",
    maturity="experimental",
    input_model=MemorySuggestionsInput,
    output_model=MemorySuggestionsOutput,
    handler=handle_memory_suggestions,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

OPERATIONS: list[Operation] = [memory_suggestions]
