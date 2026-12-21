"""Exact values and trailing-star prefix patterns (`server.core.star_patterns`): the matcher
an end-user issuer's orgs, a workload trust's claims and an issuer's required claims share."""

from __future__ import annotations

import pytest

from server.core import star_patterns


@pytest.mark.parametrize(
    ("pattern", "value", "met"),
    [
        ("app-1", "app-1", True),
        ("app-1", "app-12", False),
        ("app-1*", "app-12", True),
        ("app-1*", "app-1", True),  # a value equal to the prefix
        ("app-1*", "ap", False),
        ("app-*1", "app-x1", False),  # only a trailing star is special
        ("*", "anything", True),  # what `claim_conditions.parse` refuses
        ("*", "", True),
    ],
)
def test_a_pattern_is_exact_or_a_prefix_ending_in_a_star(
    pattern: str, value: str, met: bool
) -> None:
    assert star_patterns.matches(pattern, value) is met


@pytest.mark.parametrize(
    ("a", "b", "shared"),
    [
        ("acme", "acme", True),
        ("acme", "globex", False),
        ("acme-*", "acme-eu", True),
        ("acme-eu", "acme-*", True),
        ("acme-*", "acme-eu-*", True),
        ("acme-*", "globex-*", False),
        ("acme-*", "acme", False),
    ],
)
def test_two_patterns_overlap_when_one_value_can_match_both(a: str, b: str, shared: bool) -> None:
    assert star_patterns.overlap(a, b) is shared
