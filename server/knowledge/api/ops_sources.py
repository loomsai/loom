"""The `knowledge.source.*` operation declarations; their wire models are in
`models_sources`. Each op is addressed by the namespace the source's documents
live in, so the transport's namespace gate decides: readers list, inspect and
parse links; writers manage their connected sources, shared sources require
namespace administration inside the handler, and an administrator assigns a source to a
worker subject. A source's exclusion list is changed by whoever may remove the
source."""

from __future__ import annotations

from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceAddOutput,
    KnowledgeSourceCheckInput,
    KnowledgeSourceCheckOutput,
    KnowledgeSourceExcludeInput,
    KnowledgeSourceExcludeOutput,
    KnowledgeSourceInspectInput,
    KnowledgeSourceInspectOutput,
    KnowledgeSourceListInput,
    KnowledgeSourceListOutput,
    KnowledgeSourceParseLinksInput,
    KnowledgeSourceParseLinksOutput,
    KnowledgeSourceRemoveInput,
    KnowledgeSourceRemoveOutput,
    KnowledgeSourceRotateInput,
    KnowledgeSourceRotateOutput,
    KnowledgeSourceSetRetentionInput,
    KnowledgeSourceSetRetentionOutput,
    KnowledgeSourceSyncNowInput,
    KnowledgeSourceSyncNowOutput,
    KnowledgeSourceUpdateInput,
    KnowledgeSourceUpdateOutput,
    KnowledgeSourceWorkerAssignInput,
    KnowledgeSourceWorkerAssignOutput,
    KnowledgeSourceWorkerAssignPreviewInput,
    KnowledgeSourceWorkerAssignPreviewOutput,
)
from server.knowledge.app.assigned_sources import (
    handle_knowledge_source_worker_assign,
    handle_knowledge_source_worker_assign_preview,
    worker_assign_audit_subject,
)
from server.knowledge.app.source_controls import (
    handle_knowledge_source_set_retention,
    set_retention_audit_subject,
)
from server.knowledge.app.source_exclusions import (
    exclude_audit_subject,
    handle_knowledge_source_exclude,
)
from server.knowledge.app.sources import (
    handle_knowledge_source_add,
    handle_knowledge_source_check,
    handle_knowledge_source_inspect,
    handle_knowledge_source_list,
    handle_knowledge_source_parse_links,
    handle_knowledge_source_remove,
    handle_knowledge_source_rotate,
    handle_knowledge_source_sync_now,
    handle_knowledge_source_update,
    source_add_audit_subject,
    source_rotate_audit_subject,
    source_update_audit_subject,
)
from server.operations.base import Operation, Role


def _add_person_fields(input: KnowledgeSourceAddInput) -> tuple[str, ...]:
    """A person says a Slack channel's members were told: a dry run asks nothing."""
    return ("members_notified",) if input.members_notified and not input.dry_run else ()


def _update_person_fields(input: KnowledgeSourceUpdateInput) -> tuple[str, ...]:
    return ("members_notified",) if input.members_notified else ()


knowledge_source_list = Operation(
    name="knowledge.source.list",
    maturity="experimental",
    input_model=KnowledgeSourceListInput,
    output_model=KnowledgeSourceListOutput,
    handler=handle_knowledge_source_list,
    idempotent=True,
    required_role=Role.VIEWER,
)
knowledge_source_inspect = Operation(
    name="knowledge.source.inspect",
    maturity="experimental",
    input_model=KnowledgeSourceInspectInput,
    output_model=KnowledgeSourceInspectOutput,
    handler=handle_knowledge_source_inspect,
    idempotent=True,
    required_role=Role.VIEWER,
)
knowledge_source_add = Operation(
    name="knowledge.source.add",
    maturity="experimental",
    input_model=KnowledgeSourceAddInput,
    output_model=KnowledgeSourceAddOutput,
    handler=handle_knowledge_source_add,
    idempotent=False,
    required_role=Role.WRITER,
    audit=True,
    audit_subject=source_add_audit_subject,
    person_fields=_add_person_fields,
)
knowledge_source_update = Operation(
    name="knowledge.source.update",
    maturity="experimental",
    input_model=KnowledgeSourceUpdateInput,
    output_model=KnowledgeSourceUpdateOutput,
    handler=handle_knowledge_source_update,
    idempotent=False,
    required_role=Role.WRITER,
    audit=True,
    audit_subject=source_update_audit_subject,
    person_fields=_update_person_fields,
)
# No store request and nothing written: a reader may preview what links name.
knowledge_source_parse_links = Operation(
    name="knowledge.source.parse_links",
    maturity="experimental",
    input_model=KnowledgeSourceParseLinksInput,
    output_model=KnowledgeSourceParseLinksOutput,
    handler=handle_knowledge_source_parse_links,
    idempotent=True,
    required_role=Role.VIEWER,
)
# The owner may probe their connection; other callers need namespace administration.
knowledge_source_check = Operation(
    name="knowledge.source.check",
    maturity="experimental",
    input_model=KnowledgeSourceCheckInput,
    output_model=KnowledgeSourceCheckOutput,
    handler=handle_knowledge_source_check,
    idempotent=True,
    required_role=Role.WRITER,
)
knowledge_source_rotate = Operation(
    name="knowledge.source.rotate",
    maturity="experimental",
    input_model=KnowledgeSourceRotateInput,
    output_model=KnowledgeSourceRotateOutput,
    handler=handle_knowledge_source_rotate,
    idempotent=False,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=source_rotate_audit_subject,
)
knowledge_source_remove = Operation(
    name="knowledge.source.remove",
    maturity="experimental",
    input_model=KnowledgeSourceRemoveInput,
    output_model=KnowledgeSourceRemoveOutput,
    handler=handle_knowledge_source_remove,
    idempotent=False,
    required_role=Role.WRITER,
    audit=True,
)
knowledge_source_sync_now = Operation(
    name="knowledge.source.sync_now",
    maturity="experimental",
    input_model=KnowledgeSourceSyncNowInput,
    output_model=KnowledgeSourceSyncNowOutput,
    handler=handle_knowledge_source_sync_now,
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
)
# The handler requires what a removal of the source does. Not idempotent: a repeated
# call answers what it retired itself, which a copy written since changes.
knowledge_source_exclude = Operation(
    name="knowledge.source.exclude",
    maturity="experimental",
    input_model=KnowledgeSourceExcludeInput,
    output_model=KnowledgeSourceExcludeOutput,
    handler=handle_knowledge_source_exclude,
    idempotent=False,
    required_role=Role.WRITER,
    audit=True,
    audit_subject=exclude_audit_subject,
)
# An administrator, never the worker subject itself. Not idempotent: an answer is not
# cached, so each call compares what is stored with what it is sent.
knowledge_source_worker_assign = Operation(
    name="knowledge.source.worker_assign",
    maturity="experimental",
    input_model=KnowledgeSourceWorkerAssignInput,
    output_model=KnowledgeSourceWorkerAssignOutput,
    handler=handle_knowledge_source_worker_assign,
    idempotent=False,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=worker_assign_audit_subject,
)
# The assignment's checks with no write and no audit row. Not idempotent, as the
# assignment: no answer is cached, and a keyed call at this role would store a replay row.
knowledge_source_worker_assign_preview = Operation(
    name="knowledge.source.worker_assign_preview",
    maturity="experimental",
    input_model=KnowledgeSourceWorkerAssignPreviewInput,
    output_model=KnowledgeSourceWorkerAssignPreviewOutput,
    handler=handle_knowledge_source_worker_assign_preview,
    idempotent=False,
    required_role=Role.ADMIN,
    audit=False,
)
# A namespace admin; not on MCP. Not idempotent: a confirm opens a pending change once,
# and a repeat answers change_pending.
knowledge_source_set_retention = Operation(
    name="knowledge.source.set_retention",
    maturity="experimental",
    input_model=KnowledgeSourceSetRetentionInput,
    output_model=KnowledgeSourceSetRetentionOutput,
    handler=handle_knowledge_source_set_retention,
    idempotent=False,
    required_role=Role.ADMIN,
    destructive=True,
    audit=True,
    audit_subject=set_retention_audit_subject,
)

OPERATIONS: list[Operation] = [
    knowledge_source_list,
    knowledge_source_inspect,
    knowledge_source_add,
    knowledge_source_update,
    knowledge_source_parse_links,
    knowledge_source_check,
    knowledge_source_rotate,
    knowledge_source_remove,
    knowledge_source_sync_now,
    knowledge_source_exclude,
    knowledge_source_worker_assign,
    knowledge_source_worker_assign_preview,
    knowledge_source_set_retention,
]
