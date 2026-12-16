"""Operations over the wire models in `server.memory.api.models_user_corrections`."""

from __future__ import annotations

from typing import Any

from server.memory.api.models_user_corrections import (
    UserCorrectionsAcceptInput,
    UserCorrectionsAcceptOutput,
    UserCorrectionsDeclineInput,
    UserCorrectionsDeclineOutput,
    UserCorrectionsDismissInput,
    UserCorrectionsDismissOutput,
    UserCorrectionsListInput,
    UserCorrectionsListOutput,
    UserCorrectionsUndeclineInput,
    UserCorrectionsUndeclineOutput,
)
from server.memory.app.user_corrections_ops import (
    handle_user_corrections_accept,
    handle_user_corrections_decline,
    handle_user_corrections_dismiss,
    handle_user_corrections_list,
    handle_user_corrections_undecline,
    undecline_audit_subject,
)
from server.operations.base import Operation, Role


# Ids only: loom.audit_log outlives an erasure of the events.
def _dismiss_subject(input: UserCorrectionsDismissInput, response: Any) -> dict[str, Any]:
    return {
        "event_id": input.event_id,
        "memory_key": input.memory_key,
        "dismissed": response.get("dismissed", 0),
    }


def _accept_subject(input: UserCorrectionsAcceptInput, response: Any) -> dict[str, Any]:
    return {
        "offer_id": input.offer_id,
        "apply_to": input.apply_to,
        **{k: response.get(k, "") for k in ("memory_key", "status", "reason")},
    }


user_corrections_list = Operation(
    name="memory.user_corrections.list",
    maturity="experimental",
    input_model=UserCorrectionsListInput,
    output_model=UserCorrectionsListOutput,
    handler=handle_user_corrections_list,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

user_corrections_dismiss = Operation(
    name="memory.user_corrections.dismiss",
    maturity="experimental",
    input_model=UserCorrectionsDismissInput,
    output_model=UserCorrectionsDismissOutput,
    handler=handle_user_corrections_dismiss,
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
    audit_subject=_dismiss_subject,
)

user_corrections_accept = Operation(
    name="memory.user_corrections.accept",
    maturity="experimental",
    input_model=UserCorrectionsAcceptInput,
    output_model=UserCorrectionsAcceptOutput,
    handler=handle_user_corrections_accept,
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
    audit_subject=_accept_subject,
)

user_corrections_decline = Operation(
    name="memory.user_corrections.decline",
    maturity="experimental",
    input_model=UserCorrectionsDeclineInput,
    output_model=UserCorrectionsDeclineOutput,
    handler=handle_user_corrections_decline,
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
)

user_corrections_undecline = Operation(
    name="memory.user_corrections.undecline",
    maturity="experimental",
    input_model=UserCorrectionsUndeclineInput,
    output_model=UserCorrectionsUndeclineOutput,
    handler=handle_user_corrections_undecline,
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
    audit_subject=undecline_audit_subject,
)


OPERATIONS: list[Operation] = [
    user_corrections_list,
    user_corrections_dismiss,
    user_corrections_accept,
    user_corrections_decline,
    user_corrections_undecline,
]
