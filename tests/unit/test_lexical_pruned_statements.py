"""The statements a pruned keyword ranking sends, and how the leg drives them: the
ranking's candidates under a plan, the seed's bounded branches, the horizons' least
key, the tie group under the ranking's candidates, the statistics read once, a seed for
each window until the horizons are read, the horizons read once and kept for every later
window, and the counter of a capped search, once a request.

A defect these fail on: a floor or the least score bound to the wrong term, a capped
ranking that still filters on the least score, a seed branch that reads a whole term
or another namespace, a horizon that is not the least of a namespace's, later windows
that rank another sample or send a seed nothing reads, and a counter under another name
or counted again by another search of the request."""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import lexical_leg
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.domain import bm25_prune
from server.knowledge.domain.bm25_prune import PrunePlan, Pruning
from server.knowledge.store import chunk_terms
from server.settings import settings


class _Sent:
    """Records each statement and answers it with `rows`."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.sent: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> list[dict[str, Any]]:
        self.sent.append((" ".join(sql.split()), dict(params or {}), dict(settings or {})))
        return self.rows


PARAMS = {
    "org": "o",
    "nss": ["a", "b"],
    "model": "m",
    **chunk_terms.token_params(["fox", "owl"]),
    "idfs": [0.5, 3.0],
    "avgdl": 12.0,
}
PLAN = PrunePlan(theta=3.0, essential=(1,), floors={1: 0.25}, min_score=2.5, capped=False)
HELD = (
    "(version_id, chunk_idx) IN (SELECT version_id, chunk_idx FROM loom.chunk_terms "
    "WHERE org = {org:String} AND namespace IN {nss:Array(String)} AND ((term = {t1:String} "
    "AND {idfs:Array(Float32)}[2] * toUInt64(term_count) * (1.2 + 1) / greatest("
    "toUInt64(term_count) + 1.2 * (1 - 0.75 + 0.75 * toUInt64(doc_len) / {avgdl:Float32}), "
    "1.0) >= {floor1:Float64})))"
)


async def _ranked(pruning: Pruning | None, **kw: Any) -> tuple[str, dict[str, Any]]:
    ch = _Sent()
    await chunk_terms.ranked(ch, PARAMS, tokens=2, window=10, pruning=pruning, **kw)
    [(sql, params, _)] = ch.sent
    return sql, params


async def test_a_pruned_ranking_reads_the_chunks_at_or_above_a_floor_and_the_least_score() -> None:
    sql, params = await _ranked(Pruning(PLAN), after=(7, 3, 1))
    assert HELD in sql
    assert "HAVING lexical >= {min_score:Float64} AND (lexical_bits < {after_bits:UInt64}" in sql
    assert params["floor1"] == 0.25 and params["min_score"] == 2.5
    assert "floor0" not in params
    assert (params["after_bits"], params["after_id"], params["after_idx"]) == (7, 3, 1)


async def test_a_ranking_without_a_bound_is_the_exhaustive_one() -> None:
    zero = PrunePlan(theta=0.0, essential=(0, 1), floors={0: -1.0, 1: -1.0}, min_score=0.0,
                     capped=False)  # fmt: skip
    assert await _ranked(Pruning(zero)) == await _ranked(None)


async def test_a_plan_with_no_essential_term_ranks_no_chunk() -> None:
    none = PrunePlan(theta=9.0, essential=(), floors={}, min_score=8.9, capped=False)
    sql, _ = await _ranked(Pruning(none))
    assert " AND 0 GROUP BY" in sql


async def test_a_capped_ranking_reads_below_each_horizon_and_keeps_every_score() -> None:
    capped = Pruning(
        PrunePlan(
            theta=3.0, essential=(0, 1), floors={0: 0.1, 1: 0.1}, min_score=2.5, capped=True
        ),  # fmt: skip
        horizons={"b": (5, 2), "a": (9, 0)},
    )
    sql, params = await _ranked(capped)
    assert (
        "(namespace != {hn0:String} OR version_id < {hv0:UInt64} "
        "OR (version_id = {hv0:UInt64} AND chunk_idx < {hc0:UInt32}))"
    ) in sql
    assert "{hn1:String}" in sql
    assert {k: params[k] for k in ("hn0", "hv0", "hc0", "hn1", "hv1", "hc1")} == {
        "hn0": "a",
        "hv0": 9,
        "hc0": 0,
        "hn1": "b",
        "hv1": 5,
        "hc1": 2,
    }
    assert "min_score" not in sql and "HAVING" not in sql and "floor" not in sql


async def test_the_seed_reads_a_bounded_run_of_each_namespace_and_term() -> None:
    ch = _Sent([{"lexical": 4.0}, {"lexical": 2.5}])
    got = await chunk_terms.seed_scores(
        ch, PARAMS, tokens=2, seeds=[("a", 1), ("b", 1), ("a", 0)], depth=3, seed_rows=48
    )
    assert got == [4.0, 2.5]
    [(sql, params, sent_settings)] = ch.sent
    assert sql.count(" UNION ALL ") == 2
    for namespace, token in (("pn0", "t1"), ("pn1", "t1"), ("pn0", "t0")):
        assert (
            f"WHERE org = {{org:String}} AND namespace = {{{namespace}:String}} AND term = "
            f"{{{token}:String}} ORDER BY version_id, chunk_idx LIMIT {{seed_rows:UInt32}} "
            "SETTINGS max_block_size = 48)"
        ) in sql
    assert "LIMIT {depth:UInt32}" in sql and "hidden = 0" in sql
    assert (params["pn0"], params["pn1"], params["seed_rows"], params["depth"]) == ("a", "b", 48, 3)
    assert sent_settings["optimize_read_in_order"] == 1


async def test_a_horizon_is_the_least_key_of_a_namespace_where_a_term_passes_the_cap() -> None:
    ch = _Sent(
        [
            {"namespace": "a", "n": 4, "upto": (9, 1)},
            {"namespace": "a", "n": 4, "upto": (7, 3)},
            {"namespace": "b", "n": 3, "upto": (1, 1)},
        ]
    )
    got = await chunk_terms.horizons(ch, PARAMS, terms=[("a", 0), ("a", 1), ("b", 0)], cap=3)
    assert got == {"a": (7, 3)}
    [(sql, params, sent_settings)] = ch.sent
    assert "LIMIT {cap1:UInt32})" in sql and "GROUP BY namespace, term" in sql
    assert "max_block_size" not in sql
    assert params == {"org": "o", "cap1": 4, "t0": "fox", "t1": "owl", "pn0": "a", "pn1": "b"}
    assert sent_settings == {"optimize_read_in_order": 1}


async def test_the_tie_group_reads_under_the_rankings_candidates() -> None:
    ch = _Sent()
    await chunk_terms.group_nearest(
        ch, ["org = {org:String}"], PARAMS, tokens=2, bits=5, places=4, pruning=Pruning(PLAN)
    )
    [(sql, params, _)] = ch.sent
    assert HELD in sql
    assert params["floor1"] == 0.25 and params["bits"] == 5


def _q(top_k: int = 5) -> HybridSearchQuery:
    return HybridSearchQuery(
        org="o",
        namespaces=("a", "b"),
        embedding_model="m",
        query_vec=[0.1] * 4,
        top_k=top_k,
        tokens=["fox", "owl"],
        idfs=[0.5, 3.0],
        avgdl=12.0,
    )


@pytest.fixture
def leg_reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """The leg's reads answered here: `fox` holds more postings in `a` than the cap, the
    seed scores nothing (every term stays essential), and each window is full."""
    seen: dict[str, list[Any]] = {"dfs": [], "seeds": [], "horizons": [], "ranked": []}
    monkeypatch.setattr(settings, "knowledge_bm25_capped_blocks_max", 1)

    async def dfs(ch: Any, *, org: str, namespaces: list[str], tokens: list[str]) -> Any:
        seen["dfs"].append(namespaces)
        return {("a", "fox"): 500, ("b", "fox"): 10, ("a", "owl"): 3, ("b", "owl"): 200}

    async def seed_scores(ch: Any, params: Any, **kw: Any) -> list[float]:
        seen["seeds"].append(kw)
        return []

    async def horizons(ch: Any, params: Any, *, terms: Any, cap: int) -> Any:
        seen["horizons"].append((terms, cap))
        return {"a": (11, 0)}

    async def ranked(ch: Any, params: Any, *, window: int, pruning: Any, **kw: Any) -> Any:
        seen["ranked"].append(pruning)
        return [{"version_id": i, "chunk_idx": 0, "lexical_bits": 1} for i in range(window)]

    monkeypatch.setattr(knowledge_bm25, "dfs", dfs)
    monkeypatch.setattr(chunk_terms, "seed_scores", seed_scores)
    monkeypatch.setattr(chunk_terms, "horizons", horizons)
    monkeypatch.setattr(chunk_terms, "ranked", ranked)
    return seen


async def test_the_horizons_are_read_once_and_every_window_ranks_that_sample(
    leg_reads: dict[str, list[Any]],
) -> None:
    reads = lexical_leg._Postings(_q(), None, [], {}, dict(PARAMS), False, pruned=("a", "b"))
    for _ in range(3):
        await reads.next()
    assert leg_reads["dfs"] == [["a", "b"]]
    # The first window is capped: the later ones rank below its horizons with no seed.
    assert [(s["depth"], s["seed_rows"]) for s in leg_reads["seeds"]] == [(10, 160)]
    # The rarest token, in both pruned namespaces: its 200 postings in `b` fill the seed.
    assert leg_reads["seeds"][0]["seeds"] == [("a", 1), ("b", 1)]
    # Every token past the cap of 128 postings, in the namespace where it is.
    cap = bm25_prune.POSTINGS_PER_BLOCK
    assert leg_reads["horizons"] == [([("a", 0), ("b", 1)], cap)]
    assert len(leg_reads["ranked"]) == 3
    assert all(p.horizons == {"a": (11, 0)} for p in leg_reads["ranked"])
    assert reads.lexical == "capped"


async def test_each_window_below_the_cap_seeds_its_own_depth(
    leg_reads: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_bm25_capped_blocks_max", 1000)
    reads = lexical_leg._Postings(_q(), None, [], {}, dict(PARAMS), False, pruned=("a", "b"))
    for _ in range(3):
        await reads.next()
    assert leg_reads["dfs"] == [["a", "b"]]
    assert [(s["depth"], s["seed_rows"]) for s in leg_reads["seeds"]] == [
        (10, 160),
        (30, 480),
        (70, 1120),
    ]
    assert leg_reads["horizons"] == []
    assert all(p.horizons is None for p in leg_reads["ranked"])
    assert reads.lexical == "pruned"


async def test_a_namespace_too_small_to_prune_sends_no_seed(
    leg_reads: dict[str, list[Any]],
) -> None:
    reads = lexical_leg._Postings(_q(), None, [], {}, dict(PARAMS), False)
    await reads.next()
    assert leg_reads["seeds"] == [] and leg_reads["ranked"] == [None]
    assert reads.lexical == "exhaustive"


def test_a_capped_search_is_counted_once_a_request_under_its_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the counter's name or unit differs from the telemetry reference, when
    a request's second capped search counts again, or when a meter that raises fails the
    search."""
    from opentelemetry import metrics

    from server.core import request_work

    made: list[dict[str, Any]] = []
    added: list[int] = []

    class Counter:
        def add(self, amount: int, attributes: Any = None) -> None:
            added.append(amount)

    class Meter:
        def create_counter(self, **kwargs: Any) -> Counter:
            made.append(kwargs)
            return Counter()

    monkeypatch.setattr(lexical_leg, "_COUNTERS", {})
    monkeypatch.setattr(metrics, "get_meter", lambda name: Meter())
    # Outside a request each search counts.
    lexical_leg.count_lexical_capped()
    lexical_leg.count_lexical_capped()
    assert [(m["name"], m["unit"]) for m in made] == [("loom.search.lexical_capped", "{search}")]
    assert added == [1, 1]
    for _ in range(2):
        with request_work.bind(request_work.RequestWork()):
            lexical_leg.count_lexical_capped()
            lexical_leg.count_lexical_capped()
    assert added == [1, 1, 1, 1]

    def broken(name: str) -> Any:
        raise RuntimeError("no meter")

    monkeypatch.setattr(lexical_leg, "_COUNTERS", {})
    monkeypatch.setattr(metrics, "get_meter", broken)
    lexical_leg.count_lexical_capped()
