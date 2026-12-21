"""Each org's in-flight requests in this process, capped at its share of
LOOM_TENANT_MAX_CONCURRENT_REQUESTS and, unless the org has its own cap, never below
LOOM_TENANT_MIN_IN_FLIGHT_PER_PROCESS, and its held calls, capped at its share of
LOOM_TENANT_MAX_CONCURRENT_HELD. The transports hold a slot from a call's early rate charge
until it ends (`hold`); a call whose token names no org takes its slot once authorized. A
route outside the op registry that does comparable work (an upload) holds one around its
own. A slot is of the kind the request holds in the process pools (`server.core.admission`):
a held call (a stream route, an assistant answer, a long-poll moved by `hold_long_poll`)
counts against the held cap, so agents waiting on their inboxes never take their org's
request slots. An org's own request cap, a `tenant.inflight` runtime override
(/v1/admin/tenant_inflight.set), replaces the formula for that org on every process, held
to the request pool less its tenant reserve (`server.core.tenant_pool`); its held cap stays
the formula's. Holding a slot makes the org the request's tenant key: what the request
holds in the process pools counts as the org's (`admission.identify`), and so do its
ClickHouse statements and Postgres connections.

Each org's requests scanning memory vectors in this process, capped the same way at its
share of LOOM_MEMORY_SEARCH_ORG_VECTOR_SLOTS (`vector_scan`). A request holds one slot while
any of its memory vector scans runs, however many run at once: the request's scans
(`_RequestScans`, bound by `hold` at the op boundary) share it, sibling searches of one
request included. Between its scans a request holds none, and only its first scan of each
org can be refused: a search refused halfway would throw away the scans it already ran, so a
request admitted once takes the slot again over the cap. A request scanning two orgs takes a
slot of each. A scan outside a request (a worker's, or one a task of the request runs after
the request ended) is not capped; inside an outer request it counts on the outer one. A
nested request (an assistant's tool call) shares the admission of the request it runs
inside: it takes no in-flight slot, so an answer admitted once is not refused at a later
tool call, and takes its own scan slot while it scans. One caller holds a slot across a
whole search: `code.ask`'s memory enrichment, on the asking org, as the bound org's scans in
it run uncounted.

Under the Postgres authority an org's search statements are counted across the cell instead
(`server.core.scan_slots`): `vector_scan` and `check_vector_scan` count and refuse nothing,
and `admit_vector_scans` only marks the request admitted, so a later claim of its scans
waits for a slot rather than answering 429. A search outside a request is counted there too,
and its claims wait for a slot in the same way (`admitted`)."""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from server.core import admission, pg, tenant_pool
from server.core import runtime_overrides as ro
from server.core.errors import RateLimitedError
from server.core.listed_names import quoted_name
from server.settings import settings

log = logging.getLogger("loom.tenant_slots")

# Requests each org has running in this process (org -> count).
_IN_FLIGHT: dict[str, int] = {}
# Held calls each org has running in this process (org -> count).
_HELD: dict[str, int] = {}
# Requests each org has scanning memory vectors in this process (org -> count).
_VECTOR_SCANS: dict[str, int] = {}
_SCANNING = "requests scanning memory vectors"
# org -> its own request cap per process, from loom.runtime_overrides.
_inflight_overrides: dict[str, int] = {}
# Override keys already reported as unusable: said once each.
_unusable: set[tuple[str, ...]] = set()


class _RequestScans:
    """One request's vector scans running now per org, the orgs a scan of the request was
    admitted for, whether the request ended, and the request it runs inside."""

    __slots__ = ("active", "admitted", "ended", "outer")

    def __init__(self, outer: _RequestScans | None) -> None:
        self.active: dict[str, int] = {}
        self.admitted: set[str] = set()
        self.ended = False
        self.outer = outer


# The request's scans: every task the request starts sees the same object.
_REQUEST_SCANS: contextvars.ContextVar[_RequestScans | None] = contextvars.ContextVar(
    "loom_request_scans", default=None
)


def process_share(configured: int) -> int:
    """This process's share of a deployment-wide cap, divided the way the rate limits are
    (replicas × web workers, at least 1); 0 = no cap."""
    if configured <= 0:
        return 0
    from server.core.ratelimit import effective_divisor

    return max(1, configured // effective_divisor(shared=False))


def adopt(snapshot: ro.Snapshot) -> None:
    """Take the orgs' own request caps of a `runtime_overrides.load()` snapshot; a row that
    is not `{"per_process": n}` with n >= 1 for one org is skipped with one warning."""
    global _inflight_overrides
    caps: dict[str, int] = {}
    for key, value in snapshot.get(ro.TENANT_INFLIGHT, {}).items():
        try:
            (org,) = key
            n = value["per_process"]
            if type(n) is not int or n < 1:
                raise ValueError(f"{value!r}")
        except (TypeError, ValueError, KeyError) as e:
            if key not in _unusable:
                _unusable.add(key)
                log.warning("tenant.inflight override %r is not usable (%s); skipped", key, e)
            continue
        caps[org] = n
    _inflight_overrides = caps


def set_inflight_cap(org: str, per_process: int) -> None:
    _inflight_overrides[org] = per_process


def clear_inflight_cap(org: str) -> None:
    _inflight_overrides.pop(org, None)


def inflight_cap(org: str) -> int:
    """`org`'s own request cap when an override sets one, at most the request pool less
    its tenant reserve, so no override lets one org into the reserve. Else this process's
    share of LOOM_TENANT_MAX_CONCURRENT_REQUESTS, at least
    LOOM_TENANT_MIN_IN_FLIGHT_PER_PROCESS; 0 = no cap. The floor bounds only how many run
    at once: the org and subject rate tiers bound their rate across the deployment."""
    own = _inflight_overrides.get(org)
    if own is not None:
        most = admission.unreserved(admission.REQUESTS)
        return min(own, most) if most else own
    return default_inflight_cap()


def default_inflight_cap() -> int:
    """The request cap of an org with none of its own: this process's share of
    LOOM_TENANT_MAX_CONCURRENT_REQUESTS, at least LOOM_TENANT_MIN_IN_FLIGHT_PER_PROCESS;
    0 = no cap."""
    share = process_share(int(settings.tenant_max_concurrent_requests))
    return max(int(settings.tenant_min_in_flight_per_process), share) if share else 0


def held_cap() -> int:
    """This process's share of LOOM_TENANT_MAX_CONCURRENT_HELD; 0 = no cap. No floor above
    one: each held call re-reads ClickHouse while it waits, so the count across the
    deployment is what bounds an org's load on it."""
    return process_share(int(settings.tenant_max_concurrent_held))


def vector_scan_cap() -> int:
    """This process's share of LOOM_MEMORY_SEARCH_ORG_VECTOR_SLOTS; 0 = no cap."""
    return process_share(int(settings.memory_search_org_vector_slots))


def _refuse_when_full(slots: dict[str, int], org: str, cap: int, what: str) -> None:
    """RateLimitedError (429 RATE_LIMITED) when `org`'s `cap` slots in `slots` are all in
    use; a `cap` of 0 refuses nothing."""
    if cap and slots.get(org, 0) >= cap:
        raise RateLimitedError(
            f"org {quoted_name(org)} already has {cap} {what} on this server; retry shortly",
            retry_after_s=1,
        )


def _give_back(slots: dict[str, int], org: str) -> None:
    left = slots[org] - 1
    if left > 0:
        slots[org] = left
    else:
        del slots[org]


def _take(slots: dict[str, int], org: str) -> None:
    slots[org] = slots.get(org, 0) + 1


class _Slot:
    """The running request's tenant slot: its org, the counts it is in (None when its cap
    is 0) and the counts it goes back to as a request (`to_request`)."""

    __slots__ = ("counts", "org", "request_counts")

    def __init__(self, org: str, counts: dict[str, int] | None) -> None:
        self.org = org
        self.counts = counts
        self.request_counts = counts

    def move(self, counts: dict[str, int] | None) -> None:
        if counts is not None:
            _take(counts, self.org)
        if self.counts is not None:
            _give_back(self.counts, self.org)
        self.counts = counts


_SLOT: contextvars.ContextVar[_Slot | None] = contextvars.ContextVar(
    "loom_tenant_slot", default=None
)


@contextmanager
def hold(org: str | None) -> Iterator[None]:
    """Hold one of `org`'s slots until the block ends, however it ends. A held call
    (`admission.HELD`) takes a held slot, any other request an in-flight one. A request
    nested in an admitted one or with no org takes none, and a share whose cap is 0 counts
    none. The request's vector-scan count starts in every case. RateLimitedError (429
    RATE_LIMITED) when that share is all in use; ServerBusyError (429 SERVER_BUSY) when a
    process pool's tenant reserve refuses the org what the request holds there."""
    # Set back by value, not by token: a streamed answer may end the block in another
    # context than the one it started in.
    outer = _REQUEST_SCANS.get()
    scans = _RequestScans(outer)
    running = _request_scans()
    if running is not None:
        # A nested request (an assistant's tool call) shares the admission of the request it
        # runs inside: an answer admitted once is not refused at a later tool call.
        scans.admitted = running.admitted
    _REQUEST_SCANS.set(scans)
    try:
        # A held call (a stream route, an assistant answer) counts against the held cap.
        inside = admission.current()
        held = inside is not None and inside.slot == admission.HELD
        # A request made inside an admitted one (`admission.Admission.nested`) runs in the
        # outer request's slot and takes none of its own.
        if not org or (inside is not None and inside.nested):
            yield
            return
        counts, cap = (_HELD, held_cap()) if held else (_IN_FLIGHT, inflight_cap(org))
        # With no cap the org is counted nowhere, but the slot is still set, so a long-poll
        # that `to_held` moves counts against the held cap.
        counted = counts if cap > 0 else None
        if counted is not None:
            _refuse_when_full(
                counted, org, cap, "held calls running" if held else "requests running"
            )
        if inside is not None:
            inside.identify(org)
        if counted is not None:
            _take(counted, org)
        slot = _Slot(org, counted)
        outer_slot = _SLOT.get()
        _SLOT.set(slot)
        outer_key = tenant_pool.set_key(org)
        try:
            yield
        finally:
            _SLOT.set(outer_slot)
            tenant_pool.set_key(outer_key)
            slot.move(None)
    finally:
        # A task the request started and did not join keeps this object, as does the
        # starting context when the block ended in another: their scans then count on the
        # outer request, or run as a worker's do when there is none.
        scans.ended = True
        _REQUEST_SCANS.set(outer)


def hold_until_answered(org: str | None) -> None:
    """Hold one of `org`'s held slots until the running request's answer has been sent
    (its admission's release in `server.transport.body_limit`), for a route that returns
    its stream before streaming it (task.watch, knowledge.download), and make the org the
    request's tenant key. RateLimitedError (429 RATE_LIMITED) when the org's held share is
    all in use, ServerBusyError (429 SERVER_BUSY) when the held pool's tenant reserve
    refuses it. Outside an admitted request nothing is counted."""
    running = admission.current()
    if not org or running is None or running.nested:
        return
    cap = held_cap()
    if cap > 0:
        _refuse_when_full(_HELD, org, cap, "held calls running")
    running.identify(org)
    tenant_pool.set_key(org)
    if cap > 0:
        _take(_HELD, org)
        running.on_release(lambda: _give_back(_HELD, org))


def to_held() -> bool:
    """Move the running request from the request pools to the held pools: its process slot
    and its org's slot, both or neither. Declined, leaving it a request, when either held
    pool is full. True when it moved."""
    running = admission.current()
    if running is None or running.slot != admission.REQUESTS:
        return False
    slot = _SLOT.get()
    cap = held_cap()
    if slot is not None and cap and _HELD.get(slot.org, 0) >= cap:
        return False
    if not running.hold():
        return False
    if slot is not None:
        slot.move(_HELD)
    return True


def to_request() -> None:
    """Move a call `to_held` moved back to the request pools, when the process's has
    room; else it stays held."""
    running = admission.current()
    if running is None or running.slot != admission.HELD:
        return
    running.unhold()
    slot = _SLOT.get()
    if running.slot == admission.REQUESTS and slot is not None and slot.counts is _HELD:
        slot.move(slot.request_counts)


def hold_long_poll(op: Any, payload: Any) -> None:
    """Move a validated long-poll (an op whose input waits `wait_seconds` above 0) to the
    held pools (`to_held`); when they are full it waits as a request. Called once the
    request holds its org's slot, so the move counts it against the held cap."""
    if "wait_seconds" in op.input_model.model_fields and getattr(payload, "wait_seconds", 0) > 0:
        to_held()


@contextmanager
def uncounted() -> Iterator[None]:
    """Run the block's scans outside the request's count, as a worker's scans run. Each
    caller says why its scans are not counted."""
    outer = _REQUEST_SCANS.get()
    _REQUEST_SCANS.set(None)
    try:
        yield
    finally:
        _REQUEST_SCANS.set(outer)


def _request_scans() -> _RequestScans | None:
    """The running request's scan count: past a request that ended, the one it ran inside;
    None outside any."""
    scans = _REQUEST_SCANS.get()
    while scans is not None and scans.ended:
        scans = scans.outer
    return scans


def check_vector_scan(org: str) -> None:
    """Refuse now what the request's first scan of `org` would refuse, so a search spends no
    model call (query enrichment, HyDE, the query embedding) on a request its scan then
    turns away. Takes no slot."""
    scans = _request_scans()
    if scans is None or not org or org in scans.admitted or pg.enabled():
        return
    _refuse_when_full(_VECTOR_SCANS, org, vector_scan_cap(), _SCANNING)


def admit_vector_scans(org: str) -> None:
    """Admit the running request's scans of `org` now, as its first scan would, without
    taking a slot: a request whose first scan would come from a step it cannot answer 429 in
    (an assistant answer's tool call, after its model calls) is refused here or not at all.
    RateLimitedError (429 RATE_LIMITED) when the org's share is all in use."""
    check_vector_scan(org)
    scans = _request_scans()
    if scans is not None and org:
        scans.admitted.add(org)


def admitted(org: str) -> bool:
    """Whether a claim of `org`'s scan slots (`server.core.scan_slots`) waits for a slot
    rather than answer 429: the running request's scans of `org` were admitted, or no request
    runs (a worker's search, which has no caller to answer)."""
    scans = _request_scans()
    return scans is None or org in scans.admitted


@contextmanager
def vector_scan(org: str) -> Iterator[None]:
    """Run one memory vector scan on the request's slot: the first of the request's scans
    running takes one of `org`'s slots, the last to end gives it back. A scan outside a
    request (a worker's, or after the request ended) runs uncapped; inside an outer request
    it counts on the outer one. RateLimitedError (429 RATE_LIMITED) when it is the request's
    first scan of the org and the org's share is all in use. Under the Postgres authority
    nothing is counted here (`server.core.scan_slots` counts the search's statements)."""
    scans = _request_scans()
    if scans is None or not org or pg.enabled():
        yield
        return
    if not scans.active.get(org):
        # A request admitted once is not refused again. At cap 0 (off) the slot is still
        # counted, so a cap raised mid-scan sees the scans running.
        if org not in scans.admitted:
            _refuse_when_full(_VECTOR_SCANS, org, vector_scan_cap(), _SCANNING)
        scans.admitted.add(org)
        _VECTOR_SCANS[org] = _VECTOR_SCANS.get(org, 0) + 1
    scans.active[org] = scans.active.get(org, 0) + 1
    try:
        yield
    finally:
        scans.active[org] -= 1
        if not scans.active[org]:
            _give_back(_VECTOR_SCANS, org)
