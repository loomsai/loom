"""memory.ask reads the deployment's default namespace scope once: the searches that
widen its pool carry the scope its first search settled."""

from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.memory.api.models_search import MemorySearchInput
from server.memory.app.ask import pool
from server.settings import settings

COMPOUND = "How many cats do I have? Additionally, how many dogs do I have?"


@pytest.mark.parametrize(
    ("asked", "sent"), [(None, [None, "all_mine"]), ("this", ["this", "this"])]
)
async def test_the_widening_searches_read_the_scope_the_first_search_settled(
    monkeypatch: pytest.MonkeyPatch, asked: str | None, sent: list[str | None]
) -> None:
    """Fails when the search of the second part of a compound question is sent with no
    scope: it then reads the deployment default again, which here changed after the
    first search settled it, and one ask pools rows of two scopes."""
    default = ["all_mine"]
    scopes: list[str | None] = []

    async def _search(search_input: MemorySearchInput) -> NS:
        scopes.append(search_input.namespace_scope)
        settled = search_input.model_copy(
            update={"namespace_scope": search_input.namespace_scope or default[0]}
        )
        default[0] = "this"  # the default changes once the first search settled
        return NS(results=[], _settled_input=settled)

    async def _no_masks(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search)
    monkeypatch.setattr(pool, "superseded_rows_for_pool", _no_masks)
    run = pool._AskRun(
        search_input=MemorySearchInput(
            org="o", namespace="ns", query=COMPOUND, namespace_scope=asked
        ),
        question=COMPOUND,
        settings=settings,
        target_k=10,
        window=10,
        recency_weight=0.0,
    )
    await pool._retrieve(run)
    await pool._widen_by_question(run, llm=None, llm_cheap=None, decompose=None)
    assert scopes == sent
