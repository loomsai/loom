"""Process admission: how many requests, held calls and request-body bytes one server
process takes at once, in five pools that `server.transport.body_limit` applies to every
request. What each pool counts and how a refusal answers:
docs/architecture/failure-and-recovery.md#process-admission. Each pool keeps the tenant
reserve (`server.core.tenant_pool`), keyed by the request's org once it is known
(`Admission.identify`); upload bytes keep none, as one full-size upload is the whole pool.
The request pool also sheds by the op's criticality: batch requests first, background
ones next, interactive ones only when it is full.
"""

from __future__ import annotations

import contextvars
import functools
import json
import logging
import math
import random
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Literal, get_args

from server.core.errors import LoomServerError
from server.core.tenant_pool import TenantPool, no_reserve
from server.settings import settings

log = logging.getLogger(__name__)

MIB = 1024 * 1024
# A parsed JSON body holds the cached wire bytes, the Python objects and the validated
# model at once. Measured with tracemalloc (tests/unit/test_admission.py): about 6x the wire
# for 200-byte values and over 100x for a list of empty models, which cost up to about 270
# bytes per JSON value beyond 3x the wire.
JSON_BYTE_FACTOR = 3  # not a setting: measured
JSON_VALUE_BYTES = 320  # not a setting: measured
# An upload's peak memory over its size against a ClickHouse server, measured on the
# process's resident high-water mark (tests/integration/test_upload_peak_memory.py): the
# bytes read and the copy that holds them, then the ClickHouse client's block and its
# compressed copy beside them, about 4.0x. 5 leaves a quarter of headroom for a different
# client block size or allocator. Where chdb is installed, the same test holds chDB, whose
# engine shares the process, to this factor.
UPLOAD_PEAK_FACTOR = 5  # not a setting: measured
# A body with no Content-Length reserves as it arrives, a step at a time.
STEP_BYTES = MIB

# The routes whose answer streams for as long as the caller holds it.
STREAM_PATHS = frozenset(
    {"/v1/task/watch", "/v1/assistant/chat/completions", "/v1/knowledge.download"}
)
UPLOAD_PATH = "/v1/knowledge.upload"

REQUESTS = "requests"
HELD = "held"
BODY_BYTES = "body_bytes"
UPLOAD_BYTES = "upload_bytes"
UPLOADS = "uploads"
TOO_LARGE = "too_large"
# A pool with room whose tenant reserve refused the org.
TENANT_RESERVE = "tenant_reserve"
POOLS = (REQUESTS, HELD, BODY_BYTES, UPLOAD_BYTES, UPLOADS)
REASONS = (*POOLS, TENANT_RESERVE, TOO_LARGE)

_REFUSED: dict[str, int] = dict.fromkeys(REASONS, 0)

# How a request is shed when the request pool fills (`Operation.criticality`): batch
# past admission_share_batch of the pool, background past admission_share_background,
# interactive only when the pool is full.
Criticality = Literal["interactive", "background", "batch"]
CRITICALITIES: tuple[Criticality, ...] = get_args(Criticality)
# Every refusal of a request slot, by the request's class.
_SHED: dict[str, int] = dict.fromkeys(CRITICALITIES, 0)
# While requests are shed, the process logs it at most once per this many seconds.
SHED_LOG_INTERVAL_S = 60.0  # not a setting: spaces log lines, bounds nothing
_shed_logged_at = -math.inf


class ServerBusyError(LoomServerError):
    """429 — this server process is at one of its in-flight limits (requests, held calls,
    body bytes, upload bytes or uploads, named in `reason`). A pool's tenant reserve, kept
    for orgs holding little of it, refuses other orgs the same way. Nothing ran: resend
    after `retry_after_s`. The Python, TypeScript, Go, Rust and Ruby SDKs resend it as any
    429; the Java and .NET SDKs raise it with `retry_after`. A refused request names its
    class in `criticality`: batch and background requests are refused before the pool is
    full, so interactive ones keep room
    (docs/architecture/failure-and-recovery.md#process-admission)."""

    code = "SERVER_BUSY"
    status_code = 429

    def __init__(
        self, reason: str, *, reserve: bool = False, criticality: Criticality | None = None
    ) -> None:
        """`criticality` is the class of a request the request pool refused."""
        what = reason.replace("_", " ")
        if reserve:
            message = (
                f"this server keeps the rest of its in-flight {what} for orgs that hold "
                "little of them; retry shortly"
            )
        else:
            message = f"this server is at its limit of in-flight {what}; retry shortly"
        super().__init__(
            message,
            reason=reason,
            # Jittered, so callers refused together do not all come back together.
            retry_after_s=random.randint(1, 3),
            **({"criticality": criticality} if criticality else {}),
        )

    @classmethod
    def shedding(cls, criticality: Criticality) -> ServerBusyError:
        """The refusal of a batch or background request at its class's share of the
        request pool, before the pool is full (`shed_bound`)."""
        refused = cls(REQUESTS, criticality=criticality)
        refused.message = (
            f"this server is shedding {criticality} requests to keep room for interactive "
            "ones; retry shortly"
        )
        refused.args = (refused.message,)
        return refused


class PayloadTooLargeError(LoomServerError):
    """413 — the request body needs more memory than this server process admits for one body
    (`limit_bytes`: its body pool less the tenant reserve); no retry would admit it. Send it
    in parts."""

    code = "PAYLOAD_TOO_LARGE"
    status_code = 413

    def __init__(self, needed: int, limit: int) -> None:
        super().__init__(
            f"the request body needs {needed} bytes in memory once parsed, over this "
            f"server's limit of {limit}; send it in parts",
            limit_bytes=limit,
        )


def limit(pool: str) -> int:
    """The size of `pool` in this process; 0 is no limit."""
    if pool == REQUESTS:
        return settings.max_in_flight_requests
    if pool == HELD:
        return settings.max_in_flight_held
    if pool == BODY_BYTES:
        return settings.max_in_flight_body_bytes
    if pool == UPLOADS:
        return settings.max_in_flight_uploads
    return settings.max_in_flight_upload_bytes or (
        UPLOAD_PEAK_FACTOR * settings.knowledge_upload_max_bytes
    )


def _pool(name: str) -> TenantPool:
    size = functools.partial(limit, name)
    # One full-size upload's peak is the whole pool, so it can keep no reserve.
    return TenantPool(size, reserve=no_reserve) if name == UPLOAD_BYTES else TenantPool(size)


_POOLS: dict[str, TenantPool] = {name: _pool(name) for name in POOLS}


def unreserved(pool: str) -> int:
    """What one key holding more than the reserve's floor may hold of `pool` in this
    process, and the most one ask may take: the pool less its reserve; 0 = no limit."""
    return _POOLS[pool].unreserved()


def _refuse(pool: str, *, reserve: bool = False) -> ServerBusyError:
    """The refusal of `pool`, counted under its name, or under TENANT_RESERVE when the pool
    had room and its reserve refused the org."""
    _REFUSED[TENANT_RESERVE if reserve else pool] += 1
    return ServerBusyError(pool, reserve=reserve)


def _take(pool: str, key: str | None, n: int) -> None:
    tenant = _POOLS[pool]
    if not tenant.take(key, n):
        raise _refuse(pool, reserve=tenant.has_room(n))


def shed_bound(criticality: Criticality) -> int | None:
    """The requests in flight at which a request of this class is refused: its share of
    the request pool, rounded down, for batch and background, at least 1 so an idle
    process admits any request; None for interactive, refused only when the pool is full,
    and for a pool with no limit."""
    size = limit(REQUESTS)
    if size <= 0 or criticality == "interactive":
        return None
    share = (
        settings.admission_share_batch
        if criticality == "batch"
        else settings.admission_share_background
    )
    return max(1, math.floor(share * size))


def admits(criticality: Criticality) -> bool:
    """Whether this process would admit one more request of this class now; a background
    pass doing work of that class can skip while such requests are shed."""
    pool = _POOLS[REQUESTS]
    bound = shed_bound(criticality)
    return pool.has_room() if bound is None else pool.in_use < bound


def _take_request(criticality: Criticality) -> None:
    """A request slot for a request of this class, or its refusal, counted under
    REQUESTS and under the class."""
    pool = _POOLS[REQUESTS]
    if admits(criticality) and pool.take():
        return
    _REFUSED[REQUESTS] += 1
    _SHED[criticality] += 1
    _log_shedding(criticality)
    if pool.has_room():  # refused at its class's share
        raise ServerBusyError.shedding(criticality)
    raise ServerBusyError(REQUESTS, criticality=criticality)


def _log_shedding(criticality: Criticality) -> None:
    global _shed_logged_at
    now = time.monotonic()
    if now - _shed_logged_at >= SHED_LOG_INTERVAL_S:
        _shed_logged_at = now
        log.warning(
            "admission: shedding %s requests (%d of %d in use)",
            criticality,
            _POOLS[REQUESTS].in_use,
            limit(REQUESTS),
        )


def reading() -> dict[str, dict[str, int]]:
    """What each pool holds now, how many requests each refused since the start, and the
    request pool's refusals by class."""
    return {
        "in_use": {name: pool.in_use for name, pool in _POOLS.items()},
        "refused_total": dict(_REFUSED),
        "shed_total": dict(_SHED),
    }


class Admission:
    """One request's share of the pools, given back by `release`."""

    def __init__(self, *, upload: bool = False, nested: bool = False) -> None:
        self.upload = upload
        # Inside an admitted request: takes nothing, refuses nothing.
        self.nested = nested
        # None until `identify`.
        self.body_key: str | None = None
        self.slot_key: str | None = None
        self.slot = ""  # REQUESTS, HELD or none
        self.reserved = 0
        self.counted_upload = False
        self._on_release: list[Callable[[], None]] = []

    def identify(self, key: str | None) -> None:
        """Count as `key`'s what the request holds that no org's yet: the slot it holds now,
        and its body bytes and upload with what it takes of them from now on. A batch's
        body counts as its first org's, and each entry's slot as its own org's (`entry`).
        ServerBusyError, naming the pool, when that pool's reserve would have refused the
        key what the request already holds, which the request gives back as it ends."""
        if self.nested or not key:
            return
        slot = self.slot if self.slot_key is None else ""
        body = self.body_key is None
        unclaimed = [(slot, 1)] if slot else []
        if body:
            unclaimed += [(self._byte_pool(), self.reserved), (UPLOADS, int(self.counted_upload))]
        held = [(pool, n) for pool, n in unclaimed if n]
        for pool, n in held:
            if not _POOLS[pool].claimable(key, n):
                raise _refuse(pool, reserve=True)
        for pool, n in held:
            _POOLS[pool].claim(key, n)
        if slot:
            self.slot_key = key
        if body:
            self.body_key = key

    def take(self, slot: str, criticality: Criticality = "interactive") -> None:
        """A request or held slot, no org's until `identify`; ServerBusyError when the pool
        is full or, for a batch or background request, holds its class's share
        (`shed_bound`). A held slot is never shed by class."""
        if self.nested:
            return
        if slot == REQUESTS:
            _take_request(criticality)
        else:
            _take(slot, None, 1)
        self.slot = slot

    def hold(self) -> bool:
        """Move a request slot to the held pool when it has room; when it has none the
        call keeps its request slot. True when it moved."""
        if self.slot != REQUESTS or not _POOLS[HELD].take(self.slot_key):
            return False
        _POOLS[REQUESTS].give(self.slot_key)
        self.slot = HELD
        return True

    def unhold(self) -> None:
        """Move a held slot back to the request pool when it has room; when it has none
        the call keeps its held slot."""
        if self.slot != HELD or not _POOLS[REQUESTS].take(self.slot_key):
            return
        _POOLS[HELD].give(self.slot_key)
        self.slot = REQUESTS

    def release_slot(self) -> None:
        if self.slot:
            _POOLS[self.slot].give(self.slot_key)
            self.slot = ""
            self.slot_key = None

    def reserve(self, total: int) -> None:
        """Hold `total` bytes of the request's pool in all: 413 PAYLOAD_TOO_LARGE when
        that is more than the pool less its reserve, so no one body takes the reserve;
        ServerBusyError when the pool cannot take it now. It only grows the reservation;
        `settle` sets it once the size is known."""
        if self.nested or total <= self.reserved:
            return
        pool = self._byte_pool()
        most = unreserved(pool)
        if most > 0 and total > most:
            _REFUSED[TOO_LARGE] += 1
            raise PayloadTooLargeError(total, most)
        if self.upload and not self.counted_upload:
            _take(UPLOADS, self.body_key, 1)
            self.counted_upload = True
        _take(pool, self.body_key, total - self.reserved)
        self.reserved = total

    def settle(self, total: int) -> None:
        """Hold exactly `total` bytes, once the body's size is known: gives back what a
        reservation in steps took beyond it."""
        if self.nested:
            return
        if total > self.reserved:
            self.reserve(total)
            return
        if total < self.reserved:
            _POOLS[self._byte_pool()].give(self.body_key, self.reserved - total)
        self.reserved = total

    def _byte_pool(self) -> str:
        return UPLOAD_BYTES if self.upload else BODY_BYTES

    def on_release(self, give_back: Callable[[], None]) -> None:
        """Run `give_back` when the request's answer has been sent (`release`)."""
        self._on_release.append(give_back)

    def release(self) -> None:
        while self._on_release:
            self._on_release.pop()()
        self.release_slot()
        if self.reserved:
            _POOLS[self._byte_pool()].give(self.body_key, self.reserved)
            self.reserved = 0
        if self.counted_upload:
            _POOLS[UPLOADS].give(self.body_key)
            self.counted_upload = False


_CURRENT: contextvars.ContextVar[Admission | None] = contextvars.ContextVar(
    "loom_admission", default=None
)


def current() -> Admission | None:
    return _CURRENT.get()


def identify(key: str | None) -> None:
    """The running request's org, once its token is verified (`Admission.identify`); none
    for a token that names no org."""
    running = current()
    if running is not None:
        running.identify(key)


@contextmanager
def admitted(admission: Admission) -> Iterator[Admission]:
    """`admission` as the running request's for the block, released however it ends."""
    token = _CURRENT.set(admission)
    try:
        yield admission
    finally:
        _CURRENT.reset(token)
        admission.release()


def json_values(body: bytes) -> int:
    """The values and keys a JSON body holds, at most, counted without parsing it. Each
    follows a `,`, `[`, `{` or `:`; bytes inside strings only raise the count."""
    return body.count(b",") + body.count(b"[") + body.count(b"{") + body.count(b":") + 1


def json_reservation(body: bytes) -> int:
    """The memory reserved for a JSON body once parsed and validated, which covers the
    shapes `tests/unit/test_admission.py` measures. A body with a character past U+00FF can
    hold more: `json.loads` decodes the whole body at 2 or 4 bytes a character, and a
    string holding that character takes that width again."""
    return JSON_BYTE_FACTOR * len(body) + JSON_VALUE_BYTES * json_values(body)


def reserve_json(body: bytes) -> None:
    """Reserve a read JSON body's parsed size before it is parsed (`Admission.reserve`)."""
    running = current()
    if running is not None:
        running.reserve(json_reservation(body))


def parse_json(body: bytes) -> Any:
    """`json.loads`, with a body nested too deeply to parse refused as not JSON."""
    try:
        return json.loads(body)
    except RecursionError as e:
        raise ValueError("the body nests too deeply to parse") from e


async def json_body(request: Any) -> Any:
    """`await request.json()`, with the parsed size reserved first. Raises ValueError
    for a body that is not JSON."""
    body = await request.body()
    reserve_json(body)
    return parse_json(body)


@contextmanager
def entry(criticality: Criticality = "interactive") -> Iterator[None]:
    """One JSON-RPC entry of a `POST /mcp`: a request slot for its own run, taken as its
    op's class takes one, counted as the entry's org's once it holds its tenant slot and
    given back when it ends (ServerBusyError when the pool refuses it). Each entry starts
    with none, so a long-poll that moved to the held pool moves only itself."""
    running = current()
    if running is None or running.nested:
        yield
        return
    running.take(REQUESTS, criticality)
    try:
        yield
    finally:
        running.release_slot()
