"""The `knowledge.access.explain` operation declaration; its wire models are in
`models_access_explain`."""

from __future__ import annotations

from server.knowledge.api.models_access_explain import (
    KnowledgeAccessExplainInput,
    KnowledgeAccessExplainOutput,
)
from server.knowledge.app.access_explain import handle_knowledge_access_explain
from server.operations.base import Operation, Role

# Codes only: the answer never names a title, a text or a count, and no diagnostic keeps
# the person's address or the item's. No replay: a stored answer would outlive a change of
# the grants or lists it describes. Nothing is written, so nothing is audited.
knowledge_access_explain = Operation(
    name="knowledge.access.explain",
    maturity="experimental",
    input_model=KnowledgeAccessExplainInput,
    output_model=KnowledgeAccessExplainOutput,
    handler=handle_knowledge_access_explain,
    idempotent=True,
    required_role=Role.ADMIN,
    retains_no_payload=True,
    replays=False,
    refused_instead=(
        "A namespace admin explains who can read the items of the namespace's shared "
        "sources; a platform admin explains any item."
    ),
)

OPERATIONS: list[Operation] = [knowledge_access_explain]
