"""memory.move's lineage marker in `source_trace` (`server.memory.domain.delete_marks`):
written only by the server, kept only on the version the move wrote, and left out by
every reader of the whole trace and every answer that serves it."""

from __future__ import annotations

from datetime import datetime

import pytest

from server.identity.app import namespace_validate
from server.memory.app.curator_draft_review import TRACE as DRAFT_TRACE
from server.memory.app.curator_draft_review import candidate_of
from server.memory.app.get_output import row_output
from server.memory.domain import delete_marks as dm
from server.memory.domain.provenance import classify_trace
from server.memory.store.rows import MemoryRow
from server.tasks.domain.session_runs import PASS_AGENT

_SRC = "11111111-1111-1111-1111-111111111111"
_NEXT = "22222222-2222-2222-2222-222222222222"


def test_move_marker_reserved() -> None:
    """The trace a move stores names its source and is one no caller may send back."""
    trace = dm.move_trace("conversation:t1", _SRC, "facts/old")
    assert trace == 'conversation:t1\nmoved:{"id":"' + _SRC + '","key":"facts/old"}'
    assert dm.moved_from(trace) == (_SRC, "facts/old")
    with pytest.raises(ValueError, match="moved:"):
        dm.caller_trace(trace)
    # a key holding quotes and newlines stays inside the JSON object
    odd = dm.move_trace("", _SRC, 'a "key"\nmoved:{}')
    assert dm.moved_from(odd) == (_SRC, 'a "key"\nmoved:{}')
    assert dm.trace_body(odd) == ""


def test_later_versions_drop_the_marker() -> None:
    """Only the version the move wrote names the source: a version carried from it, a copy
    of it and a second move's trace hold the trace behind the marker, so a row moved twice
    names its last source alone."""
    first = dm.move_trace("observed://alertmanager", _SRC, "facts/old")
    assert dm.carried_trace(first) == "observed://alertmanager"
    assert dm.copied_trace(first) == "observed://alertmanager"
    assert dm.carried_trace(dm.amend_trace(first)) == "observed://alertmanager"
    second = dm.move_trace(dm.carried_trace(first), _NEXT, "facts/renamed")
    assert dm.moved_from(second) == (_NEXT, "facts/renamed")
    assert second.count(dm.MOVE_MARK) == 1


def test_parsers_ignore_move_marker() -> None:
    """Every reader of the whole trace reads what its writer stored."""
    rule = dm.copy_rule_trace("runbooks", 3)
    assert dm.copy_rule_of(dm.move_trace(rule, _SRC, "k")) == "runbooks@3"
    published = dm.correction_trace("c1", "item-2")
    assert dm.correction_of(dm.move_trace(published, _SRC, "k")) == ("c1", "item-2")
    draft = f"{DRAFT_TRACE}{_NEXT}"
    assert candidate_of(PASS_AGENT, dm.move_trace(draft, _SRC, "k")) == _NEXT
    assert dm.trace_body(None) == "" and dm.trace_body("plain") == "plain"
    # memory.provenance classifies what the writer stated
    conversation = classify_trace(dm.move_trace("conversation:t1", _SRC, "k"))
    assert (conversation.kind, conversation.refs) == ("conversation", ("t1",))
    assert classify_trace(dm.move_trace(f"learning:{_NEXT}", _SRC, "k")).refs == (_NEXT,)
    assert classify_trace(dm.move_trace("", _SRC, "k")).kind == "manual"


def test_the_sql_trace_body_cuts_at_the_marker() -> None:
    """The statements that compare a whole trace cut it at the same marker, the
    namespace check for unsourced rows among them."""
    escaped = dm.MOVE_MARK.replace("\n", "\\n")
    assert dm.TRACE_BODY_SQL == f"splitByString('{escaped}', source_trace)[1]"
    unsourced = namespace_validate._CHECKS["unsourced_low_confidence"][2]
    assert f"{dm.TRACE_BODY_SQL} = ''" in unsourced


def test_a_served_row_answers_the_trace_without_the_marker() -> None:
    """A client that writes back the trace it read sends one the write accepts."""
    row = MemoryRow(
        org="o",
        namespace="n",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k",
        memory_type="semantic",
        value="v",
        confidence=1,
        version=1,
        pinned=False,
        expires_at=None,
        created_at=datetime(2026, 12, 1),
        memory_id=_NEXT,
        source_trace=dm.move_trace("observed://runbook", _SRC, "old"),
    )
    out = row_output(row, sha="a" * 64, canonical_key=None, duplicate_of="", superseded_by="")
    assert out.source_trace == "observed://runbook"
    assert dm.caller_trace(out.source_trace) == "observed://runbook"


def test_the_cascade_traces_are_reserved_and_not_carried() -> None:
    assert dm.cascade_trace("deleted") == "decision_cascade:deleted"
    assert dm.cascade_privacy_trace("retention") == "decision_cascade:privacy:retention"
    assert dm.is_cascade("decision_cascade:deleted") and not dm.is_cascade_privacy(
        "decision_cascade:deleted"
    )
    assert dm.is_cascade_privacy("decision_cascade:privacy:retention")
    assert not dm.is_cascade("conversation:t1")
    with pytest.raises(ValueError, match="decision_cascade:"):
        dm.caller_trace("decision_cascade:anything")
    # A new version of a row the cascade tombstoned (a restore) carries no cascade trace.
    assert dm.carried_trace("decision_cascade:privacy:retention") == ""
    assert dm.carried_trace("decision_cascade:moved") == ""
