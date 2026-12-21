"""A source's sync and its retirements keep every document a legal hold covers.

A retirement deletes through `knowledge.delete` or `knowledge.bulk_delete`, which refuse a
held document; the sync reads the held set once per call so a held document is deferred
before anything else is asked of it, and unread holds retire nothing.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core.errors import LegalHoldError
from server.knowledge.app import legal_holds, source_retirements, source_sync
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.removals import Decided
from tests.unit.hold_deferral_fakes import Deletes as _Deletes
from tests.unit.hold_deferral_fakes import Records
from tests.unit.hold_deferral_fakes import held_on as _held_on
from tests.unit.hold_deferral_fakes import records as records  # the fixture
from tests.unit.hold_deferral_fakes import retirement as _retirement
from tests.unit.hold_deferral_fakes import run as _pass
from tests.unit.hold_deferral_fakes import source as _source
from tests.unit.hold_deferral_fakes import sync as sync  # the fixture

REMOVED_BY = Decided("source_removed")


def test_retiring_a_held_document_keeps_it(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    deletes = _Deletes({"kb://eng/a.md"})
    monkeypatch.setattr(source_sync.writes, "handle_knowledge_delete", deletes)
    retired = source_sync.retire(_source(), "kb://eng/a.md", decided=Decided("lookup"))
    assert asyncio.run(retired) is False
    assert deletes.deleted == []


def _retire_all_world(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, uris: list[str]
) -> _Deletes:
    deletes = _Deletes(set())
    left = list(uris)

    async def latest(*a: Any, **k: Any) -> None:
        return None

    async def documents(*a: Any, **k: Any) -> list[dict[str, Any]]:
        return [{"source_uri": u, "tags": ["source:weekly"]} for u in uris]

    async def count(*a: Any, **k: Any) -> int:
        return len([u for u in left if u not in deletes.deleted])

    monkeypatch.setattr(source_sync.writes, "handle_knowledge_delete", deletes)
    monkeypatch.setattr(source_sync.store, "latest_source", latest)
    monkeypatch.setattr(source_sync.store, "source_documents", documents)
    monkeypatch.setattr(source_sync.store, "count_documents", count)
    return deletes


def _pending(monkeypatch: pytest.MonkeyPatch, uris: list[str]) -> list[Any]:
    """The removed source's registry row, pending deletion, and the rows written over it."""
    import contextlib
    import dataclasses

    cleared: list[Any] = []
    row = dataclasses.replace(_source(), active=False, pending_delete=True)

    async def latest(*a: Any, **k: Any) -> Any:
        return row

    async def insert_source(src: Any) -> None:
        cleared.append(src)

    @contextlib.asynccontextmanager
    async def lease(*a: Any, **k: Any) -> Any:
        yield

    monkeypatch.setattr(source_sync.store, "insert_source", insert_source)
    monkeypatch.setattr(source_sync.source_ops, "sources_lease", lease)
    monkeypatch.setattr(source_sync.store, "latest_source", latest)
    return cleared


def test_a_removed_sources_held_documents_stay_deferred(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    uris = [f"kb://eng/{n}.md" for n in "abcde"]
    deletes = _retire_all_world(sync, monkeypatch, uris)
    sync["held"] = _held_on(uris[1], uris[3])
    cleared = _pending(monkeypatch, uris)
    result = source_sync.PassResult()
    asyncio.run(source_sync._retire_all(_source(), _pass(), result))
    assert result.retired == 3 and result.deferred == 2
    assert deletes.deleted == [uris[0], uris[2], uris[4]]
    (call,) = records.deferrals
    assert call["cause"] == "source_retired" and call["docs"] == {uris[1]: (7,), uris[3]: (7,)}
    assert call["decided"] == REMOVED_BY
    # only held documents are left: the request is done, the records run on release
    assert [c.pending_delete for c in cleared] == [False]


def test_a_removed_source_with_unheld_documents_left_stays_pending(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    uris = [f"kb://eng/{n}.md" for n in "abc"]
    deletes = _retire_all_world(sync, monkeypatch, uris)
    deletes.held = {uris[2]}  # refused: a hold landed after the read
    sync["held"] = _held_on(uris[1])
    cleared = _pending(monkeypatch, uris)
    asyncio.run(source_sync._retire_all(_source(), _pass(), source_sync.PassResult()))
    assert cleared == []


def test_a_held_document_already_deferred_is_not_deferred_again(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    uris = ["kb://eng/a.md"]
    _retire_all_world(sync, monkeypatch, uris)
    sync["held"] = _held_on(uris[0])
    _pending(monkeypatch, uris)
    records.add(uris[0], "source_retired")
    result = source_sync.PassResult()
    asyncio.run(source_sync._retire_all(_source(), _pass(), result))
    assert records.deferrals == [] and result.deferred == 0


def test_a_removed_sources_deferrals_spend_the_pass_and_the_next_pass_writes_the_rest(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    uris = [f"kb://eng/{n:04}.md" for n in range(2500)]
    _retire_all_world(sync, monkeypatch, uris)
    sync["held"] = _held_on(*uris)
    cleared = _pending(monkeypatch, uris)
    first, run = source_sync.PassResult(), _pass(left=1200)
    asyncio.run(source_sync._retire_all(_source(), run, first))
    # One document a deferral: 1,000 then 200, and the request stays until all are written.
    assert [len(c["docs"]) for c in records.deferrals] == [1000, 200]
    assert first.deferred == 1200 and run.left == 0 and first.cut and cleared == []
    second = source_sync.PassResult()
    asyncio.run(source_sync._retire_all(_source(), _pass(left=5000), second))
    assert second.deferred == 1300 and not second.cut
    assert sorted(u for c in records.deferrals for u in c["docs"]) == uris
    assert [c.pending_delete for c in cleared] == [False]


def test_unread_holds_retire_nothing_of_a_removed_source(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    deletes = _retire_all_world(sync, monkeypatch, ["kb://eng/a.md"])
    sync["held"] = None
    result = source_sync.PassResult()
    asyncio.run(source_sync._retire_all(_source(), _pass(), result))
    assert (result.retired, deletes.deleted) == (0, [])


def _absent_world(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> tuple[_Deletes, list[str]]:
    deletes = _Deletes(set())
    asked: list[str] = []
    monkeypatch.setattr(source_sync.writes, "handle_knowledge_delete", deletes)
    return deletes, asked


def _read_every_copy() -> source_sync.TurnResult:
    """A turn that read every copy, which absence is found in."""
    return source_sync.TurnResult(
        copies=[
            {"source_uri": "kb://eng/held.md", "file_id": "f-held"},
            {"source_uri": "kb://eng/free.md", "file_id": "f-free"},
        ]
    )


def test_a_deferred_held_document_missing_from_the_listing_is_never_looked_up(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    deletes, asked = _absent_world(sync, monkeypatch)
    sync["held"] = _held_on("kb://eng/held.md")
    records.add("kb://eng/held.md", "store_retired")

    async def gone(file_id: str) -> bool:
        asked.append(file_id)
        return True

    turn = _read_every_copy()
    asyncio.run(source_sync.retire_absent(_source(), {}, gone, _pass(), turn))
    assert asked == ["f-free"]
    assert deletes.deleted == ["kb://eng/free.md"]
    assert turn.removed == 1


def test_a_deferred_document_held_by_another_source_tag_is_never_looked_up(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    """A hold on another source covers a document by its head's tags, which the
    listing's rows do not carry: they are read once, for every absent document."""
    deletes, asked = _absent_world(sync, monkeypatch)
    sync["held"] = HeldSet({"board": (9,)}, {})
    records.add("kb://eng/held.md", "store_retired")
    heads: list[list[str]] = []

    async def source_tags_of(org: str, ns: str, uris: list[str]) -> dict[str, Any]:
        heads.append(list(uris))
        names = {"kb://eng/held.md": {"weekly", "board"}, "kb://eng/free.md": {"weekly"}}
        return {u: (frozenset(names[u]), "") for u in uris}

    async def gone(file_id: str) -> bool:
        asked.append(file_id)
        return True

    monkeypatch.setattr(legal_holds.store, "source_tags_of", source_tags_of)
    asyncio.run(source_sync.retire_absent(_source(), {}, gone, _pass(), _read_every_copy()))
    assert heads == [["kb://eng/held.md", "kb://eng/free.md"]]
    assert (asked, deletes.deleted) == (["f-free"], ["kb://eng/free.md"])


def test_unread_holds_retire_nothing_absent_from_the_listing(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    deletes, asked = _absent_world(sync, monkeypatch)
    sync["held"] = None

    async def gone(file_id: str) -> bool:
        asked.append(file_id)
        return True

    asyncio.run(source_sync.retire_absent(_source(), {}, gone, _pass(), _read_every_copy()))
    assert (asked, deletes.deleted) == ([], [])


@pytest.mark.parametrize("unreadable", [False, True], ids=["held", "unreadable"])
def test_retire_listed_deletes_only_what_no_hold_covers(
    monkeypatch: pytest.MonkeyPatch, unreadable: bool
) -> None:
    sent: list[list[str]] = []

    async def held_documents(org: str, ns: str, uris: list[str]) -> dict[str, tuple[int, ...]]:
        if unreadable:
            raise HoldsUnreadable("ReadTimeout")
        return {"kb://eng/b.md": (7,)}

    async def bulk_delete(input: Any, *, review_route: str = "") -> None:
        sent.append(list(input.source_uris))

    async def nothing(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(source_retirements.writes, "handle_knowledge_bulk_delete", bulk_delete)
    monkeypatch.setattr(source_retirements.audit, "emit", nothing)
    uris = ["kb://eng/a.md", "kb://eng/b.md", "kb://eng/c.md"]
    asyncio.run(source_retirements.retire_listed(_retirement(), uris, decided=REMOVED_BY))
    assert sent == ([] if unreadable else [["kb://eng/a.md", "kb://eng/c.md"]])


def test_retire_listed_keeps_every_copy_when_a_hold_lands_after_the_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audited: list[Any] = []

    async def held_documents(*a: Any, **k: Any) -> dict[str, tuple[int, ...]]:
        return {}

    async def bulk_delete(input: Any, *, review_route: str = "") -> None:
        raise LegalHoldError("held", held=list(input.source_uris)[:1], held_count=1)

    async def emit(*a: Any, **k: Any) -> None:
        audited.append(a)

    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(source_retirements.writes, "handle_knowledge_bulk_delete", bulk_delete)
    monkeypatch.setattr(source_retirements.audit, "emit", emit)
    asyncio.run(
        source_retirements.retire_listed(_retirement(), ["kb://eng/a.md"], decided=REMOVED_BY)
    )
    assert audited == []
