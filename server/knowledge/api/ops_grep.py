"""The `knowledge.grep` operation declaration; its wire models are in `models_grep`."""

from __future__ import annotations

from server.knowledge.api.models_grep import KnowledgeGrepInput, KnowledgeGrepOutput
from server.knowledge.app.grep import handle_knowledge_grep
from server.operations.base import Operation, Role

knowledge_grep = Operation(
    name="knowledge.grep",
    maturity="experimental",
    input_model=KnowledgeGrepInput,
    output_model=KnowledgeGrepOutput,
    handler=handle_knowledge_grep,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)
OPERATIONS: list[Operation] = [knowledge_grep]
