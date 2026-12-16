"""The fetch of a read that locates its heads under FINAL and fetches them by
`(memory_id, version)` without it.

The two statements are not one snapshot. A write to a located key that lands after the
locate, followed by a merge that drops the located version before the fetch, leaves the
fetch one row short while the key is live. A located version the fetch does not return
therefore means the key moved, to a newer version or to a tombstone, or that the fetch
ran on a replica that trails the locate's. `fetch_located` locates such keys again and
fetches what that locate names.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from server.core.errors import BackendUnavailableError

# not a setting: it bounds a retry inside one read
RELOCATE_ROUNDS = 3

_Rows = list[dict[str, Any]]


def _pair(row: dict[str, Any]) -> tuple[str, int]:
    return (str(row["memory_id"]), int(row["version"]))


def missing_keys(located: Sequence[dict[str, Any]], fetched: Sequence[dict[str, Any]]) -> list[str]:
    """The `memory_key` of each row of `located` whose `(memory_id, version)` is not
    among `fetched`, in located order."""
    got = {_pair(r) for r in fetched}
    return [str(r["memory_key"]) for r in located if _pair(r) not in got]


async def fetch_located(
    located: _Rows,
    *,
    fetch: Callable[[_Rows], Awaitable[_Rows]],
    relocate: Callable[[list[str]], Awaitable[_Rows]],
) -> _Rows:
    """The fetched row of every key of `located` that is live when the read ends, at the
    version the read last located it at.

    `fetch` reads the rows of the located rows it is given; `relocate` runs the locate
    for the keys it is given. A fetch that returns every located row sends nothing more.
    Otherwise the keys it left out are located again and fetched, at most
    `RELOCATE_ROUNDS` times: a key the locate no longer returns was deleted and is left
    out of the answer. A key still missing after the last round raises
    `BackendUnavailableError`, so no answer is short of a live key."""
    fetched = await fetch(located)
    moved = missing_keys(located, fetched)
    for _ in range(RELOCATE_ROUNDS):
        if not moved:
            return fetched
        again = await relocate(moved)
        if not again:
            return fetched
        more = await fetch(again)
        fetched += more
        moved = missing_keys(again, more)
    if moved:
        raise BackendUnavailableError(
            "every fetch of the read lacked the version just located for one of its keys;"
            " resend the call"
        )
    return fetched
