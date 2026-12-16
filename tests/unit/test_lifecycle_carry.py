"""`write_versions_by_ids(carry=...)`: a write of a row's state onto active rows mirrors the
carried columns onto the vector rows, which a search reads them from; without `carry` only
a status change is mirrored, as before."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.memory.store import lifecycle
from server.memory.store.rows import MemoryRow
from tests.unit.memory_store import heads_from

TAGS = ["kind-status:refuted", "kind-status-by:exp:A"]


def _row(mid: str) -> MemoryRow:
    return MemoryRow(
        memory_id=mid,
        org="o",
        namespace="n",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key=f"k-{mid}",
        memory_type="hypothesis",
        value="The cache is cold",
        version=1,
        confidence=1.0,
        pinned=False,
        expires_at=None,
        created_at=datetime(2026, 12, 1),
    )


@pytest.fixture
def mirrored(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], tuple[str, ...]]]:
    """Each mirror call's (memory ids, carry), over a store that writes every row."""
    calls: list[tuple[list[str], tuple[str, ...]]] = []

    async def _get(mid: str, **_: Any) -> MemoryRow:
        return _row(mid)

    async def _insert(*_: Any, **__: Any) -> None:
        return None

    async def _mirror(rows: list[dict[str, Any]], **kw: Any) -> int:
        calls.append(([str(r["memory_id"]) for r in rows], kw["carry"]))
        return len(rows)

    monkeypatch.setattr(lifecycle, "heads_by_ids", heads_from(_get))
    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", _insert)
    monkeypatch.setattr(lifecycle, "mirror_status_to_embeddings", _mirror)
    return calls


async def test_write_versions_by_ids_mirrors_tags_when_asked(mirrored: list[Any]) -> None:
    written = await lifecycle.write_versions_by_ids(
        "o",
        ["m1", "m2"],
        lambda _e: {"tags": TAGS},
        ch=object(),
        namespace="n",
        carry=("tags", "memory_type"),
    )
    assert written == 2
    assert mirrored == [(["m1", "m2"], ("tags", "memory_type"))]


async def test_without_carry_only_status_changes_mirror(mirrored: list[Any]) -> None:
    def _update(existing: MemoryRow) -> dict[str, Any]:
        return {"tags": TAGS, "status": "superseded" if existing.memory_id == "m2" else "active"}

    written = await lifecycle.write_versions_by_ids(
        "o", ["m1", "m2"], _update, ch=object(), namespace="n"
    )
    assert written == 2
    assert mirrored == [(["m2"], ())]
    mirrored.clear()
    await lifecycle.write_versions_by_ids(
        "o", ["m1"], lambda _e: {"tags": TAGS}, ch=object(), namespace="n"
    )
    assert mirrored == []
