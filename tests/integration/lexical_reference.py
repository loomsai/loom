"""The parity reference of knowledge.search's ranked lexical leg: one statement that
scores every candidate, reads its hit columns and its vector, and orders by
`(BM25 DESC, distance ASC)`. The leg ranks first and reads rows second
(`server.knowledge.app.lexical_leg`); the parity tests hold its pages to this
statement's. The server sends no statement of this shape."""

from __future__ import annotations

from typing import Any

from server.core import bm25
from server.knowledge.app.search import (
    ChunkHit,
    HybridSearchQuery,
    _common_where,
    _provenance,
    _structure,
)
from server.knowledge.store import lexical

# The leg's candidate test: a query token counted among the words the score counts.
CANDIDATE = lexical.CANDIDATE
# A candidate test on the two text indexes, whose tokenizer splits on `~` and on the
# control bytes where the score's split does not: for cost comparisons only.
TEXT_INDEX_CANDIDATE = (
    "(hasAnyTokens(content_lc, {toks:Array(String)})"
    " OR hasAnyTokens(context_lc, {toks:Array(String)}))"
)


def statement(q: HybridSearchQuery, *, limit: int, candidate: str = CANDIDATE) -> tuple[str, Any]:
    """The single ranked statement over `q`'s filters and its first `limit` rows."""
    where, params = _common_where(q)
    params["toks"] = q.tokens
    params["idfs"] = [float(x) for x in q.idfs]
    params["avgdl"] = float(q.avgdl)
    params["top_k"] = int(limit)
    where.append(candidate)
    where.append("content != ''")
    bm25_expr = bm25.bm25_sum_sql(
        bm25.tf_array_sql("countEqual(words, tok)", "{toks:Array(String)}"),
        "{idfs:Array(Float32)}",
        dl="length(words)",
        avgdl="{avgdl:Float32}",
    )
    sql = f"""
        WITH arrayConcat(splitByNonAlpha(context_lc), splitByNonAlpha(content_lc)) AS words
        SELECT
            namespace,
            source_uri,
            chunk_idx,
            doc_version,
            content,
            context,
            tags,
            chunk_metadata,
            toString(hidden_reason) AS hidden_reason,
            ingested_at,
            agent,
            session_id,
            toString(source_class) AS source_class,
            cosineDistance(embedding, {{q:Array(Float32)}}) AS distance,
            {bm25_expr} AS lexical
        FROM loom.chunks
        WHERE {" AND ".join(where)}
        ORDER BY lexical DESC, distance ASC
        LIMIT {{top_k:UInt32}}
        SETTINGS query_plan_direct_read_from_text_index = 0
    """
    return sql, params


async def hits(
    q: HybridSearchQuery, *, ch: Any, limit: int, candidate: str = CANDIDATE
) -> list[ChunkHit]:
    """The statement's first `limit` rows as hits, in the order it returned them."""
    sql, params = statement(q, limit=limit, candidate=candidate)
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
            **_structure(r),
            lexical_score=float(r["lexical"] or 0.0),
            ingested_at=r.get("ingested_at"),
            score=float(r["lexical"] or 0.0),
            **_provenance(r),
        )
        for r in rows
    ]


def page_order(hit: ChunkHit) -> tuple[float, float, str, str, int, int]:
    """The leg's total order: score descending, then distance, then key."""
    return (
        -hit.lexical_score,
        hit.distance,
        hit.namespace,
        hit.source_uri,
        hit.chunk_idx,
        hit.doc_version,
    )


async def page(q: HybridSearchQuery, *, ch: Any) -> list[ChunkHit]:
    """The page of `q.top_k` hits by `(BM25 DESC, distance ASC, key)`. The statement
    orders two rows of one score and one distance arbitrarily, so it is asked for more
    rows than the page and the key order is applied here; the read is wide enough when
    its last row does not tie with the page's last in both."""
    limit = 4 * int(q.top_k) + 64
    ranked = sorted(await hits(q, ch=ch, limit=limit), key=page_order)
    top = ranked[: q.top_k]
    if len(ranked) == limit and top:
        last, cut = ranked[-1], top[-1]
        assert (last.lexical_score, last.distance) != (cut.lexical_score, cut.distance), (
            "the reference read ends inside a full tie at the page's cut"
        )
    return top
