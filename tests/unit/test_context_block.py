"""Unit tests for the curated context-block assembler."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from server.memory.domain.context_block import (
    DEFAULT_BLOCK_TOKEN_BUDGET,
    NEWEST_OF_KEY,
    _normalize_summary_scores,
    _tokens_estimate,
    assemble_context_block,
    cap_rows_per_key,
)


@dataclass
class Hit:
    memory_key: str
    content_excerpt: str
    rank_score: float = 0.0
    source: str = "fact"
    valid_at: str = ""
    temporal_anchor: str = ""
    key_facts: list[str] = field(default_factory=list)
    created_at: str = ""
    session_id: str = ""
    score_components: dict[str, Any] = field(default_factory=dict)


def _fact(i: int, *, score: float, chars: int = 200, source: str = "fact") -> Hit:
    body = f"fact{i} " + (f"w{i}x " * (chars // 8))
    return Hit(memory_key=f"k{i}", content_excerpt=body[:chars], rank_score=score, source=source)


def _chunk(i: int, *, score: float, chars: int = 200) -> Hit:
    # Verbatim chunk with no unique signal (no numbers/dates/proper names).
    body = f"chunk{i} " + (f"w{i}x " * (chars // 8))
    return Hit(memory_key=f"c{i}", content_excerpt=body[:chars], rank_score=score, source="chunk")


def test_dense_facts_admitted_unconditionally_even_over_budget() -> None:
    pool = [_fact(i, score=1.0 - i * 0.001, chars=400) for i in range(200)]
    block = assemble_context_block(pool, top_k=120, max_block_tokens=4400)
    assert len(block) == 120
    scores = [h.rank_score for h in block]
    assert scores == sorted(scores, reverse=True)
    used = sum(_tokens_estimate(h.content_excerpt) for h in block)
    assert used > 4400


def test_dense_facts_ignore_tiny_budget() -> None:
    pool = [_fact(i, score=1.0 - i * 0.001, chars=400) for i in range(30)]
    block = assemble_context_block(pool, top_k=20, max_block_tokens=50)
    assert len(block) == 20


def test_signal_free_chunks_trimmed_by_budget() -> None:
    pool = [_chunk(i, score=1.0 - i * 0.001, chars=400) for i in range(200)]
    block = assemble_context_block(pool, top_k=200, max_block_tokens=2000)
    used = sum(_tokens_estimate(h.content_excerpt) for h in block)
    assert len(block) < 200
    assert used <= 2000 + 100


def test_sole_carrier_chunk_survives_past_budget() -> None:
    filler = [_chunk(i, score=0.9 - i * 0.001, chars=400) for i in range(40)]
    carrier = Hit("c_gold", "the user spent $1,247.50 on the new camera lens", 0.10, "chunk")
    pool = [*filler, carrier]
    block = assemble_context_block(pool, top_k=200, max_block_tokens=2000)
    keys = {h.memory_key for h in block}
    assert "c_gold" in keys, "a sole-carrier chunk survives past the budget"


def test_near_duplicate_signal_free_chunk_dropped() -> None:
    base = Hit("c1", "the user enjoys hiking and camping on weekends in summer", 0.90, "chunk")
    near = Hit(
        "c2",
        "the user enjoys hiking and camping on weekends",  # subset
        0.80,
        "chunk",
    )
    other = Hit("c3", "the user prefers tea over coffee in the morning", 0.70, "chunk")
    block = assemble_context_block(
        [base, near, other], top_k=200, max_block_tokens=DEFAULT_BLOCK_TOKEN_BUDGET
    )
    keys = {h.memory_key for h in block}
    assert "c1" in keys and "c3" in keys
    assert "c2" not in keys, "near-duplicate signal-free chunk dropped"


def test_near_duplicate_chunk_with_unique_signal_kept() -> None:
    base = Hit("c1", "the user moved to a new apartment downtown last spring", 0.90, "chunk")
    near_with_date = Hit(
        "c2", "the user moved to a new apartment on 2024-04-15", 0.80, "chunk"
    )  # near-dup prose, but unique date
    block = assemble_context_block(
        [base, near_with_date], top_k=200, max_block_tokens=DEFAULT_BLOCK_TOKEN_BUDGET
    )
    keys = {h.memory_key for h in block}
    assert "c1" in keys and "c2" in keys, "unique date overrides dedup"


def test_tier0_pinned_first_and_survives_tiny_budget() -> None:
    big_facts = [_fact(i, score=0.9 - i * 0.01, chars=400) for i in range(20)]
    obs = Hit("observation:x", "current employer = ACME (as of 2024-03-01)", 0.5, "observation")
    comp = Hit("temporal_diff", "[computed] interval = 30 days", 99.0, "computed")
    pool = [comp, obs, *big_facts]
    block = assemble_context_block(pool, top_k=500, max_block_tokens=50)
    srcs = {h.source for h in block}
    assert "observation" in srcs
    assert "computed" in srcs
    assert block[0].source in {"computed", "observation"}
    assert block[1].source in {"computed", "observation"}


def test_summary_does_not_drop_covered_fact() -> None:
    summary = Hit(
        "summary:s1",
        "On 2024-03-11 the user moved to Berlin and started a new job at ACME.",
        0.95,
        "summary",
        key_facts=["user moved to Berlin", "user started job at ACME"],
    )
    covered_fact = Hit("k_cov", "user moved to Berlin", 0.90, "fact")
    number_fact = Hit("k_num", "user scored 124 on the exam", 0.85, "fact")
    pool = [summary, covered_fact, number_fact]
    block = assemble_context_block(pool, top_k=500, max_block_tokens=DEFAULT_BLOCK_TOKEN_BUDGET)
    keys = {h.memory_key for h in block}
    assert "summary:s1" in keys, "the summary is an additive candidate"
    assert "k_cov" in keys, "a 'covered' fact is NEVER dropped — additive, not aggressive"
    assert "k_num" in keys, "facts are never de-atomized"


def test_exact_duplicate_excerpt_collapses() -> None:
    a = Hit("k1", "user lives in Berlin", 0.90, "fact")
    b = Hit("k2", "user lives in Berlin", 0.80, "fact")  # exact dup, lower rank
    c = Hit("k3", "user works at ACME", 0.70, "fact")
    block = assemble_context_block([a, b, c], top_k=500)
    keys = [h.memory_key for h in block]
    assert "k1" in keys and "k3" in keys
    assert "k2" not in keys, "exact-duplicate excerpt collapses to the higher-ranked"


def test_summary_normalized_into_pool_band() -> None:
    facts = [_fact(0, score=0.030), _fact(1, score=0.010)]
    strong_summary = Hit("s_hi", "alpha", rank_score=0.95, source="summary")
    weak_summary = Hit("s_lo", "beta", rank_score=0.05, source="summary")
    summaries = [strong_summary, weak_summary]
    _normalize_summary_scores(summaries, facts)
    assert 0.010 <= weak_summary.rank_score <= strong_summary.rank_score <= 0.030
    assert strong_summary.rank_score > weak_summary.rank_score


def test_summary_band_reads_the_raw_score_not_the_boosted_one() -> None:
    # One key-match boost lifts a single fact to 1.25 while twenty facts sit at
    # 0.81. The band is the raw band, so a 0.53-cosine summary lands between
    # the raw floor and 0.81 and cannot jump the un-boosted facts.
    @dataclass
    class Boosted(Hit):
        score_components: dict[str, Any] = field(default_factory=dict)

    top = Boosted(
        "k_top",
        "the boosted fact",
        rank_score=1.25,
        score_components={"rank_score_raw": 0.81, "key_match": 0.87},
    )
    facts = (
        [top]
        + [
            Boosted(
                f"k{i}",
                f"fact {i} body",
                rank_score=0.81,
                score_components={"rank_score_raw": 0.81},
            )
            for i in range(1, 6)
        ]
        + [Boosted("k_low", "weak fact", rank_score=0.6, score_components={"rank_score_raw": 0.6})]
    )
    summ = Hit("summary:1", "a session summary", rank_score=0.53, source="summary")
    _normalize_summary_scores([summ], facts)
    assert 0.6 <= summ.rank_score < 0.81
    out = assemble_context_block(facts + [summ], top_k=7)
    assert [h.memory_key for h in out[:6]] == ["k_top", "k1", "k2", "k3", "k4", "k5"]


def test_per_key_cap_frees_slots_for_the_next_key() -> None:
    # Ten rows of one key at 0.81 and two other keys below: with a cap of 3
    # the block holds three of the key and both other keys; with no cap the
    # other keys never make the top five.
    dup = [Hit("user_worktree_path", f"path {i}", rank_score=0.81) for i in range(10)]
    others = [
        Hit("user_task_worktree", "task worktree", rank_score=0.80),
        Hit("user_task_branch", "task branch", rank_score=0.79),
    ]
    out = assemble_context_block(dup + others, top_k=5, per_key_cap=3)
    assert [h.memory_key for h in out] == [
        "user_worktree_path",
        "user_worktree_path",
        "user_worktree_path",
        "user_task_worktree",
        "user_task_branch",
    ]
    out = assemble_context_block(dup + others, top_k=5)
    assert {h.memory_key for h in out} == {"user_worktree_path"}
    # Tier-0 rows are pinned and never counted against the cap.
    obs = [
        Hit("user_worktree_path", f"obs {i}", rank_score=0.1, source="observation")
        for i in range(4)
    ]
    out = assemble_context_block(obs + dup, top_k=6, per_key_cap=1)
    assert [h.source for h in out] == ["observation"] * 4 + ["fact"]


def _key_rows(n: int) -> list[Hit]:
    """`n` rows of one key, one from each of `n` sessions on `n` consecutive days: the
    older the row, the better it ranks."""
    return [
        Hit(
            "user_city",
            f"city on day {d}",
            rank_score=0.91 - d * 0.01,
            valid_at=f"2025-03-{d:02d}",
            session_id=f"s{d}",
        )
        for d in range(1, n + 1)
    ]


def test_per_key_cap_keeps_the_newest_row_of_a_key() -> None:
    # A cap that chooses by rank alone serves days 1, 2 and 3 of a key ten sessions
    # wrote: a reader told to prefer the later date is never shown the latest one.
    other = Hit("user_team", "team", rank_score=0.50)
    out = assemble_context_block([*_key_rows(10), other], top_k=10, per_key_cap=3)
    assert [h.valid_at for h in out] == ["2025-03-01", "2025-03-02", "2025-03-10", ""]


def test_the_newest_row_already_kept_changes_nothing() -> None:
    rows = _key_rows(10)
    rows[1].valid_at = "2025-04-01"  # the second-ranked row is the newest
    out = assemble_context_block(rows, top_k=10, per_key_cap=3)
    assert [h.session_id for h in out] == ["s1", "s2", "s3"]
    # A key with no more rows than the cap is served whole.
    out = assemble_context_block(_key_rows(3), top_k=10, per_key_cap=3)
    assert [h.session_id for h in out] == ["s1", "s2", "s3"]


def test_a_cap_of_one_keeps_the_top_ranked_row() -> None:
    # A one-per-key caller reads the key's best match: swapping in the newest row
    # would hand it the key's worst-ranked one.
    out = assemble_context_block(_key_rows(10), top_k=10, per_key_cap=1)
    assert [h.session_id for h in out] == ["s1"]


def test_undated_rows_are_capped_by_rank() -> None:
    rows = _key_rows(10)
    for h in rows:
        h.valid_at = ""
    out = assemble_context_block(rows, top_k=10, per_key_cap=3)
    assert [h.session_id for h in out] == ["s1", "s2", "s3"]


def test_the_newest_row_is_read_from_valid_at_then_the_anchor_then_created_at() -> None:
    # A row dated by the wrong field, or by the epoch a leg emits for a NULL date,
    # would win or lose the key's slot on a date it does not carry.
    rows = _key_rows(7)
    rows[2].valid_at = ""  # undated: never the newest
    rows[3].valid_at, rows[3].temporal_anchor = "1970-01-01 00:00:00", "2025-03-08"
    rows[4].valid_at, rows[4].created_at = "", "2025-03-09 10:00:00"
    rows[5].valid_at, rows[5].created_at = "2025-03-04", "2025-03-20 10:00:00"
    # The same instant as the fifth row's, written with a `T`: the better-ranked one wins.
    rows[6].valid_at, rows[6].temporal_anchor = "", "2025-03-09T10:00:00"
    out = assemble_context_block(rows, top_k=10, per_key_cap=3)
    assert [h.session_id for h in out] == ["s1", "s2", "s5"]
    # The anchor of a row whose `valid_at` is that epoch is the row's date.
    rows[3].temporal_anchor = "2025-03-12"
    out = assemble_context_block(rows, top_k=10, per_key_cap=3)
    assert [h.session_id for h in out] == ["s1", "s2", "s4"]


def test_the_block_stays_in_rank_order() -> None:
    # The newest row takes the seat of the row it replaces: no other row moves, and the
    # block is not sorted by date (days 5, 2, 10 of one key, in that order).
    days = [5, 2, 7, 1, 10, 3]
    rows = [
        Hit(
            "user_city", f"city on day {d}", rank_score=0.90 - i * 0.01, valid_at=f"2025-03-{d:02d}"
        )
        for i, d in enumerate(days)
    ]
    team = Hit("user_team", "team", rank_score=0.885)  # between the key's second and third
    role = Hit("user_role", "role", rank_score=0.875)  # between its third and fourth
    out = assemble_context_block([*rows, team, role], top_k=10, per_key_cap=3)
    assert [(h.memory_key, h.valid_at) for h in out] == [
        ("user_city", "2025-03-05"),
        ("user_city", "2025-03-02"),
        ("user_team", ""),
        ("user_city", "2025-03-10"),
        ("user_role", ""),
    ]


def test_the_newest_row_takes_the_score_of_its_seat() -> None:
    # A row served above rows that outscore it would leave its seat at the next sort by
    # score, and `rank_score` would not be the order of the list.
    rows = _key_rows(10)
    third, newest = rows[2], rows[9]
    seat_score, own_score = third.rank_score, newest.rank_score
    team = Hit("user_team", "team", rank_score=0.875)  # between the key's third and fourth
    out = assemble_context_block([*rows, team], top_k=10, per_key_cap=3)
    assert [h.session_id for h in out] == ["s1", "s2", "s10", ""]
    assert newest.rank_score == seat_score
    # `explain` names why the row holds the seat and how far above its own score.
    assert newest.score_components == {
        "newest_of_key": 1.0,
        "newest_of_key_lift": pytest.approx(seat_score - own_score),
        "rank_score": seat_score,
    }
    assert [h.score_components for h in out if h is not newest] == [{}, {}, {}]
    # A sort by score, as a later step of the search runs, leaves the block as it is.
    assert sorted(out, key=lambda h: -h.rank_score) == out


def test_a_newest_row_the_rank_kept_is_not_marked() -> None:
    rows = _key_rows(10)
    rows[1].valid_at = "2025-04-01"
    scores = [h.rank_score for h in rows]
    assemble_context_block(rows, top_k=10, per_key_cap=3)
    assert [h.rank_score for h in rows] == scores
    assert all(not h.score_components for h in rows)


def test_a_seat_past_the_window_is_not_served() -> None:
    # The newest row takes the last seat the cap keeps. A window that ends before that
    # seat serves the key's better-ranked rows, and the seat is on the next page.
    from server.memory.app.search_pages import split_tail

    key = _key_rows(10)  # days 1, 2, 3 score 0.90, 0.89, 0.88
    above = [Hit(f"k{i}", f"other {i}", rank_score=0.899 - i * 0.001) for i in range(3)]
    between = Hit("k3", "other 3", rank_score=0.885)
    pool = [*key, *above, between]
    out = assemble_context_block(pool, top_k=5, per_key_cap=3)
    assert [h.session_id or h.memory_key for h in out] == ["s1", "k0", "k1", "k2", "s2"]
    _total, tail = split_tail(pool, out)
    assert [h.session_id or h.memory_key for h in tail[:4]] == ["k3", "s3", "s10", "s4"]


def test_a_cap_of_zero_caps_nothing() -> None:
    rows = _key_rows(10)
    assert cap_rows_per_key(rows, 0) == rows
    assert all(not h.score_components for h in rows)


def test_the_displaced_row_is_in_the_paging_tail() -> None:
    # A displaced row that left the pool would be a row no page serves.
    from server.memory.app.search_pages import split_tail

    pool = [*_key_rows(10), Hit("user_team", "team", rank_score=0.50)]
    out = assemble_context_block(pool, top_k=10, per_key_cap=3)
    total, tail = split_tail(pool, out)
    assert total == 11
    assert [h.session_id for h in tail] == ["s3", "s4", "s5", "s6", "s7", "s8", "s9"]


def test_under_as_of_the_row_valid_then_is_kept() -> None:
    # An `as_of` read's legs drop every row dated after the instant, so of ten sessions
    # the block ranks the five dated up to the as-of day and keeps the row of that day.
    out = assemble_context_block(_key_rows(5), top_k=10, per_key_cap=3)
    assert [h.valid_at for h in out] == ["2025-03-01", "2025-03-02", "2025-03-05"]


def test_a_row_dated_after_the_read_is_the_newest_of_its_key() -> None:
    # A present-time search serves a row whose `valid_at` is still ahead, so the block
    # counts it: bounding "newest" at the read's instant would keep day 5 here.
    rows = _key_rows(5)
    rows[3].valid_at = "2999-01-01"
    out = assemble_context_block(rows, top_k=10, per_key_cap=3)
    assert [h.session_id for h in out] == ["s1", "s2", "s4"]


def _city_rows(texts: list[str], **newest: Any) -> list[Hit]:
    """One row of `user_city` per text, each from its own session on its own day, the older
    the better ranked; `newest` sets fields of the last one."""
    rows = [
        Hit(
            "user_city",
            text,
            rank_score=0.90 - i * 0.01,
            valid_at=f"2025-03-{i + 1:02d}",
            session_id=f"s{i + 1}",
        )
        for i, text in enumerate(texts)
    ]
    for name, value in newest.items():
        setattr(rows[-1], name, value)
    return rows


def _seated(out: list[Hit]) -> list[bool]:
    return [NEWEST_OF_KEY in h.score_components for h in out]


def test_a_value_changed_back_is_served_at_both_dates() -> None:
    # The key's newest row repeats the text of its oldest. Collapsed as a duplicate of that
    # row, the block would end at the second value, a reader would take it for the latest,
    # and the third value already gave up its seat.
    rows = _city_rows(["lives in Lisbon", "lives in Porto", "lives in Faro", "lives in Lisbon"])
    # Unseated rows of another key with a served text still collapse.
    echoes = [
        Hit("user_home", "lives in Lisbon", rank_score=0.50),
        Hit("user_base", "lives in Porto", rank_score=0.40),
    ]
    out = assemble_context_block([*rows, *echoes], top_k=10, per_key_cap=3)
    assert [(h.session_id, h.content_excerpt) for h in out] == [
        ("s1", "lives in Lisbon"),
        ("s2", "lives in Porto"),
        ("s4", "lives in Lisbon"),
    ]
    assert _seated(out) == [False, False, True]


def test_the_text_of_a_keys_newest_row_collapses_the_rows_after_it() -> None:
    rows = _city_rows(["lives in Lisbon", "lives in Porto", "lives in Faro", "lives in Braga"])
    echo = Hit("user_home", "lives in Braga", rank_score=0.50)
    out = assemble_context_block([*rows, echo], top_k=10, per_key_cap=3)
    assert [(h.memory_key, h.session_id) for h in out] == [
        ("user_city", "s1"),
        ("user_city", "s2"),
        ("user_city", "s4"),
    ]


def test_a_keys_newest_row_is_served_from_a_session_at_its_cap() -> None:
    # Under a per-session cap the newest row's session can already hold its share of
    # better-ranked rows. Dropped there, the key would show neither its newest row nor the
    # row that gave up the seat.
    team = Hit("user_team", "team", rank_score=0.95, session_id="s4")
    role = Hit("user_role", "role", rank_score=0.50, session_id="s4")
    out = assemble_context_block(
        [team, *_key_rows(4), role], top_k=10, per_key_cap=3, per_session_cap=1
    )
    assert [(h.memory_key, h.session_id) for h in out] == [
        ("user_team", "s4"),
        ("user_city", "s1"),
        ("user_city", "s2"),
        ("user_city", "s4"),
    ]
    assert _seated(out) == [False, False, False, True]
    # The newest row counts toward its session: an unseated row after it is past the cap.
    out = assemble_context_block([*_key_rows(4), role], top_k=10, per_key_cap=3, per_session_cap=1)
    assert [(h.memory_key, h.session_id) for h in out] == [
        ("user_city", "s1"),
        ("user_city", "s2"),
        ("user_city", "s4"),
    ]


def test_a_digest_seated_as_its_keys_newest_row_is_kept_past_the_digest_cap() -> None:
    # Each digest leg emits one row a key, so a digest is a key's newest row only beside
    # fact rows stored under the digest's own key. Its seat is then the place of a fact
    # row that already left the block.
    facts = [
        Hit("summary:s9", f"note {d}", rank_score=0.91 - d * 0.01, valid_at=f"2025-03-0{d}")
        for d in (1, 2, 3)
    ]
    floor = Hit("user_team", "team", rank_score=0.50)
    # Cosines the block maps into the facts' band: 0.896, 0.70 and 0.54.
    first = Hit("summary:s1", "digest of session one", rank_score=0.99, source="summary")
    newest = Hit(
        "summary:s9",
        "digest of session nine",
        rank_score=0.50,
        source="summary",
        valid_at="2025-03-09",
    )
    spare = Hit("summary:s2", "digest of session two", rank_score=0.10, source="summary")
    out = assemble_context_block(
        [*facts, floor, first, newest, spare], top_k=10, per_key_cap=3, summary_cap=1
    )
    assert [(h.memory_key, h.source) for h in out] == [
        ("summary:s9", "fact"),
        ("summary:s1", "summary"),
        ("summary:s9", "fact"),
        ("summary:s9", "summary"),
        ("user_team", "fact"),
    ]
    assert _seated(out) == [False, False, False, True, False]


def test_a_keys_newest_row_is_not_cut_as_a_repeat_of_the_key() -> None:
    # A row the key-match arm or the anchor pool added (source "anchor") is judged as a
    # chunk is: a text that mostly repeats an admitted row and carries no number, date or
    # name of its own is cut. A key's values across sessions are such texts.
    texts = [f"the user lives in {city} these days" for city in ("lisbon", "porto", "faro")]
    rows = _city_rows([*texts, "the user lives in braga these days"], source="anchor")
    # An unseated row of that source that repeats an admitted row is still cut.
    repeat = Hit("user_home", "the user lives in lisbon", rank_score=0.50, source="anchor")
    out = assemble_context_block([*rows, repeat], top_k=10, per_key_cap=3)
    assert [(h.memory_key, h.session_id) for h in out] == [
        ("user_city", "s1"),
        ("user_city", "s2"),
        ("user_city", "s4"),
    ]
    assert _seated(out) == [False, False, True]


def test_a_keys_newest_row_is_served_past_the_token_budget() -> None:
    rows = _city_rows(
        ["lives in lisbon", "lives in porto", "lives in faro", "moved north for work"],
        source="anchor",
    )
    # An unseated row of that source past the budget, with no number, date or name, is cut.
    late = Hit("user_drink", "prefers tea over coffee", rank_score=0.50, source="anchor")
    out = assemble_context_block([*rows, late], top_k=10, per_key_cap=3, max_block_tokens=4)
    assert [(h.memory_key, h.session_id) for h in out] == [
        ("user_city", "s1"),
        ("user_city", "s2"),
        ("user_city", "s4"),
    ]


def test_summary_competes_for_top_k_slot() -> None:
    facts = [_fact(i, score=0.030 - i * 0.0001) for i in range(50)]
    strong_summary = Hit("s_hi", "strong digest", rank_score=0.99, source="summary")
    pool = [*facts, strong_summary]
    block = assemble_context_block(pool, top_k=5, max_block_tokens=DEFAULT_BLOCK_TOKEN_BUDGET)
    keys = [h.memory_key for h in block]
    assert "s_hi" in keys, "a strong summary competes into the top slice"


def test_top_k_caps_rows() -> None:
    pool = [_fact(i, score=1.0 - i * 0.001, chars=40) for i in range(100)]
    block = assemble_context_block(pool, top_k=5, max_block_tokens=DEFAULT_BLOCK_TOKEN_BUDGET)
    assert len(block) <= 5


def test_top_k_cap_preserves_tier0_beyond_cap() -> None:
    obs = Hit("observation:x", "current X = Y (as of 2024-01-01)", 0.5, "observation")
    facts = [_fact(i, score=0.9 - i * 0.01, chars=40) for i in range(10)]
    block = assemble_context_block([obs, *facts], top_k=3)
    assert any(h.source == "observation" for h in block)
    assert sum(1 for h in block if h.source != "observation") <= 3


def test_empty_pool_returns_empty() -> None:
    assert assemble_context_block([], top_k=10) == []


def test_wire_hit_type_round_trips() -> None:
    # _MemorySearchHit (the wire type) lacks key_facts; the assembler must cope.
    from server.memory.api.models_search import _MemorySearchHit

    hits: list[Any] = [
        _MemorySearchHit(
            memory_key=f"k{i}",
            memory_type="semantic",
            content_excerpt=f"distinct fact number {i} about topic {i}",
            distance=0.1 + i * 0.001,
            similarity=0.9 - i * 0.001,
            rank_score=0.9 - i * 0.001,
            source="fact",
        )
        for i in range(30)
    ]
    block = assemble_context_block(hits, top_k=10, max_block_tokens=4400)
    assert len(block) <= 10
    assert all(isinstance(h, _MemorySearchHit) for h in block)


def test_per_session_cap_spreads_the_block_across_sessions() -> None:
    """Without a cap, ranks 6–10 can be the same sessions again; with a cap the
    (k+1)-th row of a session yields to the next session in rank order, rows
    without a session_id are never counted, and the block stays full."""
    from dataclasses import dataclass as _dc

    @_dc
    class SHit(Hit):
        session_id: str = ""

    s1 = [
        SHit(f"a{i}", f"session one fact {i}", rank_score=0.90 - i * 0.001, session_id="ns:s1")
        for i in range(8)
    ]
    s2 = [
        SHit(f"b{i}", f"session two fact {i}", rank_score=0.80 - i * 0.001, session_id="ns:s2")
        for i in range(3)
    ]
    s3 = [SHit("c0", "session three fact", rank_score=0.70, session_id="ns:s3")]
    summ = Hit("summary:x", "a digest", rank_score=0.75, source="summary")
    out = assemble_context_block(s1 + s2 + s3 + [summ], top_k=6, per_session_cap=2)
    keys = [h.memory_key for h in out]
    # the summary is band-normalised and may land anywhere in the middle;
    # the facts hold the cap and their rank order
    assert [k for k in keys if k != "summary:x"] == ["a0", "a1", "b0", "b1", "c0"]
    assert "summary:x" in keys and len(keys) == 6
    # no cap: the block is one session
    out = assemble_context_block(s1 + s2 + s3, top_k=6)
    assert {getattr(h, "session_id", "") for h in out} == {"ns:s1"}
    # the cap never leaves the block short when the pool is shallow
    out = assemble_context_block(s1[:2] + s2[:1], top_k=6, per_session_cap=1)
    assert [h.memory_key for h in out] == ["a0", "b0"]


def test_session_of_hit_reads_chunk_and_summary_keys() -> None:
    from server.memory.domain.context_block import session_of_hit

    assert session_of_hit(Hit("chunk:ns-a:session_17:0", "x")) == "ns-a:session_17"
    assert (
        session_of_hit(Hit("summary:ns-a:session_17", "x", source="summary")) == "ns-a:session_17"
    )
    assert session_of_hit(Hit("chunk:conv-abc:3", "x")) == "conv-abc"
    assert session_of_hit(Hit("user_pet_name", "x")) == ""

    from dataclasses import dataclass as _dc

    @_dc
    class SHit(Hit):
        session_id: str = ""

    assert session_of_hit(SHit("user_pet_name", "x", session_id="ns:s4")) == "ns:s4"
    # chunks of one session are capped like facts of one session
    chunks = [
        Hit(f"chunk:ns:session_2:{i}", f"turn {i} words", rank_score=0.9 - i * 0.01)
        for i in range(6)
    ]
    other = [Hit("chunk:ns:session_7:0", "other session", rank_score=0.5)]
    out = assemble_context_block(chunks + other, top_k=4, per_session_cap=2)
    assert [h.memory_key for h in out] == [
        "chunk:ns:session_2:0",
        "chunk:ns:session_2:1",
        "chunk:ns:session_7:0",
    ]


def test_a_summary_served_by_its_head_is_charged_its_head() -> None:
    """Under `short_summaries` a summary is served at the excerpt length, so it leaves the
    rest of the budget to the chunks below it."""
    from types import SimpleNamespace

    from server.memory.app.search.assemble import _summary_chars

    summary = Hit("k0", ("PR summary words " * 80)[:1200], rank_score=0.9)
    summary._row_tags = ("kind:summary",)  # type: ignore[attr-defined]
    # a chunk with no sole-carrier signal, which the budget alone admits or drops
    chunk = Hit("c1", "the update path refuses the column " * 5, rank_score=0.8, source="chunk")
    pool = [summary, chunk]
    stored = assemble_context_block(pool, top_k=5, max_block_tokens=300)
    served = assemble_context_block(pool, top_k=5, max_block_tokens=300, summary_chars=200)
    assert [h.memory_key for h in stored] == ["k0"]
    assert [h.memory_key for h in served] == ["k0", "c1"]
    on = [("full", True), ("excerpt", True), ("unit", True), ("full", False)]
    asked = [_summary_chars(SimpleNamespace(bodies=b, short_summaries=s), 200) for b, s in on]
    assert asked == [200, 200, 0, 0]


def test_a_summary_served_by_its_head_is_judged_by_its_head() -> None:
    """A chunk that repeats only the tail a summary is not served with is not redundant
    with it; two summaries that share a head and differ after it both stay."""
    head = "PR summary head words that the reader is served first "
    tail = "the update path refuses the column under a lightweight rewrite "
    summary = Hit("k0", (head * 4)[:200] + tail * 16, rank_score=0.9)
    twin = Hit("k1", (head * 4)[:200] + "another body entirely " * 40, rank_score=0.85)
    summary._row_tags = twin._row_tags = ("kind:summary",)  # type: ignore[attr-defined]
    chunk = Hit("c1", tail * 3, rank_score=0.8, source="chunk")
    pool = [summary, twin, chunk]
    stored = assemble_context_block(pool, top_k=5, max_block_tokens=4000)
    served = assemble_context_block(pool, top_k=5, max_block_tokens=4000, summary_chars=200)
    assert [h.memory_key for h in stored] == ["k0", "k1"]
    assert [h.memory_key for h in served] == ["k0", "k1", "c1"]
