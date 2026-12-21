"""When a caller cancels the current task at a deadline of its own.

`search.query` cancels a section still running at its deadline, and the section then
serves none of its hits; its sections and a section's last step carry that deadline here.
A wait inside that bounds itself by what is left reads `left_s` and ends first, so the task
answers with what it has: the knowledge section's wait for its sources' states
(`coverage_sources.beside`) reads it once, and the local reranker's wait for its inference
slot again as it waits, since the cut can move out while another call is a provider wait
(`sections.BudgetDeadline`). The tasks started inside `cut_by` carry it in their context;
outside, `left_s()` is `math.inf`, though another bound (a code.search stage deadline, a
caller's timeout) may still cancel the task.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_left: ContextVar[Callable[[], float] | None] = ContextVar("loom_cut_left", default=None)


@contextmanager
def cut_by(left: Callable[[], float]) -> Iterator[None]:
    """Declares that the caller cancels the tasks started inside once `left()`, seconds
    read again on every call, reaches 0; it cancels nothing itself."""
    token = _left.set(left)
    try:
        yield
    finally:
        _left.reset(token)


def left_s() -> float:
    """Seconds before the current task is cut (`cut_by`); `math.inf` when nothing cuts it."""
    left = _left.get()
    return math.inf if left is None else left()
