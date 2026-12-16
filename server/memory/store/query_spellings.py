"""How the rows a search may read spell a set of lowercase words.

A whole-namespace read takes its counts from the spelling roll-up,
`loom.memory_spelling_freq`, in one read by key: its cost does not grow with the
namespace. The roll-up counts the default read set (served statuses, no type an
unfiltered search leaves out), whatever type or status the search names. A narrowed
read (`own_user`, `own_session`) counts over the caller's own rows instead: the
roll-up has no user or session axis, so it could hand back a spelling only other
users' rows hold."""

from __future__ import annotations

from typing import Any

from server.memory.domain.query_spelling import WORD_PATTERN
from server.memory.domain.search_sql import _build_where
from server.memory.domain.search_types import SearchQuery
from server.memory.domain.spelling_rollup_sql import TABLE

# A query asks about at most eight words (`query_spelling.MAX_CANDIDATES`), each with a
# few spellings: the LIMIT states that bound, and a cut keeps the spellings most rows use.
_NAMESPACE_COUNTS = f"""
SELECT spelling, toUInt64(uniqCombinedMerge(14)(rows_state)) AS n
FROM {TABLE}
WHERE org = {{org:String}} AND namespace = {{ns:String}} AND word IN {{tokens:Array(String)}}
GROUP BY spelling
ORDER BY n DESC, spelling
LIMIT 1000
"""


async def namespace_spelling_rows(
    ch: Any, org: str, namespace: str, tokens: list[str]
) -> dict[str, int]:
    """spelling -> how many rows of the namespace's default read set write it, for each
    word in `tokens`, from the roll-up. The counts are approximate (within a few
    percent) and lag a write by up to a refresh minute."""
    if not tokens:
        return {}
    rows = await ch.query_all(
        _NAMESPACE_COUNTS, params={"org": org, "ns": namespace, "tokens": tokens}
    )
    return {str(r["spelling"]): int(r["n"]) for r in rows}


async def spelling_rows(ch: Any, q: SearchQuery, tokens: list[str]) -> dict[str, int]:
    """spelling -> how many rows use it, for each word in `tokens` written in
    any case as a whole word (`WORD_PATTERN`), over the latest version of the
    rows `q`'s fact leg may read. A row counts once per spelling. It reads
    every such row: a narrowed read's own rows, pruned by its pinned user."""
    if not tokens:
        return {}
    where, params = _build_where(q)
    # A cheap substring test first; the word split below decides.
    where.append("multiSearchAnyCaseInsensitive(e.content_excerpt, {tokens:Array(String)})")
    params.update({"tokens": tokens, "word_re": WORD_PATTERN})
    rows = await ch.query_all(
        f"""
        SELECT spelling, count() AS n
        FROM (
            SELECT arrayJoin(arrayDistinct(arrayFilter(
                       w -> lower(w) IN {{tokens:Array(String)}},
                       extractAll(e.content_excerpt, {{word_re:String}})))) AS spelling
            FROM loom.memory_embeddings AS e FINAL
            WHERE {" AND ".join(where)}
        )
        GROUP BY spelling
        """,
        params=params,
    )
    return {str(r["spelling"]): int(r["n"]) for r in rows}
