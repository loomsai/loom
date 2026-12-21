"""The in-process loom.memory (`tests.unit.memory_store`) answers the bulk key read as the
ClickHouse statement does: 'high' rows left out on request, a 'high' row past its
retention window left out of a read that is not strong, and a body total past the
budget raised as TimeoutError."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as mr
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import write as write_mod
from tests.unit.memory_store import MemoryStore, wire_memory_store

IDENTITY = mr.Identity(org="o", namespace="n", agent="a", user_id="-", session_id="-")


@pytest.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> MemoryStore:
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)
    for key in ("plain", "high"):
        await write_mod.handle_memory_set(
            MemorySetInput(**IDENTITY.model_dump(), memory_key=key, value=key, classify=False)
        )
    return store


def _mark_high(store: MemoryStore, **columns: Any) -> None:
    """The head of `high` as a 'high' row, with `columns` set on it."""
    head = store.head(memory_key="high", agent="a")
    assert head is not None
    head.update(sensitivity="high", **columns)


async def _keys(store: MemoryStore, **kw: Any) -> list[str]:
    rows = await store.get_many_by_keys(IDENTITY, ["plain", "high"], scope=WHOLE_NAMESPACE, **kw)
    return [r.memory_key for r in rows]


async def test_the_bulk_read_keeps_the_bounds_the_statement_keeps(store: MemoryStore) -> None:
    """Fails when the fake serves a 'high' row the statement leaves out, with a naive or an
    aware expiry, or ignores the body budget."""
    _mark_high(store)
    assert await _keys(store) == ["plain", "high"]
    assert await _keys(store, exclude_high_sensitivity=True) == ["plain"]
    _mark_high(store, expires_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1))
    assert await _keys(store) == ["plain"]
    _mark_high(store, expires_at=datetime.now(UTC) - timedelta(seconds=1))
    assert await _keys(store) == ["plain"]
    assert await _keys(store, strong=True) == ["plain", "high"]
    with pytest.raises(TimeoutError):
        await _keys(store, strong=True, max_value_chars=5)
