"""The `knowledge.reports.*` operation declarations; their wire models are in
`models_reports`."""

from __future__ import annotations

from server.knowledge.api.models_reports import (
    KnowledgeReportsEvidenceInput,
    KnowledgeReportsEvidenceOutput,
    KnowledgeReportsGetInput,
    KnowledgeReportsGetOutput,
    KnowledgeReportsListInput,
    KnowledgeReportsListOutput,
    KnowledgeReportsRequestRemovalInput,
    KnowledgeReportsRequestRemovalOutput,
    KnowledgeReportsSubmitInput,
    KnowledgeReportsSubmitOutput,
    KnowledgeReportsUpdateInput,
    KnowledgeReportsUpdateOutput,
)
from server.knowledge.app.removal_requests import (
    handle_knowledge_reports_request_removal,
    request_audit_subject,
)
from server.knowledge.app.reports import (
    handle_knowledge_reports_evidence,
    handle_knowledge_reports_get,
    handle_knowledge_reports_list,
    handle_knowledge_reports_submit,
    handle_knowledge_reports_update,
)
from server.operations.base import Operation, Role

# A keyed retry replays its answer; without a key the report id finds the filed report, within
# the bounds docs/architecture/knowledge-reports.md names.
knowledge_reports_submit = Operation(
    name="knowledge.reports.submit",
    maturity="experimental",
    input_model=KnowledgeReportsSubmitInput,
    output_model=KnowledgeReportsSubmitOutput,
    handler=handle_knowledge_reports_submit,
    idempotent=True,
    required_role=Role.WRITER,
)

# A reporter reads their own report; a maintainer reads any.
knowledge_reports_get = Operation(
    name="knowledge.reports.get",
    maturity="experimental",
    input_model=KnowledgeReportsGetInput,
    output_model=KnowledgeReportsGetOutput,
    handler=handle_knowledge_reports_get,
    idempotent=True,
    required_role=Role.VIEWER,
)

# Viewer: the handler serves every report to an admin and a caller's own to anyone else,
# each of which knowledge.reports.get already serves them. Idempotent and read-only: it
# writes nothing. `replays=False`: a replayed page would serve mirrored addresses without
# their proofs, and the flag keeps the answer out of the replay cache whatever the op's
# role floor or audit flag becomes.
knowledge_reports_list = Operation(
    name="knowledge.reports.list",
    maturity="experimental",
    input_model=KnowledgeReportsListInput,
    output_model=KnowledgeReportsListOutput,
    handler=handle_knowledge_reports_list,
    idempotent=True,
    replays=False,
    required_role=Role.VIEWER,
)

knowledge_reports_update = Operation(
    name="knowledge.reports.update",
    maturity="experimental",
    input_model=KnowledgeReportsUpdateInput,
    output_model=KnowledgeReportsUpdateOutput,
    handler=handle_knowledge_reports_update,
    idempotent=False,
    required_role=Role.ADMIN,
    audit=True,
)


# Viewer: a participant who reads a meeting or a thread may ask its admins to remove it, or
# their words in it. The id is derived from the reporter, the target and what is asked, so a
# retry files one request.
knowledge_reports_request_removal = Operation(
    name="knowledge.reports.request_removal",
    maturity="experimental",
    input_model=KnowledgeReportsRequestRemovalInput,
    output_model=KnowledgeReportsRequestRemovalOutput,
    handler=handle_knowledge_reports_request_removal,
    idempotent=True,
    required_role=Role.VIEWER,
    writes=True,
    audit=True,
    audit_subject=request_audit_subject,
)

knowledge_reports_evidence = Operation(
    name="knowledge.reports.evidence",
    maturity="experimental",
    input_model=KnowledgeReportsEvidenceInput,
    output_model=KnowledgeReportsEvidenceOutput,
    handler=handle_knowledge_reports_evidence,
    idempotent=False,
    required_role=Role.WRITER,
)

OPERATIONS = [
    knowledge_reports_submit,
    knowledge_reports_get,
    knowledge_reports_list,
    knowledge_reports_update,
    knowledge_reports_evidence,
    knowledge_reports_request_removal,
]
