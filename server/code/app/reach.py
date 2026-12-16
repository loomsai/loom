"""The code namespaces of an org the caller reads, and those it maintains (admin on),
for the org-level code reads that scope every statement to them."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass

from server.auth.authz import row_reach
from server.auth.context import current_auth
from server.code.app import repos
from server.core import request_work
from server.observability import degradations
from server.operations.base import Role

# Admin checks in flight at once: an org-wide reader can read thousands of namespaces.
_ADMIN_CHECKS = 32


@dataclass(frozen=True, slots=True)
class CodeReach:
    readable: frozenset[str]
    admin: frozenset[str]


# The request's reach: (request bag, org, subject, reach). It holds the bag itself, never
# its id(), so a reused id cannot serve another request's reach.
_MEMO: ContextVar[tuple[object, str, str, CodeReach] | None] = ContextVar(
    "code_reach_memo", default=None
)


async def code_reach(org: str) -> CodeReach:
    """The readable code namespaces of `org` (`repos.readable_namespaces`) and the ones the
    caller holds admin on. A check that could not be verified counts as not admin and is
    noted. Memoised for the request (its work bag); never cached across requests, so a
    grant change is seen by the next request."""
    auth = current_auth()
    subject = str(getattr(auth, "subject", "") or "")
    bag = request_work.current()
    memo = _MEMO.get()
    if bag is not None and memo is not None and memo[0] is bag and memo[1:3] == (org, subject):
        return memo[3]
    readable = await repos.readable_namespaces(auth, org)
    gate = asyncio.Semaphore(_ADMIN_CHECKS)

    async def admin(ns: str) -> bool | None:
        async with gate:
            return await row_reach(org, ns, Role.ADMIN)

    verdicts = await asyncio.gather(*(admin(ns) for ns in readable))
    if None in verdicts:
        degradations.partial("identity", "code_reach_unverified")
    reach = CodeReach(
        readable=frozenset(readable),
        admin=frozenset(ns for ns, v in zip(readable, verdicts, strict=True) if v),
    )
    if bag is not None:
        _MEMO.set((bag, org, subject, reach))
    return reach
