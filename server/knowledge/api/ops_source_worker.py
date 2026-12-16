"""The `knowledge.source.worker.*` operation declarations: the ops a worker subject
opens and closes a turn of an assigned document source with, and reads and uploads the
source's copies inside it. Their wire models are in `models_source_worker`.

A claim names no namespace, so the gate admits a scoped token on its best role in the
org (`row_scoped`), and the handler keeps only the rows whose `worker_subject` is the
caller. An agent's claim reads the agent's own namespace; any other service account's
reads the org's rows that name it and starts a turn only in a namespace where the caller
holds the writer role, the role the turn's commit needs. A commit names its namespace,
so the gate requires the writer role there first, and the handler then requires the
assignment; `stored` and `put` are gated as a commit is.
Anyone else is answered as for a source that does not exist. Only `stored`, a read, is
idempotent: a cached answer of another would keep a claim or repeat a write."""

from __future__ import annotations

from server.knowledge.api.models_source_worker import (
    KnowledgeSourceWorkerClaimInput,
    KnowledgeSourceWorkerClaimOutput,
    KnowledgeSourceWorkerCommitInput,
    KnowledgeSourceWorkerCommitOutput,
    KnowledgeSourceWorkerPutInput,
    KnowledgeSourceWorkerPutOutput,
    KnowledgeSourceWorkerStoredInput,
    KnowledgeSourceWorkerStoredOutput,
)
from server.knowledge.app.source_worker_turns import (
    handle_knowledge_source_worker_claim,
    handle_knowledge_source_worker_commit,
    handle_knowledge_source_worker_put,
    handle_knowledge_source_worker_stored,
    worker_commit_audit_subject,
)
from server.operations.base import Operation, Role

# The answer carries the turn's claim: no diagnostic keeps the arguments or the answer.
knowledge_source_worker_claim = Operation(
    name="knowledge.source.worker.claim",
    maturity="experimental",
    input_model=KnowledgeSourceWorkerClaimInput,
    output_model=KnowledgeSourceWorkerClaimOutput,
    handler=handle_knowledge_source_worker_claim,
    idempotent=False,
    required_role=Role.WRITER,
    row_scoped=True,
    retains_no_payload=True,
)
# The audit row names the source, the caller, the outcome and how many copies were
# retired, never the claim, the checkpoint or a document.
knowledge_source_worker_commit = Operation(
    name="knowledge.source.worker.commit",
    maturity="experimental",
    input_model=KnowledgeSourceWorkerCommitInput,
    output_model=KnowledgeSourceWorkerCommitOutput,
    handler=handle_knowledge_source_worker_commit,
    idempotent=False,
    required_role=Role.WRITER,
    audit=True,
    audit_subject=worker_commit_audit_subject,
)

# A read of ids, revisions and hashes of the caller's own source: no text. Not
# audited: the turn's commit carries the counts.
knowledge_source_worker_stored = Operation(
    name="knowledge.source.worker.stored",
    maturity="experimental",
    input_model=KnowledgeSourceWorkerStoredInput,
    output_model=KnowledgeSourceWorkerStoredOutput,
    handler=handle_knowledge_source_worker_stored,
    idempotent=True,
    required_role=Role.WRITER,
)
# The body is a document's text: no diagnostic keeps the arguments. Not audited: the
# turn's commit carries the counts.
knowledge_source_worker_put = Operation(
    name="knowledge.source.worker.put",
    maturity="experimental",
    input_model=KnowledgeSourceWorkerPutInput,
    output_model=KnowledgeSourceWorkerPutOutput,
    handler=handle_knowledge_source_worker_put,
    idempotent=False,
    required_role=Role.WRITER,
    retains_no_payload=True,
)

OPERATIONS: list[Operation] = [
    knowledge_source_worker_claim,
    knowledge_source_worker_commit,
    knowledge_source_worker_stored,
    knowledge_source_worker_put,
]
