"""memory.promote names its copy's source by the row it read, the identity an erasure
finds the copy by, and takes that row for the same head when it reads it again."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory import store as memory_repo
from server.memory.api.models_lifecycle import MemoryPromoteInput
from server.memory.app import promote
from server.memory.store import MemoryRow, shared
from server.memory.store.rows import _hydrate, identity_key


async def _promoted(monkeypatch: pytest.MonkeyPatch, source: MemoryRow) -> list[dict[str, Any]]:
    """The shared rows a promotion of key `k` writes when both of its reads, the lookup
    and the one under the fence, answer `source`."""
    rows: list[dict[str, Any]] = []

    async def _get(*_a: Any, **_k: Any) -> MemoryRow:
        return source

    async def _write(row: dict[str, Any]) -> None:
        rows.append(row)

    async def sources(*args, **kwargs):
        return {identity_key(source): source}

    monkeypatch.setattr(memory_repo, "get_by_key", _get)
    monkeypatch.setattr("server.memory.store.reads.memory_rows_by_identity_keys", sources)
    monkeypatch.setattr(promote, "get_embedder", lambda: None)
    monkeypatch.setattr(shared, "insert_shared_row", _write)
    await promote.handle_memory_promote(
        MemoryPromoteInput(org="o", namespace="n", agent="*", memory_key="k")
    )
    return rows


def _source(**over: Any) -> dict[str, Any]:
    return {
        "memory_id": "11111111-1111-1111-1111-111111111111",
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "alice",
        "session_id": "s1",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": "v",
        "confidence": 1.0,
        "version": 1,
        "pinned": False,
        "created_at": datetime(2026, 9, 12, tzinfo=UTC),
        "expires_at": None,
        **over,
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_blacklisted_values")
async def test_the_copy_names_the_row_it_was_read_from(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lookup by `agent="*"` reads one row; the copy names that row's identity, by
    which an erasure finds it, not the wildcard."""
    rows = await _promoted(monkeypatch, MemoryRow(**_source()))
    assert rows[0]["promoted_from"] == ["o/n/a/alice/s1/k"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_blacklisted_values")
async def test_an_object_whose_rendering_is_not_its_text_is_promoted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the promotion compares the rendering its lookup read with the stored
    text of the head it reads under the fence: a whole float, a null member and an empty
    object member make the two differ, and the promotion is refused as contended."""
    rendered = '{"a":1}'
    head = _hydrate(
        _source(value=rendered, value_text='{"a": 1.0, "b": null, "c": {}}', value_json=rendered)
    )
    rows = await _promoted(monkeypatch, head)
    assert [r["memory_key"] for r in rows] == ["k"]
