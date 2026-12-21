"""The retention stamps a writer puts on each row of a table under namespace retention.

A row stores its namespace's own `retention_days` and `warm_days` and its org's default
`org_retention_days` (`server/core/retention_stamps.py`). Writers read them here, once per
batch for the batch's distinct (org, namespace) keys, from a per-process cache whose
entries live `namespace_retention_cache_ttl_s`. An entry's age counts from the start of
the read that filled it, so no entry is served later than that after a change, however
long the read took. A namespace or org with no row is cached as 0.

A failed read fails the write: a row stamped 0 follows the table default, which can
delete it sooner than its namespace asked.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from server.core.repo_base import _CHClient
from server.core.retention_stamps import STAMP_COLUMNS, row_key
from server.core.ttl_cache import TtlCache
from server.identity.store import retention as retention_repo
from server.settings import settings

Key = tuple[str, str]


@dataclass(frozen=True)
class Stamp:
    retention_days: int
    org_retention_days: int
    warm_days: int
    # When the read that filled it started (monotonic): `ch.insert` sends no attempt
    # later than this plus the catalog's cap on the cache TTL.
    read_at: float


_CACHE: TtlCache[Key, Stamp] = TtlCache(
    lambda: settings.namespace_retention_cache_ttl_s,
    name="identity.retention_stamps",
    maxsize=200_000,  # not a setting: a memory bound
)
# Keys being read now: a concurrent miss for one waits on that read.
_INFLIGHT: dict[Key, asyncio.Future[Stamp]] = {}


async def _read(keys: list[Key], ch: _CHClient | None) -> dict[Key, Stamp]:
    started = time.monotonic()
    generation = _CACHE.generation  # a `forget` while the read runs voids its puts
    own = await retention_repo.namespace_days(keys, ch=ch)
    orgs = await retention_repo.org_days(sorted({org for org, _ in keys}), ch=ch)
    out = {}
    for key in keys:
        days, warm = own.get(key, (0, 0))
        out[key] = Stamp(days, orgs.get(key[0], 0), warm, started)
    for key, stamp in out.items():
        _CACHE.put(key, stamp, started=started, generation=generation)
    return out


async def stamps(keys: set[Key], *, ch: _CHClient | None = None) -> dict[Key, Stamp]:
    """The stamp of each of `keys`. Raises when the read fails."""
    out: dict[Key, Stamp] = {}
    waits: dict[Key, asyncio.Future[Stamp]] = {}
    missing: list[Key] = []
    for key in keys:
        hit = _CACHE.get(key)
        if hit is not None:
            out[key] = hit
        elif key in _INFLIGHT:
            waits[key] = _INFLIGHT[key]
        else:
            missing.append(key)
    if missing:
        out.update(await _lead(missing, ch))
    for key, future in waits.items():
        try:
            # Shielded: cancelling this caller must not cancel the read others wait on.
            out[key] = await asyncio.shield(future)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if not future.cancelled() or (task is not None and task.cancelling()):
                raise
            # the read this key waited on was cancelled with its own caller
            out.update(await _lead([key], ch))
    return out


async def _lead(keys: list[Key], ch: _CHClient | None) -> dict[Key, Stamp]:
    """Read `keys`, letting a concurrent miss for any of them wait on this read."""
    loop = asyncio.get_running_loop()
    mine = {key: loop.create_future() for key in keys}
    _INFLIGHT.update(mine)
    try:
        read = await _read(keys, ch)
    except Exception as e:
        for future in mine.values():
            if not future.done():
                future.set_exception(e)
                future.exception()  # retrieved: a key nobody waited on logs nothing
        raise
    except BaseException:
        for future in mine.values():
            future.cancel()
        raise
    finally:
        for key, future in mine.items():
            if _INFLIGHT.get(key) is future:  # a `forget` may have handed the key to a later read
                del _INFLIGHT[key]
    for key, future in mine.items():
        if not future.done():
            future.set_result(read[key])
    return read


async def stamp_rows(ch: Any, table: str, rows: list[dict[str, Any]]) -> float:
    """The row stamper `ch.insert` calls (`server.wiring.wire`): sets the stamps of every
    row from its own (org, namespace), and answers when the oldest read it used
    started."""
    found = await stamps({row_key(row) for row in rows}, ch=ch)
    for row in rows:
        stamp = found[row_key(row)]
        values = (stamp.retention_days, stamp.org_retention_days, stamp.warm_days)
        row.update(zip(STAMP_COLUMNS, values, strict=True))
    return min(stamp.read_at for stamp in found.values())


def forget(org: str, namespace: str) -> None:
    """Drop this process's entry for a namespace and its read in flight, after its own
    change of it: the next stamp asked here reads again."""
    _CACHE.pop((org, namespace))
    _INFLIGHT.pop((org, namespace), None)


def forget_org(org: str) -> None:
    """Drop this process's entries for every namespace of an org and their reads in
    flight, after its own change of the org's default."""
    _CACHE.pop_where(lambda key, _stamp: key[0] == org)
    for key in [key for key in _INFLIGHT if key[0] == org]:
        del _INFLIGHT[key]
