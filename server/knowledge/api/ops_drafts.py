"""The `knowledge.draft_decide` operation declaration; its wire models are in `models_drafts`."""

from __future__ import annotations

from server.knowledge.api.models_drafts import KnowledgeDraftDecideInput, KnowledgeDraftDecideOutput
from server.knowledge.app.drafts import handle_knowledge_draft_decide
from server.operations.base import Operation, Role

knowledge_draft_decide = Operation(
    name="knowledge.draft_decide",
    maturity="experimental",
    input_model=KnowledgeDraftDecideInput,
    output_model=KnowledgeDraftDecideOutput,
    handler=handle_knowledge_draft_decide,
    # A repeat of a decision that landed finds the draft decided and answers it again.
    idempotent=True,
    required_role=Role.WRITER,
    # The handler writes the op's one audit row, strictly and before the decision.
    audit=False,
)
OPERATIONS: list[Operation] = [knowledge_draft_decide]
