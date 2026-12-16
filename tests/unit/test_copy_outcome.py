"""What a copy rule does with one source memory: the rows it never copies, and what
the destination's rows at the key make of the rest. One test a cell of the outcome
table and one an exclusion code; each fails when its case answers another status or
code."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.domain.copy_outcome import Outcome, destination_outcome, source_exclusion

NOW = datetime(2030, 1, 1, 12, 0, 0)
SOURCE_NS, SOURCE_ID, COPY_ID = "alice-notes", "11111111-1111-1111-1111-111111111111", "c0py"
SAME, OTHER = "a" * 64, "b" * 64


def source(**over: Any) -> Any:
    """A live, active, namespace-wide source memory a rule copies."""
    fields: dict[str, Any] = {
        "memory_id": SOURCE_ID,
        "namespace": SOURCE_NS,
        "memory_key": "runbook/deploy",
        "memory_type": "semantic",
        "status": "active",
        "requires_review": False,
        "invalid_at": None,
        "expires_at": None,
        "valid_to": None,
        "sensitivity": "",
        "redacted_at": None,
        "cross_promoted_from_namespace": "",
        "content_sha256": SAME,
        "value": "deploy with the blue pipeline",
    }
    return SimpleNamespace(**{**fields, **over})


def held(**over: Any) -> dict[str, Any]:
    """A destination row at the source's key: by default this source's copy, live and
    active, with the source's hash."""
    fields: dict[str, Any] = {
        "memory_id": COPY_ID,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "runbook/deploy",
        "status": "active",
        "tombstoned_at": None,
        "content_sha256": SAME,
        "cross_promoted_from_memory_id": SOURCE_ID,
        "cross_promoted_from_namespace": SOURCE_NS,
    }
    return {**fields, **over}


def outcome(*rows: dict[str, Any], src: Any = None) -> Outcome:
    return destination_outcome(src or source(), list(rows))


# ---------------------------------------------------------------- the outcome table


def test_a_free_key_is_new() -> None:
    assert outcome() == Outcome("would_apply", "", "")


def test_a_tombstone_of_another_origin_frees_the_key() -> None:
    """A deleted row that is not this source's copy holds nothing, at the copy's
    identity or another, with the source's hash or another."""
    for row in (
        held(tombstoned_at=NOW, cross_promoted_from_memory_id=None),
        held(tombstoned_at=NOW, cross_promoted_from_namespace="bob-notes"),
        held(tombstoned_at=NOW, agent="planner", content_sha256=OTHER),
    ):
        assert outcome(row) == Outcome("would_apply", "", "")


def test_a_row_under_another_identity_is_a_collision() -> None:
    """A live row at the key under another agent, user or session, whatever it holds
    and whatever lineage it carries."""
    for row in (
        held(agent="planner"),
        held(user_id="u1", content_sha256=OTHER),
        held(session_id="s1", cross_promoted_from_memory_id=None),
    ):
        assert outcome(row) == Outcome("refused", "collision", "")


def test_a_live_row_at_the_copys_identity_from_elsewhere_is_a_collision() -> None:
    for row in (
        held(cross_promoted_from_memory_id=None, cross_promoted_from_namespace=""),
        held(cross_promoted_from_memory_id="22222222-2222-2222-2222-222222222222"),
        held(cross_promoted_from_namespace="bob-notes", content_sha256=OTHER),
    ):
        assert outcome(row) == Outcome("refused", "collision", "")


def test_a_removed_copy_of_the_same_hash_is_held() -> None:
    assert outcome(held(tombstoned_at=NOW)) == Outcome("refused", "removed", COPY_ID)


def test_an_edited_source_is_new_over_a_removed_copy() -> None:
    row = held(tombstoned_at=NOW, content_sha256=OTHER)
    assert outcome(row) == Outcome("would_apply", "", COPY_ID)


def test_a_rejected_copy_of_the_same_hash_is_held() -> None:
    assert outcome(held(status="rejected")) == Outcome("refused", "rejected", COPY_ID)


def test_an_edited_source_is_new_over_a_rejected_copy() -> None:
    row = held(status="rejected", content_sha256=OTHER)
    assert outcome(row) == Outcome("would_apply", "", COPY_ID)


def test_an_undecided_proposal_of_the_same_hash_is_pending() -> None:
    assert outcome(held(status="proposed")) == Outcome("noop", "pending", COPY_ID)


def test_an_undecided_proposal_of_another_hash_is_replaced() -> None:
    row = held(status="proposed", content_sha256=OTHER)
    assert outcome(row) == Outcome("would_apply", "", COPY_ID)


@pytest.mark.parametrize("status", ["active", "conflicted", "duplicate", "superseded"])
def test_a_served_copy_of_the_same_hash_is_already_copied(status: str) -> None:
    assert outcome(held(status=status)) == Outcome("already_copied", "", COPY_ID)


@pytest.mark.parametrize("status", ["active", "conflicted", "duplicate", "superseded"])
def test_a_served_copy_of_another_hash_is_kept(status: str) -> None:
    row = held(status=status, content_sha256=OTHER)
    assert outcome(row) == Outcome("noop", "diverged", COPY_ID)


def test_a_copy_is_named_by_the_source_id_and_namespace_together() -> None:
    """The id as ClickHouse answers it, a UUID object, names the source as its text
    does; the same id under another namespace does not."""
    import uuid

    assert outcome(held(cross_promoted_from_memory_id=uuid.UUID(SOURCE_ID))).status == (
        "already_copied"
    )
    assert outcome(held(), src=source(namespace="carol-notes")).reason == "collision"


def test_a_hash_that_is_not_set_equals_none() -> None:
    """A destination row with no stored hash is not known to hold the source's text: a
    served copy is kept as diverged and a removed one does not hold the key."""
    for unset in ("", "0"):
        assert outcome(held(content_sha256=unset), src=source(content_sha256=unset)) == Outcome(
            "noop", "diverged", COPY_ID
        )
        assert outcome(held(content_sha256=unset, tombstoned_at=NOW)).status == "would_apply"


@pytest.mark.parametrize("unset", ["", "0"])
def test_a_source_with_no_hash_is_not_proposed_over_its_decided_or_undecided_copy(
    unset: str,
) -> None:
    """A source row stored without a hash is not known to hold another text than the
    copy a person removed or rejected, or the one that waits for review: a run writes
    none of them again, whatever hash the copy carries."""
    src = source(content_sha256=unset)
    for sha256 in (unset, SAME):
        row = held(content_sha256=sha256)
        assert outcome({**row, "tombstoned_at": NOW}, src=src) == Outcome(
            "refused", "removed", COPY_ID
        )
        assert outcome({**row, "status": "rejected"}, src=src) == Outcome(
            "refused", "rejected", COPY_ID
        )
        assert outcome({**row, "status": "proposed"}, src=src) == Outcome(
            "noop", "pending", COPY_ID
        )
    # A key the destination does not hold this source's copy at is still new.
    assert outcome(src=src) == Outcome("would_apply", "", "")


def test_a_copy_that_needs_no_write_answers_before_a_collision() -> None:
    """With this source's copy and another live row at the key: a copy a run leaves as
    it is answers for itself, and a run that would write is refused."""
    other = held(agent="planner", memory_id="0ther")
    assert outcome(held(), other) == Outcome("already_copied", "", COPY_ID)
    assert outcome(other, held(status="proposed")) == Outcome("noop", "pending", COPY_ID)
    assert outcome(held(tombstoned_at=NOW), other) == Outcome("refused", "removed", COPY_ID)
    assert outcome(held(status="proposed", content_sha256=OTHER), other) == Outcome(
        "refused", "collision", COPY_ID
    )


# ---------------------------------------------------------------- the exclusions


def test_a_live_active_row_is_not_excluded() -> None:
    assert source_exclusion(source(), now=NOW) is None


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "proposed", "requires_review": True},
        {"status": "rejected", "requires_review": True},
        {"status": "active", "requires_review": True},
    ],
)
def test_a_proposal_or_a_rejected_one_is_pending_review(fields: dict[str, Any]) -> None:
    assert source_exclusion(source(**fields), now=NOW) == "pending_review"


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "superseded"},
        {"invalid_at": NOW},
        {"status": "conflicted"},
        {"status": "duplicate"},
        {"status": "rejected"},
        {"expires_at": NOW},
        {"valid_to": NOW - timedelta(seconds=1)},
    ],
)
def test_a_row_that_is_not_live_is_not_served(fields: dict[str, Any]) -> None:
    assert source_exclusion(source(**fields), now=NOW) == "not_served"


def test_a_row_that_expires_or_ends_later_is_served() -> None:
    later = NOW + timedelta(seconds=1)
    assert source_exclusion(source(expires_at=later, valid_to=later), now=NOW) is None


def test_a_high_row_is_sensitive_and_a_lower_grade_is_not() -> None:
    assert source_exclusion(source(sensitivity="high"), now=NOW) == "sensitive"
    for grade in ("", "low", "medium"):
        assert source_exclusion(source(sensitivity=grade), now=NOW) is None


def test_a_redacted_row_is_redacted() -> None:
    assert source_exclusion(source(redacted_at=NOW), now=NOW) == "redacted"


@pytest.mark.parametrize("memory_type", ["profile", "definition"])
def test_a_profile_or_a_definition_is_not_copied(memory_type: str) -> None:
    assert source_exclusion(source(memory_type=memory_type), now=NOW) == "type_not_copied"


def test_a_copy_is_never_copied() -> None:
    row = source(cross_promoted_from_namespace="bob-notes")
    assert source_exclusion(row, now=NOW) == "is_a_copy"


def test_the_first_exclusion_that_applies_names_the_row() -> None:
    """In the table's order: review, liveness, sensitivity, redaction, type, lineage."""
    every = {
        "status": "proposed",
        "requires_review": True,
        "expires_at": NOW,
        "sensitivity": "high",
        "redacted_at": NOW,
        "memory_type": "profile",
        "cross_promoted_from_namespace": "bob-notes",
    }
    order = ["pending_review", "not_served", "sensitive", "redacted", "type_not_copied"]
    cleared: list[dict[str, Any]] = [
        {"status": "active", "requires_review": False},
        {"expires_at": None},
        {"sensitivity": ""},
        {"redacted_at": None},
        {"memory_type": "semantic"},
    ]
    for code, clear in zip(order, cleared, strict=True):
        assert source_exclusion(source(**every), now=NOW) == code
        every.update(clear)
    assert source_exclusion(source(**every), now=NOW) == "is_a_copy"
