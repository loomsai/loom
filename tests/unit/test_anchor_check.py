"""The anchor worker's gate, its pass detail and a repository's check state.

A defect these fail on: a pass that follows a head before the repository documents of
the same fetch are written (a fixed section marked), a gate held past 600 seconds, a
pass detail rewritten when only its time changed, read wrong from another build's JSON,
a corrupt one that fails the read of every other repository's, a failed or skipped
pass that keeps the other outcome's reason, and a check state that says `checked` for a
repository no pass has caught up or whose last passes failed."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from server.code.domain.index.state import StateEntry
from server.knowledge.domain import anchor_check
from server.knowledge.domain.anchor_check import FETCH_TRAIL_S, PassDetail, gate

NOW = datetime(2026, 11, 2, 9, 30)


def _gate(**kw: object) -> anchor_check.Gate:
    args: dict[str, object] = {
        "head": "h2",
        "checked": "h1",
        "documents_on": True,
        "documents_head": "h1",
        "documents_reach_head": False,
        "blocked_since": None,
        "now": NOW,
    }
    return gate(**(args | kw))  # type: ignore[arg-type]


def test_a_trunk_at_its_checked_head_does_not_advance() -> None:
    assert not _gate(head="h1").advance
    assert not _gate(head="").advance


def test_the_gate_waits_for_the_documents_of_the_same_fetch() -> None:
    held = _gate()
    assert (held.advance, held.waiting, held.blocked_since) == (False, "documents", NOW)
    assert held.word == "documents"
    # the documents leg wrote the head, or a commit after it
    assert _gate(documents_head="h2").advance
    assert _gate(documents_reach_head=True).advance
    # with documents off nothing holds it
    assert _gate(documents_on=False).advance


def test_a_gate_held_for_600_seconds_opens_forced() -> None:
    since = NOW - timedelta(seconds=FETCH_TRAIL_S - 1)
    assert _gate(blocked_since=since).blocked_since == since  # still held from then
    forced = _gate(blocked_since=NOW - timedelta(seconds=FETCH_TRAIL_S))
    assert (forced.advance, forced.forced, forced.word) == (True, True, "forced")


def test_the_pass_detail_is_written_only_when_more_than_its_time_changed() -> None:
    d = PassDetail(at="2026-11-02T09:00:00.000+00:00", outcome="ok", rechecked=3)
    assert not d.differs_beyond_at(PassDetail(outcome="ok", rechecked=3, at="later"))
    assert d.differs_beyond_at(PassDetail(outcome="ok", rechecked=4, at=d.at))
    back = PassDetail.from_json(d.to_json())
    assert back == d


@pytest.mark.parametrize("raw", ["", '{"rechecked": "three", "unknown": 1}'])
def test_a_key_another_build_wrote_is_left_out(raw: str) -> None:
    assert PassDetail.from_json(raw) == PassDetail.EMPTY


@pytest.mark.parametrize("raw", ["not json", "[1, 2]"])
def test_a_corrupt_detail_raises(raw: str) -> None:
    """Only `to_json` writes the detail: one that is not its JSON object raises."""
    with pytest.raises(ValueError):
        PassDetail.from_json(raw)


def test_a_detail_that_does_not_decode_is_left_out() -> None:
    """One corrupt row reads as a repository with no detail; the others still read."""
    good = PassDetail(outcome="ok", anchored=True)
    entries = {
        ("o", "a"): StateEntry(detail=good.to_json()),
        ("o", "b"): StateEntry(detail="not json"),
        ("o", "c"): StateEntry(value="ok"),
    }
    assert anchor_check.pass_details(entries) == {("o", "a"): good, ("o", "c"): PassDetail.EMPTY}


def test_a_failed_pass_counts_and_bounds_its_error() -> None:
    once = PassDetail(outcome="skipped", skipped_reason="no mirror").failed("x" * 900, at=NOW)
    twice = once.failed("again", at=NOW)
    assert (once.outcome, len(once.error), once.failures) == ("failed", 500, 1)
    assert once.skipped_reason == ""
    assert (twice.failures, twice.error) == (2, "again")


def _state(**kw: object) -> anchor_check.CheckState:
    args: dict[str, object] = {
        "repo_id": "r1",
        "cns": "acme-billing",
        "worker_on": True,
        "indexed_head": "h2",
        "checked": "h2",
        "detail": PassDetail(outcome="ok"),
        "reconciled_once": True,
        "anchored": True,
        "documents_on": True,
        "now": NOW,
    }
    return anchor_check.check_state(**(args | kw))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("kw", "state", "reason"),
    [
        ({}, "checked", ""),
        ({"worker_on": False}, "not_checked", "worker_off"),
        ({"cns": ""}, "not_checked", "unknown"),
        ({"indexed_head": ""}, "not_checked", "not_indexed"),
        ({"anchored": False, "checked": ""}, "checked", ""),
        ({"detail": PassDetail(outcome="skipped")}, "not_checked", "no_mirror"),
        ({"detail": PassDetail(outcome="failed", failures=2)}, "failing", ""),
        ({"detail": PassDetail(outcome="failed", failures=1)}, "checked", ""),
        ({"reconciled_once": False}, "backfilling", ""),
        ({"checked": ""}, "backfilling", ""),
    ],
    ids=[
        "caught up",
        "worker off",
        "no repository",
        "not indexed",
        "nothing anchored",
        "no mirror here",
        "two failed passes",
        "one failed pass",
        "first cycle not done",
        "never checked",
    ],
)
def test_the_first_rule_that_applies_gives_the_check_state(
    kw: dict[str, object], state: str, reason: str
) -> None:
    got = _state(**kw)
    assert (got.state, got.reason) == (state, reason)


def test_a_repository_trailing_its_index_for_half_an_hour_reads_behind() -> None:
    def since(seconds: int) -> PassDetail:
        at = NOW - timedelta(seconds=seconds)
        return PassDetail(outcome="ok", behind_since=at.isoformat() + "+00:00")

    soon = _state(checked="h1", detail=since(anchor_check.BEHIND_AFTER_S - 60))
    late = _state(checked="h1", detail=since(anchor_check.BEHIND_AFTER_S + 60))
    assert soon.state == "checked"
    assert (late.state, late.lag_s) == ("behind", anchor_check.BEHIND_AFTER_S + 60)


def test_a_repository_with_nothing_anchored_reads_checked_at_its_head() -> None:
    got = _state(anchored=False, checked="", documents_on=False)
    assert (got.state, got.checked_commit, got.documents_off) == ("checked", "h2", True)
