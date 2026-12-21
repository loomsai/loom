"""Registrations (`loom.live_sources`) as every live path reads and writes them.

A read takes the newest row of a registration from a per-process cache of 5 s, which a
write of this process clears and another process's write reaches within that time. A
write holds the namespace's registration claim (`writing`), re-reads its head there with
`fresh=True`, and goes through `write`, the one write path of both live tables: under the
org's writer fence, which the namespace erasure takes too, and refused while an erasure of
the namespace runs or has run since the write started.

`vet` is the one vetting of a registration host: item 1 of every engine's checklist and
`pin` call it, so a host listed in `live_private_hosts` is the only one that may resolve
to a private or loopback address, and no host ever reaches a link-local or metadata one.
It is also the one call for which the outbound host check lists the hosts of the org's
sources whose spec is approved (`server/live/app/egress_hosts.py`).

`serving_state` is the one rule of whether a registration answers: the broker's classify
step and every listed row read it, so the two never disagree.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from server.auth import machines
from server.core import lease_writes, leases
from server.core.ch import get_client
from server.core.datetimes import as_aware_utc, naive_utc_now_ms
from server.core.errors import OverloadedError
from server.core.hosts import vet_host
from server.core.ttl_cache import MISS, TtlCache
from server.live.domain.model import (
    LegFailure,
    Limits,
    Registration,
    ServingState,
    SourceRow,
    Spec,
    instant,
)
from server.live.store import sources, specs
from server.memory.app.provenance import writer_actor
from server.settings import settings


@dataclass(frozen=True, slots=True)
class Pinned:
    """A registration host vetted for one connection: the address to connect to, or the
    refusal ("" when vetted)."""

    host: str
    address: str
    refusal: str


# not a setting: how long another process's write may take to reach this one's reads
_HEAD_TTL_S: Final = 5.0
_HEADS: TtlCache[tuple[str, str, str], SourceRow | None] = TtlCache(
    _HEAD_TTL_S, name="live.registration_heads", maxsize=10_000
)
_ROWS: TtlCache[tuple[str, tuple[str, ...]], tuple[SourceRow, ...]] = TtlCache(
    _HEAD_TTL_S, name="live.registration_rows", maxsize=1_000
)
_PINS: TtlCache[tuple[str, int, str], Pinned] = TtlCache(
    _HEAD_TTL_S, name="live.registration_pins", maxsize=10_000
)
# Approved specs by registration and digest, kept as long as a head.
_SPECS: TtlCache[tuple[str, str, str, str], Spec | None] = TtlCache(
    _HEAD_TTL_S, name="live.spec_reads", maxsize=1_000
)
# A worker's or `loom secrets reseal`'s write wait for the namespace's claim, which a write
# holds only for its head read and its insert.
# not a setting: a protocol bound, alike on every deployment
WRITE_WAIT_S: Final = 5.0
# not a setting: a claim outlives a write that holds it by far
_CLAIM_TTL_S: Final = 30


async def row(org: str, namespace: str, name: str, *, fresh: bool = False) -> SourceRow | None:
    """The registration's newest row, a removed one included; None when none was written.
    `fresh` reads the store, as every write does under the claim. A store error raises."""
    key = (org, namespace, name)
    if not fresh and (hit := _HEADS.get(key, MISS)) is not MISS:
        return hit
    started = time.monotonic()
    found = await sources.head(org, namespace, name)
    out = None if found is None else SourceRow.of(found)
    _HEADS.put(key, out, started=started)
    return out


async def head(org: str, namespace: str, name: str, *, fresh: bool = False) -> Registration | None:
    """The registration as a leg sees it; None when missing or removed."""
    found = await row(org, namespace, name, fresh=fresh)
    return None if found is None or found.deleted else found.registration()


async def leg_row(reg: Registration) -> SourceRow:
    """A runner's read of the row `reg` was resolved from: a missing or removed row, or
    one another write has since replaced, refuses the leg."""
    found = await row(reg.org, reg.namespace, reg.source_name)
    if (
        found is None
        or found.deleted
        or found.source_id != reg.source_id
        or found.generation != reg.generation
    ):
        raise LegFailure("unavailable", "registration_refused", breaker=False)
    return found


async def rows(org: str, namespaces: Sequence[str]) -> list[SourceRow]:
    """The live registrations of `namespaces`, in key order, in one statement."""
    key = (org, tuple(sorted(set(namespaces))))
    if (hit := _ROWS.get(key)) is not None:
        return list(hit)
    started = time.monotonic()
    found = tuple(SourceRow.of(r) for r in await sources.rows_of(org, key[1]))
    _ROWS.put(key, found, started=started)
    return list(found)


async def ready_rows(*, after: tuple[str, str, str] | None, limit: int) -> list[SourceRow]:
    """Every org's ready registrations with an approved spec, by key, after the cursor
    `after`: a worker's read."""
    return [SourceRow.of(r) for r in await sources.ready_after(after, limit)]


async def active_spec(reg: Registration) -> Spec | None:
    """The approved spec of `reg`, kept 5 s by its digest; None with none approved or
    none whole under its digest. A store error raises."""
    if not reg.active_spec:
        return None
    key = (reg.org, reg.namespace, reg.source_name, reg.active_spec)
    if (hit := _SPECS.get(key, MISS)) is not MISS:
        return hit
    started = time.monotonic()
    found = await specs.read(*key)
    _SPECS.put(key, found, started=started)
    return found


def serving_state(
    reg: Registration | SourceRow, now: datetime
) -> tuple[ServingState, datetime | None]:
    """Whether `reg` answers at `now`, and until when its last passing check stands
    (`check_expires_at`: that check plus `live_registration_check_max_age_s`; None with no
    passing check). A pending or refused registration reads its check state, any state
    this build does not know reads refused, and a ready one past its check's age, or with
    no passing check, reads `stale`."""
    if isinstance(reg, SourceRow):
        state, passed = reg.check_state, instant(reg.check_ok_at)
    else:
        state, passed = reg.state, reg.check_ok_at
    expires = (
        None
        if passed is None
        else passed + timedelta(seconds=settings.live_registration_check_max_age_s)
    )
    if state != "ready":
        return ("pending" if state == "pending" else "refused"), expires
    if expires is None or as_aware_utc(now) >= as_aware_utc(expires):
        return "stale", expires
    return "ready", expires


async def limits_for(org: str, namespace: str, name: str) -> Limits:
    found = await head(org, namespace, name)
    return found.limits if found is not None else Limits()


async def vet(org: str, host: str) -> tuple[str, str]:
    """(refusal, address) of a registration host of `org`, the refusal naming no
    address. `host` is spelled as `ascii_host` spells it, as the add input stores every
    host and as `live_private_hosts` lists them."""
    return await vet_host(
        host,
        private_listed=host in settings.live_private_host_set(),
        name_address=False,
        live_org=org,
    )


async def pin(source: SourceRow, host: str | None = None) -> Pinned:
    """`host` (the registration's own by default) vetted again, kept 5 s for the
    registration's generation."""
    h = source.host if host is None else host
    key = (source.source_id, source.generation, h)
    if (hit := _PINS.get(key)) is not None:
        return hit
    started = time.monotonic()
    refusal, address = await vet(source.org, h)
    out = Pinned(h, address, refusal)
    _PINS.put(key, out, started=started)
    return out


async def approved_hosts(ch: Any = None) -> dict[str, frozenset[str]]:
    """Per org, the hosts of its registrations whose approved spec passed its golden
    check on the target they name now."""
    return await sources.approved_hosts(ch=ch)


async def require_fleet() -> None:
    """Refuse a registration write until every live replica runs the live source tables,
    so no build that cannot erase them meets a row."""
    await machines.require_fleet(get_client(), sources.M_LV_SOURCES)


def invalidate(org: str, namespace: str, name: str) -> None:
    _HEADS.pop((org, namespace, name))
    _ROWS.pop_where(lambda k, _: k[0] == org and namespace in k[1])


@asynccontextmanager
async def writing(org: str, namespace: str, *, wait_s: float = 0.0) -> AsyncIterator[None]:
    """Hold the claim that orders every write of the namespace's registrations. An
    admin's write refuses at once while another holds it; a worker's write waits up to
    `WRITE_WAIT_S`, since the namespace's registrations share the claim."""
    async with leases.holding(
        f"live.sources/{org}/{namespace}", ttl_s=_CLAIM_TTL_S, wait_s=wait_s
    ) as held:
        if not held:
            raise OverloadedError("live sources are being changed", retry_after_s=1)
        yield


async def write(
    org: str,
    namespace: str,
    started: int,
    *,
    source: dict[str, Any] | None = None,
    specs: Sequence[dict[str, Any]] = (),
) -> None:
    """Write a registration row and its spec rows, inside `writing(org, namespace)`.
    Refused with ERASURE_RUNNING while an erasure of the namespace runs or has run since
    `started` (epoch seconds)."""
    # Imported here: the live plane loads no knowledge module at import time.
    from server.knowledge.app.record_writes import refuse_erased

    async with lease_writes.fenced(f"live_sources.writer/{org}") as uncertain:
        await refuse_erased(org, namespace, started, set())
        uncertain(True)
        if specs:
            await sources.insert_specs(specs)
        if source is not None:
            await sources.insert(source)
        uncertain(False)
    if source is not None:
        invalidate(org, namespace, str(source["source_name"]))


async def write_next(
    cur: SourceRow | dict[str, Any],
    started: int,
    *,
    specs: Sequence[dict[str, Any]] = (),
    **changes: Any,
) -> dict[str, Any]:
    """Write the next version of `cur` with `changes`, stamped with the writer and the
    time unless `changes` name them, and `specs` with that version: every spec row is
    written beside a registration row whose version passes all before it, so a spec row
    always replaces the one its key held. The row written."""
    base = cur.columns() if isinstance(cur, SourceRow) else dict(cur)
    org, namespace, name = base["org"], base["namespace"], base["source_name"]
    version = await sources.next_version(org, namespace, name)
    out = {
        **base,
        "actor": writer_actor("explicit"),
        "updated_at": naive_utc_now_ms(),
        **changes,
        "version": version,
    }
    stamped = [{**r, "version": version} for r in specs]
    await write(org, namespace, started, source=out, specs=stamped)
    return out
