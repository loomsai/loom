"""The `org.scim.*` operations: an org's admin issues and revokes the org's own SCIM token.
Wire models are in models_org_scim.py."""

from __future__ import annotations

from typing import Any

from server.identity.api.models_org_scim import (
    OrgScimIssueInput,
    OrgScimIssueOutput,
    OrgScimRevokeInput,
    OrgScimRevokeOutput,
)
from server.identity.app import org_scim as h
from server.operations.base import Operation, Role


def _op(name: str, inp: Any, out: Any, handler: Any, **kw: Any) -> Operation:
    # The admin of the org the input names, never a namespace's admin.
    return Operation(
        name=name,
        input_model=inp,
        output_model=out,
        handler=handler,
        required_role=Role.ORG_ADMIN,
        skip_namespace_authz=True,
        maturity="experimental",
        audit=True,
        **kw,
    )


OPERATIONS: list[Operation] = [
    # Each call issues another token. Its answer carries the token: the replay cache, the
    # diagnostics and the audit row keep no copy of it.
    _op(
        "org.scim.issue",
        OrgScimIssueInput,
        OrgScimIssueOutput,
        h.handle_issue,
        idempotent=False,
        replays=False,
        audit_subject=h.issue_audit_subject,
        retains_no_payload=True,
    ),
    _op(
        "org.scim.revoke",
        OrgScimRevokeInput,
        OrgScimRevokeOutput,
        h.handle_revoke,
        idempotent=True,
        audit_subject=h.revoke_audit_subject,
    ),
]
