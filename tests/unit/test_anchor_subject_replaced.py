"""The follow leg's edits on a document a live document replaces: its anchor rows still
advance under its claim, and no part is raised into its marks.

A defect these fail on: a replaced document that opens a mark again when the code its
sections cite changes, or whose rows stop advancing while it is replaced."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.knowledge.app import mark_writes
from server.knowledge.app.anchor_subject import DocumentAnchors, Edit
from server.knowledge.app.mark_writes import WavePlan
from server.knowledge.domain import marks
from server.knowledge.domain.anchor_rows import anchor_row
from server.knowledge.store import (
    document_anchors,
    document_links,
    document_marks,
    document_parses,
)

ORG, CNS = "acme", "code-billing"
DOC = ("docs", "kb/billing.md")


def _edit() -> Edit:
    """A changed symbol anchor of DOC's section `s1`, with the part it raises."""
    row = anchor_row(
        version=1,
        org=ORG,
        namespace=DOC[0],
        source_uri=DOC[1],
        code_namespace=CNS,
        anchor_key="a1",
        section_key="s1",
        kind="symbol",
        declared="billing.charge",
    )
    change = marks.PartChange(
        key="a1",
        kind="symbol",
        channel="inline",
        declared="billing.charge",
        state="changed",
        change_kind="body",
        commit="c2",
        author="bob",
        place=None,
        was=None,
        repo_id="r1",
        code_namespace=CNS,
    )
    return Edit(row, [anchor_row(row, version=2, state="changed")], change)


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """DOC's anchor row as the edit read it, no open mark, and whether a live document
    replaces DOC; each claim wave's plan kept."""
    state: dict[str, Any] = {"replaced": set(), "plans": []}

    async def for_documents_many(org: str, docs: Any, **_: Any) -> dict[Any, Any]:
        return {DOC: [_edit().row]}

    async def none(org: str, docs: Any) -> dict[Any, Any]:
        return {}

    async def replaced(org: str, docs: Any) -> set[Any]:
        return set(docs) & state["replaced"]

    async def for_each_claimed_wave(org: str, docs: Any, plan: Any) -> list[Any]:
        state["plans"].append(await plan(sorted(docs)))
        return []

    monkeypatch.setattr(document_anchors, "for_documents_many", for_documents_many)
    monkeypatch.setattr(document_parses, "sections_of_many", none)
    monkeypatch.setattr(document_marks, "open_of_documents", none)
    monkeypatch.setattr(document_links, "replaced", replaced)
    monkeypatch.setattr(mark_writes, "for_each_claimed_wave", for_each_claimed_wave)
    return state


async def _write(state: dict[str, Any]) -> tuple[WavePlan, Any]:
    result = SimpleNamespace(raised=0, advanced=0, returned=0, busy=0)
    subject = DocumentAnchors(ORG, CNS, None, result, head="c2", repo_id="r1")  # type: ignore[arg-type]
    await subject.write_edits([_edit()], rank={})
    (plan,) = state["plans"]
    return plan, result


async def test_a_changed_anchor_raises_its_part(written: dict[str, Any]) -> None:
    plan, result = await _write(written)
    (t,) = plan.marks.transitions
    assert t.before is None and [p["key"] for p in marks.open_parts(t.after)] == ["a1"]
    (row,) = plan.anchors
    assert (row["version"], row["mark_id"]) == (2, t.after.mark_id)
    assert result.raised == 1


async def test_a_replaced_document_advances_its_rows_and_raises_nothing(
    written: dict[str, Any],
) -> None:
    written["replaced"] = {DOC}
    plan, result = await _write(written)
    assert plan.marks.transitions == []
    (row,) = plan.anchors
    assert (row["version"], row["state"], row["mark_id"]) == (2, "changed", "")
    assert result.raised == 0
