"""The assistant operations the registry serves; wire models are in models.py."""

from __future__ import annotations

from server.assistant.api.models import AssistantAskInput, AssistantAskOutput
from server.assistant.app.ask import handle_assistant_ask
from server.assistant.app.outcomes import with_outcome
from server.operations.base import Operation, Role

assistant_ask = Operation(
    name="assistant.ask",
    maturity="experimental",
    input_model=AssistantAskInput,
    output_model=AssistantAskOutput,
    handler=handle_assistant_ask,
    # Each call spends model budget: never resent.
    idempotent=False,
    required_role=Role.VIEWER,
    audit=False,
    # An answer read under the caller's access now: the idempotency cache never keeps it.
    replays=False,
    # Every refusal names its reason, the client's outcome and a next step, on both
    # transports, the transport's own refusals (rate, validation, the role gate) included.
    error_detail=with_outcome,
)

OPERATIONS: list[Operation] = [assistant_ask]
