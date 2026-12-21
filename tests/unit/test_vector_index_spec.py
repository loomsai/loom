"""One vector index engine for any source table (`server/core/vectors/index`), driven
by the plane's `IndexSpec`.

A defect these fail on: a state statement that names another plane's state table, and
a state statement sent while the indexes are turned off.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from server.core.vectors.index import state
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.settings import settings

OTHER = replace(
    DOCUMENT_INDEX,
    index_table="loom.other_vectors",
    state_table="loom.other_vector_state",
    worker="other_vector_index",
)


def test_another_spec_renders_its_own_state_table() -> None:
    statements = state.sql(OTHER)
    for name, text in statements._asdict().items():
        assert "loom.chunk_vector_state" not in text, name
        assert "loom.other_vector_state" in text, name


class _Recorder:
    """A client that records every statement and answers no row."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        self.sent.append(sql)
        return []

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> dict[str, Any] | None:
        self.sent.append(sql)
        return None


async def test_a_turned_off_index_sends_no_state_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _Recorder()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)
    assert await state.indexed_namespaces(DOCUMENT_INDEX, "o") == frozenset()
    assert await state.index_width(DOCUMENT_INDEX, "o") == 0
    assert ch.sent == []
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    assert await state.indexed_namespaces(DOCUMENT_INDEX, "o") == frozenset()
    assert ch.sent == [state.sql(DOCUMENT_INDEX).state]
