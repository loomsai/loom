"""Bound server sends before an unrenewed lease can be taken over."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import math
import re
import time
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from server.core import leases, rmt_carry
from server.core.error_summary import error_summary
from server.core.errors import BackendUnavailableError, LoomServerError
from server.core.shielded import finish_cleanup
from server.settings import settings

log = logging.getLogger(__name__)


class FenceUnavailableError(BackendUnavailableError):
    """The writer cannot enter because its holder is busy or its lease expired.

    `kind` says which, for the logs: 'busy' (a key is held), 'lease_expired',
    'admission_deadline' (the admission's wait ran out) or 'left_to_expire' (a deletion
    met a fence an uncertain send or a dead holder left to expire, which frees later than
    the deletion's wait allows). `fence` is the short id (`fence_id`) of the busy key, or
    of the last one an admission met: '<8 hex>/<stripe>' for a stripe, '<8 hex>/gate' for
    a deletion's gate."""

    def __init__(self, message: str = "", *, kind: str = "", fence: str = "", **extra: Any) -> None:
        super().__init__(message, **extra)
        self.kind = kind
        self.fence = fence


class _ScopeBusy(FenceUnavailableError):
    """A write met a deletion's live gate or a scope with every stripe held: `_admit`
    retries it with growing pauses. A held key (a writer mutex, a key fence) is a plain
    FenceUnavailableError, retried every 0.1 s."""


@dataclass(eq=False)
class _RefusalBlock:
    """The block of a refusal admission (`fenced_many` with `slots` or `gates`): open from
    the admission until its body has ended. A task the block creates shares it."""

    open: bool = True


# The refusal block the running code is inside, if any (`fenced_many`).
_refusal_block: ContextVar[_RefusalBlock | None] = ContextVar(
    "lease_writes_refusal_block", default=None
)


def leave_refusal_block(ctx: contextvars.Context) -> contextvars.Context:
    """`ctx` for a deferred task, which starts outside any refusal block: the block that
    started it never waits for it, so the task may take refusal fences of its own."""
    ctx.run(_refusal_block.set, None)
    return ctx


_DIGEST_NAME = re.compile(r"[^/]+/([0-9a-f]{64})/(\d+)")
_GATE_NAME = re.compile(r"memory_gate/([0-9a-f]{64})")

# What a zero-wait admission answers when a key it needs is held, its take raced another
# holder, or a scope has every stripe held: to its caller, one more write in flight.
_SETTLING = "a previous leased write is still settling"
# What a zero-wait write answers when a deletion holds the gate of one of its scopes.
_GATED = "a deletion in this scope holds its writes"
# What a deletion answers when a fence another write left to expire frees later than its
# wait allows. Nothing the deletion sent is in doubt, so it never says "outcome". It names
# no field: a forget's caller retries after `retry_after_s`, and an erasure's saga runs the
# step again with this text in its `failure_reason`. It says "stopped", not "did not run":
# a `memory.clear` admits each block of keys on its own and keeps the blocks before this one.
_LEFT_TO_EXPIRE = (
    "another write in this scope may still land, so the deletion stopped this time;"
    " it is safe to retry once that write's hold expires"
)

# A write refused for a deletion's gate or a full scope waits with growing, jittered
# pauses, from the first up to the most.
_PAUSE_FIRST_S = 0.05  # not a setting: pacing of a wait bounded by `wait_s`
_PAUSE_MAX_S = 1.0  # not a setting: pacing of a wait bounded by `wait_s`

# A deletion's take ends its own wait (`leases.take_ordered`), naming the fence it waited for.
# not a setting: this much later, a timeout ends only a lease statement that hangs past that wait
_ORDERED_BACKSTOP_S = 5.0


def fence_id(name: str) -> str:
    """A fence's id for a log line: '<first 8 hex>/<stripe>' for a name made of a digest
    and a stripe (`memory_refusal/<sha256>/<n>`), '<first 8 hex>/gate' for a deletion's
    gate (`memory_gate/<sha256>`), '' for any other, which can name an org."""
    if match := _DIGEST_NAME.fullmatch(name):
        return f"{match[1][:8]}/{match[2]}"
    if match := _GATE_NAME.fullmatch(name):
        return f"{match[1][:8]}/gate"
    return ""


@dataclass(frozen=True)
class Exclusive:
    """What a deletion takes: the gates of the scopes it takes whole, every name of
    `names`, and one free stripe of each group of `slots` (a forget's scopes it does not
    cover whole). `fenced_many(gates=...)` takes the gates first, then the names and the
    groups in one sorted order."""

    gates: tuple[str, ...]
    names: tuple[str, ...]
    slots: tuple[leases.SlotGroup, ...] = ()


def cause_summary(error: BaseException) -> str:
    """`error_summary`, plus a fence error's kind and fence id, or a Loom error's
    operation when it names no lease. A lease store error gives its lease's fence id: its
    operation is the lease's name, never logged."""
    out = error_summary(error)
    if isinstance(error, FenceUnavailableError):
        if error.kind:
            out += f" kind={error.kind}"
        if error.fence:
            out += f" fence={error.fence}"
    elif isinstance(error, leases.LeaseUnavailable):
        out += f" kind=lease_store fence={fence_id(str(error.extra.get('operation') or ''))}"
    elif isinstance(error, LoomServerError):
        operation = str(error.extra.get("operation") or "")
        if operation and "/" not in operation:
            out += f" operation={operation}"
    return out


# The fence admissions of the sends in a `counting_admission` block: each one's seconds,
# and the last busy fence it met ('' for none). The fence admission bench's probe reads it.
_admissions: ContextVar[list[tuple[float, str]] | None] = ContextVar(
    "lease_writes_admissions", default=None
)


@contextmanager
def counting_admission() -> Iterator[list[tuple[float, str]]]:
    """Each admission in the block, the sends it gathers included, appends (seconds it
    waited, last busy fence id or '') to the list it yields."""
    waits: list[tuple[float, str]] = []
    token = _admissions.set(waits)
    try:
        yield waits
    finally:
        _admissions.reset(token)


def _wave_size() -> int:
    cap = settings.ch_write_fence_concurrency
    return min(cap, settings.ch_pool_maxsize) if settings.ch_pool_maxsize > 0 else cap


def lease_ttl_s(send_bound_s: float) -> float:
    """Keep the last admitted send's finish bound before an unrenewed lease expires."""
    return max(60.0, (send_bound_s + 5.0) / 0.6)


@asynccontextmanager
async def fenced(name: str, *, ch: Any = None) -> AsyncIterator[Callable[[bool], None]]:
    """Mark uncertain before a send and clear only after its completion is known.

    An uncertain send retains the durable holder until every admitted server send
    has finished or expired. Every eraser of the written table takes this lease too.
    """
    async with fenced_many([name], ch=ch) as mark:
        yield mark


async def _settle_tasks(
    tasks: list[asyncio.Task[leases.Lease | BaseException | None]], held: list[leases.Lease]
) -> None:
    settled = await asyncio.gather(*tasks, return_exceptions=True)
    held.extend(r for r in settled if r is not None and not isinstance(r, BaseException))


async def _take_all(names: list[str], ttl: float, ch: Any) -> list[leases.Lease]:
    async def take(name: str) -> leases.Lease | BaseException | None:
        try:
            return await leases.take(name, ttl_s=ttl, ch=ch)
        except BaseException as error:  # noqa: BLE001 — preserve the first backend refusal, including cancellation
            return error

    held: list[leases.Lease] = []
    try:
        size = _wave_size()
        for start in range(0, len(names), size):
            wave = names[start : start + size]
            if len(wave) > 1:
                # none held, the usual case: one read and one insert for the wave
                try:
                    together = await leases.take_free(wave, ttl_s=ttl, ch=ch)
                except leases.LeaseBusy as busy:
                    raise FenceUnavailableError(
                        _SETTLING, kind="busy", fence=fence_id(busy.name)
                    ) from None
                if together is not None:
                    held.extend(together)
                    continue
            tasks = [asyncio.create_task(take(name)) for name in wave]
            try:
                # Only this finally cancels acquisition tasks, once each. Repeated
                # caller cancellation must not interrupt a take's own release.
                gathered = asyncio.gather(*tasks, return_exceptions=True)
                results = await asyncio.shield(gathered)
                for name, result in zip(wave, results, strict=True):
                    if isinstance(result, BaseException):
                        raise result
                    if result is None:
                        raise FenceUnavailableError(_SETTLING, kind="busy", fence=fence_id(name))
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await finish_cleanup(_settle_tasks(tasks, held), name="lease_writes.settle")
        return held
    except BaseException:
        await finish_cleanup(_release_all(held), name="lease_writes.release")
        raise


async def _release_all(held: list[leases.Lease]) -> None:
    size = _wave_size()
    for start in range(0, len(held), size):
        await asyncio.gather(
            *(leases.release_shielded(lease) for lease in held[start : start + size])
        )


async def _take(
    names: list[str], slots: Sequence[leases.SlotGroup], ttl: float, ch: Any
) -> list[leases.Lease]:
    """A write's leases, all or none. With `slots`: its first wave of `names` and one free
    stripe of each group in one read and one insert (`leases.take_one_of_each`), refused
    while a deletion holds a group's gate, then the rest of `names` in waves. Without:
    every name, in waves (`_take_all`)."""
    if not slots:
        return await _take_all(names, ttl, ch)
    size = _wave_size()
    first, rest = names[:size], names[size:]
    try:
        held = await leases.take_one_of_each(slots, fixed=first, ttl_s=ttl, ch=ch)
    except leases.Gated as gated:
        raise _ScopeBusy(_GATED, kind="busy", fence=fence_id(gated.name)) from None
    except leases.LeaseBusy as busy:
        # A held key fence admits one waiter when it frees; a full scope is saturation,
        # paced like a gate.
        refused = FenceUnavailableError if busy.name in first else _ScopeBusy
        raise refused(_SETTLING, kind="busy", fence=fence_id(busy.name)) from None
    if held is None:  # the insert or a takeover raced another holder
        raise FenceUnavailableError(_SETTLING, kind="busy")
    if rest:  # only after the gates were read: a gated write takes no key fence
        try:
            held += await _take_all(rest, ttl, ch)
        except BaseException:
            await finish_cleanup(_release_all(held), name="lease_writes.release")
            raise
    return held


def _work_deadlines(held: list[leases.Lease], ttl: float) -> tuple[float, float]:
    # Sample both clocks before work_left: a suspension cannot extend the holder.
    loop_now = asyncio.get_running_loop().time()
    send_now = time.monotonic()
    left = min(leases.work_left(lease, ttl) for lease in held)
    if left <= 0:
        raise FenceUnavailableError("the write lease expired", kind="lease_expired")
    return loop_now + left, send_now + left


def _past_deadline(fence: str) -> FenceUnavailableError:
    return FenceUnavailableError(
        "write fence admission exceeded its deadline", kind="admission_deadline", fence=fence
    )


async def _pause_before_retry(
    refused: FenceUnavailableError, pause: float, remaining: float
) -> float:
    """Wait before an admission takes again, and return the pause to grow from next time.
    A deletion's gate frees every waiter at once, and a full scope is saturated, where
    polling lengthens every hold, so its writers back off with growing, jittered pauses,
    each cut at the deadline so the next check ends the wait there. A held key, or a race,
    admits one waiter when it frees: a long pause would hand it to a newcomer, so it is
    polled every 0.1 s."""
    if isinstance(refused, _ScopeBusy):
        await asyncio.sleep(min(leases._pause(pause, jitter=True), remaining))
        return min(pause * 1.5, _PAUSE_MAX_S)
    await asyncio.sleep(min(0.1, remaining))
    return pause


async def _admit(
    names: list[str],
    ttl: float,
    ch: Any,
    wait_s: float,
    slots: Sequence[leases.SlotGroup] = (),
) -> list[leases.Lease]:
    """The leases on `names`, and one stripe of each group of `slots` (`_take`), retried
    while busy for up to `wait_s`. The wait, and the last busy fence met, go to
    `counting_admission`'s list when one is set. A write's refusal admission (`slots`)
    refused at its deadline logs one warning."""
    started = time.monotonic()
    last_busy = ""
    loop = asyncio.get_running_loop()
    loop_until = loop.time() + wait_s
    until = started + wait_s
    deadline = asyncio.timeout_at(loop_until)
    held: list[leases.Lease] = []
    admitted = False
    pause = _PAUSE_FIRST_S

    def left() -> float:
        return min(until - time.monotonic(), loop_until - loop.time())

    def past_deadline() -> FenceUnavailableError:
        refused = _past_deadline(last_busy)
        if slots:
            log.warning(
                "lease_writes: admission refused: kind=%s fence=%s waited_s=%.2f side=publish",
                refused.kind,
                refused.fence or "-",
                time.monotonic() - started,
            )
        return refused

    try:
        if wait_s <= 0:
            try:
                return await _take(names, slots, ttl, ch)
            except FenceUnavailableError as e:
                last_busy = e.fence
                raise
        async with deadline:
            while True:
                if left() <= 0:
                    raise past_deadline()
                try:
                    held = await _take(names, slots, ttl, ch)
                except FenceUnavailableError as e:
                    last_busy = e.fence
                    remaining = left()
                    if remaining <= 0:
                        raise past_deadline() from None
                    # A take holds nothing while it waits: it released what it took.
                    pause = await _pause_before_retry(e, pause, remaining)
                    continue
                # A completed take need not yield to the timeout after suspension.
                if left() <= 0:
                    raise past_deadline()
                break
        admitted = True
        return held
    except TimeoutError:
        if not deadline.expired():
            raise
        raise past_deadline() from None
    finally:
        waits = _admissions.get()
        if waits is not None:
            waits.append((time.monotonic() - started, last_busy))
        if held and not admitted:
            await finish_cleanup(_release_all(held), name="lease_writes.release")


async def _admit_ordered(
    steps: list[str | leases.SlotGroup], ttl: float, ch: Any, wait_s: float
) -> list[leases.Lease]:
    """A deletion's leases, taken in the order of `steps` and each held while a later one
    is waited for (`leases.take_ordered`), for up to `wait_s`. The wait, and the last busy
    fence met, go to `counting_admission`'s list when one is set. A refused admission, or
    one that released what it held and took it again, logs one warning."""
    started = time.monotonic()
    last_busy = ""
    restarts: list[tuple[str, str, float]] = []
    waited_for: list[str] = []
    deadline = asyncio.timeout_at(asyncio.get_running_loop().time() + wait_s + _ORDERED_BACKSTOP_S)

    def last_waited_for() -> str:
        return fence_id(waited_for[-1]) if waited_for else ""

    def refused(error: FenceUnavailableError) -> FenceUnavailableError:
        _log_deletion_wait(error, restarts, time.monotonic() - started)
        return error

    try:
        async with deadline:
            held = await leases.take_ordered(
                steps,
                ttl_s=ttl,
                wait_s=wait_s,
                ch=ch,
                wave_max=_wave_size(),
                restarts=restarts,
                waited_for=waited_for,
            )
        last_busy = last_waited_for()
    except leases.LeaseLeftToExpire as e:
        last_busy = fence_id(e.name)
        retry_after_s = min(60, max(1, math.ceil(e.until_s)))
        raise refused(
            FenceUnavailableError(
                _LEFT_TO_EXPIRE,
                kind="left_to_expire",
                fence=last_busy,
                retry_after_s=retry_after_s,
            )
        ) from None
    except leases.LeaseBusy as e:
        last_busy = fence_id(e.name)
        raise refused(_past_deadline(last_busy)) from None
    except TimeoutError:
        if not deadline.expired():
            raise
        last_busy = last_waited_for()
        raise refused(_past_deadline(last_busy)) from None
    finally:
        waits = _admissions.get()
        if waits is not None:
            waits.append((time.monotonic() - started, last_busy))
    _log_deletion_wait(None, restarts, time.monotonic() - started)
    return held


def _log_deletion_wait(
    refused: FenceUnavailableError | None,
    restarts: list[tuple[str, str, float]],
    waited_s: float,
) -> None:
    """One warning for a deletion refused at admission, or admitted only after it
    released what it held and took it again; nothing for one admitted in one pass. The
    refused line starts as a refused write's does, so one search finds both."""
    passes = len(restarts) + 1
    slept_s = sum(slept for _cause, _name, slept in restarts)
    causes = ",".join(f"{cause}:{fence_id(name) or '-'}" for cause, name, _ in restarts)
    if refused is not None:
        log.warning(
            "lease_writes: admission refused: kind=%s fence=%s waited_s=%.2f side=delete"
            " passes=%d slept_s=%.2f restarts=%s",
            refused.kind,
            refused.fence or "-",
            waited_s,
            passes,
            slept_s,
            causes or "none",
        )
    elif restarts:
        log.warning(
            "lease_writes: deletion waited again: passes=%d slept_s=%.2f waited_s=%.2f restarts=%s",
            passes,
            slept_s,
            waited_s,
            causes,
        )


def _order_key(step: str | leases.SlotGroup) -> str:
    """A name sorts as itself, a group at its scope's place: its stripes' names share the
    scope's prefix, so they sit together in sorted order."""
    return step if isinstance(step, str) else min(step.slots)


def _require_one_of_each(held: list[leases.Lease], slots: Sequence[leases.SlotGroup]) -> None:
    """A bug guard, before any send: the admission holds exactly one stripe of each group."""
    names = {lease.name for lease in held}
    for group in slots:
        if sum(stripe in names for stripe in group.slots) != 1:
            raise RuntimeError("a fence must hold a stripe of each of its scopes")


@asynccontextmanager
async def fenced_many(
    names: list[str],
    *,
    ch: Any = None,
    wait_s: float = 0.0,
    slots: Sequence[leases.SlotGroup] = (),
    gates: Sequence[str] = (),
) -> AsyncIterator[Callable[[bool], None]]:
    """Admit keys in bounded waves and fence sends before the earliest holder expires.
    A send left uncertain leaves its leases to expire, and logs why.

    With `slots` alone, a write's refusal admission: its first wave of `names` and one
    free stripe of each group in one read and one insert, none while a deletion holds a
    group's gate, then the rest of `names` in waves (`_take`).

    With `gates`, a deletion's admission: the gates first, then `names` and one free
    stripe of each group of `slots`, in one sorted order, each held while a later one is
    waited for (`_admit_ordered`). It needs a positive `wait_s`. A send left uncertain
    releases the gates all the same: the stripes keep writes out, the gates only hold
    writers back while a deletion waits.

    A refusal admission (`slots` or `gates`) asked for inside another one's block raises
    RuntimeError before it takes anything: a deletion holding the scope's gate would wait
    for the outer block while it refuses the inner admission. A task the block starts and
    never waits for leaves the block first (`leave_refusal_block`)."""
    refusal = bool(slots or gates)
    if refusal and (outer := _refusal_block.get()) is not None and outer.open:
        raise RuntimeError("a refusal fence block takes no other refusal admission")
    ttl = lease_ttl_s(rmt_carry.send_bound_s())
    if gates:
        rest: list[str | leases.SlotGroup] = [*set(names), *slots]
        steps = [*sorted(set(gates)), *sorted(rest, key=_order_key)]
        held = await _admit_ordered(steps, ttl, ch, wait_s)
    else:
        held = await _admit(names, ttl, ch, wait_s, slots)
    admitted_at = time.monotonic()
    uncertain = False
    cause: BaseException | None = None
    block = _RefusalBlock() if refusal else None
    entered: contextvars.Token[_RefusalBlock | None] | None = None

    def mark_uncertain(value: bool) -> None:
        nonlocal uncertain
        uncertain = value

    try:
        if block is not None:
            entered = _refusal_block.set(block)
        if slots:
            _require_one_of_each(held, slots)
        loop_deadline, send_deadline = _work_deadlines(held, ttl)
        deadline = asyncio.timeout_at(loop_deadline)
        try:
            async with deadline:
                with rmt_carry.under_lease(send_deadline):
                    yield mark_uncertain
        except TimeoutError:
            if not deadline.expired():
                raise
            raise BackendUnavailableError(
                "the fenced write exceeded its deadline; retry shortly",
                operation="leased_write",
                outcome_unknown=uncertain,
            ) from None
    except BaseException as e:
        cause = e
        raise
    finally:
        if block is not None:
            # The body has ended, so nothing in it waits for a take started now: a task it
            # left running may take its own admission, which waits for this release.
            block.open = False
        if uncertain:
            # Until their TTL runs out, a deletion of these scopes waits for them and a
            # write of the same key is refused busy; other writes take another stripe. A
            # gate guards no send, so it is released.
            expiring = [lease for lease in held if lease.name not in gates]
            ids = [i for i in (fence_id(lease.name) for lease in expiring) if i]
            log.warning(
                "lease_writes: fences left to expire: fences=%d ids=%s held_s=%.2f ttl_s=%.0f"
                " cause=%s",
                len(expiring),
                ",".join(ids),
                time.monotonic() - admitted_at,
                ttl,
                "none" if cause is None else cause_summary(cause),
            )
            for lease in expiring:
                lease.let_expire()
        await finish_cleanup(_release_all(held), name="lease_writes.release")
        if entered is not None:
            _refusal_block.reset(entered)
