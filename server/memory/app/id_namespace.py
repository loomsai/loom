"""The namespace an op addressed by an org-wide memory id acts in, and the head it acts on."""

from __future__ import annotations

from typing import TYPE_CHECKING

from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.errors import ValidationError
from server.core.naming import WILDCARD_REFUSED
from server.operations.base import Role

if TYPE_CHECKING:
    from server.memory.store import MemoryRow


async def namespace_for_id(
    org: str, memory_id: str, role: Role = Role.VIEWER, *, strong: bool
) -> str | None:
    """The one namespace holding a live head of `memory_id` (restored namespaces keep the
    ids) that the caller reaches with `role`; None when it reaches none or several, or a
    holder's grant could not be read. `strong`: the holders are read current. The one
    it answers is noted for the call's ledger row (`request_work.note_row_namespace`)."""
    import server.memory.store as memory_repo
    from server.auth.authz import row_reach
    from server.auth.fail_closed import note_answered_unverified
    from server.core import request_work

    reachable: list[str] = []
    for ns in await memory_repo.namespaces_of_id(org, memory_id, strong=strong):
        verdict = await row_reach(org, ns, role)
        if verdict is None:
            note_answered_unverified()
            return None
        if verdict:
            reachable.append(ns)
    if len(reachable) != 1:
        return None
    request_work.note_row_namespace(org, reachable[0])
    return reachable[0]


def refuse_wildcard_row(namespace: str) -> None:
    """A row stored under `*` is read and erased, never revised: a write by id names no
    namespace the transports could refuse (`gates.wildcard_refusal`), so each writer by id
    calls this on the row's own namespace."""
    if namespace == "*":
        raise ValidationError(WILDCARD_REFUSED)


async def live_head_by_id(org: str, namespace: str, memory_id: str) -> MemoryRow | None:
    """The id's head in `namespace`, read current; None when it is gone or past its
    expiry, which a read by id does not filter."""
    import server.memory.store as memory_repo
    from server.identity.domain.read_scope import WHOLE_NAMESPACE

    row = await memory_repo.get_by_id(
        memory_id, org=org, namespace=namespace, fresh=True, strong=True, scope=WHOLE_NAMESPACE
    )
    expired = (
        row is not None
        and row.expires_at is not None
        and to_naive_utc(row.expires_at) <= naive_utc_now()
    )
    return None if expired else row
