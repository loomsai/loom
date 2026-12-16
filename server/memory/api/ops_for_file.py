"""Operations over the wire models in `server.memory.api.models_for_file`."""

from __future__ import annotations

from server.memory.api.models_for_file import MemoryForFileInput, MemoryForFileOutput
from server.memory.app.for_file import handle_memory_for_file
from server.memory.app.read_receipts import memory_rows, records_receipts
from server.memory.app.served_reads import printed_rows, records_served
from server.operations.base import Operation, Role

memory_for_file = Operation(
    name="memory.for_file",
    session_content=True,
    input_model=MemoryForFileInput,
    output_model=MemoryForFileOutput,
    handler=records_served(printed_rows)(
        records_receipts(memory_rows(printed_rows))(handle_memory_for_file)
    ),
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)
