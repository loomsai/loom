"""The permitted next step for one revision with the evidence the reader can inspect."""

from typing import Any

import pytest

from server.core.hashing import sha256_value
from server.memory.domain.use_guidance import guidance_for_row

SHA = sha256_value("read the index")
ROW = {"status": "active", "source_class": "asserted", "requires_review": False, "verified_by": ""}
REVIEW = {"verified_by": "human:reviewer", "verified_sha256": SHA, "content_sha256": SHA}


@pytest.mark.parametrize(
    ("facts", "code", "dispute", "step", "reason"),
    [
        ({}, "fresh", "none", "validate_lead", "no_attestation"),
        (
            REVIEW | {"verified_by": "process:validator"},
            "fresh",
            "none",
            "validate_lead",
            "process_review_current",
        ),
        (REVIEW, "fresh", "unknown", "follow_if_applicable", "human_review_current"),
        (
            REVIEW | {"content_sha256": "f" * 64},
            "fresh",
            "none",
            "obtain_review",
            "review_hash_mismatch",
        ),
        (REVIEW, "changed", "unresolved", "clarify_dispute", "dispute_unresolved"),
        (REVIEW, "changed", "none", "recheck_source", "code_recheck_needed"),
        (REVIEW, "unknown", "none", "validate_lead", "required_evidence_unknown"),
        (
            REVIEW | {"status": "rejected"},
            "changed",
            "unresolved",
            "inspect_only",
            "diagnostic_only",
        ),
        (REVIEW | {"requires_review": True}, "fresh", "none", "obtain_review", "review_pending"),
    ],
)
def test_guidance(facts: dict[str, Any], code: str, dispute: str, step: str, reason: str) -> None:
    row = {**ROW, **facts}
    opts = dict(source_state="unchanged", code_state=code, dispute=dispute)
    result = guidance_for_row(row, **opts)
    assert result.next_step == step
    assert result.reasons[0] == reason
    assert result == guidance_for_row(
        row | {"pinned": True, "verified": True, "recall_count": 999, "similarity": 1}, **opts
    )


def test_unknown_is_distinct_from_checked_absence_and_changed_bytes() -> None:
    assert guidance_for_row({}).review == "unknown"
    assert guidance_for_row(ROW).review == "none"
    row = ROW | REVIEW | {"content_sha256": "", "value": '"read the index"'}
    assert guidance_for_row(row).review == "human"
    assert guidance_for_row(row | {"value_truncated": True}).review == "unknown"
    assert (
        guidance_for_row(row | {"content_sha256": SHA.encode(), "value_truncated": True}).review
        == "human"
    )
    assert guidance_for_row(row | {"verified_sha256": "broken"}).review == "unknown"


def test_accumulates_independent_reasons_in_precedence_order() -> None:
    row = ROW | REVIEW | {"tags": ["source-changed"], "requires_review": True}
    result = guidance_for_row(
        row, source_state="changed", code_state="changed", dispute="unresolved"
    )
    assert result.reasons == [
        "dispute_unresolved",
        "source_recheck_needed",
        "code_recheck_needed",
        "review_pending",
        "human_review_current",
        "source_asserted",
    ]


def test_procedure_and_allegation_do_not_change_publication() -> None:
    opts = dict(source_state="not_applicable", code_state="not_applicable")
    for status, step in [("quarantined", "inspect_only"), ("candidate", "validate_lead")]:
        assert guidance_for_row(ROW | REVIEW, procedure_status=status, **opts).next_step == step
    result = guidance_for_row(ROW | {"status": "conflicted"}, **opts)
    assert result.next_step == "clarify_dispute"
    assert result.lifecycle.status == "conflicted"


@pytest.mark.parametrize("source", ["changed", "missing", "not_syncing"])
def test_a_source_to_recheck_decides_before_review(source: str) -> None:
    """Fails when a source that changed, is missing or is not syncing leaves the step a
    current human review decides, or `not_syncing` is read as a value this build does
    not know."""
    result = guidance_for_row(ROW | REVIEW, source_state=source, code_state="fresh", dispute="none")
    assert result.freshness.source == source
    assert (result.next_step, result.reasons[0]) == ("recheck_source", "source_recheck_needed")
    assert "source_unchanged" not in result.reasons and "freshness_unknown" not in result.reasons


def test_stage_undecided_appended() -> None:
    from server.memory.domain.use_guidance import at_code_state, with_dispute

    opts: dict[str, Any] = dict(source_state="unchanged", code_state="fresh", dispute="none")
    plain = guidance_for_row(ROW, **opts)
    undecided = guidance_for_row(ROW, stage="undecided", **opts)
    # the reason follows the rules' reasons; the step is the one the other facts decide
    assert undecided.reasons[1] == "stage_undecided"
    assert [r for r in undecided.reasons if r != "stage_undecided"] == plain.reasons
    assert undecided.next_step == plain.next_step
    assert "stage_undecided" not in guidance_for_row(ROW, stage="decided", **opts).reasons
    assert "stage_undecided" in at_code_state(undecided, "changed").reasons
    assert "stage_undecided" in with_dispute(undecided, "unresolved", None).reasons


def test_a_changed_upstream_asks_for_a_recheck_and_survives_a_rebuild() -> None:
    from server.memory.domain.use_guidance import at_code_state, with_dispute

    changed = guidance_for_row(ROW, code_state="fresh", upstream_state="changed")
    assert changed.next_step == "recheck_source"
    assert "upstream_recheck_needed" in changed.reasons
    assert changed.freshness.upstream == "changed"
    assert changed.model_dump()["freshness"]["upstream"] == "changed"
    assert at_code_state(changed, "changed").freshness.upstream == "changed"
    assert with_dispute(changed, "none", None).freshness.upstream == "changed"
    # an unread upstream asks nothing; with no watched edge the state is off the wire
    for state in ("unknown", "unchanged", "not_applicable"):
        guidance = guidance_for_row(ROW, code_state="fresh", upstream_state=state)
        assert "upstream_recheck_needed" not in guidance.reasons
        assert guidance.next_step == guidance_for_row(ROW, code_state="fresh").next_step
    plain = guidance_for_row(ROW, code_state="fresh").model_dump()
    assert "upstream" not in plain["freshness"]


def test_a_refuted_row_is_inspect_only_with_evidence_refuted() -> None:
    """Fails when a refuted hypothesis is offered as a lead or rule: the evidence went
    against it, so it is read, never followed, whatever its review says."""
    opts: dict[str, Any] = dict(source_state="unchanged", code_state="fresh", dispute="none")
    refuted = guidance_for_row(ROW | REVIEW, pursuit="refuted", **opts)
    assert (refuted.next_step, refuted.reasons[0]) == ("inspect_only", "evidence_refuted")
    assert "not_pursued" not in refuted.reasons
    # the reasons the other facts give still follow
    assert "human_review_current" in refuted.reasons


def test_a_set_aside_row_is_inspect_only_with_not_pursued() -> None:
    opts: dict[str, Any] = dict(source_state="unchanged", code_state="fresh", dispute="none")
    aside = guidance_for_row(ROW, pursuit="set_aside", **opts)
    assert (aside.next_step, aside.reasons[0]) == ("inspect_only", "not_pursued")
    assert "evidence_refuted" not in aside.reasons
    current = guidance_for_row(ROW, **opts)
    assert not {"evidence_refuted", "not_pursued"} & set(current.reasons)
    # a retired row says so first
    retired = guidance_for_row(ROW | {"status": "superseded"}, pursuit="set_aside", **opts)
    assert retired.reasons[:2] == ["diagnostic_only", "not_pursued"]


@pytest.mark.parametrize(
    ("pursuit", "reason"), [("refuted", "evidence_refuted"), ("set_aside", "not_pursued")]
)
def test_re_deciding_keeps_the_pursuit_reason(pursuit: str, reason: str) -> None:
    """Fails when a guidance decided again for another code state or dispute drops the
    row's refuted or set-aside reason: the row would read as a lead again."""
    from server.memory.domain.use_guidance import at_code_state, with_dispute

    guidance = guidance_for_row(ROW, code_state="fresh", pursuit=pursuit)
    for again in (at_code_state(guidance, "changed"), with_dispute(guidance, "none", None)):
        assert (again.next_step, again.reasons[0]) == ("inspect_only", reason)
