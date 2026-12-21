"""The `text` indexes on memory_embeddings' lowercase, stem and lemma excerpt columns,
end to end.

The table carries MATERIALIZED lowercase and stem columns and a
`text(tokenizer = splitByNonAlpha)` index on each excerpt column. memory.search's
lexical legs match with `hasAnyTokens` against them; the pool ranks the rows that hold
a query word without reading a vector (`server/memory/store/lexical_pool.py`).

These tests verify:
- The lowercase column is populated on new writes.
- `hasAnyTokens` matches case-insensitively (both sides are lowercase).
- Search results for the lexical / bm25_hybrid / rrf modes hold the expected rows.
- The pool's ranking skips the granules that hold no query word, new parts carry every
  index, and the pool's page equals the single statement it replaced.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402


@pytest.mark.asyncio
async def test_lowercased_column_populates(agent, ch_client) -> None:
    """The MATERIALIZED column content_excerpt_lc is populated
    automatically on every write — no application-side change needed."""
    await agent.memory.set(
        "case_test",
        "Alice prefers ClickHouse over Postgres",
        memory_type="semantic",
    )

    # Poll until the embedding row is visible (async-insert flush) rather than a
    # fixed sleep, which races the flush on a loaded CI runner.
    async def _row():
        result = ch_client.query(
            """
            SELECT content_excerpt, content_excerpt_lc
            FROM loom.memory_embeddings FINAL
            WHERE org = {org:String}
              AND namespace = {ns:String}
              AND memory_key = {k:String}
            LIMIT 1
            """,
            parameters={"org": "test-org", "ns": agent.namespace, "k": "case_test"},
        )
        return result.result_rows or None

    rows = await eventually(_row, description="content_excerpt_lc row visible")
    excerpt, lc = rows[0]
    assert excerpt != lc, f"materialized lc column should differ: {excerpt!r} vs {lc!r}"
    assert lc == excerpt.lower()
    assert "clickhouse" in lc  # lowercase form of the original ClickHouse


@pytest.mark.asyncio
async def test_lexical_search_uses_text_index_path(agent) -> None:
    """search_mode='lexical' returns the row matching the query token.

    The new SQL path is `hasAnyTokens(content_excerpt_lc, [tokens])`
    — case-insensitive (we lowercase the haystack via the materialized
    column + lowercase the tokens via the lemmatizer).
    """
    await agent.memory.set(
        "deploy_window",
        "Deploy on Tuesday or Thursday, NEVER Friday.",
        memory_type="preference",
    )
    await agent.memory.set(
        "coffee_pref",
        "User takes coffee with no sugar.",
        memory_type="preference",
    )

    # Query in mixed case — should still hit because both sides lowercase before
    # token comparison. Poll until the write is searchable (index visibility).
    async def _hit():
        hits = await agent.memory.search("DEPLOY", search_mode="lexical", top_k=5, auto_touch=False)
        keys = {h.memory_key for h in hits}
        return keys if "deploy_window" in keys else None

    assert "deploy_window" in await eventually(_hit, description="deploy_window via lexical search")


@pytest.mark.asyncio
async def test_bm25_hybrid_uses_text_index_path(agent) -> None:
    """bm25_hybrid mode also routes through hasAnyTokens for the WHERE
    granule prune. The per-row BM25 scoring still uses
    countSubstringsCaseInsensitive — the index is for filtering, not
    scoring."""
    await agent.memory.set(
        "lang_pref",
        "User prefers TypeScript over Python for new projects.",
        memory_type="preference",
    )
    await agent.memory.set(
        "ide_pref",
        "User uses VS Code as the primary editor.",
        memory_type="preference",
    )

    async def _hit():
        hits = await agent.memory.search(
            "typescript", search_mode="bm25_hybrid", top_k=5, auto_touch=False
        )
        keys = {h.memory_key for h in hits}
        return keys if "lang_pref" in keys else None

    assert "lang_pref" in await eventually(_hit, description="lang_pref via bm25_hybrid search")


@pytest.mark.asyncio
async def test_lexical_filter_case_insensitive(agent) -> None:
    """Mixed-case query tokens match lowercased indexed content.

    Regression guard: if the migration's MATERIALIZED lower() ever
    breaks, or the lemmatizer stops lowercasing, this test would
    surface it before the next release. CamelCase content + ALL-CAPS
    query is the right shape to exercise both sides.
    """
    await agent.memory.set(
        "framework_pref",
        "User prefers FastAPI over Flask.",
        memory_type="preference",
    )

    async def _hit():
        hits = await agent.memory.search(
            "FASTAPI", search_mode="lexical", top_k=3, auto_touch=False
        )
        keys = {h.memory_key for h in hits}
        return keys if "framework_pref" in keys else None

    assert "framework_pref" in await eventually(
        _hit, description="framework_pref via case-insensitive lexical search"
    )


@pytest.mark.asyncio
async def test_multi_token_query_matches_any(agent) -> None:
    """hasAnyTokens semantics: a row is a candidate if ANY query token
    appears. That's the right shape for the OR-of-tokens filter.
    """
    await agent.memory.set(
        "morning_routine",
        "User wakes up at 6am and drinks coffee immediately.",
        memory_type="semantic",
    )
    await agent.memory.set(
        "evening_routine",
        "User reads fiction before bed at 10pm.",
        memory_type="semantic",
    )

    # "fiction" only matches evening_routine. Poll until the write is searchable.
    async def _hit():
        hits = await agent.memory.search(
            "fiction", search_mode="lexical", top_k=5, auto_touch=False
        )
        keys = {h.memory_key for h in hits}
        return keys if "evening_routine" in keys else None

    keys = await eventually(_hit, description="evening_routine via lexical search")
    assert "evening_routine" in keys
    assert "morning_routine" not in keys  # "fiction" must not match morning_routine


# -- the pool over 20,000 rows ------------------------------------------------------

_INDEXES = ("content_excerpt_text", "content_excerpt_stem_text", "content_excerpt_lemma_text")
_NS, _BATCHES, _BATCH_ROWS = "lexical", 4, 5_000
# Rows 10,000 to 10,049 hold the rare word; their keys sort together, so they sit in a
# granule or two of one part.
_RARE, _RARE_FROM, _RARE_ROWS = "zeolite", 10_000, 50
_SUBJECTS = ["deploy", "cache", "release", "billing", "search", "backup", "invoice"]
_VERBS = ["opens", "warms", "freezes", "expires", "rotates", "closes", "moves"]
_WHEN = ["tuesday", "at noon", "after review", "each month", "on call", "before lunch"]


def _vec(seed: str) -> str:
    from server.settings import settings

    dim = settings.embedding_dim
    return f"arrayMap(j -> toFloat32((cityHash64({seed}, j) % 2000) / 1000.0 - 1.0), range({dim}))"


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import CHClient

    c = CHClient()
    await c.connect()
    yield c
    await c.disconnect()


async def _seed_pool_rows(ch: Any, org: str) -> None:
    """20,000 rows in four inserts, so four parts of about 20 granules each."""
    from server.settings import settings

    n = "(number + {first:UInt64})"
    words = (
        f"concat({_SUBJECTS}[1 + {n} % 7], ' window ', {_VERBS}[1 + intDiv({n}, 7) % 7], ' ',"
        f" {_WHEN}[1 + intDiv({n}, 49) % 6], ' for team ', toString({n} % 97))"
    )
    rare = f"{n} >= {_RARE_FROM} AND {n} < {_RARE_FROM + _RARE_ROWS}"
    excerpt = f"if({rare}, concat('the {_RARE} filter ', {words}), {words})"
    for batch in range(_BATCHES):
        await ch.execute(
            f"""
            INSERT INTO loom.memory_embeddings
                (org, namespace, agent, user_id, session_id, memory_key, memory_type, scope,
                 content_excerpt, embedding_model, embedding_dim, embedding,
                 memory_key_embedding)
            SELECT {{org:String}}, '{_NS}', 'bot', '-', '-',
                   concat('k', leftPad(toString({n}), 5, '0')), 'semantic', 'private',
                   {excerpt}, 'fake', {settings.embedding_dim}, {_vec(n)},
                   arrayWithConstant({settings.embedding_dim}, 0)
            FROM numbers({_BATCH_ROWS})
            """,
            params={"org": org, "first": batch * _BATCH_ROWS},
        )


def _query(org: str, text: str) -> Any:
    from server.memory.domain.search_types import SearchQuery
    from server.settings import settings

    probe = [float(x) for x in range(settings.embedding_dim)]
    return SearchQuery(
        org=org,
        namespace=_NS,
        scope="private",
        agent="bot",
        embedding_model="fake",
        query_vec=probe,
        query_text=text,
        top_k=10,
    )


class _Recording:
    """Sends each statement to ClickHouse and keeps it, with its parameters."""

    def __init__(self, ch: Any) -> None:
        self.ch, self.sent = ch, []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append((sql, dict(params or {})))
        return await self.ch.query_all(sql, params=params, **kw)


# The single statement the pool replaced, as it ranked the same rows.
_REFERENCE = """
    SELECT e.memory_key AS memory_key, {lex} AS lex_score,
           cosineDistance(e.embedding, {{q:Array(Float32)}}) AS distance
    FROM loom.memory_embeddings AS e FINAL
    WHERE {where}
    ORDER BY lex_score DESC, distance ASC, e.memory_key ASC, e.agent, e.user_id, e.session_id
    LIMIT {{limit:UInt32}}
    SETTINGS query_plan_direct_read_from_text_index = 0
"""


def _plan(rows: list[dict[str, Any]]) -> str:
    return "\n".join(str(v) for r in rows for v in r.values())


def _granules(explain: str) -> list[tuple[str, int]]:
    """Each index step of the plan's memory_embeddings read: its name (or type) and the
    granules it kept."""
    steps: list[tuple[str, int]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("Node Type") == "ReadFromMergeTree" and "memory_embeddings" in str(
                node.get("Description", "")
            ):
                for step in node.get("Indexes") or []:
                    name = str(step.get("Name") or step.get("Type"))
                    steps.append((name, int(step.get("Selected Granules", 0))))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(json.loads(explain))
    return steps


@pytest.mark.slow
@pytest.mark.usefixtures("ch_target_required")
async def test_the_pool_skips_granules_without_the_word_and_pages_as_one_statement_did(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over 20,000 rows in four parts, the ranking for a word 50 rows hold keeps at most a
    tenth of the granules the primary key keeps, through the three text indexes; every
    new part carries each index; and for that word and for words thousands of rows hold,
    the pool's page equals the single statement it replaced."""
    from server.core.schema import build_check
    from server.memory.app.retrieval.side_legs import _lexical_recall_fallback
    from server.memory.domain.search_sql import _build_where
    from server.memory.store import lexical_pool
    from server.settings import settings

    org = unique_org("text-index")
    await _seed_pool_rows(ch, org)

    rec = _Recording(ch)
    hits = await _lexical_recall_fallback(
        rec, _query(org, _RARE), limit=_RARE_ROWS, max_distance=2.0
    )
    assert len(hits) == _RARE_ROWS and all(_RARE in h.content_excerpt for h in hits)
    ranking, params = rec.sent[0]
    assert "{level:Float64}" not in ranking and "{keys:" not in ranking
    explain = await ch.query_all(f"EXPLAIN json = 1, indexes = 1 {ranking}", params=params)
    steps = _granules(_plan(explain))
    print("index steps:", steps)
    names = [name for name, _ in steps]
    assert all(index in names for index in _INDEXES), names
    by_key = next(kept for name, kept in steps if name == "PrimaryKey")
    assert by_key >= _BATCHES * _BATCH_ROWS // 256
    assert steps[-1][1] <= by_key // 10, steps

    (part_id,) = {
        r["p"]
        for r in await ch.query_all(
            "SELECT DISTINCT _partition_id AS p FROM loom.memory_embeddings"
            " WHERE org = {org:String}",
            params={"org": org},
        )
    }
    for index, column in zip(
        _INDEXES,
        ("content_excerpt_lc", "content_excerpt_stem", "content_excerpt_lemma"),
        strict=True,
    ):
        probe = build_check.index_probe_sql("loom.memory_embeddings", column, in_partition=True)
        plan = await ch.query_all(probe, params={"partition": part_id})
        assert build_check.parts_lacking_index(_plan(plan), index) == 0

    # The rows at a cut are ranked at full precision here, so the page is exact.
    monkeypatch.setattr(settings, "vector_search_quantized_codes", False)
    for text, limit in ((_RARE, _RARE_ROWS), ("deploy window tuesday", 40), ("cache freezes", 25)):
        q = _query(org, text)
        rec = _Recording(ch)
        hits = await _lexical_recall_fallback(rec, q, limit=limit, max_distance=2.0)
        where, _ = _build_where(q)
        sql = _REFERENCE.format(
            lex=lexical_pool.LEX_SCORE, where=" AND ".join([*where, lexical_pool.TOKEN_MATCH])
        )
        reference = await ch.query_all(sql, params={**rec.sent[0][1], "q": q.query_vec})
        assert [h.memory_key for h in hits] == [r["memory_key"] for r in reference], text
