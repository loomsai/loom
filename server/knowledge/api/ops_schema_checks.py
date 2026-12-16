"""Operations over the wire models in `server.knowledge.api.models_schema_checks`."""

from __future__ import annotations

from server.knowledge.api.models_schema_checks import (
    SchemaCheckGetInput,
    SchemaCheckGetOutput,
    SchemaCheckListInput,
    SchemaCheckListOutput,
    SchemaCheckRunInput,
    SchemaCheckRunOutput,
    SchemaCheckSetInput,
    SchemaCheckSetOutput,
)
from server.knowledge.app.schema_checks import (
    handle_schema_checks_get,
    handle_schema_checks_list,
    handle_schema_checks_run,
    handle_schema_checks_set,
)
from server.operations.base import Operation, Role

schema_checks_set = Operation(
    name="knowledge.schema_checks.set",
    maturity="experimental",
    input_model=SchemaCheckSetInput,
    output_model=SchemaCheckSetOutput,
    handler=handle_schema_checks_set,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
)

# The result row is the record of a run, so the op is not audited. A run can take the
# source read's longest deadline (120 s) plus 15 s of Loom's own statements.
schema_checks_run = Operation(
    name="knowledge.schema_checks.run",
    maturity="experimental",
    input_model=SchemaCheckRunInput,
    output_model=SchemaCheckRunOutput,
    handler=handle_schema_checks_run,
    idempotent=False,
    required_role=Role.WRITER,
    audit=False,
    client_timeout_s=135,
)

schema_checks_get = Operation(
    name="knowledge.schema_checks.get",
    maturity="experimental",
    input_model=SchemaCheckGetInput,
    output_model=SchemaCheckGetOutput,
    handler=handle_schema_checks_get,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

schema_checks_list = Operation(
    name="knowledge.schema_checks.list",
    maturity="experimental",
    input_model=SchemaCheckListInput,
    output_model=SchemaCheckListOutput,
    handler=handle_schema_checks_list,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

OPERATIONS: list[Operation] = [
    schema_checks_set,
    schema_checks_run,
    schema_checks_get,
    schema_checks_list,
]
