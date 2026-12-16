"""`collection.list` says whether the caller took each collection up, from one take-up
read of the page with visits counted, run beside the labels read, where the knowledge
fan-out reads the collection's kind; null where it does not, or when the read fails."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.api.models_collections import CollectionListInput
from server.identity.app import collections, namespace_membership
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings

_PAGE = ["col-a", "col-b", "col-me-0123456789abcdef01234567"]


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], list[str]]]:
    """Every collection of `_PAGE` readable as a viewer; the take-up calls recorded."""

    async def tree(_org: str) -> Any:
        return SimpleNamespace(parent=dict.fromkeys(_PAGE, ""))

    async def readable(*_a: Any) -> list[str]:
        return list(_PAGE)

    async def roles(_auth: Any, _org: str, names: list[str]) -> dict[str, Role | None]:
        return dict.fromkeys(names, Role.VIEWER)

    async def labels(_org: str, names: list[str]) -> dict[str, Any]:
        return {}

    calls: list[tuple[list[str], list[str]]] = []

    async def taken_up(org: str, namespaces: Any, **kw: Any) -> list[str]:
        calls.append((list(namespaces), list(kw.get("visited", ()))))
        return ["col-b"]

    monkeypatch.setattr(collections, "current_auth", lambda: object())
    monkeypatch.setattr(collections.sharing, "tree", tree)
    monkeypatch.setattr(collections.sharing, "readable", readable)
    monkeypatch.setattr(collections.sharing, "roles", roles)
    monkeypatch.setattr(collections.namespaces_repo, "labels", labels)
    monkeypatch.setattr(namespace_membership, "taken_up", taken_up)
    return calls


async def _in_sessions() -> dict[str, bool | None]:
    out = await collections.handle_collection_list(CollectionListInput(org="o"))
    return {c.namespace: c.in_sessions for c in out.collections}


async def test_one_take_up_read_with_visits_decides_the_page(
    listed: list[tuple[list[str], list[str]]],
) -> None:
    """Fails when the page is judged one collection at a time, without its visits, or a
    collection the read did not answer reads as taken up."""
    assert await _in_sessions() == {"col-a": False, "col-b": True, _PAGE[2]: False}
    assert listed == [(_PAGE, _PAGE)]


async def test_the_take_up_read_runs_beside_the_labels_read(
    monkeypatch: pytest.MonkeyPatch, listed: list[tuple[list[str], list[str]]]
) -> None:
    """Fails when the take-up read waits for the labels read: the list has an 80 ms
    budget and the take-up read needs only the names."""
    began = asyncio.Event()

    async def taken_up(org: str, namespaces: Any, **kw: Any) -> list[str]:
        began.set()
        return ["col-a"]

    async def labels(_org: str, names: list[str]) -> dict[str, Any]:
        await asyncio.wait_for(began.wait(), 5)
        return {}

    monkeypatch.setattr(collections.namespaces_repo, "labels", labels)
    monkeypatch.setattr(namespace_membership, "taken_up", taken_up)
    assert await _in_sessions() == {"col-a": True, "col-b": False, _PAGE[2]: False}


async def test_a_kind_the_fan_out_does_not_read_answers_null(
    monkeypatch: pytest.MonkeyPatch, listed: list[tuple[list[str], list[str]]]
) -> None:
    """Fails when a collection answers true or false on a deployment whose knowledge
    fan-out never reads its kind: no hook would read it whatever the caller did."""
    monkeypatch.setattr(settings, "knowledge_search_fanout_kinds", "memory,personal")
    assert await _in_sessions() == {"col-a": None, "col-b": None, _PAGE[2]: False}
    assert listed == [([_PAGE[2]], [_PAGE[2]])]
    monkeypatch.setattr(settings, "knowledge_search_fanout_kinds", "memory")
    assert await _in_sessions() == dict.fromkeys(_PAGE)
    assert len(listed) == 1


async def test_a_failed_read_answers_null_and_is_noted(
    monkeypatch: pytest.MonkeyPatch, listed: list[tuple[list[str], list[str]]]
) -> None:
    """Fails when the list fails with the take-up read, or answers a state it did not
    read, or carries no note."""

    async def down(*_a: Any, **_k: Any) -> list[str]:
        raise RuntimeError("clickhouse down")

    monkeypatch.setattr(namespace_membership, "taken_up", down)
    degradations.begin()
    assert await _in_sessions() == dict.fromkeys(_PAGE)
    assert "collection.list: in_sessions_unread (RuntimeError)" in degradations.current()
