"""The `knowledge.source.held` operation declaration; its wire models are in
`models_held`. A namespace admin's: the transport checks admin on `namespace` (an org
admin passes)."""

from __future__ import annotations

from server.knowledge.api.models_held import (
    KnowledgeSourceHeldInput,
    KnowledgeSourceHeldOutput,
)
from server.knowledge.app.held_items import handle_knowledge_source_held
from server.operations.base import Operation, Role

# A namespace admin; not on MCP. Not idempotent: a release or a purge writes a decision
# and a revision once, and a repeat stores no new decision and finishes what an interrupted
# one left. The handler writes the audit row of a confirmed release or purge once its
# decision stands, whatever fails after it; a list or an unconfirmed call writes none.
knowledge_source_held = Operation(
    name="knowledge.source.held",
    maturity="experimental",
    input_model=KnowledgeSourceHeldInput,
    output_model=KnowledgeSourceHeldOutput,
    handler=handle_knowledge_source_held,
    idempotent=False,
    required_role=Role.ADMIN,
    destructive=True,
    audit=False,
)

OPERATIONS: list[Operation] = [knowledge_source_held]
