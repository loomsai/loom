"""Which of the chunks ClickHouse ranked a knowledge read serves, under either authority
(`server.knowledge.domain.serving`). Under the Postgres authority the heads say: one
Postgres read per fetch (two when a full page is fetched again), and one more for each
round of the late read of a fused search, three at most: the rows of its lexical hits
hold their revisions (`search_legs.LegPools.read`). Under the ClickHouse authority an
address serves the newest version among the chunks ranked, and no statement is sent: a
write stores its chunks before it retires the older version's, and both read as live
between the two. A search ordered by date is outside that rule (`served_search`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

from server.core import pg
from server.knowledge.domain.serving import behind_newest, serves
from server.knowledge.store import pg_documents


class _Hit(Protocol):
    @property
    def namespace(self) -> str: ...
    @property
    def source_uri(self) -> str: ...
    @property
    def revision(self) -> int: ...
    @property
    def doc_version(self) -> int: ...


async def stale(org: str, chunks: Sequence[_Hit]) -> list[bool]:
    """For each chunk, whether it is left out: under the Postgres authority one its
    source's head does not serve, under the ClickHouse authority one of a version older
    than another of its address in `chunks` (`behind_newest`)."""
    if not pg.enabled():
        return behind_newest((c.namespace, c.source_uri, c.doc_version) for c in chunks)
    if not chunks:
        return []
    heads = await pg_documents.serving(org, [(c.namespace, c.source_uri) for c in chunks])
    return [
        not serves(heads.get((c.namespace, c.source_uri)), c.revision, c.doc_version)
        for c in chunks
    ]


async def keep_served[H: _Hit](org: str, hits: list[H]) -> tuple[list[H], int]:
    """The hits served (`stale`), in order, and how many were left out."""
    flags = await stale(org, hits)
    return [h for h, gone in zip(hits, flags, strict=True) if not gone], sum(flags)


async def keep_served_apart[H: _Hit](
    org: str, page: list[H], pools: list[H], *, by_date: bool = False
) -> tuple[list[H], list[H]]:
    """The served hits of a page and of the wider pools its legs ranked, each in order.
    Under the Postgres authority one read of the heads judges both. Under the ClickHouse
    authority a hit is stale only beside a newer one of its address, so each list is
    judged on its own: a newer version that ranks in a pool and not on the page takes no
    address off the page; a search ordered by date (`by_date`) keeps both lists whole,
    as `served_search` does."""
    if not pg.enabled():
        if by_date:
            return page, pools
        return (await keep_served(org, page))[0], (await keep_served(org, pools))[0]
    kept, _ = await keep_served(org, [*page, *pools])
    alive = {id(h) for h in kept}
    return [h for h in page if id(h) in alive], [h for h in pools if id(h) in alive]


class _Ranked(_Hit, Protocol):
    @property
    def chunk_idx(self) -> int: ...


async def keep_served_chunks[H: _Ranked](org: str, hits: list[H]) -> tuple[list[H], int]:
    """The ranked hits a search serves, in order, and how many stale ones were left out
    (`keep_served`). Under the Postgres authority it keeps one hit per chunk, the best
    ranked: a source with no head serves every version ClickHouse holds. A hit ranked
    without its row (`ChunkHit.unread`) holds no revision yet, so it takes no chunk's
    place: the hits of its chunk ranked after it stay until its row is read and the
    rule judges the page again. A read hit of its chunk ranked before it still leaves
    it out. Under the ClickHouse authority an address serves one version, so its
    chunks are one each already."""
    kept, dropped = await keep_served(org, hits)
    if not pg.enabled():
        return kept, dropped
    seen: set[tuple[str, str, int]] = set()
    first = []
    for h in kept:
        if (key := (h.namespace, h.source_uri, h.chunk_idx)) in seen:
            continue
        first.append(h)
        if not getattr(h, "unread", False):
            seen.add(key)
    return first, dropped


async def served_search[H: _Ranked](
    org: str, fetch: Callable[[int], Awaitable[list[H]]], k: int, *, by_date: bool = False
) -> tuple[list[H], int]:
    """`fetch(k)`'s hits that are served, one per chunk (`keep_served_chunks`), and how
    many stale ones it left out. When it left any out of a full page, more may rank past
    it, so it fetches once more, `2 * k` deep.

    `by_date` is a search ordered by date. Under the ClickHouse authority it is served
    `fetch(k)`'s hits as they are: it keeps one hit a document itself, the row dated
    latest, and a later page takes any live version at or before its position as that
    answer. A version left out for one written later and dated earlier would leave the
    document on no page."""
    if by_date and not pg.enabled():
        return await fetch(k), 0

    async def once(n: int) -> tuple[list[H], int, int]:
        hits = await fetch(n)
        kept, dropped = await keep_served_chunks(org, hits)
        return kept, dropped, len(hits)

    kept, dropped, fetched = await once(k)
    if len(kept) < fetched and fetched >= k:
        kept, dropped, _ = await once(2 * k)
    return kept, dropped
