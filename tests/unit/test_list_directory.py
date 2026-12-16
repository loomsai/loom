"""knowledge.list with `delimiter` over a fake store: the folder cursor reads back only for
its folder and namespaces, rows keep path order, `fields` applies, and the listing runs no
mirror leg."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from unittest.mock import ANY

import pytest

from server.core.cursors import encode_bound_cursor
from server.core.errors import CursorOrderChangedError, ValidationError
from server.knowledge.api.models_knowledge import KnowledgeListInput
from server.knowledge.app import (
    copy_freshness,
    document_reads,
    list_directory,
    list_living,
    source_access,
)
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.store import document_parses
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DirectoryEntry
from server.observability.budget_shape import current_budget_shape

AT = datetime(2026, 5, 17, 12, 0, 0)


def _row(namespace: str, uri: str) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "source_uri": uri,
        "title": uri.upper(),
        "tags": [],
        "ingested_at": AT,
        "chunk_count": 2,
        "superseded_at": None,
        "version": 1,
        "content_sha256": f"h-{uri}",
    }


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A folder of `entries` and the rows `rows` holds; `asked` records each read."""
    state: dict[str, Any] = {"entries": [], "rows": {}, "asked": [], "withheld": Withheld()}

    async def entries(org: str, namespaces: list[str], **kw: Any) -> list[DirectoryEntry]:
        state["asked"].append(("entries", namespaces, kw))
        return state["entries"][: kw["limit"]]

    async def rows_at(org: str, addresses: list[tuple[str, str]], **kw: Any) -> list[Any]:
        state["asked"].append(("rows", addresses, kw))
        # Not in the order asked: the listing keeps its own.
        return [state["rows"][a] for a in reversed(addresses) if a in state["rows"]]

    async def withheld(org: str, namespaces: Any, **_: Any) -> Withheld:
        return state["withheld"]

    async def no_mirror_leg(*_: Any, **__: Any) -> Any:
        raise AssertionError("a folder listing runs no mirror leg")

    monkeypatch.setattr(documents_repo, "directory_entries", entries)
    monkeypatch.setattr(documents_repo, "list_rows_at", rows_at)
    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(source_access, "prepare", no_mirror_leg)
    return state


def _input(**fields: Any) -> KnowledgeListInput:
    return KnowledgeListInput(org="acme", namespace="team", delimiter="/", **fields)


async def test_a_cursor_of_the_namespaces_list_with_delimiter_is_another_order(
    store: dict[str, Any],
) -> None:
    """Fails when the cursor of a list of the same namespaces, by time or `stale_since`,
    sent with `delimiter` answers as one nobody issued rather than CURSOR_ORDER_CHANGED."""
    row = {"ingested_at": AT, "dated_at": AT, "namespace": "team", "source_uri": "docs/a.md"}
    by_time = [
        document_reads._list_cursor(row, "acme", ["team"], order)  # type: ignore[arg-type]
        for order in ("ingested", "recent")
    ]
    stale_scope = document_reads._cursor_scope("acme", ["team"], list_living.STALE_SINCE)
    by_staleness = encode_bound_cursor(stale_scope, AT, json.dumps([0, "team", "docs/a.md"]))
    for cursor in (*by_time, by_staleness):
        with pytest.raises(CursorOrderChangedError):
            await document_reads.handle_knowledge_list(_input(cursor=cursor))
    assert store["asked"] == []


async def test_a_directory_cursor_reads_back_only_for_its_prefix_and_namespaces(
    store: dict[str, Any],
) -> None:
    last = DirectoryEntry("team", "docs/adr/", True, 4)
    cursor = list_directory._cursor(last, "acme", "docs/", ["team", "b"])
    assert list_directory._position(cursor, "acme", "docs/", ["b", "team"]) == (
        "team",
        "docs/adr0",
        True,
    )
    for org, prefix, names in (
        ("acme", "docs/adr/", ["team", "b"]),
        ("acme", "docs/", ["team"]),
        ("other", "docs/", ["team", "b"]),
    ):
        with pytest.raises(ValidationError) as raised:
            list_directory._position(cursor, org, prefix, names)
        assert not isinstance(raised.value, CursorOrderChangedError)
    # Nor does it read back as a cursor of a list by time.
    with pytest.raises(ValidationError) as raised:
        await document_reads.handle_knowledge_list(
            KnowledgeListInput(org="acme", namespace="team", cursor=cursor)
        )
    assert not isinstance(raised.value, CursorOrderChangedError)


async def test_rows_keep_path_order_and_drop_an_entry_deleted_between_reads(
    store: dict[str, Any],
) -> None:
    store["entries"] = [
        DirectoryEntry("team", "docs/a.md", False, 1),
        DirectoryEntry("team", "docs/adr/", True, 4),
        DirectoryEntry("team", "docs/b.md", False, 1),
        DirectoryEntry("team", "docs/gone.md", False, 1),
        DirectoryEntry("team", "docs/z.md", False, 1),
    ]
    store["rows"] = {("team", u): _row("team", u) for u in ("docs/a.md", "docs/b.md")}
    held = store["withheld"] = Withheld(unread=frozenset({"team"}))
    out = await document_reads.handle_knowledge_list(
        _input(uri_prefix=["", "docs/"], limit=4, tags=["Keep"], include_superseded=True)
    )
    assert [r.source_uri for r in out.rows] == ["docs/a.md", "docs/b.md"]
    assert [p.model_dump() for p in out.prefixes] == [
        {"namespace": "team", "prefix": "docs/adr/", "documents": 4}
    ]
    (_, names, kw), (_, addresses, rows_kw) = store["asked"]
    assert (names, kw["prefix"], kw["after"], kw["limit"]) == (["team"], "docs/", None, 5)
    assert kw["include_superseded"] and kw["tag_filter"] is not None
    # Withheld copies are left out of the folder's rows and counts in SQL.
    assert kw["exclude"] == held.sql
    assert addresses == [("team", "docs/a.md"), ("team", "docs/b.md"), ("team", "docs/gone.md")]
    assert rows_kw == {"include_superseded": True}
    # The next page starts after the page's last entry, the one deleted since.
    assert list_directory._position(out.next_cursor or "", "acme", "docs/", ["team"]) == (
        "team",
        "docs/gone.md",
        False,
    )
    store["asked"].clear()
    store["entries"] = [DirectoryEntry("team", "docs/z.md", False, 1)]
    store["rows"] = {("team", "docs/z.md"): _row("team", "docs/z.md")}
    last = await document_reads.handle_knowledge_list(
        _input(uri_prefix=["docs/"], limit=4, cursor=out.next_cursor)
    )
    assert store["asked"][0][2]["after"] == ("team", "docs/gone.md", False)
    assert ([r.source_uri for r in last.rows], last.next_cursor) == (["docs/z.md"], None)


async def test_fields_projection_applies_to_folder_rows(store: dict[str, Any]) -> None:
    store["entries"] = [DirectoryEntry("team", "a.md", False, 1)]
    store["rows"] = {("team", "a.md"): _row("team", "a.md")}
    out = await document_reads.handle_knowledge_list(_input(fields=["title"]))
    (row,) = out.model_dump(mode="json")["rows"]
    # Where the text is changed rides whatever `fields` names.
    assert row == {"namespace": "team", "source_uri": "a.md", "title": "A.MD", "text_owner": ANY}
    assert row["text_owner"]["kind"] == "loom"


async def test_folder_rows_carry_their_records_properties_whatever_fields_name(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a folder row leaves out the properties of its current parse record, or
    the listing asks for a record by anything but the row's hash and version."""
    store["entries"] = [DirectoryEntry("team", u, False, 1) for u in ("a.md", "b.md")]
    store["rows"] = {("team", u): _row("team", u) for u in ("a.md", "b.md")}
    asked: list[dict[tuple[str, str], tuple[str, int]]] = []

    async def page_parses(org: str, heads: Any, *, warnings: bool) -> document_parses.PageParses:
        asked.append(dict(heads))
        return document_parses.PageParses(properties={("team", "a.md"): {"status": "draft"}})

    monkeypatch.setattr(document_parses, "page_parses", page_parses)
    out = await document_reads.handle_knowledge_list(_input(fields=["title"]))
    assert asked == [{("team", "a.md"): ("h-a.md", 1), ("team", "b.md"): ("h-b.md", 1)}]
    titled = {"namespace": "team", "source_uri": "a.md", "title": "A.MD", "text_owner": ANY}
    assert out.model_dump(mode="json")["rows"] == [
        {**titled, "properties": {"status": "draft"}},
        {**titled, "source_uri": "b.md", "title": "B.MD"},
    ]


async def test_the_listing_notes_its_budget_shape_and_runs_no_mirror_leg(
    store: dict[str, Any],
) -> None:
    out = await document_reads.handle_knowledge_list(_input())
    assert (out.rows, out.prefixes, out.next_cursor) == ([], [], None)
    assert current_budget_shape() == list_directory.DIRECTORY_SHAPE == "directory"
    # An empty folder: no address to read by key.
    assert [step for step, *_ in store["asked"]] == ["entries", "rows"]
    assert store["asked"][1][1] == []
