"""A document hit's guidance with its lifecycle read: a replaced document is superseded
and still read again at its replacement, an archived one names its date, what replaces it
and why, a re-decision keeps both, and a memory row retired as superseded is still read
only. The two new keys stay off the wire when unset."""

from __future__ import annotations

from datetime import date
from typing import get_args

from server.memory.domain import use_guidance
from server.memory.domain.use_guidance import (
    at_code_state,
    document_guidance,
    guidance_for_row,
    with_dispute,
    with_lifecycle,
)

ON = date(2026, 1, 31)


def test_a_replaced_document_is_superseded_and_read_again_at_its_replacement() -> None:
    guidance = document_guidance("asserted", replaced=True)
    assert guidance.lifecycle.status == "superseded"
    assert guidance.next_step == "recheck_source"
    assert "document_replaced" in guidance.reasons
    assert "diagnostic_only" not in guidance.reasons


def test_an_archived_document_names_its_date_its_replacements_and_why() -> None:
    guidance = with_lifecycle(document_guidance("asserted"), "archived", ON, ["ns-a/new-wiki"])
    assert guidance.lifecycle.status == "archived"
    assert (guidance.lifecycle.archived_on, guidance.lifecycle.preferred) == (
        ON,
        ["ns-a/new-wiki"],
    )
    assert guidance.next_step == "recheck_source"
    assert "source_archived" in guidance.reasons
    assert guidance.model_dump()["lifecycle"]["archived_on"] == ON


def test_a_current_document_names_no_archive() -> None:
    guidance = with_lifecycle(document_guidance("asserted"), "current", None, [])
    assert guidance.lifecycle.status == "current"
    assert "source_archived" not in guidance.reasons
    assert guidance == with_lifecycle(guidance, "current", None, [])


def test_a_redecision_keeps_the_archive() -> None:
    archived = with_lifecycle(document_guidance("asserted"), "archived", ON, ["ns-b"])
    for again in (
        at_code_state(archived, "changed"),
        with_dispute(archived, "unresolved", None),
    ):
        assert "source_archived" in again.reasons
        assert (again.lifecycle.archived_on, again.lifecycle.preferred) == (ON, ["ns-b"])


def test_a_superseded_memory_row_is_still_read_only() -> None:
    guidance = guidance_for_row({"source_class": "asserted", "status": "superseded"})
    assert guidance.next_step == "inspect_only"
    assert "diagnostic_only" in guidance.reasons


def test_the_new_keys_stay_off_the_wire_when_unset() -> None:
    dumped = document_guidance("asserted").model_dump()["lifecycle"]
    assert "archived_on" not in dumped and "preferred" not in dumped
    assert set(dumped) == {"status", "procedure_status", "review_requirement"}
    assert "source_archived" in get_args(use_guidance.Reason)
