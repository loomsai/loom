"""Where a pass waits: the await chain of every task that runs for one pass.

A pass cancelled at its deadline names only the deadline. The tasks still running near it
are the evidence of what it waited on: a second before the deadline, the supervisor logs
their chains of awaits, one line per distinct chain. A pass's tasks are the supervisor's
own and every task started under it (gather, TaskGroup, create_task), which inherit its
pass context; a task started in a fresh context is not one, and a chain awaiting it ends
at that await.

A chain ends at the last coroutine frame Python links to: the one awaiting a future (an
event, a lock, a sleep, a socket read, another task, a thread hand-off by `to_thread`), or
entering or stepping an async generator or `asynccontextmanager`, whose own frame is not
reachable from the coroutine awaiting it.
"""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any

from server.workers import pass_context

_MAX_DEPTH = 64  # not a setting: the innermost frames name the awaited call; deeper is recursion
_MAX_LINES = 32  # not a setting: the troubleshooting page names the cap


def await_chain(task: asyncio.Task[Any]) -> list[str]:
    """`path:line function` of each coroutine `task` is suspended in, outermost first.
    A chain deeper than `_MAX_DEPTH` keeps its innermost frames after a marker of how
    many outer ones it left out."""
    out: deque[str] = deque(maxlen=_MAX_DEPTH)
    seen = 0
    aw: Any = task.get_coro()
    while aw is not None:
        frame = getattr(aw, "cr_frame", None) or getattr(aw, "gi_frame", None)
        if frame is None:
            break
        code = frame.f_code
        out.append(f"{code.co_filename}:{frame.f_lineno} {code.co_qualname}")
        seen += 1
        aw = getattr(aw, "cr_await", None) or getattr(aw, "gi_yieldfrom", None)
    cut = [f"... {seen - len(out)} outer frames"] if seen > len(out) else []
    return [*cut, *out]


def pass_waits(
    ctx: pass_context.PassContext, supervisor_task: asyncio.Task[Any] | None
) -> tuple[list[str], int]:
    """One line per distinct await chain among the running tasks of the pass `ctx` names:
    how many tasks wait there, up to three of their names, and the chain. The chain of
    `supervisor_task` comes first, then the others by how many tasks share them. Also how
    many chains past `_MAX_LINES` it leaves out."""
    by_chain: dict[tuple[str, ...], list[str]] = {}
    lead: tuple[str, ...] | None = None
    for t in asyncio.all_tasks():
        if pass_context.of(t.get_context()) is not ctx:
            continue
        chain = tuple(await_chain(t))
        by_chain.setdefault(chain, []).append(t.get_name())
        if t is supervisor_task:
            lead = chain
    named = [(chain, sorted(names)) for chain, names in by_chain.items()]
    ordered = sorted(named, key=lambda kv: (kv[0] != lead, -len(kv[1]), kv[1]))
    lines = []
    for chain, names in ordered[:_MAX_LINES]:
        shown = ", ".join(names[:3]) + (", ..." if len(names) > 3 else "")
        lines.append(f"{len(names)} task(s) ({shown}): {' -> '.join(chain)}")
    return lines, max(0, len(ordered) - _MAX_LINES)
