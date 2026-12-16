"""The `code.repo_group.list` / `code.repo_group.set` / `code.repo_group.delete`
operations.

A group names namespaces only its handlers can authorize: list gates every member for
its caller, and set and delete need admin on every member. So the transport checks the
role alone (`skip_namespace_authz`), and a scoped token is gated on its best namespace
role rather than refused for naming no namespace (`deployment_scoped`), as for
`collection.create`. The edits are audited, which already says they write.
"""

from __future__ import annotations

from server.code.api.models_repo_groups import (
    CodeRepoGroupDeleteInput,
    CodeRepoGroupDeleteOutput,
    CodeRepoGroupListInput,
    CodeRepoGroupListOutput,
    CodeRepoGroupSetInput,
    CodeRepoGroupSetOutput,
)
from server.code.app.repo_groups import (
    group_audit_namespace,
    group_audit_subject,
    handle_code_repo_group_delete,
    handle_code_repo_group_list,
    handle_code_repo_group_set,
)
from server.operations.base import Operation, Role

OPERATIONS: list[Operation] = [
    Operation(
        name="code.repo_group.list",
        maturity="experimental",
        input_model=CodeRepoGroupListInput,
        output_model=CodeRepoGroupListOutput,
        handler=handle_code_repo_group_list,
        idempotent=True,
        required_role=Role.VIEWER,
        skip_namespace_authz=True,
        deployment_scoped=True,
    ),
    Operation(
        name="code.repo_group.set",
        maturity="experimental",
        input_model=CodeRepoGroupSetInput,
        output_model=CodeRepoGroupSetOutput,
        handler=handle_code_repo_group_set,
        idempotent=True,
        # Admin on every member, old and new, is checked by the handler.
        required_role=Role.VIEWER,
        audit=True,
        audit_subject=group_audit_subject,
        audit_namespace=group_audit_namespace,
        skip_namespace_authz=True,
        deployment_scoped=True,
    ),
    Operation(
        name="code.repo_group.delete",
        maturity="experimental",
        input_model=CodeRepoGroupDeleteInput,
        output_model=CodeRepoGroupDeleteOutput,
        handler=handle_code_repo_group_delete,
        idempotent=True,
        # Admin on every stored member is checked by the handler.
        required_role=Role.VIEWER,
        audit=True,
        audit_subject=group_audit_subject,
        audit_namespace=group_audit_namespace,
        skip_namespace_authz=True,
        deployment_scoped=True,
    ),
]
