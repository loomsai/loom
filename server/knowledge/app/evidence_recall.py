"""`memory.recall`'s read of the turns extraction keeps: session search's evidence leg
(`server.knowledge.store.session_lexical`), paged by offset or by keyset, with the count of
every turn that matches. BM25 orders a relevance page, from the evidence corpus's word
statistics inside the namespace's retention window. Unlike session search it applies no
candidate cap, since its count must cover every match, and it numbers nothing, so the
turns of no named session (`-`) are read too.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from server.core import bm25
from server.core.ch import get_client
from server.knowledge.app import bm25 as bm25_app
from server.knowledge.domain.session_reach import Reach
from server.knowledge.store import session_lexical
from server.knowledge.store.session_lexical import Scoring, TurnFilter


async def recall_page(
    *,
    org: str,
    namespace: str,
    reach: Reach,
    tokens: list[str],
    match: Literal["all", "any"],
    since: datetime | None,
    until: datetime | None,
    agent: str | None,
    session_id: str | None,
    role: str | None,
    user_id: str | None,
    order: Literal["relevance", "recent"],
    limit: int,
    offset: int,
    cursor: tuple[datetime, str] | None,
) -> tuple[list[dict[str, Any]], int]:
    """(the page's rows, how many turns match in all). A turn holds every token
    (`match="all"`) or any; no token reads by the other filters alone. `matched` on a row
    is how many of `tokens` it holds. A filter left None reads every value."""
    filters = TurnFilter(
        org=org,
        namespaces=[namespace],
        reach=reach,
        narrow=match if tokens else "none",
        narrow_tokens=tokens,
        since=since,
        until=until,
        agent=agent,
        thread_id=session_id,
        role=role,
        user_id=user_id,
    )
    # Only a relevance page is ordered by score.
    scoring = await _scoring(org, namespace, reach, tokens) if order == "relevance" else None
    rows = await session_lexical.evidence_page(
        filters,
        scoring,
        counted=tokens,
        order=order,
        limit=limit,
        offset=offset,
        cursor=cursor,
    )
    return rows, await session_lexical.evidence_count(filters)


async def _scoring(org: str, namespace: str, reach: Reach, tokens: list[str]) -> Scoring | None:
    """What a relevance page scores with: each token's IDF and the average turn length.
    None without tokens or when the statistics cannot be read: every turn then scores 0
    and the page comes newest first."""
    if not tokens:
        return None
    stats = await bm25_app.session_stats(
        get_client(),
        org=org,
        namespaces=[namespace],
        corpora=("evidence",),
        floor_months=reach.floor_months(),
        tokens=tokens,
    )
    if stats is None:
        return None
    return Scoring(
        tokens=tokens, idfs=[bm25.idf(stats.df[t], stats.n) for t in tokens], avgdl=stats.avgdl
    )
