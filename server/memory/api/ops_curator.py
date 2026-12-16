"""The `curator.status` and `curator.opinions_request` operation declarations; their
wire models are in `models_curator`."""

from __future__ import annotations

from server.memory.api.models_curator import (
    CuratorOpinionsRequestInput,
    CuratorOpinionsRequestOutput,
    CuratorStatusInput,
    CuratorStatusOutput,
)
from server.memory.app.curator_requests import handle_curator_opinions_request
from server.memory.app.curator_status import handle_curator_status
from server.operations.base import Operation, Role

# Admin: the report lists facts of every writer in the namespace and what its reviewers
# decided.
curator_status = Operation(
    name="curator.status",
    maturity="experimental",
    input_model=CuratorStatusInput,
    output_model=CuratorStatusOutput,
    handler=handle_curator_status,
    idempotent=True,
    required_role=Role.ADMIN,
)

# Admin: a filed request sends proposals of every writer in the namespace to the
# deployment's model provider. `audit=False`: the handler writes the audit row itself,
# for a filed request alone, so a plan leaves none.
curator_opinions_request = Operation(
    name="curator.opinions_request",
    maturity="experimental",
    input_model=CuratorOpinionsRequestInput,
    output_model=CuratorOpinionsRequestOutput,
    handler=handle_curator_opinions_request,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=False,
)

OPERATIONS: list[Operation] = [curator_status, curator_opinions_request]
