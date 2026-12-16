"""The rename plan's CPU work: one thread per process for its parses and one for its pure
passes, facts cached by blob id across requests, and a deadline a request never waits past.

An executor job cannot be cancelled. A parse still running at the deadline finishes on
the pool thread, and its done-callback caches the facts on the event loop thread
(`TtlCache` is not thread-safe), so the next call finds them; a job still queued at the
deadline returns without parsing (`pr_overlay._in_turn` follows the same pattern). The
pure passes run on their own thread, so a request whose last parse runs on past its
deadline does not wait for it to plan.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any, NamedTuple

from server.code.domain import declaration
from server.code.domain.extract import bounded_parse
from server.code.domain.rename.facts import FACTS_VERSION, FileFacts, failed_facts, file_facts
from server.core.ttl_cache import TtlCache

# One thread: parses run one at a time per process anyway (`bounded_parse`)
_PARSE_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="loom-rename-parse")
# Module sets, the plan and page rendering: off the event loop, one at a time
_PASS_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="loom-rename-pass")

type _Key = tuple[str, str, tuple[str, ...], int]
# (blob id, grammar, names, FACTS_VERSION) -> the file's facts. A parse that ran and
# failed is kept too: the same content fails the same way.
_FACTS: TtlCache[_Key, FileFacts] = TtlCache(
    900, name="code.rename_file_facts", maxsize=4096, weigh=FileFacts.weight, maxweight=64 << 20
)
_LATE: Any = object()  # queued past its deadline, or a parse that could not run here


class ParseItem(NamedTuple):
    path: str
    blob: str
    grammar: str
    source: bytes
    names: tuple[str, ...]  # the names Pass A finds in it


class Parsed(NamedTuple):
    facts: dict[str, FileFacts]
    late: list[str]  # not parsed by the deadline: their sites are parse_deadline
    parsed: int  # parsed in this call
    cached: int  # read from the facts cache


def _key(item: ParseItem) -> _Key:
    return (item.blob, item.grammar, item.names, FACTS_VERSION)


def _cached(item: ParseItem) -> FileFacts | None:
    """The cached facts of `item`'s blob, carrying its own path."""
    hit = _FACTS.get(_key(item))
    return hit if hit is None or hit.path == item.path else replace(hit, path=item.path)


def _job(item: ParseItem, deadline: float) -> Any:
    if time.monotonic() > deadline:  # queued for a request that has left: do not parse
        return _LATE
    wait = bounded_parse.LockWait(max(0.0, deadline - time.monotonic()))
    bounded_parse.LOCK_WAIT.set(wait)
    try:
        tree = bounded_parse.parse(declaration.parser_for(item.grammar), item.source)
    except (bounded_parse.ParseTimeout, RuntimeError, OSError) as e:
        if not bounded_parse.ran_here(e):  # the lock wait, or a child that failed to run
            return _LATE
        return failed_facts(item.path, item.blob, item.grammar, item.names, "parse_failed")
    return file_facts(item.path, item.blob, item.grammar, item.source, tree, item.names)


def _keep(key: _Key) -> Callable[[asyncio.Future[Any]], None]:
    def done(fut: asyncio.Future[Any]) -> None:  # on the loop thread
        if not fut.cancelled() and fut.exception() is None and fut.result() is not _LATE:
            _FACTS.put(key, fut.result())

    return done


async def facts_for(items: Sequence[ParseItem], *, deadline: float) -> Parsed:
    """Each item's facts, from the cache or one bounded parse, in `items` order, until
    `deadline` (monotonic). A parse the deadline cuts runs on, and caches its facts when
    it ends."""
    loop = asyncio.get_running_loop()
    out: dict[str, FileFacts] = {}
    late: list[str] = []
    parsed = 0
    for i, item in enumerate(items):
        if (hit := _cached(item)) is not None:
            out[item.path] = hit
            continue
        left = deadline - time.monotonic()
        if left <= 0:
            late.append(item.path)
            continue
        key = _key(item)
        ctx = contextvars.copy_context()
        fut = loop.run_in_executor(_PARSE_POOL, ctx.run, _job, item, deadline)
        fut.add_done_callback(_keep(key))
        done, _ = await asyncio.wait({fut}, timeout=left)
        if not done:  # the parse runs on; the rest wait for a later call
            for rest in items[i:]:
                if (hit := _cached(rest)) is not None:
                    out[rest.path] = hit
                else:
                    late.append(rest.path)
            break
        if (result := fut.result()) is _LATE:
            late.append(item.path)
            continue
        out[item.path] = result
        parsed += 1
    return Parsed(out, late, parsed, len(out) - parsed)


async def run[**P, T](fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """`fn(*args, **kwargs)`, a pure pass, on the pass pool."""
    call = functools.partial(contextvars.copy_context().run, fn, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(_PASS_POOL, call)
