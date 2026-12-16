"""The state and problem of an item under stewardship, derived from its newest
assignment and review, its live head, the steward's standing and the clock
(`server.memory.domain.stewardship`). Each test fails when the rule it names moves."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from server.memory.domain import stewardship as rules
from server.memory.domain.stewardship import ABSENT, Head, Review

NOW = datetime(2026, 6, 1, 12, 0, 0)
LIVE = Head(content_sha256="a" * 64, version=7)
OTHER_SHA = "b" * 64


def _review(
    result: str = "confirmed", *, days_ago: float = 1, sha: str = LIVE.content_sha256
) -> Review:
    return Review(
        result=result,
        sha256=sha,
        target_version=7,
        actor="human:reviewer@example.com",
        at=NOW - timedelta(days=days_ago),
    )


def _row(**over: object) -> dict[str, object]:
    """A `live_revisions` row of a shared memory that is served and hashed."""
    return {
        "status": "active",
        "hash_withheld": "",
        "content_sha256": LIVE.content_sha256,
        "version": 7,
        **over,
    }


def test_never_reviewed_until_a_review_exists() -> None:
    """An assigned item with no review row is not `current`: nobody confirmed it."""
    assert rules.state_of(LIVE, None, 90, NOW) == "never_reviewed"
    assert rules.next_review_at(LIVE, None, 90) is None
    assert rules.state_of(LIVE, _review(), 90, NOW) == "current"


def test_a_review_of_another_hash_reads_out_of_date() -> None:
    """A confirm binds the hash the reviewer read; an edit after it outdates the review
    whatever its result and date were."""
    stale = _review(sha=OTHER_SHA)
    assert rules.state_of(LIVE, stale, 90, NOW) == "out_of_date"
    assert rules.next_review_at(LIVE, stale, 90) is None


def test_a_correction_request_is_a_state_until_the_content_changes() -> None:
    """A review that did not confirm is the item's state while the content it names is
    live, however old it is, and has no next date; an edit turns it out of date."""
    for result in ("correction_requested", "needs_evidence"):
        asked = _review(result, days_ago=400)
        assert rules.state_of(LIVE, asked, 30, NOW) == result
        assert rules.next_review_at(LIVE, asked, 30) is None
        assert rules.state_of(LIVE, _review(result, sha=OTHER_SHA), 30, NOW) == "out_of_date"


def test_due_inside_fourteen_days_and_overdue_after_the_date() -> None:
    """The due window is 14 days before the next review; the date itself is overdue."""
    assert rules.DUE_WINDOW_DAYS == 14 < rules.MIN_INTERVAL_DAYS
    for days_ago, state in [
        (0, "current"),
        (75.9, "current"),
        (76, "due"),
        (89.9, "due"),
        (90, "overdue"),
        (400, "overdue"),
    ]:
        assert rules.state_of(LIVE, _review(days_ago=days_ago), 90, NOW) == state, days_ago


def test_a_second_confirm_of_unchanged_content_moves_the_date() -> None:
    """The date comes from the newest review row, not from when the content was first
    attested: confirming the same hash again starts a new interval."""
    first, second = _review(days_ago=95), _review(days_ago=0)
    assert rules.state_of(LIVE, first, 90, NOW) == "overdue"
    assert rules.state_of(LIVE, second, 90, NOW) == "current"
    assert rules.next_review_at(LIVE, second, 90) == NOW + timedelta(days=90)


def test_a_shorter_interval_applies_at_once() -> None:
    """The next date is computed from the interval in force, never stored: shortening
    the interval makes a 40-day-old confirm overdue on the next read."""
    confirmed = _review(days_ago=40)
    assert rules.state_of(LIVE, confirmed, 90, NOW) == "current"
    assert rules.state_of(LIVE, confirmed, 30, NOW) == "overdue"
    assert rules.next_review_at(LIVE, confirmed, 30) == confirmed.at + timedelta(days=30)


def _problem(steward: str, *, revoked: bool = False, granted: bool = True) -> rules.Problem | None:
    return rules.steward_problem(
        steward, revoked=revoked, granted=granted, live_groups={"group:platform"}
    )


def test_no_steward_reads_unassigned_and_falls_to_the_fallback() -> None:
    """An item with nobody named is a problem, and the namespace's fallback steward is
    the account that should act; with no fallback, or one with a problem, nobody is."""
    assert _problem("") == "unassigned"
    assert rules.responsible("", "unassigned", "lead@example.com", None) == "lead@example.com"
    assert rules.responsible("", "unassigned", "", None) == ""
    assert rules.responsible("", "unassigned", "lead@example.com", "steward_revoked") == ""


def test_a_steward_without_a_writer_grant_is_a_problem() -> None:
    """A steward that lost the grant cannot review: the item counts for the fallback."""
    assert _problem("ana@example.com") is None
    assert _problem("ana@example.com", granted=False) == "steward_no_grant"
    assert (
        rules.responsible("ana@example.com", "steward_no_grant", "lead@example.com", None)
        == "lead@example.com"
    )
    assert rules.responsible("ana@example.com", None, "lead@example.com", None) == "ana@example.com"


def test_a_revoked_steward_is_a_problem() -> None:
    """A deactivation revokes the sign-in and leaves the grant, so revocation is read
    first: a revoked steward never reads as able to act."""
    assert _problem("ana@example.com", revoked=True, granted=True) == "steward_revoked"
    assert _problem("ana@example.com", revoked=True, granted=False) == "steward_revoked"


def test_a_group_steward_falls_to_the_fallback() -> None:
    """A live group has no problem and names a team; no member reviews through Loom,
    so the account that should act is the fallback steward."""
    assert _problem("group:platform") is None
    assert rules.responsible("group:platform", None, "lead@example.com", None) == "lead@example.com"
    assert rules.responsible("group:platform", None, "", None) == ""


def test_a_deleted_or_empty_group_is_a_problem() -> None:
    """A group that appears for no member is deleted or empty."""
    assert _problem("group:gone") == "group_inactive"
    assert (
        rules.steward_problem("group:platform", revoked=False, granted=False, live_groups=set())
        == "group_inactive"
    )


def test_a_missing_head_reads_missing() -> None:
    """No live row, a high-sensitivity row and a value over the bound take no review,
    whatever review exists; a row revised between the two reads is read again."""
    assert rules.head_of(None) is ABSENT
    assert rules.head_of(_row(hash_withheld="high")) == Head(unavailable="high")
    assert rules.head_of(_row(hash_withheld="size", content_sha256="")) == Head(unavailable="size")
    assert rules.head_of(_row(content_sha256="")) is None
    assert rules.head_of(_row()) == LIVE
    for head in (ABSENT, Head(unavailable="high"), Head(unavailable="size")):
        assert rules.state_of(head, _review(), 90, NOW) == "missing"
        assert rules.next_review_at(head, _review(), 90) is None


@pytest.mark.parametrize("status", ["superseded", "rejected", "proposed", "duplicate"])
def test_a_moved_memory_reads_missing(status: str) -> None:
    """A row the namespace does not serve (a move leaves its old key superseded) is no
    reviewable head, though the row is live in the table."""
    assert rules.head_of(_row(status=status)) is ABSENT
    assert rules.head_of(_row(status="conflicted")) == LIVE


def test_the_list_puts_problems_first_then_states_then_the_earliest_date() -> None:
    """Items with a problem lead, then states as the vocabulary orders them with
    `current` last, then the earliest next review."""
    soon, later = NOW + timedelta(days=1), NOW + timedelta(days=20)
    rows = [
        ("current", None, later, "d"),
        ("current", None, soon, "c"),
        ("overdue", None, None, "b"),
        ("current", "steward_no_grant", later, "a"),
        ("missing", None, None, "e"),
    ]
    ordered = sorted(rows, key=lambda r: rules.listing_order(r[0], r[1], r[2], r[3], "-", "memory"))
    assert [r[3] for r in ordered] == ["a", "e", "b", "c", "d"]
    assert rules.STATES[-1] == "current" and rules.STATES[0] == "missing"
    # A memory and a document of one key differ in kind alone, which orders them.
    same = ("due", None, soon, "handbook/refunds.md", "-")
    assert rules.listing_order(*same, "document") < rules.listing_order(*same, "memory")


DOCUMENT = Head(content_sha256=LIVE.content_sha256, version=7, revision=3)


def _read_at(revision: int, result: str = "confirmed", sha: str = LIVE.content_sha256) -> Review:
    """A document review that read `revision` (-1: none stored)."""
    return Review(
        result=result,
        sha256=sha,
        target_version=7,
        actor="human:reviewer@example.com",
        at=NOW - timedelta(days=1),
        target_revision=revision,
    )


def test_an_equal_hash_at_a_later_revision_is_rewritten_since() -> None:
    """The document's text was stored again and collapses to the reviewed hash: the
    review stands and the item says so. It fails when the flag ignores the revision."""
    review = _read_at(2)
    assert rules.rewritten_since("document", DOCUMENT, review)
    assert rules.state_of(DOCUMENT, review, 90, NOW) == "current"
    assert rules.next_review_at(DOCUMENT, review, 90) == review.at + timedelta(days=90)
    assert not rules.rewritten_since("document", DOCUMENT, _read_at(3))


def test_an_equal_hash_at_the_same_revision_and_a_later_row_version_is_not_flagged() -> None:
    """A tag edit, a permission-list refresh and a restore write a new row version and
    carry the revision: none of them stored the text again."""
    later_row = Head(content_sha256=LIVE.content_sha256, version=900, revision=3)
    assert not rules.rewritten_since("document", later_row, _read_at(3))


def test_a_review_without_a_stored_revision_is_never_flagged() -> None:
    """A review that stored no revision (-1) names nothing to compare, and no review at
    all, or a head that takes none, carries no flag."""
    assert not rules.rewritten_since("document", DOCUMENT, _read_at(-1))
    assert not rules.rewritten_since("document", DOCUMENT, None)
    assert not rules.rewritten_since("document", ABSENT, _read_at(2))
    assert not rules.rewritten_since("document", Head(unavailable="unhashed"), _read_at(2))


def test_a_memory_is_never_rewritten_since() -> None:
    """A memory's hash is exact and a confirming review itself writes the memory: the
    flag is a document's alone, whatever the two numbers say."""
    assert not rules.rewritten_since("memory", DOCUMENT, _read_at(2))
    assert not rules.rewritten_since("namespace", DOCUMENT, _read_at(2))


def test_a_changed_hash_is_out_of_date_and_not_rewritten() -> None:
    """Other words than the reviewed ones outdate the review; the flag is for the same
    words only."""
    stale = _read_at(2, sha=OTHER_SHA)
    assert rules.state_of(DOCUMENT, stale, 90, NOW) == "out_of_date"
    assert not rules.rewritten_since("document", DOCUMENT, stale)


def test_a_correction_request_of_the_live_hash_can_carry_the_flag() -> None:
    """The newest review of the live hash is the one compared, whatever it said."""
    for result in ("correction_requested", "needs_evidence"):
        asked = _read_at(2, result)
        assert rules.state_of(DOCUMENT, asked, 90, NOW) == result
        assert rules.rewritten_since("document", DOCUMENT, asked)


def test_a_document_head_carries_its_revision() -> None:
    """`document_head_of` reads the revision from the fourth leading field of the head."""
    assert rules.document_head_of((7, "a" * 64, "-", 3)) == Head(
        content_sha256="a" * 64, version=7, revision=3
    )
    assert rules.document_head_of((7, "a" * 64, "-", 3, False)).revision == 3
