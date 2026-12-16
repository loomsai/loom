"""Whether another person stands behind a row (`copy_rules.verified_by_another`, read by
`reviewed_only` and a copy rule's `verified` condition) compares case-folded actors, and
a decision's review records project the attestation it reads."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from server.memory.domain.copy_rules import verified_by_another
from server.memory.domain.review_state import ReviewRecord, projection

SHA, OLD = "a" * 64, "b" * 64
T0 = datetime(2026, 3, 2, 12, tzinfo=UTC)
WRITER = "human:a@x"


def _row(**over: Any) -> SimpleNamespace:
    base: dict[str, Any] = dict(
        actor=WRITER, content_sha256=SHA, verified_by="", verified_sha256=""
    )
    base.update(over)
    return SimpleNamespace(**base)


def test_the_writers_own_attestation_in_another_case_is_not_anothers() -> None:
    row = _row(actor="human:Ana@x", verified_by="human:ana@x", verified_sha256=SHA)
    assert not verified_by_another(row)


def test_another_persons_attestation_of_the_current_content_counts() -> None:
    assert verified_by_another(_row(verified_by="human:bo@x", verified_sha256=SHA))
    assert not verified_by_another(_row(verified_by="human:bo@x", verified_sha256=OLD))
    assert not verified_by_another(_row(verified_by="process:ci", verified_sha256=SHA))


def _confirm(actor: str, at: datetime) -> ReviewRecord:
    return ReviewRecord(
        review_id=str(uuid.uuid4()),
        memory_id="m",
        action="confirm",
        via="memory.verify",
        actor=actor,
        at=at,
        participant=False,
        sha256_before="",
        sha256_after=SHA,
        fields=(),
    )


def _withdraw(of: ReviewRecord, at: datetime) -> ReviewRecord:
    return ReviewRecord(
        review_id=str(uuid.uuid4()),
        memory_id="m",
        action="withdraw",
        via="decision.review",
        actor=of.actor,
        at=at,
        participant=False,
        sha256_before="",
        sha256_after="",
        fields=(),
        withdraws=of.review_id,
    )


def _projected(records: list[ReviewRecord]) -> SimpleNamespace:
    actor, _at = projection(records, current_sha256=SHA, head_actor=WRITER)
    return _row(verified_by=actor, verified_sha256=SHA if actor else "")


def test_a_decision_its_writer_then_another_confirmed_is_verified_by_another() -> None:
    mine = _confirm(WRITER, T0)
    theirs = _confirm("human:bo@x", T0 + timedelta(minutes=1))
    row = _projected([mine, theirs])
    assert row.verified_by == "human:bo@x" and verified_by_another(row)
    # Once the other person withdraws, only the writer stands behind it.
    row = _projected([mine, theirs, _withdraw(theirs, T0 + timedelta(minutes=2))])
    assert row.verified_by == WRITER and not verified_by_another(row)
