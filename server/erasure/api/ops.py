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
from server.operations.base import PUBLISHER_WAIT_TIMEOUT_S, Operation, Role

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
    # The audit row, with hashed identifiers, is the op's only write.
    audit=True,
    audit_subject=preview_audit_subject,
    audit_namespace=preview_audit_namespace,
    # One deadline of 20 s for the namespace blocks, plus the block running at it.
    client_timeout_s=60,
)


OPERATIONS: list[Operation] = [
    erasure_request,
    erasure_status,
    erasure_export,
    erasure_list,
    erasure_speaker_preview,
]
