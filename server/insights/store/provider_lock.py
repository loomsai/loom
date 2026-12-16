"""Cross-process serialization of short operator-configuration writes."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from uuid import uuid4

from server.core import leases
from server.core.ch import sequential_reads
from server.core.provider_process import process_identity
from server.core.repo_base import _default_client
from server.insights.store.provider_participants import ONE_SQL, running_queries

LOCK_NAME = "provider_configuration"
LOCK_TTL_S = 60


async def _participant(holder: str) -> tuple[str, bool | None]:
    """The holder's participant id, and whether that participant retired or its
    heartbeat expired; None when it has no row. Read in order."""
    participant = holder.split("/", 1)[0]
    with sequential_reads():
        row = await _default_client().query_one(ONE_SQL, {"id": participant})
    if row is None:
        return participant, None
    return participant, row["state"] == "retired" or bool(row["expired"])


async def holder_stopped(holder: str) -> bool:
    """The holder's participant retired, or its heartbeat expired, and no query
    tagged with its id still runs. A holder with no participant row never counts
    as stopped: `loom provider-lock clear`.
    An expired lease alone is no proof: a paused holder may resume and write."""
    participant, stopped = await _participant(holder)
    if not stopped:
        return False
    return await running_queries(participant) == 0


async def clear_holder(holder: str) -> str:
    """`cleared`, `absent` (the lock is free or held by someone else), `live` (it
    renewed within its TTL or its participant heartbeats) or `running` (a query tagged
    with its id still runs). A holder with no participant row is cleared: the operator
    confirmed its process stopped."""
    lock = await leases.holder_row(LOCK_NAME)
    if lock is None or lock.holder != holder:
        return "absent"
    if not lock.stale:
        return "live"
    participant, stopped = await _participant(holder)
    if stopped is False:
        return "live"
    if await running_queries(participant) != 0:
        return "running"
    await leases.release_as(LOCK_NAME, holder)
    return "cleared"


class ConfigurationLockUnavailable(RuntimeError):
    """The shared configuration lock could not be acquired."""


@asynccontextmanager
async def configuration_lock(
    *, wait_s: float = 5, on_wait: Callable[[str], None] | None = None
) -> AsyncIterator[leases.Lease]:
    """Hold the provider configuration's lease for the block; once it is lost the
    block is cancelled (`leases.LeaseLost`). `on_wait` hears each holder it waits on.

    Never a process-local lock: two containers could then overwrite one another's
    keys after both passed an expected-version check. An expired key is taken only
    from a holder whose process stopped. Validation is performed before entering
    this short critical section.
    """
    try:
        lease = await leases.take(
            LOCK_NAME,
            ttl_s=LOCK_TTL_S,
            wait_s=wait_s,
            poll_s=0.5,
            poll_max_s=5.0,
            holder=f"{process_identity()}/{uuid4()}",
            may_take_over=holder_stopped,
            on_wait=on_wait,
        )
    except Exception as e:
        raise ConfigurationLockUnavailable("provider_configuration_lock_unavailable") from e
    if lease is None:
        raise ConfigurationLockUnavailable("provider_configuration_lock_unavailable")
    async with lease.renewed():
        yield lease
