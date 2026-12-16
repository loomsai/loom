"""The `usage` operations the registry serves; wire models are in models_usage.py."""

from __future__ import annotations

from server.insights.api.models_usage import UsageMonthInput, UsageMonthOutput
from server.insights.app.usage import handle_usage_month
from server.operations.base import Operation, Role

# A platform admin's read of every org's meters on the cell, on no namespace: its orgs are
# named in `orgs`, so the transport authorizes the caller in its own org. Its answer names
# other orgs' use, so the replay cache, filed under the caller's org, keeps none of it.
usage_month = Operation(
    name="usage.month",
    maturity="experimental",
    input_model=UsageMonthInput,
    output_model=UsageMonthOutput,
    handler=handle_usage_month,
    idempotent=True,
    required_role=Role.PLATFORM_ADMIN,
    skip_namespace_authz=True,
    replays=False,
    audit=False,
)

OPERATIONS: list[Operation] = [usage_month]
