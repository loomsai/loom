"""Session word statistics (server.knowledge.app.bm25.session_stats)."""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.app import bm25 as kb
from server.observability import degradations


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    kb.reset_cache()


class Stats:
    """`loom.session_term_freq` grouped by (namespace, term): rows of
    (namespace, term, df, turns, length_sum), term '' the corpus row."""

    def __init__(self, rows: list[tuple[str, str, int, int, int]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        params = dict(params or {})
        self.calls.append((" ".join(sql.split()), params))
        asked = {"", *params["terms"]}
        return [
            {"namespace": ns, "term": t, "df": df, "turns": n, "length_sum": dl}
            for ns, t, df, n, dl in self.rows
            if ns in params["nss"] and t in asked
        ]


async def _stats(ch: Any, tokens: list[str], **kw: Any) -> kb.SessionStats | None:
    args: dict[str, Any] = {
        "org": "o",
        "namespaces": ["a", "b"],
        "corpora": ("conversation",),
        "floor_months": {},
    }
    args.update(kw)
    return await kb.session_stats(ch, tokens=tokens, **args)


async def test_statistics_sum_over_namespaces_and_cache_each_pair() -> None:
    ch = Stats(
        [
            ("a", "", 100, 100, 1000),
            ("b", "", 50, 60, 200),
            ("a", "deploy", 10, 0, 0),
        ]
    )
    stats = await _stats(ch, ["deploy", "zebra", "deploy"])
    assert stats == kb.SessionStats(n=150, avgdl=1200 / 160, df={"deploy": 10, "zebra": 0})
    sql, params = ch.calls[0]
    assert params["terms"] == ["deploy", "zebra"] and params["corpora"] == ["conversation"]
    assert "uniqCombined64Merge(12)(df_state)" in sql and sql.endswith(
        "GROUP BY namespace, term_hash"
    )
    assert "month >=" not in sql
    # a second search reads nothing: zero frequencies are cached too
    assert await _stats(ch, ["zebra", "deploy"]) == stats
    assert len(ch.calls) == 1
    # another corpus set is another cache entry
    await _stats(ch, ["deploy"], corpora=("conversation", "evidence"))
    assert len(ch.calls) == 2


async def test_a_retention_window_reads_its_months_only() -> None:
    ch = Stats([("a", "", 1, 1, 1)])
    await _stats(ch, ["deploy"], floor_months={"a": 202606})
    sql, params = ch.calls[0]
    assert "month >= transform(toString(namespace), {floor_ns:Array(String)}" in sql
    assert (params["floor_ns"], params["floor_m"]) == (["a"], [202606])
    # the floor is part of the cache key
    await _stats(ch, ["deploy"], floor_months={"a": 202607})
    assert len(ch.calls) == 2


async def test_a_read_past_the_cache_bound_stores_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kb._SESSION_CACHE, "_maxsize", 3)
    ch = Stats([("a", "", 10, 10, 10)])
    await _stats(ch, ["deploy", "rollback"])  # 2 namespaces x 3 terms > 3
    await _stats(ch, ["deploy", "rollback"])
    assert len(ch.calls) == 2 and not kb._SESSION_CACHE


async def test_a_failed_read_answers_none_and_says_so() -> None:
    class Down:
        async def query_all(self, *a: Any, **k: Any):
            raise RuntimeError("down")

    assert await _stats(Down(), ["deploy"]) is None
    assert degradations.current() == ["sessions: bm25_stats_dropped (RuntimeError)"]


def test_the_rarest_tokens_rank_the_words() -> None:
    tokens = [f"t{i:02d}" for i in range(kb.MAX_STAT_TOKENS)]
    df = {t: 100 - i for i, t in enumerate(tokens)}
    df["t00"] = 0
    stats = kb.SessionStats(n=1000, avgdl=5.0, df=df)
    rare = kb.rarest(tokens, stats)
    assert len(rare) == kb.MAX_LEXICAL_TOKENS == 16
    assert rare[0] == "t00" and rare[1] == tokens[-1]
    # without statistics, the first ones in query order
    assert kb.rarest(tokens, None) == tokens[:16]
