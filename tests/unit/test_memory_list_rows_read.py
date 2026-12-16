"""A list page says how many rows it read, so a client pages past the rows it left out:
one the authority dropped, or one whose listed version was gone before its value was read."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryListInput
from server.memory.app import query as mq
from server.memory.store.rows import MemoryRow


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A namespace of five rows whose version does not move, whose rows no instruction
    file names."""

    async def nsv(org: str, ns: str) -> int:
        return 0

    async def count(identity: Any, **k: Any) -> int:
        return 5

    async def no_refs(input: Any, sha256_by_id: dict[str, str]) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(memory_repo, "namespace_version", nsv)
    monkeypatch.setattr(memory_repo, "count_by_namespace", count)
    monkeypatch.setattr(mq, "_instruction_refs", no_refs)
    mq.reset_list_counts_cache()


@pytest.mark.asyncio
async def test_a_page_of_dropped_rows_still_says_how_many_it_read(
    monkeypatch: pytest.MonkeyPatch, counted: None
) -> None:
    async def listed(*a: Any, **k: Any) -> list[Any]:
        # one more than asked: more rows exist
        return [SimpleNamespace(value_unread=False)] * (k["limit"])

    async def served(rows: list[Any]) -> list[Any]:
        return []  # every row of the page was deleted or rewritten, not yet published

    monkeypatch.setattr(memory_repo, "list_by_namespace", listed)
    monkeypatch.setattr(memory_repo, "served_rows", served)
    out = await mq._handle_memory_list(
        MemoryListInput(org="o", namespace="n", agent="*", limit=2, offset=2)
    )
    assert (out.entries, out.truncated, out.rows_read) == ([], True, 2)


def _row(key: str, version: int, value: Any, *, value_unread: bool = False) -> MemoryRow:
    return MemoryRow(
        org="o",
        namespace="n",
        agent="bot",
        user_id="-",
        session_id="-",
        memory_id=f"00000000-0000-4000-8000-{version:012d}",
        memory_key=key,
        value=value,
        memory_type="semantic",
        confidence=1.0,
        version=version,
        created_at=datetime(2026, 9, 1),
        expires_at=None,
        pinned=False,
        value_unread=value_unread,
    )


@pytest.mark.asyncio
async def test_a_row_whose_value_was_not_read_is_left_out_of_the_located_page(
    monkeypatch: pytest.MonkeyPatch, counted: None
) -> None:
    """Three rows located for a page of two, the second not read by the fetch: the page
    serves the first alone and stays the located page, cut after two rows read. Fails
    when the unread row is served with a null value, when it is taken out before
    `rows_read`, or when the row past the limit is served in its place. The authority's
    check is handed the rows that were read."""
    checked: list[list[str]] = []

    async def listed(*a: Any, **k: Any) -> list[MemoryRow]:
        assert k["limit"] == 3
        return [
            _row("a", 30, "value of a"),
            _row("b", 20, None, value_unread=True),
            _row("c", 10, "value of c"),
        ]

    async def served(rows: list[MemoryRow]) -> list[MemoryRow]:
        checked.append([r.memory_key for r in rows])
        return rows

    async def overlay(rows: list[MemoryRow], **k: Any) -> list[MemoryRow]:
        return rows

    monkeypatch.setattr(memory_repo, "list_by_namespace", listed)
    monkeypatch.setattr(memory_repo, "served_rows", served)
    monkeypatch.setattr(memory_repo, "overlay_usage_totals_many", overlay)
    out = await mq._handle_memory_list(MemoryListInput(org="o", namespace="n", agent="*", limit=2))
    assert [(e.memory_key, e.value) for e in out.entries] == [("a", "value of a")]
    assert (out.truncated, out.rows_read) == (True, 2)
    assert checked == [["a"]]


@pytest.mark.asyncio
async def test_a_row_read_with_no_value_is_served(
    monkeypatch: pytest.MonkeyPatch, counted: None
) -> None:
    """A stored empty value, or the JSON null, reads as no value too. Fails when the
    handler takes a row with no value for one that was not read and leaves it out."""

    async def listed(*a: Any, **k: Any) -> list[MemoryRow]:
        return [_row("empty", 30, None)]

    async def overlay(rows: list[MemoryRow], **k: Any) -> list[MemoryRow]:
        return rows

    monkeypatch.setattr(memory_repo, "list_by_namespace", listed)
    monkeypatch.setattr(memory_repo, "overlay_usage_totals_many", overlay)
    out = await mq._handle_memory_list(MemoryListInput(org="o", namespace="n", agent="*", limit=2))
    assert [(e.memory_key, e.value) for e in out.entries] == [("empty", None)]
    assert (out.truncated, out.rows_read) == (False, 1)
