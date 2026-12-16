"""Operations over the wire models in `server.memory.api.models_brief`."""

from __future__ import annotations

from server.memory.api.models_brief import MemoryBriefInput, MemoryBriefOutput
from server.memory.app.brief import (
    handle_memory_brief,
)
from server.memory.app.read_receipts import brief_items, records_receipts
from server.operations.base import Operation, Role

memory_brief = Operation(
    name="memory.brief",
    input_model=MemoryBriefInput,
    output_model=MemoryBriefOutput,
    handler=records_receipts(brief_items)(handle_memory_brief),
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)


OPERATIONS = [memory_brief]
