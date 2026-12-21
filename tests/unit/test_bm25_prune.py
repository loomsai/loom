"""The plan a pruned keyword ranking reads by keeps every chunk of the window: over
random corpora, each chunk that scores at least the plan's least score holds an
essential term at or above its floor, so the pruned ranking's rows are the exhaustive
ranking's, ties included. The bounds are above every weight, the seed's bound is below
the depth's score, and the plan marks a ranking capped exactly when a term it needs
holds more postings than the cap.

A defect these fail on: a bound below a weight, a floor or a cut one margin too high, a
seed bound above the score at the depth, or a cap test on a term the ranking does not
read."""

from __future__ import annotations

import random
import struct
from dataclasses import dataclass

from server.core import bm25
from server.knowledge.domain import bm25_prune
from server.knowledge.domain.bm25_prune import TermBound

CORPORA = 500
DEPTHS = range(1, 61)


def _f32(x: float) -> float:
    """`x` as the statements bind it: a Float32 parameter."""
    return float(struct.unpack("f", struct.pack("f", x))[0])


@dataclass
class _Corpus:
    # Per document: its key order, kept or masked out by the request, and its weight
    # per term (0.0 where it does not hold the term).
    keys: list[int]
    kept: list[bool]
    weights: list[list[float]]
    scores: list[float]
    bounds: list[TermBound]
    # Per term, its documents in key order: what a seed reads first.
    postings: list[list[int]]


def _corpus(rng: random.Random) -> _Corpus:
    """Documents holding a few query terms at Zipf frequencies, with random lengths and
    a random mask; the weights and scores are computed as the ranking's statement
    computes them, with the idfs and the mean length rounded to Float32."""
    n_docs, n_terms = rng.randint(20, 300), rng.randint(1, 8)
    scale = rng.uniform(0.05, 0.9)
    rates = [min(0.95, scale / (rank + 1) ** rng.uniform(0.6, 1.4)) for rank in range(n_terms)]
    rng.shuffle(rates)
    counts = [
        [1 + int(rng.expovariate(0.7)) if rng.random() < rate else 0 for rate in rates]
        for _ in range(n_docs)
    ]
    lengths = [sum(row) + rng.randint(0, 400) for row in counts]
    avgdl = _f32(sum(lengths) / n_docs)
    dfs = [sum(1 for row in counts if row[t]) for t in range(n_terms)]
    idfs = [bm25.idf(df, n_docs) for df in dfs]
    weights = [
        [
            bm25.term(tf, _f32(idfs[t]), dl=lengths[d], avgdl=avgdl) if tf else 0.0
            for t, tf in enumerate(counts[d])
        ]
        for d in range(n_docs)
    ]
    keys = rng.sample(range(n_docs), n_docs)
    mask_rate = rng.choice([0.0, 0.0, 0.2, 0.5])
    by_key = sorted(range(n_docs), key=keys.__getitem__)
    return _Corpus(
        keys=keys,
        kept=[rng.random() >= mask_rate for _ in range(n_docs)],
        weights=weights,
        scores=[sum(row) for row in weights],
        bounds=[TermBound(t, bm25_prune.upper_bound(idfs[t]), dfs[t]) for t in range(n_terms)],
        postings=[[d for d in by_key if counts[d][t]] for t in range(n_terms)],
    )


def _seed_theta(corpus: _Corpus, depth: int, cap: int) -> float:
    """The seed's bound as the leg computes it: the first postings in key order of the
    seed terms, under the request's mask, scored exactly."""
    seen: set[int] = set()
    for t in bm25_prune.seed_terms(corpus.bounds, depth, cap):
        seen.update(corpus.postings[t][: bm25_prune.SEED_PER_PLACE * depth])
    scores = [corpus.scores[d] for d in seen if corpus.kept[d]]
    return bm25_prune.theta_from(scores, depth)


def _reaches(corpus: _Corpus, plan: bm25_prune.PrunePlan, doc: int) -> bool:
    return any(corpus.weights[doc][e] >= plan.floors[e] for e in plan.essential)


def test_the_pruned_candidates_hold_every_chunk_of_the_exhaustive_window() -> None:
    narrowed = plans = 0
    for seed in range(CORPORA):
        rng = random.Random(seed)
        corpus = _corpus(rng)
        cap = rng.choice([1, 8, 10**9])
        ranked = sorted(
            (d for d in range(len(corpus.keys)) if corpus.kept[d] and corpus.scores[d] > 0),
            key=lambda d: (-corpus.scores[d], corpus.keys[d]),
        )
        for depth in DEPTHS:
            if depth > len(ranked):
                break
            last = corpus.scores[ranked[depth - 1]]
            seeded = _seed_theta(corpus, depth, cap)
            assert seeded <= last, (seed, depth)
            for theta in {seeded, last}:
                plan = bm25_prune.plan(corpus.bounds, theta, cap)
                plans += 1
                narrowed += len(plan.essential) < len(corpus.bounds) or any(
                    f > 0 for f in plan.floors.values()
                )
                window = [d for d in ranked if corpus.scores[d] >= plan.min_score]
                # The window's last row and every chunk tied with it are kept.
                assert window[:depth] == ranked[:depth], (seed, depth, theta)
                assert all(corpus.scores[d] < last for d in ranked[len(window) :])
                missed = [d for d in window if not _reaches(corpus, plan, d)]
                assert not missed, (seed, depth, theta, missed)
    # The property is not vacuous: most plans read less than every posting.
    assert narrowed > plans // 2, (narrowed, plans)


def test_every_weight_is_below_its_terms_bound() -> None:
    rng = random.Random(7)
    for _ in range(2000):
        idf = bm25.idf(rng.randint(0, 10**6), 10**6)
        avgdl = _f32(rng.uniform(1.0, 500.0))
        weight = bm25.term(rng.randint(1, 10**4), _f32(idf), dl=rng.randint(1, 10**5), avgdl=avgdl)
        assert 0 < weight < bm25_prune.upper_bound(idf)


def test_a_theta_of_zero_reads_every_term_and_every_posting() -> None:
    terms = [TermBound(0, 1.0, 5), TermBound(1, 3.0, 50), TermBound(2, 2.0, 500)]
    plan = bm25_prune.plan(terms, 0.0, cap_postings=1000)
    assert sorted(plan.essential) == [0, 1, 2]
    assert all(f < 0 for f in plan.floors.values())
    assert not plan.capped


def test_terms_whose_bounds_sum_below_theta_are_not_essential() -> None:
    terms = [TermBound(0, 1.0, 5), TermBound(1, 3.0, 50), TermBound(2, 2.0, 500)]
    plan = bm25_prune.plan(terms, 3.5, cap_postings=1000)
    # 1.0 + 2.0 is below 3.5, 1.0 + 2.0 + 3.0 is not.
    assert plan.essential == (1,)
    eps = 1e-6 * 6.0
    assert plan.floors == {1: 3.5 - 3.0 - eps}
    assert plan.min_score == 3.5 - eps


def test_a_ranking_is_capped_only_by_an_essential_term() -> None:
    terms = [TermBound(0, 1.0, 5000), TermBound(1, 3.0, 50)]
    # The common term is below theta and not read: not capped.
    assert not bm25_prune.plan(terms, 2.0, cap_postings=100).capped
    assert bm25_prune.plan(terms, 0.5, cap_postings=100).capped


def test_a_theta_above_every_bound_leaves_no_essential_term() -> None:
    terms = [TermBound(0, 1.0, 5), TermBound(1, 3.0, 50)]
    plan = bm25_prune.plan(terms, 10.0, cap_postings=1000)
    assert plan.essential == ()
    assert not plan.capped


def test_the_seed_takes_the_rarest_terms_until_their_postings_fill_the_depth() -> None:
    terms = [
        TermBound(0, 1.0, 10_000),
        TermBound(1, 4.0, 10),
        TermBound(2, 3.0, 30),
        TermBound(3, 2.0, 5000),
    ]
    # 16 postings per place: 10 + 30 is below 48, 10 + 30 + 5000 is not.
    assert bm25_prune.seed_terms(terms, depth=3, cap_postings=10**6) == (1, 2, 3)
    assert bm25_prune.seed_terms(terms, depth=1, cap_postings=10**6) == (1, 2)
    # A term past the cap is the last one taken.
    assert bm25_prune.seed_terms(terms, depth=3, cap_postings=20) == (1, 2)


def test_theta_is_the_scores_at_the_depth() -> None:
    assert bm25_prune.theta_from([1.0, 5.0, 3.0], 2) == 3.0
    assert bm25_prune.theta_from([1.0, 5.0, 3.0], 4) == 0.0
    assert bm25_prune.theta_from([1.0], 0) == 0.0
