"""The `org` retention operations the registry serves; wire models are in
models_org_retention.py."""

from __future__ import annotations

from server.identity.api.models_org_retention import (
    OrgRetentionInput,
    OrgRetentionOutput,
    OrgSetRetentionInput,
)
from server.identity.app.org_retention import handle_org_retention, handle_org_set_retention
from server.operations.base import Operation, Role

# Org-wide: the org admin of the org named, never a namespace's admin.
org_set_retention = Operation(
    name="org.set_retention",
    maturity="experimental",
    input_model=OrgSetRetentionInput,
    output_model=OrgRetentionOutput,
    handler=handle_org_set_retention,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=True,
    skip_namespace_authz=True,
)

org_retention = Operation(
    name="org.retention",
    maturity="experimental",
    input_model=OrgRetentionInput,
    output_model=OrgRetentionOutput,
    handler=handle_org_retention,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=False,
    skip_namespace_authz=True,
)


OPERATIONS: list[Operation] = [org_set_retention, org_retention]
