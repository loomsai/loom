"""The agents' document drafts waiting for a person, as a writer of the namespace is
told them beside a document's open marks on knowledge.list rows: `open_drafts`, each
naming the sections publishing it clears, and those marks' note telling to leave the
section to the draft. Another reader is told none. The worklist's stale sections and the
stewardship list's document items are tested in `test_namespace_worklist.py` and
`test_stewardship_open_marks.py`."""

from __future__ import annotations

from datetime import timedelta

import pytest

from server.knowledge.app import document_reads, drafts
from server.knowledge.domain import drafts as drafts_rules
from server.knowledge.domain import mark_notes
from server.knowledge.domain.drafts import OpenRow
from server.observability import degradations
from tests.unit.test_knowledge_list_stale import AT, World, _input, _row
from tests.unit.test_knowledge_list_stale import world as world  # the list's reads
from tests.unit.test_marks_read import AUTH, BILLING, NS, URI, _index, _mark


def _waiting(n: int, *, clears: tuple[tuple[str, str], ...] = ()) -> OpenRow:
    return OpenRow(
        namespace=NS,
        source_uri=URI,
        draft_id=f"00000000-0000-4000-8000-00000000000{n}",
        agent="ci-bot",
        actor="process:ci-bot" if n == 1 else "human:dana",
        session_id="s-1",
        base_revision=6,
        change_note=f"note {n}",
        created_at=AT + timedelta(minutes=n),
        bytes=900,
        live_bytes=600,
        clears=clears,
        keeps_open=(),
    )


async def test_a_writers_list_row_names_the_open_drafts_and_the_sections_each_clears(
    world: World,
) -> None:
    """Fails when a writer's list row does not carry the document's open drafts, each
    with the sections publishing it clears named as the row's marks name them (a nested
    section by its title alone), a mark one clears does not tell the writer to leave the
    section, a draft that closes only part of a mark claims it, or a viewer's row
    carries any or reads them."""
    cleared = _mark(AUTH, ("Guide", "Auth"), mark_id="m1")
    other = _mark(BILLING, ("Billing",), mark_id="m2")
    part = cleared.parts[0]["key"]
    world.rows = [_row(URI)]
    world.marked = {(NS, URI): [cleared, other]}
    world.indexes = {(NS, URI): _index()}
    world.drafts = [
        _waiting(1, clears=(("m1", part),)),
        _waiting(2, clears=(("m2", "not-its-only-part"),)),
    ]
    out = await document_reads.handle_knowledge_list(_input())
    (row,) = out.rows
    assert [d.model_dump() for d in row.open_drafts or []] == [
        {
            "draft_id": "00000000-0000-4000-8000-000000000001",
            "author": "process:ci-bot",
            "author_kind": "agent",
            "age_s": row.open_drafts[0].age_s,  # type: ignore[index]
            "clears_marks": ["Auth"],
            "change_note": "note 1",
            "base_revision": 6,
            "bytes_delta": 300,
            "drafted_from": "",
        },
        {
            "draft_id": "00000000-0000-4000-8000-000000000002",
            "author": "human:dana",
            "author_kind": "person",
            "age_s": row.open_drafts[1].age_s,  # type: ignore[index]
            # The draft closes a part m2 does not hold: it does not clear the mark.
            "clears_marks": [],
            "change_note": "note 2",
            "base_revision": 6,
            "bytes_delta": 300,
            "drafted_from": "",
        },
    ]
    assert [m.section for m in row.marks if m.mark_id == "m1"] == ["Auth"]
    notes = {m.mark_id: m.note for m in row.marks}
    assert mark_notes.LEAVE_DRAFT in notes["m1"]
    assert mark_notes.LEAVE_DRAFT not in notes["m2"]
    assert world.asked["open_drafts"] == [([(NS, URI)], [NS])]
    # A viewer of the namespace: no drafts read, none served, no note about one.
    world.writes = set()
    (row,) = (await document_reads.handle_knowledge_list(_input())).rows
    assert row.open_drafts is None
    assert all(mark_notes.LEAVE_DRAFT not in m.note for m in row.marks)
    assert world.asked["open_drafts"][-1] == ([(NS, URI)], [])


async def test_a_projected_row_carries_open_drafts_only_when_one_waits(world: World) -> None:
    """Fails when a list that names `fields` drops `open_drafts` from a row where a
    draft waits, or carries it on a row where none does or, as null, to a reader who
    does not write the namespace."""
    world.rows = [_row(URI), _row("doc://plain.md")]
    world.drafts = [_waiting(1)]
    rows = (await document_reads.handle_knowledge_list(_input(fields=["title"]))).rows
    waiting, plain = (r.model_dump(mode="json") for r in rows)
    assert ("open_drafts" in waiting, "open_drafts" in plain) == (True, False)
    world.writes = set()
    rows = (await document_reads.handle_knowledge_list(_input(fields=["title"]))).rows
    assert ["open_drafts" in r.model_dump(mode="json") for r in rows] == [False, False]


async def test_a_failed_drafts_read_leaves_them_out_and_notes_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a drafts read that fails fails the list, or serves the writer an empty
    list as if none waited."""
    world.rows = [_row(URI)]

    async def away(*_: object, **__: object) -> list[OpenRow]:
        raise RuntimeError("the drafts table is away")

    monkeypatch.setattr(drafts, "open_rows_for", away)
    with degradations.scoped():
        (row,) = (await document_reads.handle_knowledge_list(_input())).rows
        noted = degradations.current()
    assert row.open_drafts is None
    assert noted == ["knowledge.list: drafts_unread (RuntimeError)"]


def test_a_mark_with_a_part_opened_after_the_draft_is_not_cleared() -> None:
    """Fails when a mark that gained a part after the draft's dry run reads as cleared
    by it, or one it addressed reads as opened after it."""
    mark = _mark("s", ("Guide", "Auth"), mark_id="m1")
    first = mark.parts[0]["key"]
    later = {**mark.parts[0], "key": "later"}
    grown = type(mark)(**{**vars(mark), "parts": (*mark.parts, later)})
    row = _waiting(1, clears=(("m1", first),))
    assert [m.mark_id for m in drafts_rules.clears_of(row.clears, [mark])] == ["m1"]
    assert drafts_rules.clears_of(row.clears, [grown]) == []
