"""The SQL access operation the registry serves; wire models are in models_sql_access.py."""

from __future__ import annotations

from server.insights.api.models_sql_access import InsightsSqlAccessInput, InsightsSqlAccessOutput
from server.insights.app.sql_access import handle_insights_sql_access
from server.operations.base import Operation, Role

insights_sql_access = Operation(
    name="insights.sql_access",
    maturity="experimental",
    input_model=InsightsSqlAccessInput,
    output_model=InsightsSqlAccessOutput,
    handler=handle_insights_sql_access,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

OPERATIONS: list[Operation] = [insights_sql_access]
