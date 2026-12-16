"""The `knowledge.citations.*` operation declarations; their wire models are in
`models_citations`."""

from __future__ import annotations

from server.knowledge.api.models_citations import (
    KnowledgeCitationsCheckInput,
    KnowledgeCitationsCheckOutput,
)
from server.knowledge.app.citations import handle_knowledge_citations_check
from server.operations.base import Operation, Role

# A read: the op is not audited and stores no state, so clients may approve it as
# read-only.
knowledge_citations_check = Operation(
    name="knowledge.citations.check",
    maturity="experimental",
    input_model=KnowledgeCitationsCheckInput,
    output_model=KnowledgeCitationsCheckOutput,
    handler=handle_knowledge_citations_check,
    idempotent=True,
    required_role=Role.VIEWER,
)

OPERATIONS = [knowledge_citations_check]
