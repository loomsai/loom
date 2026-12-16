"""The guidance of a document built from others: `freshness.source` reads the state of its
sources, the worse of it and a sync state when the document has both.

A defect these fail on: a page whose source was revised read as unchanged (an agent uses
it as current); a synced copy's `not_syncing` hiding a deleted source, or a fresh build
hiding a sync that stopped; a document built from nothing given a built-from state; a
document another one replaces used as current; a document resting on a changed decision
used as current, or one whose decision recorded a working outcome told to recheck it."""

from __future__ import annotations

import pytest

from server.memory.domain.use_guidance import (
    at_code_state,
    document_guidance,
    with_dispute,
    worse_source_state,
)


@pytest.mark.parametrize(
    ("built_from", "source"),
    [("unchanged", "unchanged"), ("changed", "changed"), ("missing", "missing")],
)
def test_built_from_sets_the_source_freshness(built_from: str, source: str) -> None:
    g = document_guidance("derived", built_from=built_from)  # type: ignore[arg-type]
    assert g.freshness.source == source


def test_a_changed_source_asks_to_recheck_it() -> None:
    g = document_guidance("derived", built_from="changed")
    assert g.next_step == "recheck_source"
    assert document_guidance("derived", built_from="unchanged").next_step != "recheck_source"


@pytest.mark.parametrize(
    ("synced", "built_from", "expected"),
    [
        ("not_syncing", "missing", "missing"),
        ("not_syncing", "unchanged", "not_syncing"),
        ("unchanged", "changed", "changed"),
        ("missing", "changed", "missing"),
        ("unknown", "unchanged", "unknown"),
    ],
)
def test_the_worse_of_a_sync_state_and_the_sources(
    synced: str, built_from: str, expected: str
) -> None:
    g = document_guidance("imported", synced, built_from=built_from)  # type: ignore[arg-type]
    assert g.freshness.source == expected
    assert worse_source_state(built_from, synced) == expected  # type: ignore[arg-type]


def test_a_document_built_from_nothing_keeps_its_own_source_state() -> None:
    assert document_guidance("asserted").freshness.source == "not_applicable"
    assert document_guidance("imported").freshness.source == "unknown"


def test_a_replaced_document_asks_to_read_its_replacement() -> None:
    g = document_guidance("asserted", code_state="fresh", replaced=True)
    assert g.next_step == "recheck_source" and "document_replaced" in g.reasons
    assert "document_replaced" not in document_guidance("asserted", code_state="fresh").reasons


def test_a_replaced_document_stays_replaced_at_another_code_state_and_dispute() -> None:
    g = document_guidance("asserted", code_state="fresh", replaced=True)
    for again in (at_code_state(g, "changed"), with_dispute(g, "none", None)):
        assert again.next_step == "recheck_source" and "document_replaced" in again.reasons
    disputed = with_dispute(g, "unresolved", None)
    assert disputed.next_step == "clarify_dispute" and "document_replaced" in disputed.reasons


def test_a_changed_decision_asks_to_recheck_it() -> None:
    g = document_guidance("asserted", code_state="fresh", decision="changed")
    assert g.next_step == "recheck_source" and "decision_recheck_needed" in g.reasons
    assert g.model_dump()["freshness"]["decision"] == "changed"
    again = at_code_state(g, "changed")
    assert again.freshness.decision == "changed" and "decision_recheck_needed" in again.reasons
    both = document_guidance("asserted", code_state="fresh", replaced=True, decision="changed")
    assert {"document_replaced", "decision_recheck_needed"} <= set(both.reasons)


def test_a_working_outcome_asks_for_nothing_and_no_decision_is_left_off() -> None:
    worked = document_guidance("asserted", code_state="fresh", decision="outcome_recorded")
    plain = document_guidance("asserted", code_state="fresh")
    assert (worked.next_step, worked.reasons) == (plain.next_step, plain.reasons)
    assert worked.model_dump()["freshness"]["decision"] == "outcome_recorded"
    assert "decision" not in plain.model_dump()["freshness"]
