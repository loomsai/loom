"""The `knowledge.covering` operation declaration; its wire models are in `models_covering`."""

from __future__ import annotations

from server.knowledge.api.models_covering import KnowledgeCoveringInput, KnowledgeCoveringOutput
from server.knowledge.app.covering import handle_knowledge_covering
from server.operations.base import Operation, Role

knowledge_covering = Operation(
    name="knowledge.covering",
    maturity="experimental",
    input_model=KnowledgeCoveringInput,
    output_model=KnowledgeCoveringOutput,
    handler=handle_knowledge_covering,
    # Reads only: the anchors of a path or symbol, their documents' titles and marks.
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)
OPERATIONS: list[Operation] = [knowledge_covering]
