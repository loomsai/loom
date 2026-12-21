"""A bulk conflict mark that lands `moved` (a revision since owes its own judge)
leaves the entry unflagged, as memory.set does for any verdict but `conflict`."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetResult
from server.memory.app.bulk_rows import _BulkWriteState
from server.memory.app.bulk_set import _bulk_settle_verdicts
from server.memory.app.bulk_verdicts import BulkVerdictPlan


@pytest.mark.asyncio
@pytest.mark.parametrize("landed", ["clear", "moved"])
async def test_a_mark_that_did_not_land_clears_the_verdict(
    monkeypatch: pytest.MonkeyPatch, landed: str
) -> None:
    async def _mark(**_: Any) -> str:
        return landed

    monkeypatch.setattr("server.memory.app.conflicts.mark_peers_conflicted", _mark)
    state = _BulkWriteState()
    state.key_of = {"new": "k"}
    state.results = [
        _BulkSetResult(memory_key="k", version=1, memory_id="new", conflict_verdict="conflict")
    ]
    plan = BulkVerdictPlan()
    plan.conflict_marks = [("new", ["peer"])]
    plan.conflicted = ["k"]
    bulk = MemoryBulkSetInput(
        org="o", namespace="n", agent="a", user_id="u", entries=[{"memory_key": "k", "value": "v"}]
    )
    await _bulk_settle_verdicts(None, bulk, state, plan)
    assert plan.conflicted == [] and plan.conflict_marks == []
    assert state.results[0].conflict_verdict == "clear"


@pytest.mark.asyncio
@pytest.mark.parametrize("landed", [True, False])
async def test_a_refused_retirement_lists_the_key_conflicted_once_its_flag_landed(
    monkeypatch: pytest.MonkeyPatch, landed: bool
) -> None:
    from server.memory.domain.conflicts import ConflictPeer

    async def _refines(*, refused: list[str], flagged: set[str], **_: Any) -> int:
        refused.append("o1")
        if landed:
            flagged.add("new")
        return 0

    async def _record(**_: Any) -> None:
        return None

    monkeypatch.setattr("server.memory.app.conflicts.apply_refines", _refines)
    monkeypatch.setattr("server.memory.app.auto_resolution.record_or_owe", _record)
    state = _BulkWriteState()
    state.key_of = {"new": "k", "dup": "d"}
    # A refused same-key retirement flagged the batch's duplicate row.
    state.flagged = {"dup"}
    state.results = [
        _BulkSetResult(memory_key="k", version=1, memory_id="new", conflict_verdict="refines"),
        _BulkSetResult(memory_key="d", version=1, memory_id="dup", conflict_verdict="duplicate"),
    ]
    plan = BulkVerdictPlan()
    plan.refines = [("new", "k", [ConflictPeer("o1", "o", 0.9, False, "v")])]
    plan.refined = ["k"]
    bulk = MemoryBulkSetInput(
        org="o", namespace="n", agent="a", user_id="u", entries=[{"memory_key": "k", "value": "v"}]
    )
    await _bulk_settle_verdicts(None, bulk, state, plan)
    # The substitution answers `conflict` either way; the list names what the flags hold.
    assert state.results[0].conflict_verdict == "conflict"
    assert plan.conflicted == (["d", "k"] if landed else ["d"])
