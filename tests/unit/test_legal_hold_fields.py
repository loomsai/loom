"""`on_hold`, `hold_ids` and `documents_on_hold`: answered to a namespace admin, left out
of anyone else's answer, and never a reason for a read to fail."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.knowledge.api.models_knowledge import KnowledgeGetOutput
from server.knowledge.api.models_sources import KnowledgeSourceDocument
from server.knowledge.app import legal_holds
from server.knowledge.store import legal_holds as store
from tests.unit.legal_holds_fake import NS, ORG, HoldsWorld
from tests.unit.legal_holds_fake import world as world  # the fixture


@pytest.fixture
def held(world: HoldsWorld) -> HoldsWorld:
    world.seed(7, ("source", "a"))
    world.seed(9, ("document", "docs://b/1"))
    return world


def _rows() -> list[Any]:
    return [
        SimpleNamespace(
            namespace=NS, source_uri="docs://a/1", tags=["source:a"], on_hold=None, hold_ids=None
        ),
        SimpleNamespace(
            namespace=NS, source_uri="docs://b/1", tags=["source:b"], on_hold=None, hold_ids=None
        ),
        SimpleNamespace(
            namespace=NS, source_uri="docs://c/1", tags=[], on_hold=None, hold_ids=None
        ),
    ]


def test_an_admin_reads_which_documents_are_held(held: HoldsWorld) -> None:
    rows = _rows()
    asyncio.run(legal_holds.fill_document_rows(ORG, rows))
    assert [(r.on_hold, r.hold_ids) for r in rows] == [
        (True, ["H-7"]),
        (True, ["H-9"]),
        (False, []),
    ]


def test_anyone_else_reads_no_field(held: HoldsWorld) -> None:
    held.admin = False
    rows = _rows()
    asyncio.run(legal_holds.fill_document_rows(ORG, rows))
    assert all(r.on_hold is None and r.hold_ids is None for r in rows)


def test_unread_holds_leave_the_fields_out(held: HoldsWorld) -> None:
    held.unreadable = True
    rows = _rows()
    asyncio.run(legal_holds.fill_document_rows(ORG, rows))
    assert all(r.on_hold is None for r in rows)


def _other(uri: str, *tags: str) -> Any:
    return SimpleNamespace(
        namespace="other", source_uri=uri, tags=list(tags), on_hold=None, hold_ids=None
    )


def test_a_page_of_several_namespaces_reads_their_holds_at_once(held: HoldsWorld) -> None:
    held.seed(3, ("source", "a"), ns="other")
    rows = [*_rows(), _other("docs://o/1", "source:a")]
    asyncio.run(legal_holds.fill_document_rows(ORG, rows))
    assert held.active_reads == [[NS, "other"]]
    assert (rows[0].hold_ids, rows[-1].hold_ids) == (["H-7"], ["H-3"])


def test_a_namespace_past_the_hold_limit_leaves_only_its_fields_out(held: HoldsWorld) -> None:
    for n in range(10, 211):
        held.seed(n, ("document", f"docs://x/{n}"), ns="other")
    rows = [*_rows(), _other("docs://o/1")]
    asyncio.run(legal_holds.fill_document_rows(ORG, rows))
    assert rows[0].on_hold is True and rows[-1].on_hold is None


def test_a_source_reads_its_holds_and_documents(
    held: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def counts(org: str, namespaces: list[str]) -> dict[tuple[str, str], int]:
        return {(NS, "source:a"): 31}

    monkeypatch.setattr(store, "on_hold_by_source", counts)
    held.defer("docs://a/1", "a", "source_retired")
    held.defer("docs://a/2", "a", "retention")
    held.defer("docs://a/3", "a", "retention")
    entries = [SimpleNamespace(name="a"), SimpleNamespace(name="b")]
    asyncio.run(legal_holds.fill_sources(ORG, NS, entries))
    assert vars(entries[0]) == {
        "name": "a",
        "on_hold": True,
        "hold_ids": ["H-7"],
        "documents_on_hold": 31,
        "deferred_deletions": {"retention": 2, "source_retired": 1},
    }
    assert vars(entries[1]) == {
        "name": "b",
        "on_hold": False,
        "hold_ids": [],
        "documents_on_hold": 0,
        "deferred_deletions": {},
    }


def test_an_unread_deferred_count_is_left_out(
    held: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(org: str, namespaces: list[str]) -> dict[tuple[str, str, str], int]:
        raise ConnectionError

    monkeypatch.setattr(store, "deferred_counts", down)
    entries = [SimpleNamespace(name="a")]
    asyncio.run(legal_holds.fill_sources(ORG, NS, entries))
    assert entries[0].on_hold is True and entries[0].deferred_deletions is None


def test_an_unread_count_is_left_out_not_zero(
    held: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(org: str, namespaces: list[str]) -> dict[tuple[str, str], int]:
        raise ConnectionError

    monkeypatch.setattr(store, "on_hold_by_source", down)
    entries = [SimpleNamespace(name="a")]
    asyncio.run(legal_holds.fill_sources(ORG, NS, entries))
    assert entries[0].on_hold is True and entries[0].documents_on_hold is None


def test_the_wire_leaves_out_fields_nobody_set() -> None:
    doc = KnowledgeSourceDocument(
        source_uri="docs://a/1", title="A", source_revision="r1", ingested_at="2026-12-03"
    )
    assert "on_hold" not in doc.model_dump() and "hold_ids" not in doc.model_dump()
    doc.on_hold, doc.hold_ids = True, ["H-7"]
    assert doc.model_dump()["hold_ids"] == ["H-7"]
    get = KnowledgeGetOutput(found=False, source_uri="docs://a/1")
    assert "on_hold" not in get.model_dump() and "hold_ids" not in get.model_dump()
    get.on_hold, get.hold_ids = False, []
    assert get.model_dump()["on_hold"] is False
