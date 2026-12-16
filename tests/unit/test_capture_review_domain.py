"""Which of a writer's waiting captures a capture batch rejects (`to_reject`), which ones
the expiry rule drops within 3 days (`expiring_before`), and the grouping that names a key
once per decision call (`one_key_each`)."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta, timezone

import pytest

from server.memory.domain.capture_review import (
    BACKLOG,
    CEILING_FACTOR,
    DAY_SECONDS,
    EXPIRED,
    Queued,
    epoch_seconds,
    expiring_before,
    one_key_each,
    to_reject,
)

NOW = 2_000_000_000
TTL = 14
DAY = DAY_SECONDS


def _queue(*days_ago: float) -> list[Queued]:
    """One capture per age, oldest first, keyed by its position."""
    ages = sorted(days_ago, reverse=True)
    return [Queued(f"k{n}", f"sha{n}", int(NOW - age * DAY)) for n, age in enumerate(ages)]


def _reasons(picks: list[tuple[Queued, str]]) -> list[tuple[str, str]]:
    return [(q.key, why) for q, why in picks]


def _reject(queue: list[Queued], **kw: int) -> list[tuple[Queued, str]]:
    args = {"total": len(queue), "now": NOW, "ttl_days": TTL, "cap": 30, "n_new": 0}
    return to_reject(queue, **{**args, **kw})


def test_a_capture_never_offered_survives() -> None:
    """Fails when a capture its writer was never offered expires, however old."""
    assert _reject(_queue(20, 30), offered_before=0) == []


def test_an_offered_capture_expires_past_the_ttl() -> None:
    """Fails when an offered capture older than the TTL waits on, or when a younger one, or
    one written after the offer, is dropped with it."""
    queue = _queue(20, 15, 10, 1)
    offer = NOW - 5 * DAY  # offered before the 1-day-old capture was written
    assert _reasons(_reject(queue, offered_before=offer)) == [("k0", EXPIRED), ("k1", EXPIRED)]


def test_the_oldest_offered_past_the_cap_are_backlog() -> None:
    """Fails when a writer keeps more offered captures waiting than the cap, or when the
    cap drops a capture that was never offered."""
    queue = _queue(5, 4, 3, 2, 1)
    offer = NOW - int(1.5 * DAY)  # the 1-day-old capture was never offered
    picks = _reject(queue, offered_before=offer, cap=2)
    assert _reasons(picks) == [("k0", BACKLOG), ("k1", BACKLOG)]


def test_expired_ones_count_before_the_cap() -> None:
    """Fails when the cap counts captures the TTL already drops, rejecting one too many."""
    queue = _queue(20, 5, 4, 3)
    picks = _reject(queue, offered_before=NOW, cap=2)
    assert _reasons(picks) == [("k0", EXPIRED), ("k1", BACKLOG)]


def test_past_the_ceiling_the_oldest_of_all_go() -> None:
    """Fails when a writer who is never offered a review keeps more waiting captures than
    the ceiling once the batch's facts land, or when the batch's facts are not counted."""
    cap = 2
    queue = _queue(*range(10, 10 - CEILING_FACTOR * cap, -1))  # six, at the ceiling
    assert _reject(queue, offered_before=0, cap=cap) == []
    picks = _reject(queue, offered_before=0, cap=cap, n_new=2)
    assert _reasons(picks) == [("k0", BACKLOG), ("k1", BACKLOG)]


def test_the_ceiling_counts_every_waiting_capture_past_the_queue_read() -> None:
    """Fails when the ceiling counts only the part of the queue that was read: `total`
    counts every waiting capture."""
    cap = 2
    queue = _queue(9, 8, 7)
    picks = _reject(queue, total=10, offered_before=0, cap=cap)
    assert _reasons(picks) == [("k0", BACKLOG), ("k1", BACKLOG), ("k2", BACKLOG)]


def test_an_offer_in_the_future_counts_as_now() -> None:
    """Fails when an offer time ahead of the server's clock makes a capture written after
    now count as offered."""
    queue = [Queued("k0", "a", NOW + 5), Queued("k1", "b", NOW + 6)]
    assert _reject(queue, offered_before=NOW + 100, cap=1) == []


def test_the_answer_is_always_a_prefix_of_the_queue() -> None:
    """Fails when a pick skips an older capture: each step takes the oldest of what is
    left, so the rejected ones are always the oldest-written."""
    rng = random.Random(7)
    for _ in range(500):
        queue = _queue(*(rng.uniform(0, 40) for _ in range(rng.randint(0, 12))))
        cap = rng.randint(1, 4)
        picks = _reject(
            queue,
            total=len(queue) + rng.randint(0, 3),
            offered_before=NOW - int(rng.uniform(-2, 30) * DAY),
            cap=cap,
            n_new=rng.randint(0, 5),
        )
        assert [q for q, _ in picks] == queue[: len(picks)]


def test_one_key_each() -> None:
    """Fails when one decision call names a key twice, or when the groups lose or reorder
    a row."""
    rows = [Queued(k, k + "-sha", n) for n, k in enumerate(["a", "b", "a", "c", "a", "a"])]
    groups = one_key_each(rows)
    assert [[q.key for q in g] for g in groups] == [["a", "b"], ["a", "c"], ["a"], ["a"]]
    assert one_key_each([]) == []


@pytest.mark.parametrize("offered_days_ago", [0, 2, 20])
def test_a_capture_is_expiring_exactly_when_the_rule_drops_it_within_three_days(
    offered_days_ago: int,
) -> None:
    """Fails when `expiring` and the expiry rule disagree: a capture marked expiring now
    must be dropped by a batch three days later under the same offer, and one not marked
    must not, at the TTL edge and on either side of it."""
    offer = NOW - offered_days_ago * DAY
    cut = expiring_before(offer, now=NOW, ttl_days=TTL)
    later = NOW + 3 * DAY
    edge = later - TTL * DAY
    for at in (edge - 1, edge, edge + 1, offer - 1, offer, offer + 1):
        queue = [Queued("k", "sha", at)]
        dropped = _reject(queue, now=later, offered_before=offer) == [(queue[0], EXPIRED)]
        assert (at < cut) is dropped, (at, cut)


def test_nothing_is_expiring_without_an_offer() -> None:
    assert expiring_before(0, now=NOW, ttl_days=TTL) == 0


def test_an_offer_in_the_future_marks_nothing_written_after_now() -> None:
    assert expiring_before(NOW + DAY, now=NOW, ttl_days=1) == NOW


def test_epoch_seconds_reads_a_naive_time_as_utc() -> None:
    """Fails when a naive time, ClickHouse's UTC, is read in the host's zone."""
    at = datetime(2026, 1, 2, 3, 4, 5)
    assert epoch_seconds(at) == epoch_seconds(at.replace(tzinfo=UTC))
    east = timezone(timedelta(hours=2))
    assert epoch_seconds(datetime(2026, 1, 2, 5, 4, 5, tzinfo=east)) == epoch_seconds(at)
    assert epoch_seconds(None) == 0
