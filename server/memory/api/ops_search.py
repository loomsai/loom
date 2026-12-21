"""Operations over the wire models in `server.memory.api.models_search`."""

from __future__ import annotations

from server.memory.api.models_search import (
    MemoryAggregateInput,
    MemoryAggregateOutput,
    MemorySearchInput,
    MemorySearchOutput,
    MemorySearchTraceInput,
    MemorySearchTraceOutput,
    SearchTraceLogInput,
    SearchTraceLogOutput,
)
from server.memory.app.query import handle_memory_aggregate
from server.memory.app.read_receipts import records_receipts, search_items
from server.memory.app.search import (
    handle_memory_search_op,
    handle_memory_search_trace,
    handle_memory_search_trace_log,
)
from server.memory.app.served_reads import records_served, search_keys
from server.operations.base import Operation, Role
from server.operations.reply_shape import ReplyShape

# ============================================================
# Operation declarations
# ============================================================

memory_search = Operation(
    name="memory.search",
    session_content=True,
    input_model=MemorySearchInput,
    output_model=MemorySearchOutput,
    handler=records_served(search_keys)(records_receipts(search_items)(handle_memory_search_op)),
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    reply_shape=ReplyShape(
        kind="items",
        paths=("results",),
        narrow=("top_k", "bodies"),
        # `render: "reader"`'s block repeats the hits' excerpts.
        derived=(("results", ("reader_block", "reader_instructions")),),
    ),
)

memory_search_trace = Operation(
    name="memory.search_trace",
    input_model=MemorySearchTraceInput,
    output_model=MemorySearchTraceOutput,
    handler=handle_memory_search_trace,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)


memory_search_trace_log = Operation(
    name="memory.search_trace_log",
    input_model=SearchTraceLogInput,
    output_model=SearchTraceLogOutput,
    handler=handle_memory_search_trace_log,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

memory_aggregate = Operation(
    name="memory.aggregate",
    maturity="experimental",
    input_model=MemoryAggregateInput,
    output_model=MemoryAggregateOutput,
    handler=handle_memory_aggregate,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)
