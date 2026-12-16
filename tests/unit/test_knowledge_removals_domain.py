"""The one predicate every reader of removal records applies: a privacy removal is a
privacy record in state `removed` or `purged` naming the document, never `deferred`."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from server.knowledge.domain import removals
from server.knowledge.domain.removals import Removal, privacy_removal, restorable_removal


def _record(kind: str, state: str, doc_id: str, cause: str = "retention") -> Removal:
    return Removal(
        removal_id=f"{kind}-{state}-{doc_id}",
        kind=kind,
        cause=cause,
        state=state,
        source_name="",
        item_type="other_document",
        item_time=None,
        hold_ids=(),
        pass_id="p",
        doc_id=doc_id,
        changed_at=datetime(2026, 12, 3, tzinfo=UTC),
    )


# newest first, as the store answers them
RECORDS = [
    _record("restorable", "removed", "A", "source_retired"),
    _record("privacy", "purged", "A"),
    _record("privacy", "removed", "B"),
]


def test_a_privacy_removal_names_its_document() -> None:
    assert privacy_removal(RECORDS, "A") == RECORDS[1]
    assert privacy_removal(RECORDS, "B") == RECORDS[2]
    assert privacy_removal(RECORDS, "C") is None


def test_with_no_row_left_any_privacy_removal_of_the_address_answers() -> None:
    assert privacy_removal(RECORDS, None) == RECORDS[1]


def test_a_deferred_record_is_never_a_removal() -> None:
    held = [_record("privacy", "deferred", "A"), _record("privacy", "candidate", "A")]
    assert privacy_removal(held, "A") is None
    assert privacy_removal(held, None) is None


def test_a_restorable_removal_is_never_a_privacy_one() -> None:
    assert restorable_removal(RECORDS, "A") == RECORDS[0]
    assert restorable_removal(RECORDS, "B") is None
    assert privacy_removal(RECORDS[:1], "A") is None


def test_the_ids_are_stable_per_change_or_pass_and_address() -> None:
    assert removals.removal_id_for("pc_1", "a.md") == removals.removal_id_for("pc_1", "a.md")
    assert removals.removal_id_for("pc_1", "a.md") != removals.removal_id_for("pc_2", "a.md")
    assert removals.removal_id_for("pc_1", "a.md") != removals.removal_id_for("pc_1", "b.md")
    assert removals.deferral_id("source_retired") == "hold:source_retired"


def test_the_zero_doc_id_reads_empty() -> None:
    assert removals.record_doc_id(removals.NIL_DOC_ID) == ""
    assert removals.record_doc_id("d1") == "d1"


@pytest.mark.parametrize(
    ("before", "after", "allowed"),
    [
        ("candidate", "removed", True),
        ("candidate", "cancelled", True),
        ("removed", "purged", True),
        ("removed", "deferred", True),
        ("deferred", "deferred", True),
        ("purged", "removed", False),
        ("cancelled", "removed", False),
        ("removed", "candidate", False),
    ],
)
def test_the_transitions(before: str, after: str, allowed: bool) -> None:
    assert (after in removals.TRANSITIONS[before]) is allowed


def test_no_holds_covers_nothing() -> None:
    assert removals.NoHolds().covers(["a"], "a.md") == ()
