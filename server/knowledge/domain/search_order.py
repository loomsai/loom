"""`order: "recent"` on `knowledge.search`: what a search ordered by date may not ask
for, and the key its hits are ordered by. Pure: no I/O.
"""

from __future__ import annotations

from datetime import datetime

from server.core.errors import (
    GlossaryNeedsLexicalError,
    GlossaryOrderRecentError,
    OrderRecentNeedsAWordError,
    OrderRecentNeedsLexicalError,
    OrderRecentNoRerankError,
)

# The `source` of a hit ordered by date. Its `distance` is no cosine, so it is not the
# `knowledge` marker the retrieval-quality metrics read a similarity from.
UNSCORED_SOURCE = "knowledge_recent"
# The largest `doc_version` its `UInt64` column holds.
LAST_VERSION = 2**64 - 1


def check_recent(
    *, search_mode: str, rerank: str, narrow_spans: bool, tokens: list[str], contains: str | None
) -> None:
    """Refuse what a search ordered by date cannot serve, each message naming the fix
    first. `rerank` of "" and "none" name no reranker, and `tokens` are the query's
    words as the lexical leg matches them. A request that names a literal (`contains`)
    needs no word: the literal says which documents to list."""
    if search_mode != "lexical":
        raise OrderRecentNeedsLexicalError(
            'Set search_mode to "lexical" to order by date. ClickHouse pushes the top-k '
            "into the vector scan only when the distance is the one sort key."
        )
    if rerank not in ("", "none") or narrow_spans:
        raise OrderRecentNoRerankError(
            'Leave out rerank and narrow_spans to order by date, or send order "relevance". '
            "A reranker reorders the page, and span narrowing embeds the query, which a "
            "search ordered by date does not."
        )
    if not tokens and not contains:
        raise OrderRecentNeedsAWordError(
            "Put a word to match in the query, send contains for an exact string, or use "
            "knowledge.list with since and until to read documents by date without "
            "either."
        )


def check_glossary(*, search_mode: str, order: str) -> None:
    """Refuse `glossary` where it cannot add a passage, each message naming the fix
    first: its pass is lexical, and its passages go after the ordinary hits, which a
    page in date order has no place for."""
    if search_mode == "semantic":
        raise GlossaryNeedsLexicalError(
            'Set search_mode to "hybrid" or "lexical", or leave out glossary. The '
            "glossary adds passages from a lexical pass, which a semantic search does "
            "not run."
        )
    if order == "recent":
        raise GlossaryOrderRecentError(
            'Set order to "relevance", or leave out glossary. The glossary places its '
            "passages after the ordinary hits, and a search ordered by date would no "
            "longer be in date order."
        )


def newest_first(
    dated_at: datetime | None, namespace: str, source_uri: str, doc_version: int
) -> tuple[datetime, str, str, int]:
    """The key the order statement sorts its rows by, for a merge of the pages it
    ordered and for a position in the order (`search_cursor.Position`): largest first
    is newest first, then namespace, address and document version descending."""
    return (dated_at or datetime.min, namespace, source_uri, doc_version)


def copy_position(
    dated_at: datetime | None, namespace: str, source_uri: str
) -> tuple[datetime, str, str, int]:
    """A mirrored copy's place in the order, under the namespace and address it is
    served at: before every row of that address and second. A mirror row's version is
    not on the counter of the document stored at that address, and no read tells a
    later page which copies answered, so a copy is placed by its date and address
    alone. With the largest version, a position at any row of its address and second
    is at or after the copy: a page that ended there has passed every copy of it."""
    return newest_first(dated_at, namespace, source_uri, LAST_VERSION)


__all__ = [
    "LAST_VERSION",
    "UNSCORED_SOURCE",
    "check_glossary",
    "check_recent",
    "copy_position",
    "newest_first",
]
