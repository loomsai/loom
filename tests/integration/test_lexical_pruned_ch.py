"""knowledge.search's keyword ranking of a namespace large enough to prune, on a live
ClickHouse: each window of the pruned ranking returns the rows of the ranking that
scores every posting, bit for bit, after the window before and under the request's
filters; the tie group's statement returns the same chunks; a search returns the same
hits pruned and exhaustive; a word past the cap ranks a sample that coverage, `degraded`
and the counter name; the seed and the capped ranking read bounded rows; and another
org's postings under the same namespace name change nothing.

A defect these fail on: a bound or a floor that drops a chunk of the window, a seed that
reads past its sample or another org's postings, a horizon that does not bound what a
word reads, and a capped answer that coverage, `degraded` or the counter do not name.

Each test writes an org of its own. Skips without LOOM_CH_HOST."""

from __future__ import annotations

import dataclasses
import secrets
from collections.abc import Iterator
from typing import Any

import pytest

from server.core.ch import CHClient, set_query_tag
from server.core.vectors.index import state as index_state
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import lexical_leg
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.domain.bm25_prune import POSTINGS_PER_BLOCK, SEED_PER_PLACE
from server.knowledge.store import chunk_terms
from server.knowledge.store import chunks as chunks_repo
from server.settings import settings
from tests.integration import _postings
from tests.integration._resources import unique_org
from tests.integration.test_chunk_terms_ch import (
    ch,  # noqa: F401 — the fixture: the process's client, which reads the state
)
from tests.integration.test_lexical_postings_ch import (
    RETIRED_GRANULE,
    TERMS_GRANULE,
    _seed_words,
    _tagged,
)
from tests.integration.test_lexical_ranked_parity_ch import (
    DIM,
    NS,
    REAL_PAGES,
    _query,
    _real_rows,
    _seed,
    _vector,
    _vector_sql,
)

pytestmark = [pytest.mark.oldest_clickhouse, pytest.mark.usefixtures("ch_target_required")]

# The chunks of the real-text namespace, and the copies of its first chunks that tie
# with them.
CHUNKS, COPIES = 3000, 40
# The synthetic namespace the bounds are measured on.
WORDS_CHUNKS = 20_000
# A row of the window: the version id, the chunk and the score's bits.
Row = tuple[int, int, int]


def _forget() -> None:
    """Drop what this process keeps of the orgs' state and statistics."""
    index_state.reset_cache()
    knowledge_bm25.reset_cache()


@pytest.fixture(autouse=True)
def _nothing_kept() -> Iterator[None]:
    _forget()
    yield
    _forget()


async def _corpus(
    ch: CHClient,  # noqa: F811
    org: str,
    model: str,
    *,
    dim: int = DIM,
) -> list[str]:
    """`CHUNKS` chunks of this repository's `docs/` with complete postings, and the
    headings of their pages. A third of the documents are one user's, a quarter carry
    the tag `ops`, every ninth chunk's text is hidden, `COPIES` chunks are stored again
    under another address, so they tie with their originals, and one document is
    retired."""
    rows, headings = _real_rows(org, model, pages=3 * REAL_PAGES, chunks_kept=CHUNKS, dim=dim)
    assert len(rows) == CHUNKS
    uris = list(dict.fromkeys(row["source_uri"] for row in rows))
    for i, row in enumerate(rows):
        at = uris.index(row["source_uri"])
        if at % 3 == 0:
            row["user_id"] = "reader@example.com"
        if at % 4 == 0:
            row["tags"] = ["docs", "ops"]
        if i % 9 == 0:
            row["hidden"] = 1
    copies = [dict(row, source_uri=f"copy/{row['source_uri']}") for row in rows[:COPIES]]
    stored = rows + copies
    for at in range(0, len(stored), 250):
        await chunks_repo.insert_chunks(stored[at : at + 250], ch=ch)  # type: ignore[arg-type]
    await ch.execute(
        "INSERT INTO loom.chunk_supersessions "
        "(org, namespace, embedding_model, source_uri, doc_version, superseded_at) "
        "VALUES ({org:String}, {ns:String}, {model:String}, {uri:String}, 1, now())",
        params={"org": org, "ns": NS, "model": model, "uri": uris[5]},
        settings={"async_insert": 0},
    )
    await _postings.complete(org, NS, model=model, ch=ch)
    _forget()
    return headings


def _queries(headings: list[str]) -> list[list[str]]:
    """Sixty queries from the headings: one word, two words and three or more, and a
    query of common words."""
    worded = [knowledge_bm25.tokenize(h) for h in headings]
    one = [[t] for t in dict.fromkeys(t for tokens in worded for t in tokens[:1])][:20]
    two = [list(pair) for pair in dict.fromkeys(tuple(t[:2]) for t in worded if len(t) >= 2)][:20]
    many = [t for t in worded if len(t) >= 3][::3][:19]
    queries = [*one, *two, *many, ["the", "and", "search", "loom"]]
    assert len(queries) == 60
    return queries


async def _windows(
    ch: CHClient,  # noqa: F811
    q: HybridSearchQuery,
    pruned: tuple[str, ...],
    n: int = 3,
) -> tuple[list[list[Row]], list[Any], Any]:
    """Up to `n` windows of the postings ranking of `q`, each after the one before, the
    plan of each and the reads behind them; pruned over `pruned`, exhaustive with
    none."""
    reads = await lexical_leg._postings_reads(q, ch, pruned)
    windows: list[list[Row]] = []
    plans: list[Any] = []
    for _ in range(n):
        rows = await reads.next()
        windows.append(
            [(int(r["version_id"]), int(r["chunk_idx"]), int(r["lexical_bits"])) for r in rows]
        )
        plans.append(reads.pruning)
        if not reads.full:
            break
    return windows, plans, reads


async def _group(
    ch: CHClient,  # noqa: F811
    reads: Any,
    bits: int,
    pruning: Any,
) -> list[tuple[Any, ...]]:
    """Every chunk of the tie group of `bits`, with its distance, in a fixed order."""
    q = reads.q
    rows = await chunk_terms.group_nearest(
        ch,
        reads.where,
        reads.params,
        tokens=len(q.tokens),
        bits=bits,
        places=1000,
        shared_only=q.shared_only,
        include_hidden=q.include_hidden,
        pruning=pruning,
    )
    return sorted(tuple(r.values()) for r in rows)


async def test_every_pruned_window_equals_the_exhaustive_ranking(
    ch: CHClient,  # noqa: F811
) -> None:
    """Sixty queries at three page sizes over `CHUNKS` chunks of real text with ties, a
    user's documents, hidden chunks and a retired document, each ranked three windows
    deep, then under `shared_only`, `include_hidden` and a tag. Fails when a window of
    the pruned ranking differs from the exhaustive one's in a row, its order or a
    score's bits, when the tie group's statement returns other chunks under the plan,
    or when no window pruned a word."""
    org, model = unique_org("pruned-equal"), "pruned-fixture"
    set_query_tag("test.lexical_pruned.equal")
    queries = _queries(await _corpus(ch, org, model))
    windows = theta_set = narrowed = 0
    for n, tokens in enumerate(queries):
        for top_k in (5, 20, 50):
            q = await _query(ch, org, model, tokens, vector=_vector(0.3 + n), top_k=top_k)
            exhaustive, _, _ = await _windows(ch, q, ())
            pruned, plans, reads = await _windows(ch, q, (NS,))
            assert pruned == exhaustive, (tokens, top_k)
            assert reads.lexical == "pruned" and all(p is not None for p in plans)
            windows += len(plans)
            theta_set += sum(p.plan.theta > 0 for p in plans)
            narrowed += sum(len(p.plan.essential) < len(tokens) for p in plans)
            if exhaustive[0]:
                bits = exhaustive[0][-1][2]
                assert await _group(ch, reads, bits, plans[0]) == await _group(
                    ch, reads, bits, None
                ), (tokens, top_k)
        if n % 3:
            continue
        for options in ({"shared_only": True}, {"include_hidden": True}, {"tags": ["ops"]}):
            q = await _query(ch, org, model, tokens, vector=_vector(0.7 + n), top_k=20)
            q = dataclasses.replace(q, **options)
            exhaustive, _, _ = await _windows(ch, q, ())
            pruned, _, _ = await _windows(ch, q, (NS,))
            assert pruned == exhaustive, (tokens, options)
    # The seed bounded most windows, and words of many-word queries were left unread.
    assert theta_set > 0.8 * windows and narrowed > 0, (theta_set, narrowed, windows)
    print(f"\n{windows} pruned windows: {theta_set} bounded, {narrowed} read fewer words")


def _as_reader(org: str) -> None:
    """Bind a reader of the namespace for a call of the handler in this process."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    set_current_auth(
        AuthInfo(
            subject="pruned-reader@example.com",
            org=org,
            namespaces=(NS,),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )


async def _search(org: str, query: str, *, mode: str, top_k: int) -> Any:
    """`knowledge.search`'s answer, the handler the op runs called in this process."""
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app.knowledge_search import handle_knowledge_search

    _as_reader(org)
    return await handle_knowledge_search(
        KnowledgeSearchInput(
            org=org,
            namespace=NS,
            namespace_scope="this",
            query=query,
            search_mode=mode,
            top_k=top_k,
            collapse_sections=False,
        )
    )


async def _served_corpus(ch: CHClient, org: str) -> list[str]:  # noqa: F811
    """`_corpus` under the model this process embeds a query with."""
    from server.embedding import get_embedder

    embedder = get_embedder()
    if not embedder.model_name.startswith("fake-ngram-"):
        pytest.skip("needs the deterministic embedder")
    return await _corpus(ch, org, embedder.model_name, dim=embedder.dim)


@pytest.fixture
def lexical_paths(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """How each lexical page the leg ranked scored its candidates."""
    seen: list[str | None] = []
    rank = lexical_leg.rank

    async def recorded(
        q: HybridSearchQuery,
        *,
        ch: Any = None,  # noqa: F811 — `rank`'s own keyword
    ) -> lexical_leg.LexicalPage:
        page = await rank(q, ch=ch)
        seen.append(page.lexical)
        return page

    monkeypatch.setattr(lexical_leg, "rank", recorded)
    return seen


async def test_a_search_returns_the_same_hits_pruned_and_exhaustive(
    ch: CHClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    lexical_paths: list[str | None],
) -> None:
    """Twenty queries through `knowledge.search` in lexical and hybrid mode, with the
    pruning size at one chunk and above the namespace. Fails when an answer's hits
    differ, when the leg or the answer's coverage does not say it pruned at one size and
    scored every posting at the other, or when an answer that read no sample is not
    complete."""
    org = unique_org("pruned-search")
    set_query_tag("test.lexical_pruned.search")
    headings = await _served_corpus(ch, org)
    answers: dict[int, list[Any]] = {}
    for least in (1, 10**9):
        monkeypatch.setattr(settings, "knowledge_bm25_prune_min_chunks", least)
        expected = "pruned" if least == 1 else "exhaustive"
        lexical_paths.clear()
        answers[least] = []
        for heading in headings[:20]:
            for mode in ("lexical", "hybrid"):
                out = await _search(org, heading, mode=mode, top_k=10)
                answers[least].append([hit.model_dump(mode="json") for hit in out.results])
                assert out.coverage is not None and out.coverage.complete, heading
                [leg] = out.coverage.legs
                assert (leg.leg, leg.state, leg.lexical) == ("knowledge", "searched", expected)
        assert lexical_paths and set(lexical_paths) == {expected}, (least, lexical_paths)
    assert answers[1] == answers[10**9]
    assert sum(map(len, answers[1])) > 300


async def test_a_word_past_the_cap_ranks_a_sample_that_coverage_names(
    ch: CHClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    lexical_paths: list[str | None],
) -> None:
    """Every word of the query is in more than one block of postings. Fails when the
    answer's coverage does not name the documents leg `partial` with `lexical_capped`
    and `lexical: capped`, when it reads complete or its summary lacks the reason's
    words or shows its code, when `degraded` does not name it, when the counter does
    not rise once, or when the page is short."""
    from server.observability import degradations

    org = unique_org("pruned-capped")
    set_query_tag("test.lexical_pruned.capped")
    await _served_corpus(ch, org)
    counted: list[int] = []
    monkeypatch.setattr(lexical_leg, "count_lexical_capped", lambda: counted.append(1))
    monkeypatch.setattr(settings, "knowledge_bm25_prune_min_chunks", 1)
    monkeypatch.setattr(settings, "knowledge_bm25_capped_blocks_max", 1)
    degradations.begin()
    out = await _search(org, "the and for with", mode="lexical", top_k=10)
    assert lexical_paths == ["capped"]
    assert out.coverage is not None
    [leg] = out.coverage.legs
    assert (leg.leg, leg.state, leg.reason, leg.lexical) == (
        "knowledge",
        "partial",
        "lexical_capped",
        "capped",
    )
    assert out.coverage.complete is False
    summary = out.coverage.summary
    assert "Partly searched: documents (very common words ranked over a sample)." in summary
    assert "lexical_capped" not in summary
    assert "knowledge: lexical_capped" in degradations.current()
    assert counted == [1]
    assert len(out.results) == 10


async def test_the_seed_and_a_capped_ranking_read_bounded_rows(
    ch: CHClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`WORDS_CHUNKS` chunks of 30 to 39 words out of 2,000, searched for a rare and a
    common word, then for two common words with a cap of one block. Fails when the
    seed reads more than its leading postings and the granules that hold its chunks'
    postings of each query word, which reading a seed word's whole range exceeds, or
    when a capped ranking reads more than the cap of each word and the granules at the
    ends of its ranges."""
    org, model, run = unique_org("pruned-bounds"), "bounds-fixture", secrets.token_hex(4)
    set_query_tag("test.lexical_pruned.seed")
    # In blocks a ClickHouse of 2 GiB inserts; each is a part until a merge.
    for first in range(0, WORDS_CHUNKS, 4000):
        await _seed_words(ch, org, model, n=4000, first=first)
    await _postings.complete(org, NS, model=model, ch=ch)
    _forget()
    scope = {"org": org, "ns": NS}
    parts_row = await ch.query_one(
        "SELECT uniqExact(_part) AS parts FROM loom.chunk_terms "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        scope,
    )
    retired_row = await ch.query_one(
        "SELECT sum(least(rows, {granule:UInt32})) AS rows FROM system.parts "
        "WHERE database = currentDatabase() AND table = 'chunk_supersessions' AND active",
        {"granule": RETIRED_GRANULE},
    )
    assert parts_row is not None and retired_row is not None
    # Every statement reads the retired ids of the namespace: a granule a part at most.
    parts, retired = int(parts_row["parts"]), int(retired_row["rows"] or 0)

    tokens = ["wd1990", "wd1"]
    q = await _query(ch, org, model, tokens, vector=_vector(1.1), top_k=10)
    tag = f"test.lexical_pruned.{run}.seed"
    set_query_tag(tag)
    exhaustive, _, _ = await _windows(ch, q, (), n=1)
    pruned, plans, _ = await _windows(ch, q, (NS,), n=1)
    set_query_tag("")
    assert pruned == exhaustive and plans[0].plan.theta > 0
    # The log holds each statement with its values: the seed reads the leading
    # postings and returns scores alone.
    sent = await _tagged(ch, tag)
    [seed] = [s for s in sent if "UNION ALL" in s["query"] and "lexical_bits" not in s["query"]]
    # The pruned ranking's candidates are a subquery of the postings; the exhaustive
    # ranking has none.
    held = "SELECT version_id, chunk_idx FROM loom.chunk_terms"
    [scored] = [s for s in sent if "lexical_bits" in s["query"] and held not in s["query"]]
    [pruned_ranking] = [s for s in sent if "lexical_bits" in s["query"] and held in s["query"]]
    common = ["wd1", "wd2"]
    dfs = await knowledge_bm25.dfs(ch, org=org, namespaces=[NS], tokens=[*tokens, *common])
    seed_rows = SEED_PER_PLACE * 2 * 10
    # Each seed word's leading postings, with the granules at their ends in each part;
    # then each query word's granules that hold a seed chunk, at most one a chunk.
    seeded = sum(min(dfs[NS, t], seed_rows) for t in tokens)
    leading = len(tokens) * (seed_rows + 2 * TERMS_GRANULE * parts)
    granules = sum(
        min(seeded, dfs[NS, t] // TERMS_GRANULE + 2 * parts) * TERMS_GRANULE for t in tokens
    )
    assert int(seed["read_rows"]) <= leading + granules + retired, seed
    assert dfs[NS, "wd1"] > 4 * seed_rows

    monkeypatch.setattr(settings, "knowledge_bm25_capped_blocks_max", 1)
    q = await _query(ch, org, model, common, vector=_vector(2.3), top_k=10)
    tag = f"test.lexical_pruned.{run}.capped"
    set_query_tag(tag)
    windows, _, reads = await _windows(ch, q, (NS,), n=1)
    set_query_tag("")
    assert reads.lexical == "capped" and len(windows[0]) == 20
    [ranking] = [
        s
        for s in await _tagged(ch, tag)
        if "lexical_bits" in s["query"] and "namespace != " in s["query"]
    ]
    cap = POSTINGS_PER_BLOCK
    bound = len(common) * (cap + 3 * TERMS_GRANULE * parts) + retired
    assert int(ranking["read_rows"]) <= bound, ranking
    # What a window of each ranking read, for the record: at this size the seed's and
    # the candidates' chunks fall in every granule of the common word's range, which the
    # exhaustive ranking reads once.
    print(
        f"\n{tokens}: exhaustive ranking read {scored['read_rows']} rows; pruned window "
        f"read {seed['read_rows']} (seed) + {pruned_ranking['read_rows']} (ranking) rows of "
        f"{sum(dfs[NS, t] for t in tokens)} postings; capped ranking of {common}: read "
        f"{ranking['read_rows']} rows of {sum(dfs[NS, t] for t in common)} postings"
    )


async def test_another_orgs_postings_under_the_same_namespace_change_nothing(
    ch: CHClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One org's namespace ranked pruned, then capped at one block, then both again once
    another org holds a namespace of the same name whose chunks hold the query's words
    many times. A pruned window is exact whatever its seed's bound, so it changes only
    when another org's chunks join its rows; the capped one ranks below horizons, which
    another org's postings would lower. Fails when a window changes. The `org` term of
    the seed's branches and of the floors' candidates is pinned by the statement shapes
    (`tests/unit/test_lexical_pruned_statements.py`)."""
    org, other, model = unique_org("pruned-own"), unique_org("pruned-other"), "own-fixture"
    set_query_tag("test.lexical_pruned.orgs")
    await _seed_words(ch, org, model, n=4000)
    await _postings.complete(org, NS, model=model, ch=ch)
    _forget()
    tokens = ["wd7", "wd30", "wd1"]

    async def ranked() -> tuple[list[list[Row]], list[list[Row]]]:
        q = await _query(ch, org, model, tokens, vector=_vector(0.5), top_k=10)
        pruned, _, reads = await _windows(ch, q, (NS,))
        assert reads.lexical == "pruned"
        with monkeypatch.context() as patch:
            patch.setattr(settings, "knowledge_bm25_capped_blocks_max", 1)
            capped, _, reads = await _windows(ch, q, (NS,))
        assert reads.lexical == "capped"
        return pruned, capped

    alone = await ranked()
    await _seed(
        ch,
        other,
        model,
        uri="concat('kb://other/', toString(number))",
        text="'wd7 wd7 wd7 wd30 wd30 wd30 wd1 wd1 wd1'",
        vector=_vector_sql("number"),
        n=2000,
    )
    await _postings.complete(other, NS, model=model, ch=ch)
    _forget()
    beside = await ranked()
    q = await _query(ch, org, model, tokens, vector=_vector(0.5), top_k=10)
    exhaustive, _, _ = await _windows(ch, q, ())
    assert beside == alone and beside[0] == exhaustive
