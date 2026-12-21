"""The parity replay's rank measures: recall@k, overlap at the baseline's depth, and
extrapolated rank-biased overlap, pinned on hand-computed values."""

from __future__ import annotations

import pytest
from loom.parity.measures import mean, overlap_at_k, rbo, recall_at_k, rounded


@pytest.mark.parametrize(
    ("expected", "got", "value"),
    [
        ("abc", "abc", 1.0),
        ("ab", "axb", 0.82),
        ("abc", "abz", 0.73),
        ("ab", "abd", 1.0),
        ("abc", "ab", 1.0),
        ("abc", "acb", 0.955),
        ("abc", "xyz", 0.0),
    ],
)
def test_rbo_matches_the_hand_values(expected: str, got: str, value: float) -> None:
    assert rbo(list(expected), list(got)) == pytest.approx(value)


def test_rbo_is_none_without_expected_documents_and_zero_without_any_found() -> None:
    assert rbo([], ["a"]) is None
    assert rbo(["a"], []) == 0.0


def test_recall_and_overlap_cut_both_lists() -> None:
    # E is shorter than k: recall reads L to k, overlap only to |E|.
    assert recall_at_k(["a", "b"], ["x", "a", "b"], 3) == 1.0
    assert overlap_at_k(["a", "b"], ["x", "a", "b"], 3) == 0.5
    assert recall_at_k(["a", "b", "c"], ["a", "c"], 2) == 0.5
    assert overlap_at_k(["a", "b", "c", "d"], ["d", "c", "b", "a"], 2) == 0.0


def test_an_empty_expected_list_measures_nothing() -> None:
    assert recall_at_k([], ["a"], 3) is None
    assert overlap_at_k([], ["a"], 3) is None


def test_mean_skips_none_and_rounded_keeps_four_places() -> None:
    assert mean([1.0, None, 0.5]) == 0.75
    assert mean([None, None]) is None
    assert rounded(2 / 3) == 0.6667
    assert rounded(None) is None
