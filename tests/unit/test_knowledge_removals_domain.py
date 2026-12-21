"""The one predicate every reader of removal records applies: a privacy removal is a
privacy record in state `removed` or `purged` naming the document, never `deferred`."""

from __future__ import annotations

import hashlib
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


def test_a_revoked_credential_is_a_privacy_cause() -> None:
    assert "credential_revoked" in removals.PRIVACY_CAUSES
    assert "credential_revoked" not in removals.RESTORABLE_CAUSES


RECEIPT_KEYS = {
    "source",
    "source_id",
    "kind",
    "cause",
    "mechanism",
    "removed",
    "deferred",
    "done_at",
}


def _receipt(**extra: object) -> dict[str, object]:
    return removals.receipt_subject(
        source="eng-chat",
        source_id="id-1",
        kind="slack",
        cause="credential_revoked",
        mechanism="revocation",
        removed=12,
        deferred=1,
        done_at="2026-12-23T10:00:00+00:00",
        **extra,  # type: ignore[arg-type]
    )


def test_a_receipt_names_the_source_the_cause_and_the_counts_and_nothing_unset() -> None:
    subject = _receipt()
    assert set(subject) == RECEIPT_KEYS
    assert (subject["removed"], subject["deferred"]) == (12, 1)
    assert None not in subject.values()


def test_a_receipt_with_the_optional_keys_keeps_the_required_ones_unchanged() -> None:
    given = {
        "learned_at": "2026-12-20T09:00:00+00:00",
        "due_by": "2026-12-21T09:00:00+00:00",
        "late": False,
        "purged": 0,
        "hold_ids": (7,),
        "decisions_kept": 2,
        "copies_reached": ({"store": "chunks", "rows": 3},),
    }
    subject = _receipt(**given)
    assert {k: subject[k] for k in RECEIPT_KEYS} == _receipt()
    assert {k: subject[k] for k in given} == {
        **given,
        "hold_ids": [7],
        "copies_reached": [{"store": "chunks", "rows": 3}],
    }


def test_a_listing_digest_ignores_order_and_repeats() -> None:
    digest = removals.listing_digest(["b", "a", "a"])
    assert digest == removals.listing_digest(["a", "b"])
    assert digest == hashlib.sha256(b"a\nb\n").hexdigest()
    assert removals.listing_digest([]) == hashlib.sha256(b"").hexdigest()
    assert removals.listing_digest(["a"]) != removals.listing_digest(["a", "b"])


def test_a_decision_names_a_known_mechanism_with_its_own_fields() -> None:
    digest = removals.listing_digest(["a"])
    listing = removals.Decided("listing", 1, digest, "cd" * 32)
    assert listing.subject() == {
        "mechanism": "listing",
        "listing_count": 1,
        "listing_digest": digest,
        "profile_digest": "cd" * 32,
    }
    assert removals.Decided("lookup").subject() == {"mechanism": "lookup"}
    # A listing that recorded neither its size nor its digest names neither.
    assert removals.Decided("listing").subject() == {"mechanism": "listing"}
    for bad in (
        lambda: removals.Decided("guess"),  # type: ignore[arg-type]
        lambda: removals.Decided("lookup", 1),
        lambda: removals.Decided("lookup", listing_digest=digest),
        lambda: removals.Decided("listing", -1),
        lambda: removals.Decided("listing", 1, "not-a-digest"),
        lambda: removals.Decided("lookup", profile_digest="AB" * 32),
    ):
        with pytest.raises(ValueError):
            bad()


def test_every_cause_has_the_mechanism_a_record_written_before_them_takes() -> None:
    causes = set(removals.PRIVACY_CAUSES) | set(removals.RESTORABLE_CAUSES)
    assert set(removals.MECHANISM_OF_CAUSE) == causes
    assert set(removals.MECHANISM_OF_CAUSE.values()) <= set(removals.MECHANISMS)


def test_a_record_of_no_mechanism_adds_nothing_to_its_audit_row() -> None:
    unset = {"listing_count": 0, "listing_digest": "", "profile_digest": ""}
    assert removals.decision_subject(mechanism="", **unset) == {}
