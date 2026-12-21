"""The `code.draft_doc` and `code.draft_targets` operations."""

from __future__ import annotations

from server.code.api.models_draft_doc import (
    CodeDraftDocInput,
    CodeDraftDocOutput,
    CodeDraftTargetsInput,
    CodeDraftTargetsOutput,
)
from server.code.app.draft_doc import CALL_BUDGET_S, handle_code_draft_doc
from server.code.app.draft_targets import handle_code_draft_targets
from server.operations.base import Operation, Role

OPERATIONS: list[Operation] = [
    Operation(
        name="code.draft_doc",
        maturity="experimental",
        input_model=CodeDraftDocInput,
        output_model=CodeDraftDocOutput,
        handler=handle_code_draft_doc,
        # Not idempotent: a repeat, a retry with no key after a timeout included, finds
        # each draft the first call wrote by its inputs' digest and answers it `unchanged`,
        # so its answer no longer says which documents the first call drafted. A resend
        # under the same idempotency key gets the first call's answer once that call has
        # answered.
        idempotent=False,
        # The target namespace is the repository's trunk unless named, which only the
        # handler resolves: it checks VIEWER on the code namespace and WRITER on the
        # target, and refuses in the target's own role words.
        required_role=Role.VIEWER,
        skip_namespace_authz=True,
        # A scoped token shows the transport no namespace when `namespace` is '' (the
        # trunk): the gate asks only that it hold VIEWER somewhere in the org, and the
        # handler decides.
        row_scoped=True,
        audit=True,
        audit_namespace=lambda _input, output: output.namespace,
        # A tree call runs up to CALL_BUDGET_S, past the SDKs' default timeout.
        client_timeout_s=CALL_BUDGET_S + 30,
    ),
    Operation(
        name="code.draft_targets",
        maturity="experimental",
        input_model=CodeDraftTargetsInput,
        output_model=CodeDraftTargetsOutput,
        handler=handle_code_draft_targets,
        idempotent=True,
        # The handler authorizes the repository's trunk (VIEWER, else the unknown
        # repository's answer) and reads drafts only for its maintainers; a scoped token
        # shows the transport no namespace, as for code.draft_doc.
        required_role=Role.VIEWER,
        skip_namespace_authz=True,
        row_scoped=True,
    ),
]
