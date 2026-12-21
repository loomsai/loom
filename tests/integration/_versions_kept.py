"""`versions_kept`, the merge pause the erasure integration tests run their cases under."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Iterable

from server.core.ch import get_client


@contextlib.asynccontextmanager
async def versions_kept(org: str, *tables: str) -> AsyncIterator[None]:
    """Merges of `tables` paused, so every version a write left is still a row when the
    erasure reads them (a merge keeps only a key's newest). A table's merges resume once a
    delete of `org` is pending on it: a paused table never applies the mutation, which by
    then covers every version the erasure read."""
    ch = get_client()
    paused = set(tables)
    for table in tables:
        await ch.execute(f"SYSTEM STOP MERGES {table}")

    async def start_merges(names: Iterable[str]) -> None:
        for table in sorted(names):
            await ch.execute(f"SYSTEM START MERGES {table}")
            paused.discard(table)

    async def resume_each_on_its_delete() -> None:
        # The tables still paused resume however the poll ends, or a failed poll would
        # leave the step waiting on a mutation a paused table never applies.
        try:
            while paused:
                pending = await ch.query_all(
                    "SELECT DISTINCT database || '.' || table AS t FROM system.mutations"
                    " WHERE NOT is_done AND position(command, {org:String}) > 0"
                    " AND database || '.' || table IN {tables:Array(String)}",
                    {"org": f"'{org}'", "tables": sorted(paused)},
                )
                await start_merges(str(r["t"]) for r in pending)
                if paused:
                    await asyncio.sleep(0.05)
        finally:
            await start_merges(paused)

    poller = asyncio.create_task(resume_each_on_its_delete())
    try:
        yield
    finally:
        poller.cancel()
        try:
            await poller  # a poll's own error surfaces here
        except asyncio.CancelledError:
            if (task := asyncio.current_task()) and task.cancelling():
                raise  # the test itself is cancelled, not only the poller
        finally:
            await start_merges(paused)  # those the poller failed to resume
