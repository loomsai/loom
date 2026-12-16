"""`knowledge.update_metadata` with `confirm` beside a metadata edit: the answer's open
marks are the ones the edit's effects read once they ran, the confirm's only when the
effects were deferred, and a row the head refuses writes nothing of the confirm. The
confirm's plan, its write and the effects are fakes over the in-memory document store.

A defect these fail on: a mark the effects closed answered both cleared and open, or a
confirm stored while the answer (or the 409) says nothing of the call was."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.knowledge.api.models_anchors import ConfirmIn, MarkRef
from server.knowledge.api.models_knowledge import KnowledgeUpdateMetadataInput
from server.knowledge.app import document_effects, marks_confirm
from server.knowledge.app import writes as kh
from server.knowledge.app.anchoring import AnchorOutcome
from server.knowledge.app.marks_confirm import ConfirmPlan, ConfirmResult
from server.knowledge.store.pg_documents import HeadMoved
from tests.unit.test_knowledge_delete_looks_again import _upsert
from tests.unit.test_knowledge_guarded_writes import _postgres_at_the_row
from tests.unit.test_knowledge_write_claims import _Claimed
from tests.unit.test_knowledge_write_overtaken import URI

SEEN = "a1b2c3d4e5f6"
AUTH = MarkRef(mark_id="m-auth", section="Auth", cause="code", parts=["src/auth.py#verify"])
# a mark on an automatic anchor, which the call's `auto_anchors: false` closes
BILLING = MarkRef(mark_id="m-billing", section="Billing", cause="code", parts=["charge"])


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Claimed:
    """A document at revision 1, written before the test's write."""
    store = _Claimed(monkeypatch)
    asyncio.run(_upsert("first text"))
    return store


@pytest.fixture
def applied(monkeypatch: pytest.MonkeyPatch) -> list[ConfirmPlan]:
    """The confirm clears Auth and leaves Billing open; the plans written are listed."""
    plan = ConfirmPlan(
        [ConfirmResult(0, "Auth", AUTH.mark_id, "cleared", state="changed")],
        False,
        cleared=[AUTH],
        still_open=[BILLING],
    )
    written: list[ConfirmPlan] = []

    async def plan_confirm(*_a: Any, **_k: Any) -> ConfirmPlan:
        return plan

    async def apply(p: ConfirmPlan | None) -> None:
        if p is not None:
            written.append(p)

    monkeypatch.setattr(marks_confirm, "plan_confirm", plan_confirm)
    monkeypatch.setattr(marks_confirm, "apply", apply)
    return written


def _confirm_and_switch_off(**more: Any) -> Any:
    body = KnowledgeUpdateMetadataInput(
        org="o",
        namespace="n",
        source_uri=URI,
        auto_anchors=False,
        confirm=[ConfirmIn(section="Auth", seen_commit=SEEN)],
        note="verify still checks the token first",
        **more,
    )
    return asyncio.run(kh.handle_knowledge_update_metadata(body))


@pytest.mark.parametrize("deferred", [False, True])
def test_the_open_marks_are_the_effects_unless_they_were_deferred(
    store: _Claimed,
    applied: list[ConfirmPlan],
    monkeypatch: pytest.MonkeyPatch,
    deferred: bool,
) -> None:
    """The effects close Billing (`auto_anchors_off`) after the confirm left it open: it
    is answered cleared and not open. Deferred effects closed nothing, so the marks are
    as the confirm left them."""
    effects = (
        AnchorOutcome(deferred=True)
        if deferred
        else AnchorOutcome(marks_cleared=[BILLING], marks_open=[])
    )

    async def after_publish_many(ctxs: Any) -> list[AnchorOutcome]:
        return [effects for _ in ctxs]

    monkeypatch.setattr(document_effects, "after_publish_many", after_publish_many)
    out = _confirm_and_switch_off()
    assert (out.outcome, out.written, out.updated, out.auto_anchors) == (
        "updated",
        True,
        True,
        False,
    )
    assert [r.result for r in out.confirm_results] == ["cleared"]
    assert len(applied) == 1 and store.documents[URI].auto_anchors_off
    if deferred:
        assert (out.marks_cleared, out.marks_open) == ([AUTH], [BILLING])
    else:
        assert (out.marks_cleared, out.marks_open) == ([AUTH, BILLING], [])


@pytest.mark.parametrize("guarded", [True, False])
def test_a_row_the_head_refuses_writes_nothing_of_the_confirm(
    store: _Claimed,
    applied: list[ConfirmPlan],
    monkeypatch: pytest.MonkeyPatch,
    guarded: bool,
) -> None:
    """A writer that takes no claim moves the head as the row is committed: the guarded
    call answers a `conflict` that stored nothing, the unguarded one 409, and in both the
    confirm's marks and anchors are not written."""
    _postgres_at_the_row(store, monkeypatch)
    if guarded:
        out = _confirm_and_switch_off(expected_revision=1)
        assert (out.outcome, out.written, out.conflict) == ("conflict", False, True)
        assert (out.confirm_results, out.marks_cleared, out.marks_open) == ([], [], [])
    else:
        with pytest.raises(HeadMoved):
            _confirm_and_switch_off()
    assert applied == []
    assert store.documents[URI].revision == 2 and not store.documents[URI].auto_anchors_off
