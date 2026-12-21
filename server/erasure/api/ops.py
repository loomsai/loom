"""The `erasure.*` operation declarations; their wire models are in `server.erasure.api.erasure`."""

from __future__ import annotations

from server.erasure.api.erasure import (
    ErasureExportInput,
    ErasureExportOutput,
    ErasureListInput,
    ErasureListOutput,
    ErasureRequestInput,
    ErasureRequestOutput,
    ErasureStatusInput,
    ErasureStatusOutput,
)
from server.erasure.api.models_speaker import (
    ErasureSpeakerPreviewInput,
    ErasureSpeakerPreviewOutput,
    ErasureSuppressionsListInput,
    ErasureSuppressionsListOutput,
    ErasureSuppressionsRemoveInput,
    ErasureSuppressionsRemoveOutput,
)
from server.erasure.app.handlers import (
    handle_erasure_export,
    handle_erasure_list,
    handle_erasure_request,
    handle_erasure_status,
)
from server.erasure.app.speaker_preview import (
    handle_erasure_speaker_preview,
    preview_audit_namespace,
    preview_audit_subject,
)
from server.erasure.app.speaker_saga import request_audit_subject
from server.erasure.app.suppressions import (
    handle_erasure_suppressions_list,
    handle_erasure_suppressions_remove,
)
from server.operations.base import PUBLISHER_WAIT_TIMEOUT_S, Operation, Role
from server.operations.reply_shape import ReplyShape

# ============================================================
# Operation declarations
# ============================================================


erasure_request = Operation(
    name="erasure.request",
    input_model=ErasureRequestInput,
    output_model=ErasureRequestOutput,
    handler=handle_erasure_request,
    idempotent=True,  # saga steps are individually idempotent
    # Input encodes the target via scope_type/scope_value, not a literal
    # `namespace` field, so the transport can't bind the authz grant — the
    # handler does the scope-specific check itself. WRITER (not ADMIN) lets a
    # namespace owner erase their own namespace.
    required_role=Role.WRITER,
    skip_namespace_authz=True,
    audit=True,
    # A speaker scope is audited as its summary and the person's hashes, never clear.
    audit_subject=request_audit_subject,
    client_timeout_s=PUBLISHER_WAIT_TIMEOUT_S,
)

erasure_status = Operation(
    name="erasure.status",
    maturity="experimental",
    input_model=ErasureStatusInput,
    output_model=ErasureStatusOutput,
    handler=handle_erasure_status,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    row_scoped=True,  # The handler authorizes the row's namespace
)


erasure_export = Operation(
    name="erasure.export",
    input_model=ErasureExportInput,
    output_model=ErasureExportOutput,
    handler=handle_erasure_export,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
    # One answer runs seven section reads in turn, each within `ch_timeout_read_s` (30 s
    # by default), after the reads that authorize it.
    client_timeout_s=300,
)


erasure_list = Operation(
    name="erasure.list",
    maturity="experimental",
    input_model=ErasureListInput,
    output_model=ErasureListOutput,
    handler=handle_erasure_list,
    idempotent=True,
    required_role=Role.VIEWER,
    # The op lists the erasures of every namespace the caller reads, so the transport has
    # no one namespace to check: the handler scopes the read by the caller's role and
    # namespaces. A token scoped to namespaces passes the gate on its best role in the org.
    skip_namespace_authz=True,
    row_scoped=True,
    audit=False,
)


erasure_speaker_preview = Operation(
    name="erasure.speaker_preview",
    maturity="experimental",
    input_model=ErasureSpeakerPreviewInput,
    output_model=ErasureSpeakerPreviewOutput,
    handler=handle_erasure_speaker_preview,
    idempotent=True,
    # The answer names the person (emails, sample turns, titles, outcomes): a replay kept
    # in loom.idempotency would outlive any erasure step.
    replays=False,
    required_role=Role.WRITER,
    # `namespaces` is a list the handler authorizes, admin on each.
    skip_namespace_authz=True,
    # It writes the audit row, with hashed identifiers, and the preview record (hashes and
    # addresses, no text), which a confirmation reads.
    audit=True,
    audit_subject=preview_audit_subject,
    audit_namespace=preview_audit_namespace,
    # One deadline of 20 s for the whole preview, the upstream lookups bounded to its first
    # 10 s, plus the blocks running at it.
    client_timeout_s=60,
    # A confirmation erases what the preview listed: a cut preview would hide items it
    # then erases unseen, so one past the reply budget is refused, never cut.
    reply_shape=ReplyShape(kind="whole", narrow=("namespaces",)),
)


erasure_suppressions_list = Operation(
    name="erasure.suppressions_list",
    maturity="experimental",
    input_model=ErasureSuppressionsListInput,
    output_model=ErasureSuppressionsListOutput,
    handler=handle_erasure_suppressions_list,
    idempotent=True,
    required_role=Role.ADMIN,
)


erasure_suppressions_remove = Operation(
    name="erasure.suppressions_remove",
    maturity="experimental",
    input_model=ErasureSuppressionsRemoveInput,
    output_model=ErasureSuppressionsRemoveOutput,
    handler=handle_erasure_suppressions_remove,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
    # Later syncs store the person's turns again: a client asks before it runs one.
    destructive=True,
    audit_subject=lambda i, r: {"entry_id": i.entry_id, "removed": r["removed"]},
)


OPERATIONS: list[Operation] = [
    erasure_request,
    erasure_status,
    erasure_export,
    erasure_list,
    erasure_speaker_preview,
    erasure_suppressions_list,
    erasure_suppressions_remove,
]
