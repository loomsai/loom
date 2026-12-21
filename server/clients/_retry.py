"""The retry policy every HTTP provider client (LLM and embedding) runs: which
failures a second attempt can clear, how long a call and its retries may take, how
many retries one upstream may receive, and what a failure the retries could not
clear is raised as.

A call's retries end at one wall-clock deadline (`retrying`'s `total_s`, or an
enclosing `call_budget`'s when that is earlier, as the LLM fallback opens one around
both of its models). The deadline bounds when a retry may start, never an attempt in
flight: each attempt keeps its client's request timeout. Retries to one upstream are
also held to a share of the first attempts to it over the last `SHARE_WINDOW_S`
seconds, in this process, so a failing provider is not sent a multiple of its load."""

from __future__ import annotations

import asyncio
import logging
import math
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal

import httpx
from tenacity import AsyncRetrying, RetryCallState

from server.clients._http_errors import configuration_refusal, permanent_refusal, status_text
from server.core import gcra
from server.core.diagnostics import public_diagnostics
from server.core.errors import ProviderUnavailableError, RetryBudgetExhaustedError

log = logging.getLogger(__name__)

# 408 request timeout, 409 conflict, 425 too early, 429 rate limited, the
# transient 5xx and 529 (Anthropic's "overloaded"). Any other 4xx (400, 401,
# 413, 422, …) is the request's problem: no retry.
RETRYABLE_STATUS: frozenset[int] = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 529})

BACKOFF_FIRST_S = 0.5  # not a setting: the first backoff; each later one doubles
BACKOFF_CAP_SHARE = 6  # not a setting: the longest backoff is the call's budget over this
READ_TIMEOUT_RESENDS = 1  # not a setting: a server that timed out answers no faster again
SHARE_WINDOW_S = 60  # not a setting: the window the retry share is counted over
RETRY_FLOOR = 3  # not a setting: retries per upstream per window the ratio never takes away
_MAX_UPSTREAMS = 64  # not a setting: bounds the share table; the least recently used leaves

RetryOutcome = Literal["sent", "budget_spent", "share_exhausted"]

_DEADLINE: ContextVar[float | None] = ContextVar("loom_call_deadline", default=None)
_now = time.monotonic  # the clock and the wait a test replaces
_sleep = asyncio.sleep


def is_retryable(exc: BaseException) -> bool:
    """A dropped connection or timeout at the transport, or a retryable status."""
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRYABLE_STATUS
    return False


def _deadline_in(total_s: float) -> float:
    """The earlier of the enclosing budget's deadline and now + `total_s`."""
    if not (math.isfinite(total_s) and total_s > 0):
        raise ValueError(f"a retry budget is a positive finite number of seconds, not {total_s}")
    own = _now() + total_s
    outer = _DEADLINE.get()
    return own if outer is None else min(outer, own)


@contextmanager
def call_budget(total_s: float) -> Iterator[float]:
    """One deadline for a provider call, its retries and its fallbacks: the earlier of
    the enclosing budget's and now + `total_s`. Yields the deadline."""
    deadline = _deadline_in(total_s)
    token = _DEADLINE.set(deadline)
    try:
        yield deadline
    finally:
        _DEADLINE.reset(token)


def spent(deadline: float) -> bool:
    """Whether a `call_budget`'s deadline has passed."""
    return _now() >= deadline


def retrying(*, total_s: float, upstream: str) -> AsyncRetrying:
    """Retries of one call to `upstream` on retryable failures (`is_retryable`), until
    the earlier of the enclosing `call_budget` and now + `total_s`. The wait is the
    larger of the backoff (0.5 s doubling, capped at `total_s` / 6) and the answer's
    Retry-After; a wait that does not fit the deadline ends the call at once, the last
    failure re-raised. After an httpx.ReadTimeout the call is resent once. A retry the
    upstream's share refuses (`take_retry`) raises RetryBudgetExhaustedError from the
    last failure, and no retry is sent. A ratio of 0 turns retries off: the first
    failure ends the call."""
    from server.settings import settings

    deadline = _deadline_in(total_s)
    cap = total_s / BACKOFF_CAP_SHARE
    read_timeouts = 0
    counted_in = 0  # the share second the retry about to be sent is counted in

    def before(rs: RetryCallState) -> None:
        # Every call counts toward the share, the ones that succeed first time included.
        if rs.attempt_number == 1:
            note_first(upstream)

    def retry(rs: RetryCallState) -> bool:
        nonlocal read_timeouts
        exc = _failure(rs)
        if exc is None or not is_retryable(exc):
            return False
        if settings.upstream_retry_budget_ratio <= 0:
            return False  # retries off: the failure ends the call as PROVIDER_UNAVAILABLE
        if isinstance(exc, httpx.ReadTimeout):
            read_timeouts += 1
            return read_timeouts <= READ_TIMEOUT_RESENDS
        return True

    def wait(rs: RetryCallState) -> float:
        backoff = min(BACKOFF_FIRST_S * 2.0 ** (rs.attempt_number - 1), cap)
        return max(backoff, _retry_after_s(_failure(rs)) or 0.0)

    def stop(rs: RetryCallState) -> bool:
        nonlocal counted_in
        if _now() + rs.upcoming_sleep >= deadline:
            _record(upstream, "budget_spent")
            return True  # reraise: the last failure
        counted = take_retry(upstream)
        if counted is None:
            _record(upstream, "share_exhausted")
            raise RetryBudgetExhaustedError(
                upstream, retry_after_s=retry_wait_s(upstream)
            ) from _failure(rs)
        counted_in = counted
        return False

    async def sleep(seconds: float) -> None:
        # The retry is counted before its wait, so calls failing together cannot all pass
        # the share; one a caller's own timeout cancels during the wait is never sent.
        try:
            await _sleep(seconds)
        except asyncio.CancelledError:
            give_back(upstream, counted_in)
            raise
        _record(upstream, "sent")

    return AsyncRetrying(
        sleep=sleep, before=before, retry=retry, wait=wait, stop=stop, reraise=True
    )


def _failure(rs: RetryCallState) -> BaseException | None:
    return rs.outcome.exception() if rs.outcome is not None else None


def _retry_after_s(exc: BaseException | None) -> float | None:
    """The Retry-After of a status answer (seconds or an HTTP date); None for any other
    failure."""
    if isinstance(exc, httpx.HTTPStatusError):
        response = exc.response
        return gcra.parse_headers(
            response.status_code, response.headers, now=time.time()
        ).retry_after_s
    return None


def _record(upstream: str, outcome: RetryOutcome) -> None:
    from server.observability.metrics import record_provider_retry

    record_provider_retry(upstream, outcome)


class _Share:
    """One upstream's first attempts and retries over the last `SHARE_WINDOW_S` seconds,
    in one-second buckets `[second, firsts, retries]`, oldest first."""

    __slots__ = ("buckets", "warned_at")

    def __init__(self) -> None:
        self.buckets: deque[list[int]] = deque()
        self.warned_at = -math.inf

    def slide(self, second: int) -> None:
        while self.buckets and self.buckets[0][0] <= second - SHARE_WINDOW_S:
            self.buckets.popleft()

    def add(self, second: int, *, firsts: int = 0, retries: int = 0) -> None:
        if not self.buckets or self.buckets[-1][0] != second:
            self.buckets.append([second, 0, 0])
        self.buckets[-1][1] += firsts
        self.buckets[-1][2] += retries

    def sums(self) -> tuple[int, int]:
        return sum(b[1] for b in self.buckets), sum(b[2] for b in self.buckets)

    def give_back(self, second: int) -> None:
        for bucket in self.buckets:
            if bucket[0] == second:
                bucket[2] -= 1
                return


_SHARES: OrderedDict[str, _Share] = OrderedDict()
_LOCK = threading.Lock()


def _share(upstream: str, second: int) -> _Share:
    """The upstream's share slid to `second`; the caller holds `_LOCK`."""
    share = _SHARES.get(upstream)
    if share is None:
        share = _SHARES[upstream] = _Share()
        if len(_SHARES) > _MAX_UPSTREAMS:
            _SHARES.popitem(last=False)
    else:
        _SHARES.move_to_end(upstream)
    share.slide(second)
    return share


def note_first(upstream: str) -> None:
    """One first attempt to `upstream`, counted in its share."""
    second = int(_now())
    with _LOCK:
        _share(upstream, second).add(second, firsts=1)


def take_retry(upstream: str) -> int | None:
    """Counts one more retry to `upstream` when it fits its share: with it, the retries
    of the last `SHARE_WINDOW_S` seconds stay within max(`RETRY_FLOOR`, ratio × first
    attempts). Returns the second it is counted in, None when it does not fit."""
    from server.settings import settings

    ratio = settings.upstream_retry_budget_ratio
    now = _now()
    second = int(now)
    with _LOCK:
        share = _share(upstream, second)
        firsts, retries = share.sums()
        if retries + 1 <= max(RETRY_FLOOR, ratio * firsts):
            share.add(second, retries=1)
            return second
        # Where diagnostics are not public the line is dropped: it takes no minute.
        warn = public_diagnostics() and now - share.warned_at >= SHARE_WINDOW_S
        if warn:
            share.warned_at = now
    if warn:
        log.warning(
            "provider retries: %s past its retry share (%d retries, %d first attempts in %d s)",
            upstream,
            retries,
            firsts,
            SHARE_WINDOW_S,
        )
    return None


def give_back(upstream: str, second: int) -> None:
    """Uncounts a retry `take_retry` counted in `second` that was never sent; nothing once
    that second has left the window."""
    with _LOCK:
        share = _SHARES.get(upstream)
        if share is not None:
            share.give_back(second)


def retry_wait_s(upstream: str) -> int:
    """Seconds until the oldest retry counted for `upstream` leaves the window, so one
    more fits: 1 to `SHARE_WINDOW_S`."""
    now = _now()
    with _LOCK:
        share = _share(upstream, int(now))
        oldest = next((b[0] for b in share.buckets if b[2]), None)
    if oldest is None:
        return 1
    return min(SHARE_WINDOW_S, max(1, math.ceil(oldest + SHARE_WINDOW_S - now)))


def reset() -> None:
    """Forgets every upstream's share."""
    with _LOCK:
        _SHARES.clear()


@contextmanager
def unavailable_after_retries(provider: str, model: str) -> Iterator[None]:
    """Around a provider client's call and its retries: a failure they could not clear
    (`is_retryable`, or the client's own timeout) is raised as ProviderUnavailableError,
    the original as its cause, so an op that needed the answer refuses with a 503 of
    category `dependency` instead of a 500. Any other failure is raised as it was: a
    request or key the provider refused is not the provider being down, and keeps its own
    error: one a 401, 403 or 404 answered is tagged with the call (`ConfigurationRefused`)
    for the transports to answer as PROVIDER_REFUSED, unless the next call can succeed
    with no operator step (`permanent_refusal`). A retry the provider's share refused stays
    RetryBudgetExhaustedError, named with the model and the last failure the same way."""
    try:
        yield
    except RetryBudgetExhaustedError as exc:
        raise RetryBudgetExhaustedError(
            provider,
            model=model,
            failure=_failure_text(last_failure(exc)),
            retry_after_s=exc.extra["retry_after_s"],
        ) from exc.__cause__
    except Exception as exc:
        if not (isinstance(exc, TimeoutError) or is_retryable(exc)):
            if isinstance(exc, httpx.HTTPStatusError) and permanent_refusal(exc):
                raise configuration_refusal(exc, provider, model) from exc.__cause__
            raise
        # Unquoted, so the request ledger's row keeps the model and the failure.
        raise ProviderUnavailableError(
            f"the {provider} model {model} did not answer after its retries ({_failure_text(exc)})",
            provider=provider,
            model=model,
        ) from exc


def _failure_text(exc: BaseException) -> str:
    """The status and the body's error code, else the error's class; never the error's
    text, which can quote the provider."""
    return status_text(exc) if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__


def last_failure(exc: BaseException) -> BaseException:
    """The failure a provider client's retries ended on: the cause of a
    ProviderUnavailableError, else `exc` itself."""
    if isinstance(exc, ProviderUnavailableError) and exc.__cause__ is not None:
        return exc.__cause__
    return exc
