"""Operations over the wire models in `server.memory.api.models_decision`."""

from __future__ import annotations

from typing import Any

from server.memory.api.models_decision import (
    DecisionChainInput,
    DecisionChainOutput,
    DecisionOutcomeInput,
    DecisionOutcomeOutput,
    DecisionPrecedentsInput,
    DecisionPrecedentsOutput,
    DecisionRecordInput,
    DecisionRecordOutput,
    DecisionReviewInput,
    DecisionReviewOutput,
    DecisionReviewQueueInput,
    DecisionReviewQueueOutput,
)
from server.memory.api.models_pr_block import DecisionPrBlockInput, DecisionPrBlockOutput
from server.memory.app.decision import (
    handle_decision_chain,
    handle_decision_outcome,
    handle_decision_precedents,
    handle_decision_record,
)
from server.memory.app.decision_review import handle_decision_review, review_audit_subject
from server.memory.app.pr_block import handle_decision_pr_block
from server.memory.app.review_queue import handle_decision_review_queue
from server.operations.base import Operation, Role

decision_record = Operation(
    name="decision.record",
    maturity="experimental",
    input_model=DecisionRecordInput,
    output_model=DecisionRecordOutput,
    handler=handle_decision_record,
    # Same category+scenario → supersedes; the record plane is versioned.
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
    # A coding plugin records a decision its person made in the session, as memory.set is
    # dual-use: deployment session protection admits the call.
    session_content=True,
)

decision_precedents = Operation(
    name="decision.precedents",
    maturity="experimental",
    input_model=DecisionPrecedentsInput,
    output_model=DecisionPrecedentsOutput,
    handler=handle_decision_precedents,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

decision_chain = Operation(
    name="decision.chain",
    maturity="experimental",
    input_model=DecisionChainInput,
    output_model=DecisionChainOutput,
    handler=handle_decision_chain,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

decision_outcome = Operation(
    name="decision.outcome",
    maturity="experimental",
    input_model=DecisionOutcomeInput,
    output_model=DecisionOutcomeOutput,
    handler=handle_decision_outcome,
    idempotent=False,
    required_role=Role.WRITER,
    audit=True,
)


def _review_namespace(inp: DecisionReviewInput, out: dict[str, Any] | None) -> str:
    """The decision's own namespace, where its review's audit row is filed."""
    return str((out or {}).get("namespace") or inp.namespace)


decision_review = Operation(
    name="decision.review",
    maturity="experimental",
    input_model=DecisionReviewInput,
    output_model=DecisionReviewOutput,
    handler=handle_decision_review,
    # A repeat by the same caller (a confirm at the same content, a mark that stands at
    # the content it marked, a withdraw already made) writes no record and answers
    # changed=false, finishing what an earlier attempt left. A correction's retry meets the
    # content it wrote and answers 409.
    idempotent=True,
    required_role=Role.VIEWER,
    audit=True,
    audit_subject=review_audit_subject,
    audit_namespace=_review_namespace,
    # Addressed by an org-wide id: the handler authorizes the row's own namespace and
    # answers a row the caller cannot read as missing. The transport checks the role only,
    # on no namespace (as memory.verify): `row_scoped` alone would still check VIEWER on
    # the `namespace` the body names.
    skip_namespace_authz=True,
    row_scoped=True,
)

decision_review_queue = Operation(
    name="decision.review_queue",
    maturity="experimental",
    input_model=DecisionReviewQueueInput,
    output_model=DecisionReviewQueueOutput,
    handler=handle_decision_review_queue,
    idempotent=True,
    required_role=Role.VIEWER,
    # A read: nothing is stored. The rows a caller may not review still list, with the
    # reason each action is refused.
    audit=False,
)

decision_pr_block = Operation(
    name="decision.pr_block",
    maturity="experimental",
    input_model=DecisionPrBlockInput,
    output_model=DecisionPrBlockOutput,
    handler=handle_decision_pr_block,
    # Equal inputs and decision versions answer the same block, byte for byte.
    idempotent=True,
    required_role=Role.VIEWER,
    # A read: nothing is stored, and the logs hold counts and ids, never body text.
    audit=False,
)

OPERATIONS: list[Operation] = [
    decision_record,
    decision_precedents,
    decision_chain,
    decision_outcome,
    decision_review,
    decision_review_queue,
    decision_pr_block,
]
