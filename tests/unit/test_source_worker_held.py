"""The record of the puts a required regression suite holds for a source assigned to a
worker subject (`domain.source_worker_held`): what a held put, an admitted put, a
commit's observations, a completed full listing and revoked access leave in the source's
sync state."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from server.knowledge.domain import source_worker_held as holds
from server.knowledge.domain.assigned_source import MAX_ITEM_ID_BYTES, assigned_uri
from server.knowledge.domain.document_gate import HeldDocument
from server.knowledge.domain.sources import CHECKS_HELD_RECORDED, checks_held_in

SOURCE_ID = "11111111-2222-4333-8444-000000000005"
SHA = "c4" * 32


def _held(document_id: str = "page-1", **changes: Any) -> HeldDocument:
    fields: dict[str, Any] = {
        "source_uri": assigned_uri(SOURCE_ID, document_id),
        "suite": "handbook",
        "revision": 3,
        "state": "missing",
        "passed": 0,
        "failed": 0,
        "unavailable": 0,
        "content_sha256": SHA,
        **changes,
    }
    return HeldDocument(**fields)


def _key(document_id: str) -> str:
    return hashlib.sha256(document_id.encode()).hexdigest()


def _after(detail: dict[str, Any], *document_ids: str, full: bool = False) -> dict[str, Any]:
    """`detail` after a held put of each of `document_ids`, in order."""
    for document_id in document_ids:
        detail = holds.hold(detail, _held(document_id), full=full) or detail
    return detail


def _at_the_bound() -> dict[str, Any]:
    return _after({}, *(f"page-{n}" for n in range(CHECKS_HELD_RECORDED)))


def test_a_hold_is_recorded_under_the_address_end_without_an_upstream_revision() -> None:
    """Fails while the key is the document's id, which may be 2,048 bytes, or an upstream
    revision is stored."""
    long_id = "p" * MAX_ITEM_ID_BYTES
    before = {"checkpoint": "cursor-4", "turn_seq": 2}
    after = holds.hold(before, _held(long_id, state="failed", passed=4, failed=1), full=False)
    assert after == {
        "checkpoint": "cursor-4",
        "turn_seq": 2,
        "checks_held": {
            _key(long_id): {
                "revision": "",
                "source_uri": assigned_uri(SOURCE_ID, long_id),
                "content_sha256": SHA,
                "suite": "handbook",
                "suite_revision": 3,
                "state": "failed",
                "passed": 4,
                "failed": 1,
                "unavailable": 0,
                "drifted": 0,
                "listed": False,
            }
        },
    }
    assert before == {"checkpoint": "cursor-4", "turn_seq": 2}  # the detail read is not changed
    assert long_id not in str(after)


def test_the_same_hold_again_changes_nothing() -> None:
    """Fails when `hold` answers a detail for an equal entry, which would cost the put a
    lease and an insert."""
    once = _after({}, "page-1", full=True)
    assert holds.hold(once, _held(), full=True) is None
    assert holds.hold(once, _held(), full=False) is None  # the mark stays: nothing differs
    # Another hash of the same document replaces the entry.
    other = holds.hold(once, _held(content_sha256="d5" * 32), full=False)
    assert other is not None
    assert other["checks_held"][_key("page-1")]["content_sha256"] == "d5" * 32
    assert len(other["checks_held"]) == 1


def test_a_full_listings_sweep_keeps_only_what_its_puts_held() -> None:
    """A full listing spans turns. Fails when the sweep keeps every entry, or drops the
    one a put of the listing's first turn held."""
    recorded = _after({}, "page-1", "page-2", "page-3")
    first_turn = _after(recorded, "page-1", full=True)
    second_turn = _after(first_turn, "page-2", full=True)
    swept = holds.swept(second_turn)
    assert sorted(swept["checks_held"]) == sorted([_key("page-1"), _key("page-2")])
    assert [entry["listed"] for entry in swept["checks_held"].values()] == [False, False]
    # The next completed listing that holds neither drops both, and leaves no empty key.
    assert holds.swept({**swept, "checkpoint": "c"}) == {"checkpoint": "c"}


def test_a_hold_never_clears_a_mark() -> None:
    """Fails when a hold of a turn that is not full writes `listed: false` over the mark
    a full turn's put set, so the listing's sweep would drop a held document."""
    marked = _after({}, "page-1", full=True)
    again = holds.hold(marked, _held(state="failed", failed=2), full=False)
    assert again is not None
    assert again["checks_held"][_key("page-1")] == {
        **marked["checks_held"][_key("page-1")],
        "state": "failed",
        "failed": 2,
        "listed": True,
    }


def test_past_500_a_hold_of_a_full_turn_is_counted_and_not_recorded() -> None:
    """Fails when entry 501 is stored, or is not counted for the listing's sweep."""
    full = _at_the_bound()
    assert len(full["checks_held"]) == CHECKS_HELD_RECORDED == 500
    over = _after(full, "page-over-1", "page-over-2", full=True)
    assert over["checks_held"] == full["checks_held"]
    assert over["checks_held_over_pending"] == 2 and "checks_held_over" not in over
    # A document the record already holds is replaced at the bound, not counted.
    held_again = holds.hold(over, _held("page-7", state="failed", failed=1), full=True)
    assert held_again is not None and held_again["checks_held_over_pending"] == 2
    assert held_again["checks_held"][_key("page-7")]["state"] == "failed"


def test_past_500_a_hold_of_another_turn_changes_nothing() -> None:
    """Fails when `hold` answers a detail: a turn that lists only changes would write the
    state for a document the record has no room for."""
    assert holds.hold(_at_the_bound(), _held("page-over"), full=False) is None


def test_the_sweep_serves_the_count_the_listing_made() -> None:
    """Fails when `checks_held_over` keeps the count of the listing before, or the
    pending key stays."""
    detail = {**_after(_after({}, "page-1", full=True), "page-2"), "checks_held_over": 9}
    counted = holds.swept({**detail, "checks_held_over_pending": 3})
    assert counted["checks_held_over"] == 3 and "checks_held_over_pending" not in counted
    assert checks_held_in(counted)[1] == 4  # one recorded entry and three past the bound
    none = holds.swept(detail)
    assert "checks_held_over" not in none and "checks_held_over_pending" not in none
    assert list(none["checks_held"]) == [_key("page-1")]


def test_an_admitted_document_leaves_the_record() -> None:
    """Fails when the entry stays after the document was written, or an empty
    `checks_held` key is left."""
    one, two = assigned_uri(SOURCE_ID, "page-1"), assigned_uri(SOURCE_ID, "page-2")
    both = {"turn_seq": 4, **_after({}, "page-1", "page-2")}
    without = holds.admit(both, one)
    assert without is not None and list(without["checks_held"]) == [_key("page-2")]
    assert holds.admit(without, one) is None  # nothing recorded: no write
    assert holds.admit(without, two) == {"turn_seq": 4}
    assert holds.admit({}, one) is None


def test_an_observed_document_leaves_the_record() -> None:
    """Fails when the entry of a document a commit reports gone, denied or absent stays,
    or an empty `checks_held` key is left."""
    one, two = assigned_uri(SOURCE_ID, "page-1"), assigned_uri(SOURCE_ID, "page-2")
    both = {"turn_seq": 4, **_after({}, "page-1", "page-2"), "checks_held_over": 2}
    assert holds.observed(both, []) == both
    without = holds.observed(both, [one, assigned_uri(SOURCE_ID, "page-9")])
    assert list(without["checks_held"]) == [_key("page-2")] and without["checks_held_over"] == 2
    assert holds.observed(without, [two]) == {"turn_seq": 4, "checks_held_over": 2}
    assert holds.cleared(both) == {"turn_seq": 4}
    assert holds.cleared({"turn_seq": 4}) == {"turn_seq": 4}


@pytest.mark.parametrize("stored", [[], "held", 7, None, {"k": "not an entry"}, {"k": ["x"]}])
def test_a_record_that_is_not_an_object_reads_as_empty(stored: Any) -> None:
    """Fails with a TypeError on a stored `checks_held` that is a list or a string, or
    on an entry that is no object."""
    detail = {"checks_held": stored, "checks_held_over": "many", "checkpoint": "c"}
    uri = assigned_uri(SOURCE_ID, "page-1")
    held = holds.hold(detail, _held(), full=True)
    assert held is not None and list(held["checks_held"]) == [_key("page-1")]
    assert "checks_held_over" not in held and held["checkpoint"] == "c"
    assert holds.admit(detail, uri) is None
    for emptied in (holds.observed(detail, [uri]), holds.swept(detail), holds.cleared(detail)):
        assert emptied == {"checkpoint": "c"}
