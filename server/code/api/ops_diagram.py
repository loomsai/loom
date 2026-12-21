"""The `code.diagram` operation."""

from __future__ import annotations

from server.code.api.models_diagram import CodeDiagramInput, CodeDiagramOutput
from server.code.app.diagram.handler import handle_code_diagram
from server.operations.base import Operation, Role
from server.operations.reply_shape import ReplyShape

OPERATIONS: list[Operation] = [
    Operation(
        name="code.diagram",
        maturity="experimental",
        # a change's `diff` is the caller's working tree
        session_content=True,
        input_model=CodeDiagramInput,
        output_model=CodeDiagramOutput,
        handler=handle_code_diagram,
        idempotent=True,
        required_role=Role.VIEWER,
        # the diagram is fitted to the reply budget as it is drawn
        reply_shape=ReplyShape(kind="self"),
    ),
]
