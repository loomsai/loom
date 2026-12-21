"""Operations over the wire models in `server.memory.api.models_context_offload`."""

from __future__ import annotations

from server.memory.api.models_context_offload import (
    ContextFetchInput,
    ContextFetchOutput,
    ContextOffloadInput,
    ContextOffloadOutput,
)
from server.memory.app.context_offload import (
    fetch_resume,
    handle_context_fetch,
    handle_context_offload,
)
from server.operations.base import Operation, Role
from server.operations.reply_shape import ReplyShape

context_offload = Operation(
    name="context.offload",
    maturity="experimental",
    input_model=ContextOffloadInput,
    output_model=ContextOffloadOutput,
    handler=handle_context_offload,
    idempotent=True,
    required_role=Role.WRITER,
    audit=False,
)

context_fetch = Operation(
    name="context.fetch",
    maturity="experimental",
    input_model=ContextFetchInput,
    output_model=ContextFetchOutput,
    handler=handle_context_fetch,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    reply_shape=ReplyShape(
        kind="ranges",
        paths=("content",),
        narrow=("limit", "pattern"),
        resume=fetch_resume,
        resume_field=("next_offset", "offset"),
    ),
)

OPERATIONS = [context_offload, context_fetch]
