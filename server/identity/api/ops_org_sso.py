"""The `org.sso.*` operations: an org's admin connects, reads and removes the org's own
OIDC sign-in connection. Wire models are in models_org_sso.py."""

from __future__ import annotations

from typing import Any

from server.identity.api.models_org_sso import (
    OrgSsoDeleteInput,
    OrgSsoDeleteOutput,
    OrgSsoGetInput,
    OrgSsoOutput,
    OrgSsoSetInput,
    OrgSsoSetOutput,
)
from server.identity.app import org_sso as h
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
    # The input carries the client secret: the replay cache, the diagnostics and the
    # audit row keep no copy of it.
    _op(
        "org.sso.set",
        OrgSsoSetInput,
        OrgSsoSetOutput,
        h.handle_set,
        idempotent=True,
        replays=False,
        audit=True,
        audit_subject=h.set_audit_subject,
        retains_no_payload=True,
    ),
    _op("org.sso.get", OrgSsoGetInput, OrgSsoOutput, h.handle_get, idempotent=True),
    _op(
        "org.sso.delete",
        OrgSsoDeleteInput,
        OrgSsoDeleteOutput,
        h.handle_delete,
        idempotent=True,
        audit=True,
    ),
]
