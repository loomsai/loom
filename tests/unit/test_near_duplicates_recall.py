"""The projection loses no planted near duplicate: pairs at the duplicate threshold, among
sections whose embeddings share a strong common direction (as one namespace's do), are
all candidates after the seeded 128-dimension projection of 1,024-dimension vectors that
keep no meaning in a prefix of their dimensions, and the exact cosine keeps them. CH-free."""

from __future__ import annotations

import numpy as np
import pytest

from server.knowledge.domain import near_duplicates as nd

DIM = 1024
SECTIONS = 5_000
PLANTED = 200


def _unit(v: np.ndarray) -> np.ndarray:
    return v / np.linalg.norm(v, axis=-1, keepdims=True)


def _namespace(rng: np.random.Generator, common: float, cosine: float) -> np.ndarray:
    """SECTIONS unit vectors around one direction (a background cosine of about
    common**2), the last PLANTED each at `cosine` to one of the first PLANTED."""
    c = _unit(rng.normal(size=DIM))
    noise = _unit(rng.normal(size=(SECTIONS, DIM)))
    x = _unit(common * c + np.sqrt(1 - common**2) * noise)
    for i in range(PLANTED):
        u = x[i]
        w = rng.normal(size=DIM)
        w = _unit(w - (w @ u) * u)
        x[SECTIONS - 1 - i] = cosine * u + np.sqrt(1 - cosine**2) * w
    return x.astype(np.float32)


@pytest.mark.parametrize("common", [0.0, 0.85])
@pytest.mark.parametrize("threshold", [0.9, 0.95])
def test_every_planted_pair_at_the_threshold_is_found(common: float, threshold: float) -> None:
    rng = np.random.default_rng(int(common * 100) + int(threshold * 1000))
    cosine = threshold + 0.002  # at the threshold, clear of float32 rounding
    x = _namespace(rng, common, cosine)
    acc: dict[tuple[int, int], nd.Floats] = {}
    for start in range(0, SECTIONS, 512):  # pages, as the store reads them
        rows = np.arange(start, min(start + 512, SECTIONS))
        nd.add_projections(
            acc, nd.page_projections(rows, np.zeros(len(rows), np.int64), x[rows], DIM)
        )
    projected, kept = nd.unit_rows(np.stack([acc[(i, 0)] for i in range(SECTIONS)]))
    assert len(kept) == SECTIONS
    doc = np.arange(SECTIONS)  # every section its own document
    cands = nd.nearest_pairs(projected, doc, rows=None, k=nd.K, floor=nd.candidate_floor(threshold))
    planted = [(i, SECTIONS - 1 - i) for i in range(PLANTED)]
    assert all(p in cands for p in planted)
    # every candidate is verified here: at 0.85 and 0.9 more sections are candidates than
    # one report verifies (VERIFY_SECTIONS_MAX), which a report names in `skipped`
    pairs = list(cands)
    ia, ib = np.array(pairs).T
    verified = {p for p, c in zip(pairs, nd.pair_cosines(x, ia, ib), strict=True) if c >= threshold}
    # the exact cosine keeps every planted pair and nothing else
    assert verified == set(planted)
