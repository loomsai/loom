"""Operations over the wire models in `server.memory.api.models_stewardship`."""

from __future__ import annotations

from server.memory.api.models_stewardship import (
    StewardshipAssignInput,
    StewardshipAssignOutput,
    StewardshipGetInput,
    StewardshipGetOutput,
    StewardshipListInput,
    StewardshipListOutput,
    StewardshipReviewInput,
    StewardshipReviewOutput,
)
from server.memory.app.stewardship import (
    handle_stewardship_assign,
    handle_stewardship_get,
    handle_stewardship_list,
    handle_stewardship_review,
)
from server.operations.base import Operation, Role

stewardship_assign = Operation(
    name="stewardship.assign",
    maturity="experimental",
    input_model=StewardshipAssignInput,
    output_model=StewardshipAssignOutput,
    handler=handle_stewardship_assign,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
)

stewardship_review = Operation(
    name="stewardship.review",
    maturity="experimental",
    input_model=StewardshipReviewInput,
    output_model=StewardshipReviewOutput,
    handler=handle_stewardship_review,
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
)

stewardship_list = Operation(
    name="stewardship.list",
    maturity="experimental",
    input_model=StewardshipListInput,
    output_model=StewardshipListOutput,
    handler=handle_stewardship_list,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

stewardship_get = Operation(
    name="stewardship.get",
    maturity="experimental",
    input_model=StewardshipGetInput,
    output_model=StewardshipGetOutput,
    handler=handle_stewardship_get,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)


OPERATIONS: list[Operation] = [
    stewardship_assign,
    stewardship_review,
    stewardship_list,
    stewardship_get,
]
