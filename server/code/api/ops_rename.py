"""The `code.rename_plan` operation."""

from __future__ import annotations

from server.code.api.models_rename import CodeRenamePlanInput, CodeRenamePlanOutput
from server.code.app.rename.handler import handle_code_rename_plan
from server.operations.base import Operation, Role

OPERATIONS: list[Operation] = [
    Operation(
        name="code.rename_plan",
        maturity="experimental",
        # changed_paths describes the caller's checkout: a client fills it, not the agent
        session_content=True,
        input_model=CodeRenamePlanInput,
        output_model=CodeRenamePlanOutput,
        handler=handle_code_rename_plan,
        idempotent=True,
        required_role=Role.VIEWER,
    ),
]
