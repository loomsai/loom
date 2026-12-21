"""The `org.issuers.*` operations: an org's admin registers, reads and removes the org's
own end-user token issuers. Wire models are in models_org_issuers.py."""

from __future__ import annotations

from typing import Any

from server.identity.api.models_org_issuers import (
    OrgIssuersDeleteInput,
    OrgIssuersDeleteOutput,
    OrgIssuersGetInput,
    OrgIssuersOutput,
    OrgIssuersSetInput,
)
from server.identity.app import org_issuers as h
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
        **kw,
    )


OPERATIONS: list[Operation] = [
    _op(
        "org.issuers.set",
        OrgIssuersSetInput,
        OrgIssuersOutput,
        h.handle_set,
        idempotent=True,
        audit=True,
        audit_subject=h.set_audit_subject,
    ),
    _op("org.issuers.get", OrgIssuersGetInput, OrgIssuersOutput, h.handle_get, idempotent=True),
    _op(
        "org.issuers.delete",
        OrgIssuersDeleteInput,
        OrgIssuersDeleteOutput,
        h.handle_delete,
        idempotent=True,
        audit=True,
    ),
]
