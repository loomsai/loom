"""Read many items of one edit-context batch at most `EDIT_CONTEXT_MAX_NAMES` at a time."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence

from server.code.api.models_symbol import EDIT_CONTEXT_MAX_NAMES


async def gather_edit_reads[T, R](
    items: Sequence[T],
    read: Callable[[T], Awaitable[R]],
    first_raised: type[BaseException] = Exception,
) -> list[R]:
    """`read` of each item in order, at most `EDIT_CONTEXT_MAX_NAMES` at once. A failed
    read cancels the running ones and those still queued, and its error is raised with its
    own cause: the first of type `first_raised` if one failed so, else the first."""
    gate = asyncio.Semaphore(EDIT_CONTEXT_MAX_NAMES)

    async def gated(item: T) -> R:
        async with gate:
            return await read(item)

    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(gated(item)) for item in items]
    except ExceptionGroup as e:
        preferred = [x for x in e.exceptions if isinstance(x, first_raised)]
        first = (preferred or e.exceptions)[0]
        raise first from first.__cause__  # its own cause, not the group
    return [task.result() for task in tasks]
