"""The write steps the knowledge records share: reports and corrections.

Each record is one versioned row per id. A write waits for the fleet, names its writer
from the token, takes the record's claim and inserts inside the write fence the table's
erasers take. The record passes what is its own: its fleet check, its lease name and its
store's insert.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from server.core import lease_writes, leases
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    ErasureRunningError,
    OverloadedError,
)
from server.knowledge.app.people import PersonUnresolved, folded_person, token_person
from server.memory.app.provenance import writer_actor
from server.memory.domain.provenance import source_class_for

# A record's changes are read-modify-write under its claim, one writer at a time.
CLAIM_TTL_S = 30.0  # not a setting: one change's bound, not a capacity
CLAIM_WAIT_S = 5.0  # not a setting: how long a second writer waits its turn


async def require_rollout(ready: Callable[[], Awaitable[bool]], what: str) -> None:
    """Refuse a write while `ready`, the record's own fleet check, says a live replica
    lacks the record's table or its erasure step. `what` names the record in the refusal."""
    if not await ready():
        raise OverloadedError(
            f"not every replica serves {what} yet; retry once the rollout is done",
            retry_after_s=30,
        )


def stamped(row: dict[str, Any], writer: str) -> dict[str, Any]:
    """The version with its writer stamped from the token, never the body: `actor` is the
    token's principal and `written_by` the person it stands for (`writer`, from `person`),
    whom a user erasure matches. With auth off `writer` is the identity's agent or '-'."""
    return {
        **row,
        "actor": writer_actor(writer),
        "written_by": writer,
        "source_class": source_class_for(default="asserted"),
    }


async def person(org: str) -> str:
    """The person the token stands for, folded onto one spelling; the token's own principal
    when no person stands behind it (an agent's own account); '' with auth off. An unfolded
    person is refused, never stored under a spelling that stops matching once it folds."""
    found, _ = token_person()
    if not found:
        return ""
    try:
        return await folded_person(org, found) or found
    except PersonUnresolved as e:
        if e.tied:
            raise AuthInsufficientError(
                "the directory ties the token to two accounts; the record needs one person"
            ) from e
        raise BackendUnavailableError("the directory could not be read; retry") from e


async def maintainer(org: str, namespace: str) -> bool:
    """Whether the caller administers the namespace now, as the gate decides it: a lowered
    grant ends an older token's admin claim. With auth off everyone does."""
    from server.auth.authz import row_in_scope
    from server.operations.base import Role

    return await row_in_scope(org, namespace, Role.ADMIN)


def claim(name: str) -> AbstractAsyncContextManager[bool]:
    """One writer of a record at a time, across replicas."""
    return leases.holding(name, ttl_s=CLAIM_TTL_S, wait_s=CLAIM_WAIT_S)


async def refuse_erased(org: str, namespace: str, started_s: int, people: set[str]) -> None:
    """Refuse while an erasure reaching one of `people`, or the namespace, is unfinished
    or has finished since `started_s`."""
    from server.knowledge.app.gaps import erasure_since

    reaching = {p for p in people if p and p != "-"}
    if await erasure_since(org, namespace, started_s, reaching):
        raise ErasureRunningError("an erasure reaching this record is running; retry after it")


async def fenced_insert(
    row: dict[str, Any],
    started_s: int,
    people: set[str],
    *,
    lease: str,
    insert: Callable[[dict[str, Any]], Awaitable[None]],
) -> None:
    """Insert a record version inside `lease`, the write fence the table's erasers take,
    refusing while an erasure reaching the record is unfinished or has finished since
    `started_s`. A send whose outcome is unknown keeps the fence until it settles, so an
    eraser never runs before it lands. `people`: everyone the version names and its writer."""
    async with lease_writes.fenced_many([lease], wait_s=CLAIM_WAIT_S) as uncertain:
        await refuse_erased(row["org"], row["namespace"], started_s, people)
        uncertain(True)
        await insert(row)
        uncertain(False)
