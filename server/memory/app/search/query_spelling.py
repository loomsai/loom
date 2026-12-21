"""The query text a search embeds: its lowercase words in the spelling the
rows it may read use most. An embedder reads `datalakecatalog` and
`DataLakeCatalog` as different strings, so the vector leg otherwise misses
rows that spell an identifier in CamelCase."""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from server.core.ch import get_client, statement_timeout
from server.core.errors import EmbedTimeoutError
from server.core.llm_free import reads_llm_free
from server.core.ttl_cache import TtlCache
from server.identity.app.request_scope import request_narrowed
from server.memory.api.models_search import MemorySearchFields
from server.memory.app.search.filters import read_filters
from server.memory.domain.query_spelling import apply_spellings, pick_spellings, spelling_candidates
from server.memory.domain.search_types import SearchQuery
from server.memory.store.query_spellings import namespace_spelling_rows, spelling_rows
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__package__)

# A cached answer's key: the read bounds and the words.
_Key = tuple[str, tuple[str, ...]]

# After a respelled embed times out, how long the text as typed may take:
# long enough for an embedding-cache hit, not for a provider call.
_CACHE_HIT_GRACE_S = 0.25
# Short queries repeat (an agent re-asks, a reader retypes) and a corpus's
# spelling changes slowly, so an answer is reused for a minute.
_CACHE_TTL_S = 60.0
_cache: TtlCache[_Key, dict[str, str]] = TtlCache(
    _CACHE_TTL_S, name="memory.query_spellings", maxsize=4096
)
# A lookup that fails or runs past the deadline skips only its own query.
# Narrowed lookups scan rows, so their failures also count toward a back-off.
# Failures that overlap (one recorded while another lookup ran) count once.
# A namespace whose narrowed lookups fail _BACKOFF_AFTER times in a row is not
# scanned again for a while: a minute, doubling with each further failure up to an
# hour; a success ends the streak. (org, namespace) -> (failures in a row,
# retry_at): until the back-off starts, retry_at is the last failure's time,
# which is what the overlap check compares; after, the time to try again.
# An entry expires an hour after its back-off ends, so a later failure starts a
# new streak, and the least recently read goes first past the size bound.
_BACKOFF_AFTER = 3
_MAX_BACKOFF_S = 3600.0
_MAX_DOUBLINGS = 6  # 60 s doubled six times passes the hour
_failed: TtlCache[tuple[str, str], tuple[int, float]] = TtlCache(
    _MAX_BACKOFF_S, name="memory.spelling_failures", maxsize=4096
)


def _lookup_for(
    input: MemorySearchFields, embedding_model: str
) -> tuple[_Key, Callable[[], Awaitable[dict[str, str] | None]]] | None:
    """The cache key of a lookup and the lookup itself; None when the query has no
    word to respell, the feature is off, or reads are LLM-free
    (`LOOM_READS_LLM_FREE`: one query embedding per read).

    A caller that may read every row of the namespace, whatever its body's filters,
    takes the roll-up's counts, which depend on the namespace alone. A narrowed caller
    (`own_user`, `own_session`, or a token bound below the namespace) counts over its
    own rows."""
    from server.settings import settings

    if reads_llm_free():
        return None
    tokens = spelling_candidates(
        input.query, max_words=settings.memory_search_query_spelling_max_words
    )
    if not tokens:
        return None
    if input.read_scope == "namespace" and not request_narrowed():
        key = (repr((input.org, input.namespace)), tuple(tokens))
        return key, functools.partial(_read_rollup, input.org, input.namespace, tokens)
    q = SearchQuery(
        org=input.org,
        namespace=input.namespace,
        **read_filters(input),
        embedding_model=embedding_model,
        query_vec=[],
        top_k=0,
    )
    return (repr(q), tuple(tokens)), functools.partial(_scan_own_rows, q, tokens)


async def _bounded(read: Awaitable[dict[str, int]]) -> dict[str, int]:
    # The outer bound also covers the wait for a pool slot and a reconnect; the inner
    # one makes ClickHouse stop the statement.
    async with asyncio.timeout(settings.memory_search_spelling_lookup_timeout_s):
        with statement_timeout(settings.memory_search_spelling_lookup_timeout_s):
            return await read


async def _read_rollup(org: str, namespace: str, tokens: list[str]) -> dict[str, str] | None:
    """lowercase word -> the identifier spelling the namespace's rows use instead ({}
    when none does), from one read of the roll-up by key, or None when the read failed
    or ran past its deadline. It never backs off: a narrowed caller's slow scans do not
    switch it off."""
    try:
        rows = await _bounded(namespace_spelling_rows(get_client(), org, namespace, tokens))
    except Exception as e:  # noqa: BLE001 — the spelling is a recall aid; the query embeds as typed
        degradations.partial("memory.search", "query_spellings_skipped", e)
        log.debug("query spelling lookup in %s failed: %r", namespace, e)
        return None
    return pick_spellings(tokens, rows)


async def _scan_own_rows(q: SearchQuery, tokens: list[str]) -> dict[str, str] | None:
    """As `_read_rollup`, from a scan of the rows `q` may read: a narrowed caller's own.
    The namespace backs off after failures in a row, and answers None while it does."""
    started = time.monotonic()
    where = (q.org, q.namespace)
    if _failed.get(where, (0, 0.0))[1] > started:
        return None
    try:
        rows = await _bounded(spelling_rows(get_client(), q, tokens))
    except Exception as e:  # noqa: BLE001 — the spelling is a recall aid; the query embeds as typed
        degradations.partial("memory.search", "query_spellings_skipped", e)
        _back_off(where, started, e)
        return None
    _failed.pop(where, None)
    return pick_spellings(tokens, rows)


def _back_off(where: tuple[str, str], started: float, e: Exception) -> None:
    """Count a narrowed lookup's failure toward its namespace's back-off."""
    # Read after the await. A failure recorded since this lookup started
    # (or a back-off begun) is the same slow moment, so it counts once.
    failures, retry_at = _failed.get(where, (0, 0.0))
    if retry_at > started:
        return
    now = time.monotonic()
    failures += 1
    backoff = 0.0
    if failures >= _BACKOFF_AFTER:
        doublings = min(failures - _BACKOFF_AFTER, _MAX_DOUBLINGS)
        backoff = min(_CACHE_TTL_S * 2**doublings, _MAX_BACKOFF_S)
    _failed.put(where, (failures, now + backoff), ttl_s=backoff + _MAX_BACKOFF_S)
    # One warning per streak, when its back-off starts; the rest log at debug.
    level = logging.WARNING if failures == _BACKOFF_AFTER else logging.DEBUG
    log.log(
        level,
        "query spelling lookup in %s failed (%d in a row), retrying in %.0f s: %r",
        where[1],
        failures,
        backoff,
        e,
    )


async def embed_query(
    embed: Callable[[str], Coroutine[Any, Any, list[float]]],
    text: str,
    input: MemorySearchFields,
    embedding_model: str,
) -> tuple[list[float], dict[str, str] | None]:
    """The vector for `text` with the corpus spellings of `input.query`'s
    words applied, and those spellings; None when `text` was embedded as
    typed because the lookup did not answer or the respelled embed failed.
    A lookup runs beside the embed of `text` as typed; a cached answer
    embeds only the text it names, and as typed only if that fails (after a
    timeout, only as long as an embedding-cache hit takes). The search fails
    only when every embed it tried failed."""
    found = _lookup_for(input, embedding_model)
    if found is None:
        return await embed(text), {}
    key, lookup = found
    as_typed: asyncio.Task[list[float]] | None = None
    try:
        spellings = _cache.get(key)
        if spellings is None:
            as_typed = asyncio.create_task(embed(text))  # overlaps the lookup
            started = time.monotonic()
            spellings = await lookup()
            if spellings is not None:
                _cache.put(key, spellings, started=started)
        if not spellings:
            return await (as_typed or embed(text)), spellings
        try:
            return await embed(apply_spellings(text, spellings)), spellings
        except Exception as e:  # noqa: BLE001 — the rewrite is a recall aid; the vector as typed serves
            degradations.partial("memory.search", "query_spellings_skipped", e)
            failure = e
        if as_typed is None and isinstance(failure, EmbedTimeoutError):
            # The provider hangs: only an embedding-cache hit can still answer
            # as typed, and one answers within _CACHE_HIT_GRACE_S.
            try:
                async with asyncio.timeout(_CACHE_HIT_GRACE_S):
                    return await embed(text), None
            except TimeoutError:
                raise failure from None
        vec = await (as_typed or embed(text))
        # Per request it shows as query_spellings_skipped; an outage would log it on every search.
        log.debug("embedding the respelled query failed, using it as typed: %r", failure)
        return vec, None
    finally:
        if as_typed is not None:
            as_typed.cancel()
            await asyncio.gather(as_typed, return_exceptions=True)
