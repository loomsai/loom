"""The folds of a decision's review records (`server.memory.domain.review_state`): the
confirmation every read serves, the attestation `loom.memory.verified_by` projects, a
repeat, an attestation no record explains, a standing mark, and the review actions a
caller may take."""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta
from typing import get_args

import pytest

from server.erasure.domain.scopes import ERASED
from server.knowledge.domain.removals import PRIVACY_CAUSES
from server.memory.api.models_decision import DecisionReviewInput
from server.memory.domain.lineage import LineageEdge
from server.memory.domain.review_copy import PARTICIPANT_COPY, REFUSAL_COPY
from server.memory.domain.review_state import (
    ADMIN_REQUIRED,
    AS_ADMIN,
    NO_PARTICIPANT_EMAILS,
    NOT_PARTICIPANT,
    PERSON_REQUIRED,
    WRITER_REQUIRED,
    Projection,
    ReviewRecord,
    RowFacts,
    adopted,
    allowed_actions,
    attestation_agrees,
    derive_confirmation,
    edge_moves,
    expected_status,
    kept_by_another,
    next_at,
    next_second,
    own_reject,
    projection,
    reject_reason_text,
    repeat_of,
    standing_reject,
    stands_at,
    upgrade_review_id,
)

MID = "6b47c9b7-0000-4000-8000-0000000000d1"
S, S2 = "a" * 64, "b" * 64
A, B, C = "human:a@x", "human:b@x", "human:c@x"
R = "human:r@x"
P = "process:ci-bot"
EXTRACTOR = "process:cli:decisions"
T0 = datetime(2026, 11, 3, 12, 0, 0, tzinfo=UTC)

_n = 0


def rec(action: str, actor: str, sec: float, *, sha: str = S, **over: object) -> ReviewRecord:
    global _n
    _n += 1
    base: dict[str, object] = dict(
        review_id=f"r{_n:04d}",
        memory_id=MID,
        action=action,
        via="decision.review",
        actor=actor,
        at=T0 + timedelta(seconds=sec),
        participant=False,
        sha256_before=S if action == "correct" else sha,
        sha256_after=sha,
        fields=(),
    )
    base.update(over)
    return ReviewRecord(**base)  # type: ignore[arg-type]


def withdraw(of: ReviewRecord, actor: str, sec: float, *, admin: bool = False) -> ReviewRecord:
    return rec("withdraw", actor, sec, withdraws=of.review_id, fields=(AS_ADMIN,) if admin else ())


def facts(**over: object) -> RowFacts:
    base: dict[str, object] = dict(
        memory_id=MID,
        memory_type="decision",
        status="active",
        pinned=False,
        head_actor=EXTRACTOR,
        current_sha256=S,
        extractor_row=True,
    )
    base.update(over)
    return RowFacts(**base)  # type: ignore[arg-type]


def by(records: list[ReviewRecord], *, sha: str = S, head: str = EXTRACTOR) -> list[str]:
    c = derive_confirmation(records, current_sha256=sha, head_actor=head)
    return [b.actor for b in c.by]


def state(records: list[ReviewRecord], *, sha: str = S, head: str = EXTRACTOR) -> str:
    return derive_confirmation(records, current_sha256=sha, head_actor=head).state


# derive_confirmation


def test_confirmations_fold_newest_first_and_withdraws_undo_their_own() -> None:
    assert state([]) == "unconfirmed" and by([]) == []
    a = rec("confirm", A, 1)
    assert by([a]) == [A] and state([a]) == "confirmed"
    b = rec("confirm", B, 2)
    assert by([a, b]) == [B, A]
    assert by([a, b, withdraw(b, B, 3)]) == [A]
    assert state([a, withdraw(a, A, 3)]) == "unconfirmed"
    # Another person's withdraw undoes nothing.
    assert by([a, b, withdraw(a, B, 3)]) == [B, A]


def test_a_confirmation_of_earlier_content_is_a_stale_review() -> None:
    c = derive_confirmation([rec("confirm", A, 1)], current_sha256=S2, head_actor=EXTRACTOR)
    assert (c.state, c.stale_review) == ("unconfirmed", True)


def test_cleared_ends_every_confirmation_of_its_content() -> None:
    records = [rec("confirm", A, 1), rec("confirm", B, 2), rec("cleared", B, 3)]
    assert state(records) == "unconfirmed"
    assert not stands_at(records, S)


def test_a_request_for_evidence_stands_until_a_person_confirms_after_it() -> None:
    a = rec("confirm", A, 1)
    ask = rec("needs_evidence", C, 2)
    assert derive_confirmation([a, ask], current_sha256=S, head_actor=EXTRACTOR).needs_evidence
    again = rec("confirm", B, 3)
    after = derive_confirmation([a, ask, again], current_sha256=S, head_actor=EXTRACTOR)
    assert not after.needs_evidence


def test_a_correction_by_the_head_writer_reads_corrected() -> None:
    fix = rec("correct", R, 1, sha=S2, fields=("outcome",))
    assert state([fix], sha=S2, head=R) == "corrected"
    c = rec("confirm", C, 2, sha=S2)
    assert (state([fix, c], sha=S2, head=R), by([fix, c], sha=S2, head=R)) == ("corrected", [C, R])
    out = [fix, c, withdraw(fix, R, 3)]
    assert (by(out, sha=S2, head=R), state(out, sha=S2, head=R)) == ([C], "confirmed")


def test_a_process_check_is_no_confirmation() -> None:
    c = derive_confirmation([rec("process_checked", P, 1)], current_sha256=S, head_actor=EXTRACTOR)
    assert (c.state, c.process_checked) == ("unconfirmed", True)


def test_an_admin_withdraw_undoes_a_reject_and_no_confirmation() -> None:
    no = rec("reject", A, 1)
    assert standing_reject([no]) == no
    assert standing_reject([no, withdraw(no, A, 2)]) is None
    assert standing_reject([no, withdraw(no, B, 2, admin=True)]) is None
    assert standing_reject([no, withdraw(no, B, 2)]) == no
    yes = rec("confirm", A, 1)
    assert by([yes, withdraw(yes, B, 2, admin=True)]) == [A]
    mark = derive_confirmation([no], current_sha256=S, head_actor=EXTRACTOR).marked_wrong
    assert mark is not None and (mark.actor, mark.at) == (A, no.at)
    assert derive_confirmation([yes], current_sha256=S, head_actor=EXTRACTOR).marked_wrong is None


# projection


def proj(records: list[ReviewRecord], *, head: str = EXTRACTOR, sha: str = S) -> Projection:
    return projection(records, current_sha256=sha, head_actor=head)


def test_the_projection_names_the_earliest_person_and_the_newest_time() -> None:
    a, b = rec("confirm", A, 1), rec("confirm", B, 2)
    assert proj([a, b]) == Projection(A, b.at)
    assert proj([a, b, withdraw(b, B, 3)]) == Projection(A, a.at)
    assert proj([a, b, withdraw(a, A, 3)]) == Projection(B, b.at)
    again = rec("confirm", A, 4)
    assert proj([a, b, again]).actor == A and proj([a, b, again]).at == again.at


def test_the_writer_is_projected_last() -> None:
    a = rec("confirm", A, 1)
    assert proj([a], head=A) == Projection(A, a.at)
    b = rec("confirm", B, 2)
    assert proj([a, b], head=A) == Projection(B, b.at)
    assert proj([a, b, withdraw(b, B, 3)], head=A) == Projection(A, a.at)
    fix = rec("correct", R, 1, sha=S2, fields=("outcome",))
    assert proj([fix], head=R, sha=S2).actor == R
    assert proj([fix, rec("confirm", C, 2, sha=S2)], head=R, sha=S2).actor == C


def test_a_person_is_projected_before_a_process() -> None:
    check, a = rec("process_checked", P, 1), rec("confirm", A, 2)
    assert proj([check, a]) == Projection(A, a.at)
    assert proj([rec("confirm", A, 1), rec("process_checked", P, 2)]).actor == A
    assert proj([check]) == Projection(P, check.at)
    assert proj([]) == Projection("", None)
    assert proj([rec("confirm", ERASED, 1)]).actor == f"human:{ERASED}"


# repeat_of, attestation_agrees


def test_a_repeat_is_the_actors_standing_record_of_its_kind() -> None:
    a = rec("confirm", A, 1)
    assert repeat_of([a], actor=A, current_sha256=S) == a
    assert repeat_of([a], actor=A, current_sha256=S2) is None
    assert repeat_of([a], actor=B, current_sha256=S) is None
    assert repeat_of([a, withdraw(a, A, 2)], actor=A, current_sha256=S) is None
    check = rec("process_checked", P, 1)
    assert repeat_of([check], actor=P, current_sha256=S) == check
    assert repeat_of([check], actor=A, current_sha256=S) is None


def test_the_columns_agree_at_the_projections_second_or_after_every_record() -> None:
    a = rec("confirm", A, 1.4)
    p = proj([a])
    at = a.at.replace(microsecond=0)
    attested = facts(verified_by=A, verified_sha256=S, verified_at=at)
    assert attestation_agrees(attested, [a], p)
    older = facts(verified_by=A, verified_sha256=S, verified_at=at - timedelta(seconds=1))
    assert not attestation_agrees(older, [a], p)
    newer = facts(verified_by=A, verified_sha256=S, verified_at=at + timedelta(seconds=5))
    assert attestation_agrees(newer, [a], p)
    assert not attestation_agrees(facts(verified_by=B, verified_sha256=S, verified_at=at), [a], p)
    # A stale attestation and nothing standing agree.
    stale = facts(verified_by=A, verified_sha256=S2, verified_at=at)
    assert attestation_agrees(stale, [], proj([]))


def test_columns_behind_a_withdraw_disagree() -> None:
    a, b = rec("confirm", A, 1), rec("confirm", B, 2)
    w = withdraw(b, B, 3)
    p = proj([a, b, w])
    stale = facts(verified_by=A, verified_sha256=S, verified_at=b.at.replace(microsecond=0))
    assert not attestation_agrees(stale, [a, b, w], p)
    same_second = facts(verified_by=A, verified_sha256=S, verified_at=w.at.replace(microsecond=0))
    assert not attestation_agrees(same_second, [a, b, w], p)


# adopted


def test_an_attestation_without_records_is_adopted_as_an_upgrade_record() -> None:
    at = T0 + timedelta(seconds=5)
    row = facts(verified_by="human:Ana@x", verified_sha256=S, verified_at=at)
    (up,) = adopted([], row)
    assert (up.action, up.actor, up.via, up.at, up.fields) == (
        "confirm",
        "human:ana@x",
        "upgrade",
        at,
        (),
    )
    assert up.review_id == upgrade_review_id(MID, S, "human:ana@x", at)
    assert state([up]) == "confirmed"
    (check,) = adopted([], facts(verified_by=P, verified_sha256=S, verified_at=at))
    assert check.action == "process_checked"
    assert adopted([], facts(verified_by=A, verified_sha256=S2, verified_at=at)) == []
    a = rec("confirm", A, 1)
    assert adopted([a], facts(verified_by=A, verified_sha256=S, verified_at=a.at)) == [a]


def test_an_attestation_newer_than_every_record_is_adopted_once() -> None:
    a = rec("confirm", A, 0.4)
    later = facts(verified_by=B, verified_sha256=S, verified_at=T0 + timedelta(seconds=2))
    got = adopted([a], later)
    assert len(got) == 2 and got[-1].actor == B and by(got) == [B, A]
    same_second = facts(verified_by=B, verified_sha256=S, verified_at=T0)
    assert adopted([a], same_second) == [a]
    b = rec("confirm", B, 1)
    assert adopted([a, b], later) == [a, b]
    check = facts(verified_by=P, verified_sha256=S, verified_at=T0 + timedelta(seconds=2))
    assert [r.action for r in adopted([a], check)] == ["confirm", "process_checked"]
    revoked = facts(verified_by="", verified_sha256="", verified_at=None)
    assert by(adopted([a], revoked)) == [A]


def test_an_erased_projected_confirmer_is_the_records_erased_actor() -> None:
    """The projection names an erased confirmer `human:<erased>` while the records hold
    `<erased>`: another person's repeat, which moves `verified_at` past every record,
    adopts no confirmer that does not exist."""
    erased = rec("confirm", ERASED, 1)
    b = rec("confirm", B, 2)
    proj = projection([erased, b], current_sha256=S, head_actor=EXTRACTOR)
    assert proj.actor == "human:" + ERASED
    repeated = facts(
        verified_by=proj.actor, verified_sha256=S, verified_at=T0 + timedelta(seconds=3)
    )
    folded = adopted([erased, b], repeated)
    assert folded == [erased, b] and by(folded) == [B, ERASED]
    assert attestation_agrees(repeated, folded, proj)
    # An erased process check keeps its kind: a person's record by `<erased>` explains none.
    check = rec("process_checked", ERASED, 1)
    later = T0 + timedelta(seconds=3)
    checked = facts(verified_by="process:" + ERASED, verified_sha256=S, verified_at=later)
    assert adopted([check], checked) == [check]
    (person,) = adopted(
        [], facts(verified_by="human:" + ERASED, verified_sha256=S, verified_at=later)
    )
    assert (person.action, person.actor) == ("confirm", ERASED)
    unexplained = adopted([erased], checked)
    assert [(r.action, r.actor) for r in unexplained] == [
        ("confirm", ERASED),
        ("process_checked", ERASED),
    ]


def test_a_repeat_by_a_person_since_erased_reads_beside_their_erased_record() -> None:
    """A user erasure scrubs records, not `verified_by` (a known gap): A's repeat moved
    `verified_at` past A's record before the scrub, and the fold cannot tell it from B's
    attestation by a rollback build after A's erasure, which it must adopt. Scrubbing
    `verified_by` with the records ends the double count."""
    scrubbed = rec("confirm", ERASED, 0.4)
    later = T0 + timedelta(minutes=5)
    repeated = facts(verified_by=A, verified_sha256=S, verified_at=later)
    assert by(adopted([scrubbed], repeated)) == [A, ERASED]
    rollback = facts(verified_by=B, verified_sha256=S, verified_at=later)
    assert by(adopted([scrubbed], rollback)) == [B, ERASED]
    # Scrubbed with the records, the attestation names the records' `<erased>`.
    scrubbed_too = facts(verified_by="human:" + ERASED, verified_sha256=S, verified_at=later)
    assert by(adopted([scrubbed], scrubbed_too)) == [ERASED]


def test_upgrade_ids_differ_by_attestation_time() -> None:
    one = upgrade_review_id(MID, S, A, T0)
    assert one != upgrade_review_id(MID, S, A, T0 + timedelta(seconds=1))
    assert one == upgrade_review_id(MID, S, A, T0)


@pytest.mark.parametrize("newest_ms", [0, 5])
def test_next_at_is_after_the_newest_record(newest_ms: int) -> None:
    now = T0 + timedelta(microseconds=1500)
    newest = T0 + timedelta(milliseconds=newest_ms)
    got = next_at(now, newest)
    assert got > newest
    assert got == (
        now.replace(microsecond=1000) if newest_ms == 0 else newest + timedelta(milliseconds=1)
    )


def test_next_second_is_a_whole_second_after_the_newest_record() -> None:
    newest = T0 + timedelta(milliseconds=227)
    # Within the newest record's second: the next whole second.
    assert next_second(T0 + timedelta(milliseconds=500), newest) == T0 + timedelta(seconds=1)
    # A later second: that second.
    later = T0 + timedelta(seconds=4, milliseconds=10)
    assert next_second(later, newest) == T0 + timedelta(seconds=4)


# Which review actions a caller may take (decision.review)


def offered(
    *,
    caller: str = A,
    can_write: bool = False,
    is_admin: bool = False,
    participant: bool = False,
    emails: bool = True,
    origin: str = "meeting",
    records: list[ReviewRecord] | None = None,
    **row: object,
) -> tuple[list[str], dict[str, str]]:
    return allowed_actions(
        can_write=can_write,
        is_admin=is_admin,
        caller=caller,
        caller_participant=participant,
        item_has_emails=emails,
        origin=origin,
        row=facts(**row),
        records=records or [],
    )


def test_a_writer_confirms_corrects_and_marks_wrong_and_withdraws_once_confirmed() -> None:
    assert offered(can_write=True) == (["confirm", "correct", "reject"], {})
    mine = rec("confirm", A, 1)
    assert offered(can_write=True, records=[mine]) == (["correct", "reject", "withdraw"], {})
    # Confirmed at an earlier content: confirm again at this one, or withdraw.
    assert offered(can_write=True, records=[mine], current_sha256=S2) == (
        ["confirm", "correct", "reject", "withdraw"],
        {},
    )


def test_a_viewer_who_took_part_confirms_a_discussion_decision_and_no_more() -> None:
    refused = {"correct": WRITER_REQUIRED, "reject": WRITER_REQUIRED}
    assert offered(participant=True) == (["confirm"], refused)
    assert offered(participant=True, origin="chat") == (["confirm"], refused)


def test_a_viewer_is_told_why_they_may_not_review() -> None:
    edits = {"correct": WRITER_REQUIRED, "reject": WRITER_REQUIRED}
    assert offered() == ([], {"confirm": NOT_PARTICIPANT, **edits})
    assert offered(emails=False) == ([], {"confirm": NO_PARTICIPANT_EMAILS, **edits})
    for origin in ("document", "recorded"):
        # A participant flag a read never sets outside meetings and chat changes nothing.
        assert offered(origin=origin, participant=True) == (
            [],
            {"confirm": WRITER_REQUIRED, **edits},
        )


def test_a_process_checks_as_a_writer_and_never_edits_marks_or_withdraws() -> None:
    person_only = dict.fromkeys(("correct", "reject", "withdraw"), PERSON_REQUIRED)
    assert offered(caller=P, can_write=True) == (["confirm"], person_only)
    assert offered(caller=P, participant=True) == ([], {"confirm": WRITER_REQUIRED, **person_only})
    checked = rec("process_checked", P, 1)
    # A process's repeat takes the repeat path; its check is no person's confirmation.
    assert offered(caller=P, can_write=True, records=[checked]) == (["confirm"], person_only)


def test_marking_wrong_what_another_person_stands_behind_needs_an_admin() -> None:
    confirmed_by_b = [rec("confirm", B, 1)]
    refused = (["confirm", "correct"], {"reject": ADMIN_REQUIRED})
    assert offered(can_write=True, records=confirmed_by_b) == refused
    assert offered(can_write=True, is_admin=True, records=confirmed_by_b)[0] == [
        "confirm",
        "correct",
        "reject",
    ]
    assert offered(can_write=True, pinned=True) == refused
    assert offered(can_write=True, head_actor=B, extractor_row=False) == refused
    # The caller's own edit, and a confirmation of earlier content, keep no one else behind it.
    assert offered(can_write=True, head_actor=A, extractor_row=False)[1] == {}
    assert offered(can_write=True, records=[rec("confirm", B, 1, sha=S2)])[1] == {}


def test_a_rejected_decision_is_reopened_by_its_rejecter_or_an_admin_alone() -> None:
    mark = rec("reject", A, 1)
    assert offered(can_write=True, status="rejected", records=[mark]) == (["withdraw"], {})
    assert offered(caller=B, can_write=True, status="rejected", records=[mark]) == ([], {})
    assert offered(caller=B, is_admin=True, status="rejected", records=[mark]) == (["withdraw"], {})
    # No record says who rejected it (memory.reject before decision reviews): admins only.
    assert offered(can_write=True, status="rejected") == ([], {})
    assert offered(is_admin=True, status="rejected") == (["withdraw"], {})
    erased = rec("reject", ERASED, 1)
    assert offered(is_admin=True, status="rejected", records=[erased]) == (["withdraw"], {})
    assert offered(caller=P, can_write=True, status="rejected") == (
        [],
        {"withdraw": PERSON_REQUIRED},
    )


def test_a_call_with_no_actor_is_refused_every_action() -> None:
    every = dict.fromkeys(("confirm", "correct", "reject", "withdraw"), PERSON_REQUIRED)
    assert offered(caller="", can_write=True) == ([], every)


def test_another_persons_confirmation_is_not_the_callers_to_withdraw() -> None:
    assert offered(can_write=True, is_admin=True, records=[rec("confirm", B, 1)]) == (
        ["confirm", "correct", "reject"],
        {},
    )


def test_no_actions_on_a_row_that_is_no_decision() -> None:
    assert offered(can_write=True, memory_type="semantic") == ([], {})


def _every_offer() -> list[tuple[list[str], dict[str, str]]]:
    """allowed_actions over every caller kind, role, participant flag, item, origin, status
    and record set a read meets."""
    out = []
    for (
        can_write,
        is_admin,
        caller,
        participant,
        emails,
        origin,
        status,
        records,
    ) in itertools.product(
        (False, True),
        (False, True),
        (A, P, ""),
        (False, True),
        (False, True),
        ("meeting", "chat", "document", "recorded"),
        ("active", "rejected"),
        (
            [],
            [rec("confirm", A, 1)],
            [rec("confirm", B, 1)],
            [rec("process_checked", P, 1)],
            [rec("reject", B, 1)],
        ),
    ):
        out.append(
            offered(
                caller=caller,
                can_write=can_write,
                is_admin=is_admin,
                participant=participant,
                emails=emails,
                origin=origin,
                records=records,
                status=status,
            )
        )
    return out


def test_only_actions_the_op_takes_are_offered_and_every_refusal_has_its_sentence() -> None:
    """Fails when allowed_actions offers or refuses an action decision.review refuses at
    request validation, when a pair it returns has no sentence, or when REFUSAL_COPY keeps
    a sentence for a pair nothing returns (other than a refusal of a call with no person
    behind it, which the op makes for each action)."""
    takes = set(get_args(DecisionReviewInput.model_fields["action"].annotation))
    assert takes == {"confirm", "correct", "reject", "withdraw"}
    pairs = set()
    for actions, refusals in _every_offer():
        assert set(actions) | set(refusals) <= takes
        assert not set(actions) & set(refusals)
        pairs |= set(refusals.items())
    assert set(REFUSAL_COPY) == pairs | {(a, PERSON_REQUIRED) for a in takes}
    assert set(PARTICIPANT_COPY) <= set(REFUSAL_COPY)


# The mark: own_reject, expected_status, kept_by_another, edge_moves


def test_own_reject_is_the_standing_mark_when_the_caller_made_it() -> None:
    mark = rec("reject", A, 1)
    assert own_reject([mark], A) == mark
    assert own_reject([mark], B) is None
    assert own_reject([mark, withdraw(mark, A, 2)], A) is None
    assert own_reject([mark, withdraw(mark, B, 2, admin=True)], A) is None


def at(sec: float) -> datetime:
    return T0 + timedelta(seconds=sec)


def test_a_standing_mark_asks_rejected_only_of_an_older_head_at_its_content() -> None:
    mark = rec("reject", A, 1.4)
    recorded = {"extractor_row": False, "head_actor": B}
    assert expected_status([mark], facts(updated_at=at(0), **recorded)) == "rejected"
    # A write in the mark's second, or after it, wins.
    assert expected_status([mark], facts(updated_at=at(1), **recorded)) is None
    assert expected_status([mark], facts(updated_at=at(2), **recorded)) is None
    # A mark of other content than the head holds asks nothing.
    other = rec("reject", A, 1.4, sha=S2)
    assert expected_status([other], facts(updated_at=at(0), **recorded)) is None
    assert expected_status([], facts(updated_at=at(0), **recorded)) is None


def test_a_withdrawn_mark_or_an_admin_reopen_asks_active_of_an_older_head() -> None:
    mark = rec("reject", A, 1)
    rejected = {"status": "rejected", "updated_at": at(0)}
    assert expected_status([mark, withdraw(mark, A, 3)], facts(**rejected)) == "active"
    reopen = rec("withdraw", B, 3, withdraws="", fields=(AS_ADMIN,))
    assert expected_status([reopen], facts(**rejected)) == "active"
    # Another person's withdraw without the admin flag undoes nothing.
    assert expected_status([rec("withdraw", B, 3, withdraws="")], facts(**rejected)) is None
    assert (
        expected_status([mark, withdraw(mark, A, 3)], facts(status="rejected", updated_at=at(5)))
        is None
    )


def test_a_withdraw_in_its_marks_second_asks_active_of_that_marks_own_rejection() -> None:
    mark = rec("reject", A, 1.2)
    undo = withdraw(mark, A, 1.9)
    own = {"status": "rejected", "updated_at": at(1.4)}
    marked = facts(rejection_reason=reject_reason_text(mark.review_id), **own)
    assert expected_status([mark, undo], marked) == "active"
    # Another rejection in that second, or the mark's text written after it, wins.
    assert expected_status([mark, undo], facts(rejection_reason="duplicate", **own)) is None
    later = facts(status="rejected", updated_at=at(2), rejection_reason=marked.rejection_reason)
    assert expected_status([mark, undo], later) is None
    # An admin's reopen of a rejection no record explains names no mark.
    reopen = rec("withdraw", B, 1.9, withdraws="", fields=(AS_ADMIN,))
    assert expected_status([reopen], facts(rejection_reason=reject_reason_text(""), **own)) is None


def test_a_standing_mark_beats_a_later_re_mine_of_an_extractor_row() -> None:
    mark = rec("reject", A, 1)
    remined = {"updated_at": at(300), "current_sha256": S2}
    for head in ("worker:knowledge-source-sync", EXTRACTOR):
        assert expected_status([mark], facts(head_actor=head, **remined)) == "rejected", head
    # A person's Revise wins; so does any write over a recorded decision.
    assert expected_status([mark], facts(head_actor=B, **remined)) is None
    assert expected_status([mark], facts(extractor_row=False, **remined)) is None
    assert expected_status([mark, withdraw(mark, A, 2)], facts(**remined)) is None


def test_kept_by_another_is_another_persons_confirmation_edit_or_a_pin() -> None:
    assert kept_by_another(facts(), [rec("confirm", B, 1)], A)
    assert kept_by_another(facts(), [rec("correct", B, 1)], A)
    assert not kept_by_another(facts(), [rec("confirm", A, 1)], A)
    assert not kept_by_another(facts(), [rec("process_checked", P, 1)], A)
    assert kept_by_another(facts(pinned=True), [], A)
    assert kept_by_another(facts(head_actor=B), [], A)
    assert not kept_by_another(facts(head_actor=A), [], A)


def edge(state: str, cause: str = "", memory_id: str = MID) -> LineageEdge:
    return LineageEdge(
        org="o",
        key=("ns", "loom-decisions", "-", "-", "decision:redis"),
        doc_namespace="ns",
        source_uri=f"zoom://{state}-{cause}-{memory_id[-2:]}",
        memory_id=memory_id,
        section="",
        doc_revision=1,
        origin="meeting",
        item_type="meeting_transcript",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state=state,
        cause=cause,
        kept_by="",
        pass_id="p",
    )


def test_a_mark_refuses_live_and_kept_edges_and_never_one_with_a_privacy_cause() -> None:
    clean, kept = edge("live"), edge("kept", "deleted")
    others = [edge("retired"), edge("live", "erasure"), edge("kept", "retention")]
    earlier = edge("live", memory_id="6b47c9b7-0000-4000-8000-0000000000e2")
    mark = rec("reject", A, 1)
    assert edge_moves(facts(status="rejected"), mark, [clean, kept, *others, earlier]) == (
        "refused",
        [clean, kept],
    )
    refused, erased = edge("refused"), edge("refused", "erasure")
    assert edge_moves(facts(), None, [refused, erased]) == ("live", [refused])
    assert edge_moves(facts(), mark, [clean, refused]) == ("", [])
    assert edge_moves(facts(status="rejected"), None, [clean, refused]) == ("", [])
    for cause in PRIVACY_CAUSES:
        assert edge_moves(facts(status="rejected"), mark, [edge("live", cause)]) == ("", [])
        assert edge_moves(facts(), None, [edge("refused", cause)]) == ("", [])


def test_unconfirmed_kind_names_a_discussion_decision_no_person_stands_behind() -> None:
    from server.memory.domain.review_state import unconfirmed_kind

    assert unconfirmed_kind("meeting", "unconfirmed") == "meeting"
    assert unconfirmed_kind("chat", "unconfirmed") == "chat"
    for origin, state in (
        ("meeting", "confirmed"),
        ("chat", "corrected"),
        ("recorded", "unconfirmed"),
        ("document", "unconfirmed"),
        ("", ""),
    ):
        assert unconfirmed_kind(origin, state) == "", (origin, state)
