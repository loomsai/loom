"""Which postings a ranking of a large namespace reads, and still returns what scoring
every posting returns.

Every BM25 weight is positive and below its term's upper bound `(k1 + 1) * idf`: the
denominator is `tf + k1 * (...)`, above `tf` for a count of one or more. Let `theta`
be a lower bound on the score of the window's last row, the exact score of a chunk
ranked at that depth among a sample of the candidates. Sort the query's terms by bound,
smallest first, and take the longest run whose bounds sum below `theta`: a chunk that
holds none of the other terms, the essential ones, scores below `theta` and cannot reach
the window. A chunk that scores at least `theta` holds an essential term `e`, and its
weight on `e` is above `theta` minus the bounds of every other term, the term's floor.
So the chunks that hold an essential term at or above its floor contain the window, and
scoring them with the full expression returns its rows bit for bit (MaxScore).

A term whose postings in one namespace number more than the cap is not read whole: the
ranking reads the postings below a horizon instead (`store.chunk_terms.horizons`).
Postings sort by a hash of the document version, so the postings below a key are an
even sample of the namespace's chunks, and the page is a ranking of that sample.

Pure: no I/O."""

from __future__ import annotations

import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from server.core.bm25 import K1

# The postings one block of a term holds in key order: the unit
# `knowledge_bm25_capped_blocks_max` counts.
POSTINGS_PER_BLOCK = 128  # not a setting: the unit a setting counts in
# Postings of each seed term read per row of the ranking's depth, in key order: a
# random sample of the term's chunks, scored exactly to bound the depth's score.
SEED_PER_PLACE = 16  # not a setting: the sample's size per place, not an operator's bound
# The relative margin of every bound comparison: the floors and the least score are
# lowered by it, so a float difference between a weight and the summed score keeps a
# chunk in.
_REL_EPS = 1e-6  # not a setting: a float margin, not a knob


@dataclass(frozen=True)
class TermBound:
    # The term's position in the request's tokens: the `t{index}` parameter.
    index: int
    # Above every weight of the term (`upper_bound`).
    ub: float
    # The term's postings in the namespace that holds the most of them: what a ranking
    # reads of it there, an estimate.
    df: int


@dataclass(frozen=True)
class PrunePlan:
    # A lower bound on the score at the ranking's depth; 0 reads every posting.
    theta: float
    # The terms whose postings decide the candidates, by index.
    essential: tuple[int, ...]
    # Per essential term, the least weight on it a chunk that reaches the depth has.
    floors: Mapping[int, float]
    # The least score a row of the window has, `theta` less the margin.
    min_score: float
    # An essential term holds more postings in a namespace than the cap.
    capped: bool


class Pruning(NamedTuple):
    """A ranking's plan and, when it is capped, the horizon of each namespace: the key
    `(version_id, chunk_idx)` its postings are read below."""

    plan: PrunePlan
    horizons: Mapping[str, tuple[int, int]] | None = None


def upper_bound(idf: float) -> float:
    """Above every weight of a term of this idf: `(k1 + 1)` times the idf as the
    statements bind it (Float32), raised by the margin."""
    (bound_idf,) = struct.unpack("f", struct.pack("f", idf))
    return (K1 + 1.0) * float(bound_idf) * (1.0 + _REL_EPS)


def seed_terms(terms: Sequence[TermBound], depth: int, cap_postings: int) -> tuple[int, ...]:
    """The terms whose postings seed the bound, by index: the rarest first (the largest
    bound), until their postings reach `SEED_PER_PLACE * depth` or a term holds more
    than `cap_postings`, which is the last one taken."""
    wanted = SEED_PER_PLACE * depth
    chosen: list[int] = []
    held = 0
    for term in sorted(terms, key=lambda t: (-t.ub, t.index)):
        chosen.append(term.index)
        held += term.df
        if held >= wanted or term.df > cap_postings:
            break
    return tuple(chosen)


def theta_from(scores: Sequence[float], depth: int) -> float:
    """The `depth`-th largest of `scores`, or 0.0 with fewer: a lower bound on the score
    at that depth of a ranking whose candidates hold the scored chunks."""
    if depth < 1 or len(scores) < depth:
        return 0.0
    return sorted(scores, reverse=True)[depth - 1]


def plan(terms: Sequence[TermBound], theta: float, cap_postings: int) -> PrunePlan:
    """The essential terms and their floors for a ranking whose depth scores at least
    `theta`. With `theta` at 0 every term is essential and every floor is below 0, so
    every posting is read; with `theta` above the bounds' sum no term is, and no chunk
    reaches the depth."""
    total = sum(t.ub for t in terms)
    eps = _REL_EPS * total
    ordered = sorted(terms, key=lambda t: (t.ub, t.index))
    below = 0.0
    cut = 0
    for term in ordered:
        if below + term.ub >= theta - eps:
            break
        below += term.ub
        cut += 1
    essential = ordered[cut:]
    return PrunePlan(
        theta=theta,
        essential=tuple(t.index for t in essential),
        floors={t.index: theta - (total - t.ub) - eps for t in essential},
        min_score=theta - eps,
        capped=any(t.df > cap_postings for t in essential),
    )


__all__ = [
    "POSTINGS_PER_BLOCK",
    "SEED_PER_PLACE",
    "PrunePlan",
    "Pruning",
    "TermBound",
    "plan",
    "seed_terms",
    "theta_from",
    "upper_bound",
]
