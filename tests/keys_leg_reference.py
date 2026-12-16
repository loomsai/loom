"""The parity reference of knowledge.search's exact-key leg: one statement that reads
the hit columns and the vector of every chunk that holds one of the query's keys, and
orders by `(keys matched DESC, distance ASC)`. The leg ranks first and reads rows second
(`server.knowledge.app.lexical_leg.keys_page`); the parity tests hold its pages to this
statement's. The server sends no statement of this shape."""

from __future__ import annotations

from typing import Any

from server.knowledge.app.search import (
    ChunkHit,
    HybridSearchQuery,
    _common_where,
    _provenance,
    _structure,
)
from server.knowledge.store import source_candidates


def statement(q: HybridSearchQuery, *, limit: int) -> tuple[str, dict[str, Any]]:
    """The single statement over `q`'s filters and its first `limit` rows."""
    where, params = _common_where(q)
    params["keys"] = list(q.keys)
    params["top_k"] = int(limit)
    where.append("hasAny(keys, {keys:Array(String)})")
    sql = f"""
        SELECT
            namespace,
            source_uri,
            chunk_idx,
            doc_version,
            {source_candidates.HIT_FIELDS},
            cosineDistance(embedding, {{q:Array(Float32)}}) AS distance,
            arrayIntersect(keys, {{keys:Array(String)}}) AS matched
        FROM loom.chunks
        WHERE {" AND ".join(where)}
        ORDER BY length(matched) DESC, distance ASC
        LIMIT {{top_k:UInt32}}
    """
    return sql, params


async def hits(q: HybridSearchQuery, *, ch: Any, limit: int) -> list[ChunkHit]:
    """The statement's first `limit` rows as hits, in the order it returned them."""
    sql, params = statement(q, limit=limit)
    rows = await ch.query_all(sql, params=params)
    return [
        ChunkHit(
            namespace=r["namespace"],
            source_uri=r["source_uri"],
            chunk_idx=int(r["chunk_idx"]),
            doc_version=int(r["doc_version"]),
            content=r["content"],
            context=r["context"],
            tags=list(r["tags"] or []),
            distance=float(r["distance"]),
            ingested_at=r.get("ingested_at"),
            score=1.0 - float(r["distance"]),
            keys_matched=tuple(str(k) for k in (r.get("matched") or [])),
            **_structure(r),
            **_provenance(r),
        )
        for r in rows
    ]


def page_order(hit: ChunkHit) -> tuple[int, float, str, str, int, int]:
    """The leg's total order: keys matched descending, then distance, then key."""
    return (
        -len(hit.keys_matched),
        hit.distance,
        hit.namespace,
        hit.source_uri,
        hit.chunk_idx,
        hit.doc_version,
    )


async def page(q: HybridSearchQuery, *, ch: Any) -> list[ChunkHit]:
    """The page of `q.top_k` hits by `(keys matched DESC, distance ASC, key)`. The
    statement orders two rows of one count and one distance arbitrarily, so it is asked
    for more rows than the page and the key order is applied here; the read is wide
    enough when its last row does not tie with the page's last in both."""
    limit = 4 * int(q.top_k) + 64
    ranked = sorted(await hits(q, ch=ch, limit=limit), key=page_order)
    top = ranked[: q.top_k]
    if len(ranked) == limit and top:
        last, cut = ranked[-1], top[-1]
        assert (len(last.keys_matched), last.distance) != (len(cut.keys_matched), cut.distance), (
            "the reference read ends inside a full tie at the page's cut"
        )
    return top
