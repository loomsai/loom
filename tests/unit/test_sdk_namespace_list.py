"""`agent.namespaces.list` reads one page of namespace.list and hands back its cursor and
its `degraded` notes."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest


class _Pages:
    """A transport answering namespace.list from `pages`, one per call, recording each body."""

    def __init__(self, *pages: dict[str, Any]) -> None:
        self.pages = list(pages)
        self.bodies: list[dict[str, Any]] = []

    async def post(self, path: str, payload: dict[str, Any], *a: Any, **k: Any) -> Any:
        assert path == "/v1/namespace.list"
        self.bodies.append(dict(payload))
        return self.pages.pop(0)


def _client(transport: _Pages) -> Any:
    from loom.namespace import NamespaceClient

    agent: Any = SimpleNamespace(org="o", namespace="ns", transport=transport)
    return NamespaceClient(agent)


async def test_a_page_carries_its_cursor_and_the_next_call_sends_it() -> None:
    transport = _Pages(
        {"rows": [{"namespace": "a"}], "next_cursor": "k1", "truncated": True},
        {"rows": [{"namespace": "b"}], "next_cursor": None, "truncated": False},
    )
    client = _client(transport)
    first = await client.list(limit=1)
    last = await client.list(limit=1, cursor=first.next_cursor)
    assert (first, first.next_cursor) == ([{"namespace": "a"}], "k1")
    assert (last, last.next_cursor) == ([{"namespace": "b"}], None)
    assert [b.get("cursor") for b in transport.bodies] == [None, "k1"]


async def test_a_page_carries_the_notes_of_its_answer() -> None:
    """An answer given with the restricted set unread holds no row and says so under
    `degraded`: the page carries the note. A page whose answer holds none carries none."""
    transport = _Pages(
        {
            "rows": [],
            "next_cursor": None,
            "truncated": False,
            "degraded": ["identity: restricted_unread"],
        },
        {"rows": [{"namespace": "a"}], "next_cursor": None, "truncated": False},
    )
    client = _client(transport)
    unread = await client.list()
    whole = await client.list()
    assert (unread, unread.degraded) == ([], ("identity: restricted_unread",))
    assert (whole, whole.degraded) == ([{"namespace": "a"}], ())


async def test_a_server_that_ignores_the_cursor_is_refused() -> None:
    from loom.errors import LoomError

    transport = _Pages({"rows": [{"namespace": "a"}], "ignored_args": ["cursor"]})
    with pytest.raises(LoomError):
        await _client(transport).list(cursor="k1")
