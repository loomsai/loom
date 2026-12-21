"""The `ops` operations the registry serves; wire models are in models_ops.py."""

from __future__ import annotations

from server.insights.api.models_ops import (
    OpsCapabilitiesInput,
    OpsCapabilitiesOutput,
    OpsHealthInput,
    OpsHealthOutput,
    OpsIncidentsInput,
    OpsIncidentsOutput,
    ProjectionFailureListInput,
    ProjectionFailureListOutput,
    ProjectionFailureResolveInput,
    ProjectionFailureResolveOutput,
    ProjectionFailureRetryInput,
    ProjectionFailureRetryOutput,
)
from server.insights.app.incidents import handle_ops_incidents
from server.insights.app.ops import (
    capabilities_resume,
    handle_ops_capabilities,
    handle_ops_health,
    handle_projection_failures_list,
    handle_projection_failures_resolve,
    handle_projection_failures_retry,
)
from server.operations.base import Operation, Role
from server.operations.reply_shape import ReplyShape

ops_capabilities = Operation(
    name="ops.capabilities",
    input_model=OpsCapabilitiesInput,
    output_model=OpsCapabilitiesOutput,
    handler=handle_ops_capabilities,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    skip_namespace_authz=True,
    deployment_scoped=True,
    # Over MCP the whole catalogue is past the transport ceiling: a cut names the call
    # that lists the ops after the last one kept.
    reply_shape=ReplyShape(
        kind="items",
        paths=("ops",),
        resume=capabilities_resume,
        resume_field=("next_cursor", "cursor"),
    ),
)


ops_health = Operation(
    name="ops.health",
    input_model=OpsHealthInput,
    output_model=OpsHealthOutput,
    handler=handle_ops_health,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=False,
    skip_namespace_authz=True,
)


# Any caller polls it to tell a Loom incident from an empty answer: a viewer anywhere in
# the org, a scoped token on its best namespace role.
ops_incidents = Operation(
    name="ops.incidents",
    maturity="experimental",
    input_model=OpsIncidentsInput,
    output_model=OpsIncidentsOutput,
    handler=handle_ops_incidents,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    skip_namespace_authz=True,
    deployment_scoped=True,
)


projection_failures_list = Operation(
    name="ops.projection_failures.list",
    maturity="experimental",
    input_model=ProjectionFailureListInput,
    output_model=ProjectionFailureListOutput,
    handler=handle_projection_failures_list,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=False,
    skip_namespace_authz=True,
)

projection_failures_resolve = Operation(
    name="ops.projection_failures.resolve",
    maturity="experimental",
    input_model=ProjectionFailureResolveInput,
    output_model=ProjectionFailureResolveOutput,
    handler=handle_projection_failures_resolve,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=True,
    skip_namespace_authz=True,
)

projection_failures_retry = Operation(
    name="ops.projection_failures.retry",
    maturity="experimental",
    input_model=ProjectionFailureRetryInput,
    output_model=ProjectionFailureRetryOutput,
    handler=handle_projection_failures_retry,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=True,
    skip_namespace_authz=True,
)


OPERATIONS = [
    ops_capabilities,
    ops_health,
    ops_incidents,
    projection_failures_list,
    projection_failures_resolve,
    projection_failures_retry,
]
