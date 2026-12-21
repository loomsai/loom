"""The `knowledge.source.import_archive` operation declaration; its wire models are in
`models_archive_import`."""

from __future__ import annotations

from server.knowledge.api.models_archive_import import (
    KnowledgeSourceImportArchiveInput,
    KnowledgeSourceImportArchiveOutput,
)
from server.knowledge.app.archive_import import handle_import_archive
from server.operations.base import Operation, Role

# A namespace admin; not on MCP: a person decides what history a source takes in. Not
# idempotent: a dry run records a job each time. The handler audits each decision itself
# (knowledge.source.archive_import.*), so the registry writes no row of its own.
knowledge_source_import_archive = Operation(
    name="knowledge.source.import_archive",
    maturity="experimental",
    input_model=KnowledgeSourceImportArchiveInput,
    output_model=KnowledgeSourceImportArchiveOutput,
    handler=handle_import_archive,
    idempotent=False,
    required_role=Role.ADMIN,
    audit=False,
    refused_instead=(
        "Only a namespace admin imports a chat archive into a source, over HTTP or an SDK."
    ),
)

OPERATIONS: list[Operation] = [knowledge_source_import_archive]
