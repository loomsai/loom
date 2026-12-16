"""A request's write deadline: the last moment a write the request starts may begin.

The check that admits a call for an org draws it (`server.auth.tenancy.acted_for_and_held`,
which the op gate, the tenancy middleware and the routes outside the op registry run): this
process's monotonic clock plus `DEADLINE_S`. It lives in a context variable, so every task
the handler spawns carries it. Each attempt of a ClickHouse insert, a Postgres statement
that adds rows, a Postgres commit and the post-handler rows check it before they start;
past it they raise 504 REQUEST_DEADLINE, and a write that started in time lands within the
insert bound. Nothing else is cut: the handler and its reads, a stream's included, run as
long as they like. An erasure a call runs stops before the deadline and is left to the
recovery worker (`server.erasure.app.saga.run_saga`). So once an org is stopped, the last
write of a call admitted before, but for the few writes `lifted` lets through, lands within
the stale bound, the deadline and the insert bound
(docs/architecture/failure-and-recovery.md).

A worker pass, the boot and a CLI command draw no deadline: their own bounds apply. A
task started with `background.detached_task` belongs to no request and carries none.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from server.core.errors import RequestDeadlineError

DEADLINE_S = 600.0  # not a setting: an org's deletion waits this long for calls already admitted
# The time a call keeps after work it stops short of the deadline, for the writes that follow:
# an erasure's terminal rows and collection.delete's removal of the collection
# (`server.erasure.app.saga.run_saga`), code.repo.remove's namespace delete and purge
# registration, memory.reindex's page, then each call's audit and replay rows.
HANDOFF_BEFORE_DEADLINE_S = 60.0  # not a setting: a share of the fixed write deadline

_deadline: ContextVar[float | None] = ContextVar("loom_write_deadline", default=None)


def start() -> None:
    """Draw the deadline of the call being admitted: now plus `DEADLINE_S`. A call that
    already has one keeps it, so a second check in its handler never moves it later."""
    if _deadline.get() is None:
        _deadline.set(time.monotonic() + DEADLINE_S)


def clear() -> None:
    """No deadline, for the next call a task serves (an MCP batch runs its calls in one)."""
    _deadline.set(None)


@contextmanager
def lifted() -> Iterator[None]:
    """No deadline inside the block, for the few writes that must not be refused: the
    registration of a purge its call has committed to, a marked call's ledger row and
    this process's carry acknowledgement."""
    token = _deadline.set(None)
    try:
        yield
    finally:
        _deadline.reset(token)


def left_s() -> float | None:
    """Seconds until the deadline (negative once past it), or None without one."""
    deadline = _deadline.get()
    return None if deadline is None else deadline - time.monotonic()


def passed() -> bool:
    left = left_s()
    return left is not None and left <= 0


def refusal(what: str) -> RequestDeadlineError:
    """The error for `what`, a write that was not started past the deadline."""
    return RequestDeadlineError(
        f"{what} was not started: the request ran past its write deadline; retry it"
    )


def check(what: str) -> None:
    """Refuse `what`, a write about to start, once the request's deadline has passed."""
    if passed():
        raise refusal(what)
