"""The mark of a memory a user said is wrong: `(contradicted by the user on <date>;
confirm first)` on a search hit, a recalled line and a file-context row.

A served memory is marked while one of the namespace's corrections that were not
dismissed contradicts it at the revision it holds now: any revision clears the mark. It is
marked for the correction's author, and for everyone once two or more authors contradicted
it. The map of contradicted memories is read once per namespace, replica and minute (Q8 of
`server.memory.store.user_corrections.contradicted`), one load at a time; no reader waits
longer than its own bound for it, and a load that finishes late fills the cache for the
next read. A dismiss drops the cached map and the load in flight. A token narrowed below
the namespace sees no mark.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from server.core.background import create_deferred_task
from server.core.hashing import hash_text
from server.core.ttl_cache import TtlCache
from server.identity.app.request_scope import request_narrowed
from server.memory.app.provenance import session_owner
from server.memory.domain.trust import hash_is_set
from server.memory.store import user_corrections as store
from server.memory.store.rows import version_time

log = logging.getLogger(__name__)

# memory_key -> [(author, memory_sha256, last correction)]
ContradictedMap = dict[str, list[tuple[str, str, datetime]]]

# not a setting: a mark is a hint, and this bound keeps its read off the op's critical path
MARK_LOAD_TIMEOUT_S = 2.0  # one Q8 load; a slow load still fills the cache for the next read
# not a setting: memory.for_file's allowance for that hint; a later load marks the next read
FOR_FILE_MARK_WAIT_S = 0.02  # how long memory.for_file waits, past its rows, for a load
# not a setting: the mark tolerates a minute of lag, as the other marks do
_CONTRADICTED: TtlCache[tuple[str, str], ContradictedMap] = TtlCache(
    60, name="memory.user_contradicted", maxsize=4096
)
# The one load in flight per namespace; an entry leaves when its task ends.
_LOADING: dict[tuple[str, str], asyncio.Task[ContradictedMap]] = {}


async def _load(org: str, namespace: str) -> ContradictedMap:
    """The namespace's map, cached; {} uncached on any error or timeout."""
    by_key: ContradictedMap = {}
    try:
        rows = await asyncio.wait_for(store.contradicted(org, namespace), MARK_LOAD_TIMEOUT_S)
        for r in rows:
            by_key.setdefault(str(r["memory_key"]), []).append(
                (str(r["author"]), hash_text(r["memory_sha256"]), r["last_at"])
            )
    except Exception as e:  # noqa: BLE001 — a mark is a hint; a failed read marks nothing
        log.warning("user-contradicted map of %s/%s unread: %s", org, namespace, e)
        return {}
    # Cached only while still the namespace's load: a dismiss during the read dropped it
    # (`forget_namespace`), and its map may hold the dismissed corrections.
    if _LOADING.get((org, namespace)) is asyncio.current_task():
        _CONTRADICTED.put((org, namespace), by_key)
    return by_key


def _done(value: ContradictedMap) -> asyncio.Future[ContradictedMap]:
    fut: asyncio.Future[ContradictedMap] = asyncio.get_running_loop().create_future()
    fut.set_result(value)
    return fut


def launch_contradicted(input: Any) -> asyncio.Future[ContradictedMap]:
    """The map of the request's namespace as a future, never blocking: done at once for a
    narrowed token ({}) or a cached map, else the one load in flight for the namespace,
    started when none is."""
    if request_narrowed():
        return _done({})
    key = (str(input.org), str(input.namespace))
    cached = _CONTRADICTED.get(key)
    if cached is not None:
        return _done(cached)
    task = _LOADING.get(key)
    if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
        task = create_deferred_task(_load(*key), name="memory.user_contradicted.load")
        _LOADING[key] = task
        task.add_done_callback(functools.partial(_loaded, key))
    return task


def _loaded(key: tuple[str, str], task: asyncio.Task[ContradictedMap]) -> None:
    """Drop the ended load, unless a newer one already took its place."""
    if _LOADING.get(key) is task:
        del _LOADING[key]


async def await_contradicted(
    fut: asyncio.Future[ContradictedMap], wait_s: float
) -> ContradictedMap:
    """The map once `fut` is done within `wait_s`, else {}; the load is never cancelled."""
    done, _ = await asyncio.wait({fut}, timeout=wait_s)
    return fut.result() if fut in done else {}


async def read_contradicted(input: Any, timeout_s: float) -> ContradictedMap:
    return await await_contradicted(launch_contradicted(input), timeout_s)


def forget_namespace(org: str, namespace: str) -> None:
    """Drop the namespace's cached map and its load in flight, which may have read before
    the dismiss: a dismiss shows at this replica's next read."""
    _CONTRADICTED.pop((org, namespace), None)
    _LOADING.pop((org, namespace), None)


def contradicted_date(
    key: str,
    sha: str,
    version: int,
    by_key: Mapping[str, Iterable[tuple[str, str, datetime]]],
    viewer: str,
) -> str:
    """The day of the newest correction that marks the row at `key` holding `sha` (or, with
    no stored hash, '' or the column's '0', written at `version`) for `viewer`, as
    `YYYY-MM-DD`; "" for no mark.
    A correction marks the revision it saw; the row is marked for an author of one, and
    for everyone once two or more authors made one."""
    written = version_time(version) if version else None
    picked = [
        (author, at)
        for author, said_sha, at in by_key.get(key, ())
        if (said_sha == sha if hash_is_set(sha) else written is not None and written <= at)
    ]
    authors = {author for author, _ in picked}
    if viewer not in authors and len(authors) < 2:
        return ""
    return max(at for _, at in picked).date().isoformat()


def apply_user_contradicted(
    hits: Iterable[Any], by_key: ContradictedMap, namespace: str, viewer: str | None = None
) -> None:
    """Set the `contradicted_by_user` of each search hit of `namespace`, the request's,
    from its map; a hit of another namespace (`all_mine`) is left unmarked."""
    if not by_key:
        return
    who = session_owner() if viewer is None else viewer
    for hit in hits:
        if hit.namespace and hit.namespace != namespace:
            continue
        hit.contradicted_by_user = contradicted_date(
            str(hit.memory_key),
            hash_text(hit._row_content_sha256),
            int(hit._row_version or hit.version or 0),
            by_key,
            who,
        )


async def mark_rows(
    input: Any, rows: list[dict[str, Any]], contradicted: asyncio.Future[ContradictedMap]
) -> None:
    """Mark the selected rows of `memory.for_file` of the request's namespace (the dicts
    holding the stored `content_sha256` and `version`), waiting at most
    `FOR_FILE_MARK_WAIT_S` for a load still in flight."""
    by_key = await await_contradicted(contradicted, FOR_FILE_MARK_WAIT_S)
    if not by_key:
        return
    viewer = session_owner()
    for row in rows:
        if str(row.get("namespace") or input.namespace) != input.namespace:
            continue
        row["contradicted_by_user"] = contradicted_date(
            str(row["memory_key"]),
            hash_text(row.get("content_sha256")),
            int(row.get("version") or 0),
            by_key,
            viewer,
        )
