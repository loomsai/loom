"""Passes run the way the supervisor runs them, for a worker that keeps a cursor.

    passes = Passes("embedding_worker")
    await passes.run(lambda: w.run_pass())
    passes.cursor  # what the status row holds now

Each pass resumes from the cursor the last one left (`pass_context.resume_cursor`),
and a pass that leaves none keeps the one before, as `supervisor._record_status_row`
does. `stored` lists every cursor a pass left, in order.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from server.workers import pass_context


@dataclass
class Passes:
    worker: str
    cursor: str = ""
    stored: list[str] = field(default_factory=list)

    async def run(self, body: Callable[[], Awaitable[Any]]) -> Any:
        ctx = pass_context.begin(self.worker, resume_cursor=self.cursor)
        try:
            return await body()
        finally:
            if ctx.cursor:
                self.cursor = ctx.cursor
                self.stored.append(ctx.cursor)
            pass_context.clear()
