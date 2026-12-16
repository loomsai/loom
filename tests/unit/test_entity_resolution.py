from __future__ import annotations

import pytest

from server.memory.app.entity_resolution import choose_canonical_candidate


def test_choose_canonical_candidate_merges_high_similarity_low_entropy() -> None:
    decision = choose_canonical_candidate(
        "Northwind AI",
        ["northwindai", "unrelated product"],
    )

    assert decision.canonical_text == "northwindai"
    assert decision.strategy == "fuzzy"
    assert decision.confidence >= 0.95


def test_choose_canonical_candidate_keeps_ambiguous_short_name_separate() -> None:
    decision = choose_canonical_candidate("acme", ["acme labs", "acme corp"])

    assert decision.canonical_text == "acme"
    assert decision.strategy == "self"


# ----------------------------------------------------------------------
# Short-name over-merge guard
# ----------------------------------------------------------------------


def test_short_name_mismatch_blocks_near_identical_short_heads() -> None:
    """High string similarity on short tokens joins genuinely distinct
    names (a one-char edit flips the referent): the fuzzy gate must
    refuse, leaving the mention self-canonical."""
    decision = choose_canonical_candidate("qin dynasty", ["qing dynasty"])

    assert decision.canonical_text == "qin dynasty"
    assert decision.strategy == "self"


def test_short_name_guard_allows_separator_variants() -> None:
    """Pure spacing/punctuation variants compact to the same surface and
    must keep merging."""
    decision = choose_canonical_candidate("white water rafting", ["whitewater rafting"])

    assert decision.canonical_text == "whitewater rafting"
    assert decision.strategy == "fuzzy"


def test_short_name_guard_allows_long_token_typos() -> None:
    """Long-token near-duplicates (typos) still merge."""
    decision = choose_canonical_candidate("naomi alderman", ["naomi alderdman"])

    assert decision.strategy == "fuzzy"


# ----------------------------------------------------------------------
# Similarity scoring
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("Northwind AI", "northwindai"),
        ("white water rafting", "whitewater rafting"),
        ("naomi alderman", "naomi alderdman"),
        ("qin dynasty", "qing dynasty"),
        ("Aster's cloud", "aster cloud"),
        ("Aster’s cloud", "aster-cloud"),
        ("ＴＯＫＹＯ cloud", "tokyo cloud"),
        ("İstanbul service", "istanbul-service"),
        ("cafe\u0301 cluster", "cafécluster"),
        ("user", "I"),
        ("", "northwind"),
        ("...", "---"),
    ],
)
def test_similarity_preserves_frozen_raw_scorer(left: str, right: str) -> None:
    from difflib import SequenceMatcher

    from server.memory.app import entity_resolution as owner

    # The prefilter oracle imports the live scorer, so retain an independent one.
    a_canon = owner.canonical_entity_text(left)
    b_canon = owner.canonical_entity_text(right)
    if not a_canon or not b_canon:
        expected = 0.0
    elif a_canon == b_canon:
        expected = 1.0
    else:
        compact_a = owner.compact_entity_text(a_canon)
        compact_b = owner.compact_entity_text(b_canon)
        expected = float(
            max(
                [
                    SequenceMatcher(None, a_canon, b_canon).ratio(),
                    SequenceMatcher(None, compact_a, compact_b).ratio()
                    if compact_a and compact_b
                    else 0.0,
                ]
            )
        )
    assert owner.entity_similarity(left, right) == expected
    assert owner.compact_entity_text(left) == "".join(c for c in a_canon if c.isalnum())
    assert owner.compact_entity_text(right) == "".join(c for c in b_canon if c.isalnum())


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("Northwind AI", "northwindai", 1.0),
        ("naomi alderman", "naomi alderdman", 28 / 29),
        ("ＴＯＫＹＯ cloud", "tokyo cloud", 1.0),
        ("", "northwind", 0.0),
    ],
    ids=["compact-pair", "typo-pair", "equal-control", "empty-control"],
)
def test_similarity_normalizes_only_raw_inputs(monkeypatch, left, right, expected) -> None:
    from server.memory.app import entity_resolution as owner

    original = owner.canonical_entity_text
    calls = []

    def counted(raw):
        calls.append(raw)
        return original(raw)

    monkeypatch.setattr(owner, "canonical_entity_text", counted)
    assert owner.entity_similarity(left, right) == expected
    # The compact filter receives values already normalized above.
    assert calls == [left, right]


def _frozen_raw_entity_similarity(left, right):
    from difflib import SequenceMatcher

    from server.memory.domain.graph_quality import canonical_entity_text

    left = canonical_entity_text(left)
    right = canonical_entity_text(right)
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    compact_left = "".join(char for char in left if char.isalnum())
    compact_right = "".join(char for char in right if char.isalnum())
    return float(
        max(
            [
                SequenceMatcher(None, left, right).ratio(),
                SequenceMatcher(None, compact_left, compact_right).ratio()
                if compact_left and compact_right
                else 0.0,
            ]
        )
    )


def _frozen_raw_entity_decision(
    mention_text, candidates, *, min_score=0.95, max_entropy=0.55, min_gap=0.02
):
    from server.memory.app import entity_resolution as owner
    from server.memory.domain.graph_quality import canonical_entity_text

    mention = canonical_entity_text(mention_text)
    if not mention:
        return owner.EntityResolutionDecision("", "", 0.0, "empty")
    raw = [candidate[0] if isinstance(candidate, tuple) else candidate for candidate in candidates]
    unique = sorted({canonical_entity_text(candidate) for candidate in raw if candidate})
    if mention in unique:
        return owner.EntityResolutionDecision(mention, mention, 1.0, "exact")
    scored = sorted(
        ((candidate, _frozen_raw_entity_similarity(mention, candidate)) for candidate in unique),
        key=lambda item: item[1],
        reverse=True,
    )
    if not scored:
        return owner.EntityResolutionDecision(mention, mention, 1.0, "self")
    best, best_score = scored[0]
    second = scored[1][1] if len(scored) > 1 else 0.0
    entropy = owner.normalized_entropy([score for _, score in scored if score >= min_score])
    if (
        best_score >= min_score
        and best_score - second >= min_gap
        and entropy <= max_entropy
        and not owner._short_name_mismatch(mention, best)
        and not owner.identifier_mismatch(mention, best)
    ):
        return owner.EntityResolutionDecision(mention, best, best_score, "fuzzy")
    return owner.EntityResolutionDecision(mention, mention, 1.0, "self")


def test_prepared_scoring_reuses_pair_surfaces_and_preserves_ratio_order(monkeypatch):
    from difflib import SequenceMatcher

    from server.memory.app import entity_resolution as owner

    raw = ["northwindai", "north-wind-ai"]
    prepared = owner._prepare_candidates(raw)
    assert len(prepared) == 2
    assert all(len(candidate) == 4 for candidate in prepared)
    expected = _frozen_raw_entity_decision("Northwind AI", raw)
    assert expected == owner.EntityResolutionDecision("northwind ai", "northwind ai", 1.0, "self")
    normalize = owner.canonical_entity_text
    normalizations, ratios = [], []

    def counted_normalize(value):
        normalizations.append(value)
        return normalize(value)

    def observed_ratio(*args, **kwargs):
        ratios.append((args[1], args[2]))
        return SequenceMatcher(*args, **kwargs)

    monkeypatch.setattr(owner, "canonical_entity_text", counted_normalize)
    monkeypatch.setattr(owner, "SequenceMatcher", observed_ratio)
    assert owner.choose_canonical_candidate("Northwind AI", raw) == expected
    # Both compact-equal candidates must still be scored, in stable canonical order.
    assert ratios == [
        surface
        for canonical, compact, _length, _compact_length in prepared
        for surface in (("northwind ai", canonical), ("northwindai", compact))
    ]
    # The mention and each candidate are normalized once; scoring must not normalize
    # either prepared surface again.
    assert normalizations == ["Northwind AI", *raw]


@pytest.mark.parametrize(
    ("mention", "raw"),
    [
        ("Northwind AI", ["northwindai", "unrelated product"]),
        ("Northwind AI", ["northwindai", "north-wind-ai"]),
        ("naomi alderman", ["naomi alderdman"]),
        ("qin dynasty", ["qing dynasty"]),
        ("white water rafting", ["whitewater rafting"]),
        ("ＴＯＫＹＯ cloud", ["tokyo cloud"]),
        ("...", ["---"]),
        ("ClickHouse", [" CLICKHOUSE "]),
        ("novel entity", []),
    ],
)
def test_prepared_decision_matches_independent_raw_scorer(mention, raw):
    from server.memory.app import entity_resolution as owner

    assert owner.choose_canonical_candidate(mention, raw) == _frozen_raw_entity_decision(
        mention, raw
    )


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("commit:ABC123s", "commit:abc123s"),
        ("Aster’s service", "aster-service"),
        ("cafe\u0301 cluster", "cafécluster"),
    ],
)
def test_generic_similarity_keeps_raw_normalization_contract(monkeypatch, left, right):
    from server.memory.app import entity_resolution as owner

    expected = _frozen_raw_entity_similarity(left, right)
    normalize = owner.canonical_entity_text
    calls = []

    def counted(value):
        calls.append(value)
        return normalize(value)

    monkeypatch.setattr(owner, "canonical_entity_text", counted)
    assert owner.entity_similarity(left, right) == expected
    assert calls == [left, right]


@pytest.mark.parametrize(
    ("mention", "suffixes"),
    [
        ("mnj", ["mj", "mn", "mni", "nj"]),
        ("hijk", ["hij", "hik", "hjk"]),
    ],
)
def test_ambiguous_candidate_gap_stops_unnecessary_scores(monkeypatch, mention, suffixes):
    from server.memory.app import entity_resolution as owner

    prefix = "gate-95e31a07d4c84b62a90f65de28c713bf-2-"
    mention = prefix + mention
    raw = [prefix + suffix for suffix in suffixes]
    expected = _frozen_raw_entity_decision(mention, raw)
    assert expected == owner.EntityResolutionDecision(mention, mention, 1.0, "self")
    prepared = owner._prepare_candidates(raw)
    score_pair = owner._prepared_similarity
    pairs = []

    def observed_score(left, right, compact_left, compact_right):
        pairs.append((left, right))
        return score_pair(left, right, compact_left, compact_right)

    monkeypatch.setattr(owner, "_prepared_similarity", observed_score)
    assert owner.choose_canonical_candidate(mention, raw) == expected
    # Two exact scores already make the winner gap impossible, even for a later score of one.
    assert pairs == [(mention, candidate[0]) for candidate in prepared[:2]]


@pytest.mark.parametrize("min_gap", [0.0, -0.1, 0.01, 1.0 - 84 / 85, float("nan")])
def test_ambiguous_gap_bound_keeps_smaller_or_unordered_gap_scoring(monkeypatch, min_gap):
    from server.memory.app import entity_resolution as owner

    prefix = "gate-95e31a07d4c84b62a90f65de28c713bf-2-"
    mention = prefix + "mnj"
    raw = [prefix + suffix for suffix in ("mj", "mn", "mni", "nj")]
    expected = _frozen_raw_entity_decision(mention, raw, min_gap=min_gap, max_entropy=1.0)
    prepared = owner._prepare_candidates(raw)
    score_pair = owner._prepared_similarity
    pairs = []

    def observed_score(left, right, compact_left, compact_right):
        pairs.append((left, right))
        return score_pair(left, right, compact_left, compact_right)

    monkeypatch.setattr(owner, "_prepared_similarity", observed_score)
    assert (
        owner.choose_canonical_candidate(mention, raw, min_gap=min_gap, max_entropy=1.0) == expected
    )
    # Equality still admits a winner; zero, negative and NaN gaps cannot prove rejection.
    assert pairs == [(mention, candidate[0]) for candidate in prepared]


def test_one_high_candidate_still_resolves_fuzzy():
    from server.memory.app import entity_resolution as owner

    prefix = "gate-95e31a07d4c84b62a90f65de28c713bf-2-"
    mention, candidate = prefix + "mnj", prefix + "mn"
    expected = _frozen_raw_entity_decision(mention, [candidate])
    assert expected == owner.EntityResolutionDecision(mention, candidate, 84 / 85, "fuzzy")
    assert owner.choose_canonical_candidate(mention, [candidate]) == expected


@pytest.mark.parametrize("gap", ["default", "equal", "above"])
def test_gap_bound_leaves_room_for_later_perfect_candidate(monkeypatch, gap):
    import math

    from server.memory.app import entity_resolution as owner

    family = "95e31a07d4c84b62a90f65de28c713bf"
    prefix = f"gate-{family}-2-"
    mention = prefix + "mnj"
    later = f"gate.{family}-2-mnj"
    raw = [prefix + "mhj", prefix + "mij", later]
    boundary = 1.0 - 42 / 43
    min_gap = 0.02 if gap == "default" else boundary
    if gap == "above":
        min_gap = math.nextafter(boundary, math.inf)
    expected = _frozen_raw_entity_decision(mention, raw, min_gap=min_gap, max_entropy=1.0)
    assert expected == owner.EntityResolutionDecision(
        mention, mention if gap == "above" else later, 1.0, "self" if gap == "above" else "fuzzy"
    )
    prepared = owner._prepare_candidates(raw)
    assert [candidate[0] for candidate in prepared] == raw
    score_pair = owner._prepared_similarity
    pairs = []

    def observed_score(left, right, compact_left, compact_right):
        pairs.append((left, right))
        return score_pair(left, right, compact_left, compact_right)

    monkeypatch.setattr(owner, "_prepared_similarity", observed_score)
    assert (
        owner.choose_canonical_candidate(mention, raw, min_gap=min_gap, max_entropy=1.0) == expected
    )
    if gap != "above":
        assert pairs == [(mention, candidate) for candidate in raw]
