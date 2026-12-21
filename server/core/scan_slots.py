"""An org's ClickHouse search statements under the Postgres authority, counted across the
cell in loom.org_scan_slots: the org's own rows, then the cell's pool under org ''. A search
(`counting`) keeps one claim for every read statement `server.core.ch` sends inside it
(`start`), except the reads of a listing it runs (`listing`). How the claim, its hold, the
permits and the pin bound an org is in
docs/architecture/failure-and-recovery.md#search-cost-per-tenant.
The ClickHouse authority keeps the per-process share of `server.core.tenant_slots`."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import secrets
import time
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from server.core import background, pg, tenant_slots
from server.core.error_summary import error_summary
from server.core.errors import RateLimitedError
from server.core.listed_names import quoted_name
from server.settings import settings

log = logging.getLogger(__name__)

POOL = ""  # the org of the cell's pool rows
# The word a counted statement's log_comment ends with (its whole log_comment under private
# work), so system.query_log and system.processes tell it from the request's other statements.
MARK = "scan_slot"
# A hold's three bounds are set together: a statement ends before its hold does, and a hold
# too old for that is renewed first.
HOLD_S = 40.0  # not a setting: the 30 s read bound and a margin
RENEW_AFTER_S = 10.0  # not a setting: how old a hold is renewed at
END_MARGIN_S = 1.0  # not a setting: how long before its hold a statement ends
FIRST_POLL_S = 0.02  # not a setting: the poller's first wait between claims
LAST_POLL_S = 0.5  # not a setting: the poller's longest wait between claims

# The org's lowest free row, else the pool's, in one statement; two claims never take one
# row. The pool is read only when all the org's rows exist and none is free: an org whose
# rows are missing (a new org, a table a failover emptied, a raised base) finds no row, so
# its claim adds them rather than taking the pool.
CLAIM_SQL = f"""
WITH own AS (
    SELECT org, slot FROM loom.org_scan_slots
    WHERE org = $1 AND slot < $2 AND held_until < clock_timestamp()
    ORDER BY slot LIMIT 1 FOR UPDATE SKIP LOCKED
), pool AS (
    SELECT org, slot FROM loom.org_scan_slots
    WHERE org = '' AND slot < $3 AND held_until < clock_timestamp()
      AND NOT EXISTS (SELECT 1 FROM own)
      AND (SELECT count(*) FROM loom.org_scan_slots WHERE org = $1 AND slot < $2) >= $2
    ORDER BY slot LIMIT 1 FOR UPDATE SKIP LOCKED
)
UPDATE loom.org_scan_slots AS s
SET holder = $4, holder_org = $1,
    held_until = clock_timestamp() + make_interval(secs => {HOLD_S})
FROM (SELECT org, slot FROM own UNION ALL SELECT org, slot FROM pool) AS pick
WHERE s.org = pick.org AND s.slot = pick.slot
RETURNING s.org, s.slot
"""
SEED_SQL = """
INSERT INTO loom.org_scan_slots (org, slot)
SELECT $1, s FROM generate_series(0, $2 - 1) AS s
UNION ALL
SELECT '', s FROM generate_series(0, $3 - 1) AS s
ON CONFLICT DO NOTHING
"""
RENEW_SQL = f"""
UPDATE loom.org_scan_slots
SET held_until = clock_timestamp() + make_interval(secs => {HOLD_S})
WHERE org = $1 AND slot = $2 AND holder = $3
RETURNING slot
"""
RELEASE_SQL = """
UPDATE loom.org_scan_slots SET held_until = '-infinity'
WHERE org = $1 AND slot = $2 AND holder = $3
"""

# Pool rows this process holds, for the pool gauge.
_pool_held = 0
# One poller a process and org; the org's other waiting claims queue on its lock.
_pollers: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
_releases = background.TaskSet()
_sleep = asyncio.sleep  # the poller's wait; a test replaces it without patching asyncio


def pool_held() -> int:
    return _pool_held


def _note_pool(row_org: str, delta: int) -> None:
    global _pool_held
    if row_org == POOL:
        _pool_held += delta


def _statement_bound_s() -> float:
    """The longest a counted statement may run: the read bound, inside a hold."""
    read = float(settings.ch_timeout_read_s)
    longest = HOLD_S - END_MARGIN_S
    return min(read, longest) if read > 0 else longest


def _full(org: str) -> RateLimitedError:
    return RateLimitedError(
        f"org {quoted_name(org)} holds all its search slots and the cell's pool; retry shortly",
        retry_after_s=1,
    )


async def _claim_row(org: str, token: int) -> tuple[str, int, float] | None:
    """The row the claim took (its org, its slot) and when the claim that took it was
    sent; None when the org and the pool hold no free row."""
    base, pool = (
        int(settings.memory_search_org_vector_slots),
        int(settings.memory_search_cell_pool_slots),
    )
    sent = time.monotonic()
    row = await pg.fetchrow(CLAIM_SQL, org, base, pool, token)
    if row is None:
        # The org's rows may be missing: add them and claim again, also when this seed adds
        # none because a concurrent claim's seed added them first.
        await pg.execute(SEED_SQL, org, base, pool)
        sent = time.monotonic()
        row = await pg.fetchrow(CLAIM_SQL, org, base, pool, token)
    return None if row is None else (row["org"], row["slot"], sent)


async def _wait_for_row(org: str, token: int, wanted: Callable[[], bool]) -> tuple[str, int, float]:
    """A row for a claim that waits rather than answer 429: the process's one poller of
    `org` claims after 20 ms, doubling to 500 ms, within a statement's bound, while
    `wanted()` (a statement still waits for it); its other claims wait for the poller's
    lock. RateLimitedError (429) when none comes."""
    until = time.monotonic() + _statement_bound_s()
    lock = _pollers.setdefault(org, asyncio.Lock())
    try:
        await asyncio.wait_for(lock.acquire(), until - time.monotonic())
    except TimeoutError:
        raise _full(org) from None
    try:
        wait = FIRST_POLL_S
        while time.monotonic() + wait < until:
            await _sleep(wait)
            if not wanted():
                break
            found = await _claim_row(org, token)
            if found is not None:
                return found
            wait = min(wait * 2, LAST_POLL_S)
    finally:
        lock.release()
    raise _full(org)


async def _send_release(org: str, slot: int, token: int) -> None:
    try:
        await pg.execute(RELEASE_SQL, org, slot, token)
    except Exception as e:  # noqa: BLE001 — a lost release frees the row at its held_until
        log.warning("scan slot %s/%d not released: %s", org or "pool", slot, error_summary(e))


def _claim_done(task: asyncio.Task[None]) -> None:
    if not task.cancelled():
        task.exception()  # each statement awaiting it raised it


class _Account:
    """One request's claim on its org's scan slots, shared by every statement it counts."""

    def __init__(self, org: str, *, admitted: bool, permits: int) -> None:
        self.org = org
        # A claim waits for a row rather than answer 429: the request was admitted for the
        # org's scans, or one of its claims was answered.
        self.admitted = admitted
        self.running = 0  # statements started and not ended
        self.row: tuple[str, int] | None = None  # (the row's org, its slot)
        self.token = 0
        self.confirmed_at = 0.0  # when the claim or renewal that confirmed the hold was sent
        self.pending: asyncio.Task[None] | None = None
        self.linger: asyncio.TimerHandle | None = None
        self.permits = asyncio.Semaphore(permits) if permits > 0 else None

    async def _held(self) -> None:
        """Return once the hold was confirmed under `RENEW_AFTER_S` ago, sending its claim
        or renewal unless another statement is."""
        while self.row is None or time.monotonic() - self.confirmed_at >= RENEW_AFTER_S:
            if self.pending is None:
                self.pending = asyncio.get_running_loop().create_task(self._claim_or_renew())
                self.pending.add_done_callback(_claim_done)
            await asyncio.shield(self.pending)

    async def _claim_or_renew(self) -> None:
        try:
            if self.row is not None:
                org, slot = self.row
                sent = time.monotonic()
                if await pg.fetchrow(RENEW_SQL, org, slot, self.token) is not None:
                    self.confirmed_at = sent
                    return
                self._drop()  # the hold lapsed and another request took the row
            token = secrets.randbelow(2**63 - 1) + 1
            found = await _claim_row(self.org, token)
            if found is None:
                if not self.admitted:
                    raise _full(self.org)
                found = await _wait_for_row(self.org, token, lambda: self.running > 0)
            org, slot, sent = found
            self.row, self.token, self.confirmed_at = (org, slot), token, sent
            self.admitted = True
            _note_pool(org, 1)
        finally:
            # Cleared as the task ends, not by its done callback, so a statement that starts
            # after a claim that failed sends its own.
            self.pending = None
            self._settle()

    def _drop(self) -> None:
        if self.row is not None:
            _note_pool(self.row[0], -1)
        self.row = None

    def _settle(self) -> None:
        """With no statement in flight and none claiming, let the held row linger, then
        release it."""
        if self.running or self.pending is not None or self.row is None or self.linger is not None:
            return
        linger_s = int(settings.memory_search_slot_linger_ms) / 1000
        self.linger = asyncio.get_running_loop().call_later(linger_s, self._release)

    def _release(self) -> None:
        self.linger = None
        if self.running or self.row is None:
            return
        (org, slot), token = self.row, self.token
        # Dropped before the release is sent: a later statement claims again, never
        # reuses a row whose release may already have landed.
        self._drop()
        _releases.spawn(_send_release(org, slot, token), name="scan_slots.release")

    async def start(self) -> Statement:
        self.running += 1
        if self.linger is not None:
            self.linger.cancel()
            self.linger = None
        took = False
        try:
            if self.permits is not None:
                await self.permits.acquire()
                took = True
            await self._held()
        except BaseException:
            self.finish(took)
            raise
        return Statement(self, took, int(settings.memory_search_scan_max_threads))

    def finish(self, permit: bool) -> None:
        """End a statement that started: give back its permit if it took one, and let the
        claim linger once no statement runs."""
        if permit and self.permits is not None:
            self.permits.release()
        self.running -= 1
        self._settle()


class Statement:
    """A counted statement: it must end by `deadline` (a `time.monotonic()` instant) and
    runs on at most `threads` threads (0: no pin)."""

    def __init__(self, account: _Account, permit: bool, threads: int) -> None:
        self.account = account
        self.permit = permit
        self.deadline = account.confirmed_at + HOLD_S - END_MARGIN_S
        self.threads = threads
        self._token = _running.set(self)

    def end(self) -> None:
        _running.reset(self._token)
        self.account.finish(self.permit)


# The request's account: every task the request starts sees the same object.
ACCOUNT: contextvars.ContextVar[_Account | None] = contextvars.ContextVar(
    "loom_scan_account", default=None
)
# The counted statement `server.core.ch` is sending in this task.
_running: contextvars.ContextVar[Statement | None] = contextvars.ContextVar(
    "loom_scan_statement", default=None
)
# Set in a listing a search runs (`listing`): the listing's own reads count on no slot.
_listing: contextvars.ContextVar[bool] = contextvars.ContextVar("loom_scan_listing", default=False)


@contextmanager
def counting(org: str) -> Iterator[None]:
    """Count the block's ClickHouse reads on `org`'s scan slots under the Postgres
    authority, on the account of the search the block runs in when there is one, a
    `listing()` of it included, else on a new one. Only the first claim of a request not
    admitted for the org's scans answers 429 when no row is free; an admitted request's
    (`tenant_slots.admit_vector_scans`) and a search's outside any request (a worker's)
    wait for a row within a statement's bound (`tenant_slots.admitted`)."""
    if not org or not pg.enabled():
        yield
        return
    listing_token = _listing.set(False)
    account_token = None
    if ACCOUNT.get() is None:
        account = _Account(
            org,
            admitted=tenant_slots.admitted(org),
            permits=int(settings.memory_search_slot_statements),
        )
        account_token = ACCOUNT.set(account)
    try:
        yield
    finally:
        if account_token is not None:
            ACCOUNT.reset(account_token)
        _listing.reset(listing_token)


@contextmanager
def listing() -> Iterator[None]:
    """The block's own reads count on no scan slot, as outside a search, while a search
    inside it (`counting`) counts on the account of the search around it."""
    token = _listing.set(True)
    try:
        yield
    finally:
        _listing.reset(token)


def current_account() -> _Account | None:
    """The account a read sent here counts on: None outside a search or in a listing."""
    return None if _listing.get() else ACCOUNT.get()


async def start() -> Statement | None:
    """Count the statement about to be sent on the request's account, once it holds a
    permit and a confirmed hold; None when nothing counts it. RateLimitedError (429) for
    a first claim that finds no row, PostgresUnavailableError (503) when Postgres does
    not answer."""
    account = current_account()
    if account is None or int(settings.memory_search_org_vector_slots) <= 0:
        return None
    return await account.start()


def running() -> Statement | None:
    """The counted statement this task is sending; None outside one."""
    return _running.get()
