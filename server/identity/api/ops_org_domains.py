"""The `org.domain.*` operations: an org's admin verifies, by a DNS TXT record, a mail
domain whose people join the org at their first platform sign-in, lists the org's, and
removes one. Wire models are in models_org_domains.py."""

from __future__ import annotations

from typing import Any

from server.identity.api.models_org_domains import (
    OrgDomainAddInput,
    OrgDomainAddOutput,
    OrgDomainListInput,
    OrgDomainListOutput,
    OrgDomainRemoveInput,
    OrgDomainRemoveOutput,
    OrgDomainVerifyInput,
    OrgDomainVerifyOutput,
)
from server.identity.app import org_domains as h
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
        idempotent=True,
        **kw,
    )


OPERATIONS: list[Operation] = [
    _op("org.domain.add", OrgDomainAddInput, OrgDomainAddOutput, h.handle_add),
    _op(
        "org.domain.verify",
        OrgDomainVerifyInput,
        OrgDomainVerifyOutput,
        h.handle_verify,
        audit=True,
    ),
    _op("org.domain.list", OrgDomainListInput, OrgDomainListOutput, h.handle_list),
    _op(
        "org.domain.remove",
        OrgDomainRemoveInput,
        OrgDomainRemoveOutput,
        h.handle_remove,
        audit=True,
    ),
]
