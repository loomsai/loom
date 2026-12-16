"""The SDK's document writes pass a document's description, source link and source
date: `knowledge.add` and `knowledge.upsert` take each as an argument sent only when
given, and a `knowledge.bulk_add` entry carries them as it is given."""

from __future__ import annotations

import functools
import json
from typing import Any

import httpx
import pytest
from loom import Agent, SyncAgent

LINK = "https://pages.example.com/page-1?tab=2"
DATE = "2024-05-01T12:00:00+02:00"


@pytest.fixture
def bodies(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Each op the SDK posts with its JSON body, answered 200."""
    sent: list[tuple[str, dict[str, Any]]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        sent.append((req.url.path.removeprefix("/v1/"), dict(json.loads(req.content))))
        return httpx.Response(200, json={"doc_id": "d", "written": []})

    for client in (httpx.AsyncClient, httpx.Client):
        monkeypatch.setattr(
            httpx,
            client.__name__,
            functools.partial(client, transport=httpx.MockTransport(handle)),
        )
    return sent


def _agent(cls: Any = Agent) -> Any:
    return cls("acme", "support", "a", base_url="http://loom.test", api_key="k", auto_run=False)


async def test_add_upsert_and_bulk_add_pass_the_link_and_the_date(
    bodies: list[tuple[str, dict[str, Any]]],
) -> None:
    """Fails when a helper drops either field, renames one, or sends one a caller did
    not give: an upsert without them must reach the server without them, which clears
    what the document held."""
    entries = [
        {"content": "alpha", "source_uri": "a", "source_link": LINK, "source_modified_at": DATE},
        {"content": "beta", "source_uri": "b"},
    ]
    async with _agent() as a:
        await a.knowledge.add("text", source_uri="u", source_link=LINK, source_modified_at=DATE)
        await a.knowledge.upsert("text", source_uri="u", source_link=LINK, source_modified_at=DATE)
        await a.knowledge.bulk_add(entries)
        await a.knowledge.add("text", source_uri="u")
        await a.knowledge.upsert("text", source_uri="u", source_modified_at=DATE)
    fields = {"source_link", "source_modified_at"}
    sent = [(op, {k: v for k, v in body.items() if k in fields}) for op, body in bodies]
    assert sent == [
        ("knowledge.add", {"source_link": LINK, "source_modified_at": DATE}),
        ("knowledge.upsert", {"source_link": LINK, "source_modified_at": DATE}),
        ("knowledge.bulk_add", {}),
        ("knowledge.add", {}),
        ("knowledge.upsert", {"source_modified_at": DATE}),
    ]
    assert bodies[2][1]["entries"] == entries


async def test_add_and_upsert_send_the_description_only_when_given(
    bodies: list[tuple[str, dict[str, Any]]],
) -> None:
    """Fails when either write drops the description, or sends one the caller did not
    give; an empty one is sent, since the caller gave it."""
    async with _agent() as a:
        await a.knowledge.add("text", source_uri="u", description="Read me first.")
        await a.knowledge.upsert("text", source_uri="u", description="")
        await a.knowledge.add("text", source_uri="u")
        await a.knowledge.upsert("text", source_uri="u")
    sent = [(op, {k: v for k, v in body.items() if k == "description"}) for op, body in bodies]
    assert sent == [
        ("knowledge.add", {"description": "Read me first."}),
        ("knowledge.upsert", {"description": ""}),
        ("knowledge.add", {}),
        ("knowledge.upsert", {}),
    ]


def test_the_sync_agent_passes_both_too(bodies: list[tuple[str, dict[str, Any]]]) -> None:
    with _agent(SyncAgent) as a:
        a.knowledge.upsert("text", source_uri="u", source_link=LINK, source_modified_at=DATE)
    [(op, body)] = bodies
    assert op == "knowledge.upsert"
    assert (body["source_link"], body["source_modified_at"]) == (LINK, DATE)
