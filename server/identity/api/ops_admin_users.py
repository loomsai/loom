"""The `admin.users` operations the registry serves; wire models are in models_admin_users.py."""

from __future__ import annotations

from server.identity.api.models_admin_users import (
    AdminUsersInput,
    AdminUsersOutput,
)
from server.identity.app.admin_users import handle_admin_users
from server.operations.base import Operation, Role

admin_users = Operation(
    name="admin.users",
    maturity="experimental",
    input_model=AdminUsersInput,
    output_model=AdminUsersOutput,
    handler=handle_admin_users,
    idempotent=True,
    # No replay: the answer depends on what the calling token may read, and each call
    # that names a restricted namespace the caller may read leaves its access row.
    replays=False,
    required_role=Role.ORG_ADMIN,
    audit=False,
    # An org-level listing: the role is the gate, and the handler leaves out the
    # restricted namespaces the caller may not read.
    skip_namespace_authz=True,
)


OPERATIONS: list[Operation] = [admin_users]
