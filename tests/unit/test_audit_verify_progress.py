"""The audit verifier's progress rules: spans, the merge of queued windows, the
re-scan rule and the requeue merge (server/insights/domain/audit_verify.py)."""

from __future__ import annotations

import pytest

from server.insights.domain import audit_verify as v

L = 3600
S = 1_800_000_000 - 1_800_000_000 % L  # a window start


def test_a_progress_row_round_trips_and_garbage_does_not_decode() -> None:
    import json

    p = v.Progress(
        through=S,
        pending=[S - 2 * L],
        span=(S - 2 * L, S - L),
        at=["o", "n", "e", 1, "r", "h"],
        span_counts={S - 2 * L: 3},
        counts={S - 3 * L: 9},
        checkpoints_at=12.5,
        requeued_through=11.0,
        requeue_seen=["h1"],
    )
    assert v.decode(json.dumps(v.encode(p))) == p
    for bad in ("[]", '{"pending": []}', '{"through": 1, "span": [1]}'):
        with pytest.raises(ValueError):
            v.decode(bad)


def test_pending_windows_and_w_are_walked_as_one_contiguous_span() -> None:
    p = v.Progress(through=S + 10 * L, pending=[S, S + L, S + 2 * L])
    assert v.start_span(p, S + 20 * L, L, 24)
    assert p.span == (S, S + 3 * L) and p.at is None
    p.span_counts = {S: 1, S + 2 * L: 2}
    assert v.finish_span(p, L, 24) == 3
    assert p.pending == [] and p.counts == {S: 1, S + L: 0, S + 2 * L: 2}
    assert p.through == S + 10 * L  # the span did not reach W


def test_a_gap_in_pending_ends_the_span_and_a_span_from_w_moves_w() -> None:
    p = v.Progress(through=S + 10 * L, pending=[S, S + 2 * L])
    v.start_span(p, S + 20 * L, L, 24)
    assert p.span == (S, S + L)
    p = v.Progress(through=S + 2 * L, pending=[S + L])
    v.start_span(p, S + 5 * L, L, 24)
    assert p.span == (S + L, S + 5 * L)  # pending, then W onwards
    v.finish_span(p, L, 24)
    assert p.through == S + 5 * L and p.pending == []


def test_span_windows_caps_a_span() -> None:
    p = v.Progress(through=S)
    v.start_span(p, S + 100 * L, L, 24)
    assert p.span == (S, S + 24 * L)


def test_a_recorded_span_keeps_its_end_after_c_moved_on() -> None:
    p = v.Progress(through=S, span=(S, S + 2 * L), at=["o", "n", "e", 1, "r", "h"])
    assert v.start_span(p, S + 50 * L, L, 24)
    assert p.span == (S, S + 2 * L) and p.at is not None


def test_a_span_ends_at_c_and_a_pending_window_that_is_not_closed_waits() -> None:
    # The recorded span is clipped to the windows closed now, keeping its position.
    p = v.Progress(
        through=S, span=(S, S + 4 * L), at=["o", "n", "e", 1, "r", "h"], span_counts={S + 3 * L: 1}
    )
    assert v.start_span(p, S + 2 * L, L, 24)
    assert p.span == (S, S + 2 * L) and p.at is not None and p.span_counts == {}
    # A queued window at or after floor(C) is not walked until C passes it.
    p = v.Progress(through=S + 10 * L, pending=[S + 5 * L])
    assert not v.start_span(p, S + 5 * L, L, 24)
    assert p.span is None


def test_a_span_that_is_no_longer_the_oldest_work_is_dropped() -> None:
    p = v.Progress(
        through=S + 5 * L,
        pending=[S],
        span=(S + 5 * L, S + 7 * L),
        at=["o", "n", "e", 1, "r", "h"],
        span_counts={S + 5 * L: 4},
    )
    v.start_span(p, S + 20 * L, L, 24)
    assert p.span == (S, S + L) and p.at is None and p.span_counts == {}


def test_the_merge_rule() -> None:
    p = v.Progress(through=S + 10 * L, pending=[S + 2 * L])
    v.merge(p, [S + 4 * L, S + 2 * L, S + 2 * L + 5, S + 20 * L], L)
    assert p.pending == [S + 2 * L, S + 4 * L]  # in order, once; W onwards is walked anyway
    # Inside the span in progress (pending or at or after W): the span restarts.
    for start in (S + 2 * L, S + 11 * L):
        p = v.Progress(
            through=S + 10 * L,
            pending=[S + 2 * L],
            span=(S + 2 * L, S + 12 * L),
            at=["o", "n", "e", 1, "r", "h"],
            span_counts={S + 2 * L: 3},
        )
        v.merge(p, [start], L)
        assert p.at is None and p.span_counts == {} and p.span == (S + 2 * L, S + 12 * L)
    # Before the span: queued, and the span is dropped when the next walk starts.
    p = v.Progress(through=S + 10 * L, span=(S + 10 * L, S + 12 * L), at=["o"] * 6)
    v.merge(p, [S], L)
    assert p.pending == [S]
    v.start_span(p, S + 20 * L, L, 24)
    assert p.span == (S, S + L)


def test_the_rescan_rule() -> None:
    p = v.Progress(through=S + 10 * L, counts={S + 3 * L: 5})
    # Before W with no entry: stored, not queued.
    assert v.recounted(p, {S + 2 * L: 7}) == [] and p.counts[S + 2 * L] == 7
    # A later recount above the entry queues it once.
    assert v.recounted(p, {S + 2 * L: 8, S + 3 * L: 5}) == [S + 2 * L]
    v.merge(p, [S + 2 * L], L)
    v.merge(p, v.recounted(p, {S + 2 * L: 8}), L)
    assert p.pending == [S + 2 * L]
    # At or after W outside the span: not queued, no entry.
    assert v.recounted(p, {S + 12 * L: 4}) == [] and S + 12 * L not in p.counts
    # Inside the span in progress, above its entry: the span restarts.
    p = v.Progress(
        through=S + 10 * L,
        pending=[S + 3 * L],
        span=(S + 3 * L, S + 4 * L),
        at=["o"] * 6,
        counts={S + 3 * L: 5},
    )
    v.merge(p, v.recounted(p, {S + 3 * L: 6}), L)
    assert p.at is None


def test_a_requeue_row_is_merged_once() -> None:
    p = v.Progress(through=S + 10 * L)
    rows = [(100.0, "a", [S]), (95.0, "b", [S + L])]
    assert sorted(v.requeue_starts(p, rows, 600)) == [S, S + L]
    assert p.requeued_through == 100.0 and p.requeue_seen == ["a", "b"]
    # Read again from requeued_through less the grace: seen rows are skipped, a row
    # still in flight then, with an older ts, is merged.
    rows += [(90.0, "c", [S + 2 * L])]
    assert v.requeue_starts(p, rows, 600) == [S + 2 * L]
    assert v.requeue_starts(p, rows, 600) == []


def test_the_oldest_open_window() -> None:
    assert v.oldest_open(v.Progress(through=S)) == S
    assert v.oldest_open(v.Progress(through=S, pending=[S - 5 * L])) == S - 5 * L
    assert v.oldest_open(v.Progress(through=S, span=(S - L, S + L))) == S - L
