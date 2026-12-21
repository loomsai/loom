"""Every request of a knowledge-source client draws from its credential's upstream budget
before it is sent, and reports its answer (docs/architecture/upstream-budgets.md).

An entry point (a sync turn, an op's probe, a live search, a push renewal, a person
erasure's lookup) opens a `scope` naming the org, the credential, the upstream and the
principal; a client in it calls `draw` before each request and `observed` with each
answer. A draw outside a scope raises RuntimeError: an upstream call nobody accounts for
fails closed. A refusal is waited out while its wait fits the scope's deadline and longest
wait, else `draw` raises `BudgetDenied`, which each client raises as its own rate-limit
error. A store that cannot answer raises `upstream_budget.Unavailable`, and every later
draw of the scope raises it too, with no store call, so nothing is sent unmetered while
the store flaps. A step of the entry point with a time bound of its own, or whose calls
go out together, narrows the scope for its duration (`step`).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from server.core import gcra, upstream_budget
from server.core.ttl_cache import TtlCache
from server.core.upstream_budget import BudgetKey, Declared
from server.observability.metrics import record_upstream_answer, record_upstream_draw

# not a setting: a wait that would leave less than this before the deadline is not waited
SEND_MARGIN_S = 0.05
LIVE_WAIT_S = 5.0  # not a setting: a live call waits out one refusal this long at most
LIMIT_MEMO_S = 60.0  # not a setting: an unchanged header limit is reported at most once a minute
LIMIT_MEMO_MAX = 256  # not a setting: bounds the memo of reported limits


class BudgetDenied(Exception):
    """The budget refused this call and its wait does not fit the scope; each client
    raises its own rate-limit error from it. `paused_until` is when the budget lets the
    next call out."""

    def __init__(
        self, retry_after_s: float, paused_until: datetime, reason: gcra.DenyReason
    ) -> None:
        super().__init__(f"upstream budget refused the call: {reason}")
        self.retry_after_s = retry_after_s
        self.paused_until = paused_until
        self.reason = reason


@dataclass
class DrawScope:
    """Whose budget an entry point's upstream calls draw from, and what they learned:
    the latest time a refusal it gave up on or a throttle lets the next call out, and
    whether the store failed."""

    org: str
    cls: gcra.PrincipalClass
    credential_id: str
    upstream: str
    principal: str
    declared: Mapping[str, Declared] = field(default_factory=dict)
    deadline: float | None = None  # time.monotonic(); None: no deadline
    max_wait_s: float | None = None  # the longest single wait; None: the deadline bounds it
    batch: int = 1  # the draws of one method class that may go out together (`step`)
    paused_until: datetime | None = None
    unavailable: bool = False  # sticky: after one Unavailable every draw raises at once

    def note_pause(self, until: datetime | None) -> None:
        """Keep `until` as `paused_until` when it is later than the one kept."""
        if until is not None and (self.paused_until is None or until > self.paused_until):
            self.paused_until = until


_SCOPE: ContextVar[DrawScope | None] = ContextVar("upstream_draw_scope", default=None)
# The wait between two draws and the clock a deadline is read on; a test replaces both.
_sleep = asyncio.sleep
_monotonic = time.monotonic
# Budget key -> the header limit this process last reported for it.
_reported: TtlCache[BudgetKey, float] = TtlCache(
    LIMIT_MEMO_S, name="upstream.reported_limits", maxsize=LIMIT_MEMO_MAX
)


@contextmanager
def scope(
    org: str,
    cls: gcra.PrincipalClass,
    *,
    credential_id: str,
    upstream: str,
    principal: str,
    declared: Mapping[str, Declared] | None = None,
    deadline: float | None = None,
    max_wait_s: float | None = None,
) -> Iterator[DrawScope]:
    """The scope every upstream call inside it draws in, as `principal`'s share of the
    `cls` class. A nested scope replaces this one until it ends; tasks started inside
    share it."""
    s = DrawScope(
        org=org,
        cls=cls,
        credential_id=credential_id,
        upstream=upstream,
        principal=principal,
        declared=dict(declared or {}),
        deadline=deadline,
        max_wait_s=max_wait_s,
    )
    token = _SCOPE.set(s)
    try:
        yield s
    finally:
        _SCOPE.reset(token)


@contextmanager
def step(*, deadline: float | None = None, batch: int = 1) -> Iterator[None]:
    """Shape the current scope's draws for one step of its entry point. They wait for the
    budget until `deadline` (time.monotonic()) at the latest, so a step with a time bound
    of its own, such as an op's probe, is refused a wait it cannot finish instead of
    running out of time in it. Up to `batch` draws of one method class go out together,
    as one request's checks: a class drawn at a stated burst of fewer calls (a documented
    tier's one at a time) takes them at once, and the budget's later draws wait until the
    rate has paid them back. Outside a scope it changes nothing: a draw there raises.

    It narrows the scope object the tasks inside it share and puts the deadline and batch
    it found back on exit, so steps nest within one task; tasks running steps on one
    scope at once would restore each other's values out of order."""
    s = _SCOPE.get()
    if s is None:
        yield
        return
    before = s.deadline, s.batch
    if deadline is not None:
        s.deadline = deadline if s.deadline is None else min(s.deadline, deadline)
    s.batch = max(s.batch, batch)
    try:
        yield
    finally:
        s.deadline, s.batch = before


def current() -> DrawScope | None:
    """The scope this task's upstream calls draw in, if any."""
    return _SCOPE.get()


async def draw(method_class: str = "default", *, documented: Declared | None = None) -> None:
    """Take one call of `method_class` from the scope's budget, waiting out a refusal
    that fits the scope. `documented` is the upstream's published rate, used when the
    source declares none for the class. Raises BudgetDenied, upstream_budget.Unavailable,
    or RuntimeError outside a scope."""
    s = _SCOPE.get()
    if s is None:
        raise RuntimeError("an upstream call outside upstream_draw.scope")
    if s.unavailable:
        _count(s, method_class, "unavailable")
        raise upstream_budget.Unavailable(
            "the upstream budget store did not answer", operation="acquire"
        )
    key = BudgetKey(s.org, s.credential_id, s.upstream, method_class)
    declared = s.declared.get(method_class) or documented
    if declared is not None and declared.burst is not None and declared.burst < s.batch:
        declared = replace(declared, burst=float(s.batch))
    waited = False
    while True:
        try:
            # The store's own wait bounds its answer; the deadline bounds only the waits
            # for the budget, so a draw at the deadline still gets the store's answer.
            out = await upstream_budget.acquire(
                key, 1, s.cls, principal=s.principal, declared=declared
            )
        except upstream_budget.Unavailable:
            s.unavailable = True
            _count(s, method_class, "unavailable")
            raise
        if isinstance(out, upstream_budget.Grant):
            _count(s, method_class, "waited" if waited else "granted")
            return
        left = None if s.deadline is None else s.deadline - _monotonic()
        if (
            (left is not None and out.retry_after_s > left - SEND_MARGIN_S)
            or (s.max_wait_s is not None and out.retry_after_s > s.max_wait_s)
            or out.retry_after_s > gcra.MAX_PAUSE_S
        ):
            # When the budget lets the next call out: the stored pause, else the end of
            # the rate refusal's wait. Only a refusal the scope gives up on moves
            # `paused_until`: the end of a wait it finished is already past.
            resume = out.paused_until or datetime.now(UTC) + timedelta(
                seconds=min(out.retry_after_s, gcra.MAX_PAUSE_S)
            )
            s.note_pause(resume)
            _count(s, method_class, "refused")
            raise BudgetDenied(out.retry_after_s, resume, out.reason)
        waited = True
        await _sleep(out.retry_after_s)


def _count(s: DrawScope, method_class: str, outcome: str) -> None:
    record_upstream_draw(
        kind=s.upstream, method_class=method_class, principal_class=s.cls, outcome=outcome
    )


async def observed(
    status: int,
    headers: Mapping[str, str],
    method_class: str = "default",
    *,
    documented: Declared | None = None,
) -> None:
    """Teach the scope's budget what an upstream answer says about its limit, and keep
    the budget's pause after it as the scope's `paused_until`: the store's instant, the
    one the surfaces show. A refused answer the upstream gives as a success (a rate limit
    in a 200 body) comes as 429. Nothing outside a scope: an answer that arrived was
    drawn. An unchanged header limit is reported at most once per `LIMIT_MEMO_S` by this
    process."""
    s = _SCOPE.get()
    if s is None:
        return
    now = time.time()
    obs = gcra.parse_headers(status, headers, now=now)
    record_upstream_answer(
        kind=s.upstream,
        method_class=method_class,
        throttled=obs.throttled,
        unparsed=len(obs.unparsed),
    )
    if obs.empty:
        return
    key = BudgetKey(s.org, s.credential_id, s.upstream, method_class)
    if _memoized(key, obs):
        return
    paused = await upstream_budget.report(
        key, obs, declared=s.declared.get(method_class) or documented
    )
    if paused is None and obs.throttled and obs.retry_after_s is not None:
        # The store did not take the throttle: its Retry-After on this process's clock.
        pause = min(obs.retry_after_s, gcra.MAX_PAUSE_S)
        paused = datetime.fromtimestamp(now, tz=UTC) + timedelta(seconds=pause)
    s.note_pause(paused)


def _memoized(key: BudgetKey, obs: gcra.Observation) -> bool:
    """Whether `obs` holds only a header limit this process reported for `key` within
    `LIMIT_MEMO_S`; records it otherwise."""
    limit_only = not obs.throttled and not (obs.remaining == 0 and (obs.reset_s or 0.0) > 0)
    if not limit_only or obs.limit_rps is None:
        return False
    if _reported.get(key) == obs.limit_rps:
        return True
    _reported.put(key, obs.limit_rps)
    return False


def credential_ref(*, connection_id: str, source_id: str, sealed_id: str = "") -> str:
    """The id a budget names a credential by, never its secret: a sealed credential's
    id, else its account connection's, else the source's own."""
    if sealed_id:
        return sealed_id
    if connection_id:
        return f"connection:{connection_id}"
    return f"source:{source_id}"


def denial(exc: BaseException) -> BudgetDenied | None:
    """The budget refusal `exc` was raised from, if any."""
    return raised_from(exc, BudgetDenied)


def raised_from[E: BaseException](
    exc: BaseException, types: type[E] | tuple[type[E], ...]
) -> E | None:
    """`exc`, or the first error of its `__cause__` chain, that is one of `types`: each
    client raises its own error from a refusal or a transport failure."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        if isinstance(cur, types):
            return cur
        seen.add(id(cur))
        cur = cur.__cause__
    return None
