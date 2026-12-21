"""The `knowledge.catalog` operation declaration; its wire models are in `models_catalog`."""

from __future__ import annotations

from server.knowledge.api.models_catalog import KnowledgeCatalogInput, KnowledgeCatalogOutput
from server.knowledge.app.catalog import NARROW, handle_catalog
from server.operations.base import Operation, Role
from server.operations.reply_shape import ReplyShape

knowledge_catalog = Operation(
    name="knowledge.catalog",
    maturity="stable",
    input_model=KnowledgeCatalogInput,
    output_model=KnowledgeCatalogOutput,
    handler=handle_catalog,
    idempotent=True,
    required_role=Role.VIEWER,
    # The handler pages its entries under the reply budget and continues by `cursor`.
    reply_shape=ReplyShape(kind="self", narrow=NARROW),
)

OPERATIONS = [knowledge_catalog]
