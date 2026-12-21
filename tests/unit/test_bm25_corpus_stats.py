"""The read path of the BM25 corpus-stats lookup. df must read the uniqExact
aggregate state and N must come from count() over the deduped doc_stats
ReplacingMergeTree FINAL; a SummingMergeTree sum(df)/sum(total_docs) shape
would silently return 0 against these columns.
"""

from __future__ import annotations

import math
from typing import Any

import pytest

from server.memory.app.search_bm25 import _fetch_bm25_corpus_stats


@pytest.fixture(autouse=True)
def _fresh_bm25_reader_state():
    """The reader caches a namespace's corpus figure per process; it may not
    leak into another test's stub."""
    from server.memory.app import search_bm25 as m

    m._BM25_CORPUS_CACHE.clear()
    yield
    m._BM25_CORPUS_CACHE.clear()


class _StubCH:
    def __init__(self) -> None:
        self.sqls: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        self.sqls.append(sql)
        if "uniqExactMerge" in sql:  # df-per-term query
            return [{"term": "fox", "df": 2}, {"term": "quick", "df": 2}]
        return [{"n": 10, "avgdl": 20.0}]  # corpus query


@pytest.mark.asyncio
async def test_bm25_read_path_uses_deduped_stat_shape() -> None:
    ch = _StubCH()
    idfs, avgdl = await _fetch_bm25_corpus_stats(
        ch, org="o", namespace="ns-bm25-unit-uniqexact", tokens=["fox", "quick", "unseen"]
    )
    joined = " ".join(ch.sqls)
    # df reads the uniqExact aggregate state, not a per-insert sum.
    assert "uniqExactMerge(df_state)" in joined
    assert "sum(df)" not in joined
    # N/avgdl come from count() over the deduped doc_stats under FINAL.
    assert "count()" in joined
    assert "FROM loom.memory_doc_stats FINAL" in joined
    assert "total_docs" not in joined and "total_excerpt_length" not in joined
    # idf math + token alignment unchanged.
    assert len(idfs) == 3 and avgdl == 20.0
    assert idfs[0] == pytest.approx(math.log(1.0 + (10 - 2 + 0.5) / (2 + 0.5)))
    # an unseen token has df=0 and a (larger) finite idf.
    assert idfs[2] == pytest.approx(math.log(1.0 + (10 - 0 + 0.5) / (0 + 0.5)))
    assert idfs[2] > idfs[0]


@pytest.mark.asyncio
async def test_bm25_reader_merges_the_live_tail() -> None:
    """By default both statements merge the roll-ups with the
    source rows newer than the roll-ups' sentinel mark (set-union states, so a
    document folded twice counts once)."""
    from server.memory.app import search_bm25 as m

    m._BM25_CORPUS_CACHE.clear()
    ch = _StubCH()
    idfs, avgdl = await _fetch_bm25_corpus_stats(ch, org="o", namespace="n", tokens=["fox"])
    assert len(idfs) == 1 and avgdl == 20.0
    joined = "\n".join(ch.sqls)
    assert joined.count("version > (SELECT max(ts_hwm) FROM loom.memory_term_freq") == 1
    assert joined.count("version > (SELECT max(ts_hwm) FROM loom.memory_doc_stats") == 1
    assert "WHERE org = '' AND namespace = ''" in joined  # the sentinel key, a PK lookup
    assert "uniqExactMerge(df_state)" in joined and "UNION ALL" in joined
    assert "argMax(len, v)" in joined  # a re-versioned doc counts once, at its newest length
    assert "PREWHERE" not in joined


@pytest.mark.asyncio
async def test_bm25_reader_setting_off_reads_the_rollups_alone(monkeypatch) -> None:
    from server.memory.app import search_bm25 as m
    from server.settings import settings

    m._BM25_CORPUS_CACHE.clear()
    monkeypatch.setattr(settings, "memory_search_bm25_live_tail", False)
    ch = _StubCH()
    await _fetch_bm25_corpus_stats(ch, org="o", namespace="n", tokens=["fox"])
    assert not any("ts_hwm" in q for q in ch.sqls)
    assert "FROM loom.memory_doc_stats FINAL" in "\n".join(ch.sqls)


# The knowledge plane: N and the mean length come from the stored chunk length, and are
# cached with each term's document frequency.


class _KnowledgeCH:
    """Answers the two statistics statements from `corpus` (namespace -> (N, mean
    length)) and `dfs` ((namespace, term) -> document frequency), recording each."""

    def __init__(
        self, corpus: dict[str, tuple[int, float]], dfs: dict[tuple[str, str], int]
    ) -> None:
        self.corpus = corpus
        self.dfs = dfs
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> None:
        raise AssertionError("the statistics are read with query_all")

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        params = dict(params or {})
        self.calls.append((sql, params))
        if "sum(df)" in sql:  # one row per term, summed over the namespaces in ClickHouse
            summed = {
                term: sum(self.dfs.get((ns, term), 0) for ns in params["nss"])
                for term in params["terms"]
            }
            return [{"term": term, "df": df} for term, df in summed.items() if df]
        if "loom.chunk_term_freq" in sql:
            return [
                {"namespace": ns, "term": term, "df": self.dfs[ns, term]}
                for ns in params["nss"]
                for term in params["terms"]
                if (ns, term) in self.dfs
            ]
        return [
            {"namespace": ns, "n": self.corpus[ns][0], "avgdl": self.corpus[ns][1]}
            for ns in params["nss"]
            if ns in self.corpus
        ]


@pytest.fixture
def knowledge_bm25():
    """The knowledge statistics module with both of its caches empty."""
    from server.knowledge.app import bm25

    bm25.reset_cache()
    yield bm25
    bm25.reset_cache()


async def _stats(bm25: Any, ch: _KnowledgeCH, nss: list[str], tokens: list[str]) -> Any:
    return await bm25.lexical_stats(ch, org="o", namespaces=nss, embedding_model="m", tokens=tokens)


@pytest.mark.asyncio
async def test_the_statistics_read_names_doc_len_and_no_text_column(knowledge_bm25) -> None:
    """Fails when N and the mean length are read by splitting each chunk's text again
    instead of averaging the stored length."""
    ch = _KnowledgeCH({"n": (4, 12.5)}, {})
    got = await knowledge_bm25.corpus_stats(ch, org="o", namespaces=["n"], embedding_model="m")
    assert got == (4, 12.5)
    [(sql, params)] = ch.calls
    assert "count()" in sql and "avg(doc_len)" in sql
    assert "content_lc" not in sql and "context_lc" not in sql
    assert "splitByNonAlpha" not in sql
    assert params == {"org": "o", "nss": ["n"], "model": "m"}


@pytest.mark.asyncio
async def test_a_second_search_within_the_ttl_sends_no_statistics_statement(
    knowledge_bm25, monkeypatch
) -> None:
    """Fails when a search inside the TTL reads N, the mean length or a cached term's
    document frequency again, or when one past the TTL is served the old numbers."""
    from server.core.bm25 import idf
    from server.settings import settings
    from tests.unit.clock_fake import ManualClock

    clock = ManualClock(t=1_000.0)
    monkeypatch.setattr(knowledge_bm25, "time", clock)
    monkeypatch.setattr(settings, "knowledge_bm25_corpus_ttl_s", 300.0)
    ch = _KnowledgeCH(
        {"a": (10, 8.0), "b": (30, 4.0)}, {("a", "fox"): 2, ("b", "fox"): 3, ("a", "dog"): 1}
    )
    fox, dog, owl = idf(5, 40), idf(1, 40), idf(0, 40)
    assert await _stats(knowledge_bm25, ch, ["a", "b"], ["fox", "dog", "owl"]) == (
        5.0,
        [fox, dog, owl],
    )
    assert len(ch.calls) == 2  # one read of N and the mean length, one of the frequencies
    clock.advance(299.0)
    ch.corpus, ch.dfs = {"a": (1, 1.0)}, {("a", "cat"): 4}
    assert await _stats(knowledge_bm25, ch, ["a", "b"], ["dog", "fox", "owl"]) == (
        5.0,
        [dog, fox, owl],
    )
    assert len(ch.calls) == 2
    # A term used for the first time is the only one read.
    assert await _stats(knowledge_bm25, ch, ["a", "b"], ["fox", "cat"]) == (5.0, [fox, idf(4, 40)])
    assert len(ch.calls) == 3 and ch.calls[2][1]["terms"] == ["cat"]
    clock.advance(2.0)  # past the TTL of the first reads
    assert await _stats(knowledge_bm25, ch, ["a", "b"], ["fox"]) == (1.0, [idf(0, 1)])
    assert len(ch.calls) == 5


@pytest.mark.asyncio
async def test_an_empty_namespace_is_read_again_after_its_first_upload(knowledge_bm25) -> None:
    """Fails when a namespace read while it held no chunk keeps N = 0 for the TTL, which
    drops the lexical leg of the searches that follow its first upload."""
    from server.core.bm25 import idf

    ch = _KnowledgeCH({}, {})
    assert await _stats(knowledge_bm25, ch, ["n"], ["fox"]) == (0.0, [])
    assert len(ch.calls) == 1  # no chunk: no frequency is read and the leg is skipped
    ch.corpus, ch.dfs = {"n": (2, 6.0)}, {("n", "fox"): 1}
    assert await _stats(knowledge_bm25, ch, ["n"], ["fox"]) == (6.0, [idf(1, 2)])
    assert len(ch.calls) == 3
    # No namespace in scope reads nothing.
    assert await _stats(knowledge_bm25, ch, [], ["fox"]) == (0.0, [])
    assert len(ch.calls) == 3


@pytest.mark.asyncio
async def test_the_frequency_cache_is_bounded_and_keyed_by_org_and_namespace(
    knowledge_bm25, monkeypatch
) -> None:
    """Fails when one org or namespace is served another's cached frequency, or when the
    cache grows past its bound instead of dropping its oldest entries."""
    from server.core.bm25 import idf

    ch = _KnowledgeCH({}, {})
    for org, ns, df in (("o", "a", 7), ("o", "b", 1), ("other", "a", 3)):
        ch.dfs = {(ns, "fox"): df}
        got = await knowledge_bm25.idfs_for(ch, org=org, namespaces=[ns], tokens=["fox"], n_docs=10)
        assert got == [idf(df, 10)]
    assert [(c[1]["org"], c[1]["nss"]) for c in ch.calls] == [
        ("o", ["a"]),
        ("o", ["b"]),
        ("other", ["a"]),
    ]
    cache = knowledge_bm25._DF_CACHE
    assert len(cache) == 3
    assert all(k in cache for k in [("o", "a", "fox"), ("o", "b", "fox"), ("other", "a", "fox")])
    monkeypatch.setattr(cache, "_maxsize", 4)
    terms = [f"term{i}" for i in range(4)]
    ch.dfs = {("a", term): i + 1 for i, term in enumerate(terms)}
    # A read that fills the cache pushes out every older entry.
    got = await knowledge_bm25.idfs_for(ch, org="o", namespaces=["a"], tokens=terms, n_docs=10)
    assert got == [idf(i + 1, 10) for i in range(4)]
    assert len(cache) == 4 and all(("o", "a", term) in cache for term in terms)
    # A token longer than a cache key may hold is answered on each search and not stored.
    long = "x" * (knowledge_bm25._CACHED_TERM_CHARS + 1)
    ch.dfs, sent = {("a", long): 2, ("a", "term0"): 1}, len(ch.calls)
    for _ in range(2):
        got = await knowledge_bm25.idfs_for(
            ch, org="o", namespaces=["a"], tokens=[long, "term0"], n_docs=10
        )
        assert got == [idf(2, 10), idf(1, 10)]
    assert [c[1]["terms"] for c in ch.calls[sent:]] == [[long], [long]]
    assert len(cache) == 4 and all(("o", "a", term) in cache for term in terms)


@pytest.mark.asyncio
async def test_a_search_wider_than_the_frequency_cache_is_summed_in_clickhouse_and_not_stored(
    knowledge_bm25, monkeypatch
) -> None:
    """Fails when a search with more (namespace, term) pairs than the cache keeps is
    stored: it evicts its own entries, so every such search reads them again and pushes
    out what narrower searches cached."""
    from server.core.bm25 import idf

    cache = knowledge_bm25._DF_CACHE
    monkeypatch.setattr(cache, "_maxsize", 4)
    ch = _KnowledgeCH({}, {("a", "fox"): 2, ("b", "fox"): 3, ("c", "dog"): 1})
    narrow = await knowledge_bm25.idfs_for(ch, org="o", namespaces=["a"], tokens=["fox"], n_docs=40)
    assert narrow == [idf(2, 40)]
    assert len(cache) == 1 and ("o", "a", "fox") in cache
    for _ in range(2):  # three namespaces by two terms: six pairs, two more than the bound
        got = await knowledge_bm25.idfs_for(
            ch, org="o", namespaces=["a", "b", "c"], tokens=["fox", "dog", "fox"], n_docs=40
        )
        assert got == [idf(5, 40), idf(1, 40), idf(5, 40)]
    wide = ch.calls[1:]
    assert len(wide) == 2 and all("sum(df)" in sql for sql, _ in wide)
    assert all(
        params == {"org": "o", "nss": ["a", "b", "c"], "terms": ["fox", "dog"]}
        for _, params in wide
    )
    assert len(cache) == 1 and ("o", "a", "fox") in cache
    # Four pairs fit: the same namespaces with one term less are cached.
    for _ in range(2):
        got = await knowledge_bm25.idfs_for(
            ch, org="o", namespaces=["a", "b"], tokens=["fox", "dog"], n_docs=40
        )
        assert got == [idf(5, 40), idf(0, 40)]
    assert len(ch.calls) == 4 and "sum(df)" not in ch.calls[3][0]


@pytest.mark.asyncio
async def test_the_frequencies_by_namespace_share_the_cache_and_a_wide_read_stores_none(
    knowledge_bm25, monkeypatch
) -> None:
    """Fails when a pruned ranking's frequency of a term in one namespace is another's or
    the sum, when a pair read once is read again inside the TTL, or when a read with
    more pairs than the cache keeps is stored and evicts its own entries."""
    ch = _KnowledgeCH({}, {("a", "fox"): 2, ("b", "fox"): 3, ("b", "dog"): 1})
    got = await knowledge_bm25.dfs(ch, org="o", namespaces=["a", "b"], tokens=["fox", "dog"])
    assert got == {("a", "fox"): 2, ("b", "fox"): 3, ("a", "dog"): 0, ("b", "dog"): 1}
    again = await knowledge_bm25.dfs(ch, org="o", namespaces=["b"], tokens=["dog", "fox", "dog"])
    assert again == {("b", "dog"): 1, ("b", "fox"): 3}
    assert len(ch.calls) == 1
    cache = knowledge_bm25._DF_CACHE
    monkeypatch.setattr(cache, "_maxsize", 4)
    knowledge_bm25.reset_cache()
    wide = ["a", "b", "c"]
    for _ in range(2):  # three namespaces by two terms: six pairs, two more than the bound
        got = await knowledge_bm25.dfs(ch, org="o", namespaces=wide, tokens=["fox", "dog"])
        assert got == {
            ("a", "fox"): 2,
            ("a", "dog"): 0,
            ("b", "fox"): 3,
            ("b", "dog"): 1,
            ("c", "fox"): 0,
            ("c", "dog"): 0,
        }
    assert [c[1]["nss"] for c in ch.calls[1:]] == [wide, wide]
    assert len(cache) == 0


@pytest.mark.asyncio
async def test_a_namespace_is_pruned_from_the_least_live_chunks_and_an_unread_size_prunes_none(
    knowledge_bm25, monkeypatch
) -> None:
    """Fails when a namespace below the setting's size is ranked pruned, one at it is
    not, or a corpus read that fails raises instead of scoring every posting."""
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_bm25_prune_min_chunks", 100)
    ch = _KnowledgeCH({"small": (99, 4.0), "large": (100, 4.0)}, {})
    got = await knowledge_bm25.pruned_namespaces(
        ch, org="o", namespaces=["small", "large", "empty"], embedding_model="m"
    )
    assert got == frozenset({"large"})

    class _Failing(_KnowledgeCH):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
            raise ConnectionError("down")

    knowledge_bm25.reset_cache()
    failed = await knowledge_bm25.pruned_namespaces(
        _Failing({}, {}), org="o", namespaces=["large"], embedding_model="m"
    )
    assert failed == frozenset()
