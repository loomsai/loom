"""The `person.alias_*` operations: an org admin enters or removes a person's email alias,
and the person starts its proof. Wire models are in models_aliases.py."""

from __future__ import annotations

from server.identity.api.models_aliases import (
    AliasAddInput,
    AliasAddOutput,
    AliasConfirmInput,
    AliasConfirmOutput,
    AliasRemoveInput,
    AliasRemoveOutput,
)
from server.identity.app import person_aliases as h
from server.operations.base import Operation, Role

OPERATIONS: list[Operation] = [
    Operation(
        name="person.alias_add",
        input_model=AliasAddInput,
        output_model=AliasAddOutput,
        handler=h.handle_add,
        required_role=Role.ORG_ADMIN,
        skip_namespace_authz=True,
        maturity="experimental",
        idempotent=True,
        audit=True,
    ),
    Operation(
        name="person.alias_remove",
        input_model=AliasRemoveInput,
        output_model=AliasRemoveOutput,
        handler=h.handle_remove,
        required_role=Role.ORG_ADMIN,
        skip_namespace_authz=True,
        maturity="experimental",
        idempotent=True,
        audit=True,
    ),
    # Any member of the org reaches the handler, which answers only the person's own
    # sign-in session. The ticket it answers starts a proof that writes the alias verified,
    # so it is no read a client may approve on its own; no replay keeps it.
    Operation(
        name="person.alias_confirm",
        input_model=AliasConfirmInput,
        output_model=AliasConfirmOutput,
        handler=h.handle_confirm,
        required_role=Role.VIEWER,
        skip_namespace_authz=True,
        maturity="experimental",
        idempotent=True,
        replays=False,
        writes=True,
    ),
]
