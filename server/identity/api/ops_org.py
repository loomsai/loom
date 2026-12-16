"""The `org.*` operations: a platform admin creates, reads, lists, renames, suspends and
deletes the orgs in the org directory: the router's, or with no router under the ClickHouse
authority the deployment's own. Wire models are in models_org.py."""

from __future__ import annotations

from typing import Any

from server.identity.api.models_org import (
    Org,
    OrgClaimed,
    OrgCreateInput,
    OrgDeleteInput,
    OrgGetInput,
    OrgListInput,
    OrgListOutput,
    OrgUpdateInput,
)
from server.identity.app import orgs as h
from server.operations.base import Operation, Role


def _op(name: str, inp: Any, out: Any, handler: Any, **kw: Any) -> Operation:
    # Every one is a platform admin's, on no namespace, and names its target in `name`, so
    # the transport authorizes it in the caller's own org.
    return Operation(
        name=name,
        input_model=inp,
        output_model=out,
        handler=handler,
        required_role=Role.PLATFORM_ADMIN,
        skip_namespace_authz=True,
        maturity="experimental",
        **kw,
    )


OPERATIONS: list[Operation] = [
    # The directory answers a resent create with the org it made, at any age, so the
    # replay cache keeps no copy filed under the caller's org. Its answer carries the owner
    # claim, a secret.
    _op(
        "org.create",
        OrgCreateInput,
        OrgClaimed,
        h.handle_create,
        idempotent=True,
        replays=False,
        audit=True,
        retains_no_payload=True,
    ),
    _op("org.get", OrgGetInput, Org, h.handle_get, idempotent=True),
    _op("org.list", OrgListInput, OrgListOutput, h.handle_list, idempotent=True),
    # At a version: a resend after a lost answer is refused as stale, never applied twice.
    _op(
        "org.update",
        OrgUpdateInput,
        OrgClaimed,
        h.handle_update,
        idempotent=True,
        replays=False,
        audit=True,
        retains_no_payload=True,
    ),
    # A resend of a delete answers the deletion under way, never a second one.
    _op(
        "org.delete",
        OrgDeleteInput,
        Org,
        h.handle_delete,
        idempotent=True,
        replays=False,
        audit=True,
    ),
]
