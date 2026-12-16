"""The `knowledge.suites.*` operation declarations; their wire models are in
`models_suites`."""

from __future__ import annotations

from server.knowledge.api.models_suites import (
    KnowledgeSuitesAddDraftInput,
    KnowledgeSuitesAddDraftOutput,
    KnowledgeSuitesDismissDraftsInput,
    KnowledgeSuitesDismissDraftsOutput,
    KnowledgeSuitesGetInput,
    KnowledgeSuitesGetOutput,
    KnowledgeSuitesListInput,
    KnowledgeSuitesListOutput,
    KnowledgeSuitesPublishInput,
    KnowledgeSuitesPublishOutput,
    KnowledgeSuitesResultsInput,
    KnowledgeSuitesResultsOutput,
    KnowledgeSuitesSubmitResultsInput,
    KnowledgeSuitesSubmitResultsOutput,
)
from server.knowledge.app.suite_drafts import (
    add_draft_audit_subject,
    dismiss_drafts_audit_subject,
    handle_knowledge_suites_add_draft,
    handle_knowledge_suites_dismiss_drafts,
)
from server.knowledge.app.suite_results import (
    handle_knowledge_suites_results,
    handle_knowledge_suites_submit_results,
    submit_audit_subject,
)
from server.knowledge.app.suites import (
    handle_knowledge_suites_get,
    handle_knowledge_suites_list,
    handle_knowledge_suites_publish,
    publish_audit_subject,
)
from server.operations.base import Operation, Role

# Admin on all three: a suite holds the answers an agent under test is graded against,
# and a writer or a viewer of the namespace is such an agent.
knowledge_suites_publish = Operation(
    name="knowledge.suites.publish",
    maturity="experimental",
    input_model=KnowledgeSuitesPublishInput,
    output_model=KnowledgeSuitesPublishOutput,
    handler=handle_knowledge_suites_publish,
    # A retry of a publish that landed finds its own document current and writes nothing.
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=publish_audit_subject,
)

knowledge_suites_get = Operation(
    name="knowledge.suites.get",
    maturity="experimental",
    input_model=KnowledgeSuitesGetInput,
    output_model=KnowledgeSuitesGetOutput,
    handler=handle_knowledge_suites_get,
    idempotent=True,
    required_role=Role.ADMIN,
)

knowledge_suites_list = Operation(
    name="knowledge.suites.list",
    maturity="experimental",
    input_model=KnowledgeSuitesListInput,
    output_model=KnowledgeSuitesListOutput,
    handler=handle_knowledge_suites_list,
    idempotent=True,
    required_role=Role.ADMIN,
)

# Writer: an agent files a case for the suite that covers a key and reads nothing of the
# suite back. The answer is the draft's id alone.
knowledge_suites_add_draft = Operation(
    name="knowledge.suites.add_draft",
    maturity="experimental",
    input_model=KnowledgeSuitesAddDraftInput,
    output_model=KnowledgeSuitesAddDraftOutput,
    handler=handle_knowledge_suites_add_draft,
    # Each call files one draft; a retry under one `Idempotency-Key` replays the answer.
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
    audit_subject=add_draft_audit_subject,
)

# Admin: a maintainer decides what joins the suite, and a dismissal cannot be undone.
knowledge_suites_dismiss_drafts = Operation(
    name="knowledge.suites.dismiss_drafts",
    maturity="experimental",
    input_model=KnowledgeSuitesDismissDraftsInput,
    output_model=KnowledgeSuitesDismissDraftsOutput,
    handler=handle_knowledge_suites_dismiss_drafts,
    # A repeat finds the drafts dismissed and writes nothing.
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=dismiss_drafts_audit_subject,
)

# Admin on both: a result names the suite's case ids, and a result set a writer could
# record would let the agent under test state its own outcome.
knowledge_suites_submit_results = Operation(
    name="knowledge.suites.submit_results",
    maturity="experimental",
    input_model=KnowledgeSuitesSubmitResultsInput,
    output_model=KnowledgeSuitesSubmitResultsOutput,
    handler=handle_knowledge_suites_submit_results,
    # Each call stores one set; a retry under one `Idempotency-Key` replays the answer.
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=submit_audit_subject,
)

knowledge_suites_results = Operation(
    name="knowledge.suites.results",
    maturity="experimental",
    input_model=KnowledgeSuitesResultsInput,
    output_model=KnowledgeSuitesResultsOutput,
    handler=handle_knowledge_suites_results,
    idempotent=True,
    required_role=Role.ADMIN,
)

OPERATIONS = [
    knowledge_suites_publish,
    knowledge_suites_get,
    knowledge_suites_list,
    knowledge_suites_add_draft,
    knowledge_suites_dismiss_drafts,
    knowledge_suites_submit_results,
    knowledge_suites_results,
]
