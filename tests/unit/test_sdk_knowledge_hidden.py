"""The SDK's knowledge reads send `include_hidden` only when it is set, and a search hit
carries `hidden`, why the original file hid its text.

A defect these fail on: a verb that drops `include_hidden`, sends it when the caller did
not (a server a release behind would name it in `ignored_args`), or a `SearchHit` that
reads a labelled hidden slide as visible text."""

from __future__ import annotations

import functools
import json
from typing import Any

import httpx
import pytest
from loom import Agent

ANSWERS: dict[str, dict[str, Any]] = {
    "knowledge.search": {
        "results": [
            {
                "source_uri": "deck.pptx",
                "chunk_idx": 3,
                "content": "Speaker notes.",
                "tags": [],
                "distance": 0.2,
                "similarity": 0.8,
                "hidden": "hidden_slide",
            },
            {
                "source_uri": "guide.md",
                "chunk_idx": 0,
                "content": "Visible text.",
                "tags": [],
                "distance": 0.3,
                "similarity": 0.7,
            },
        ]
    },
    "knowledge.get": {"found": True, "source_uri": "guide.md", "content": "Visible text."},
    "knowledge.grep": {"lines": [], "truncated": False, "scanned_documents": 1},
}


@pytest.fixture
def bodies(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Each op the SDK posts with its JSON body, answered from ANSWERS."""
    sent: list[tuple[str, dict[str, Any]]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        op = req.url.path.removeprefix("/v1/")
        sent.append((op, dict(json.loads(req.content))))
        return httpx.Response(200, json=ANSWERS[op])

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    return sent


def _agent() -> Agent:
    return Agent("acme", "support", "a", base_url="http://loom.test", api_key="k", auto_run=False)


async def test_include_hidden_is_sent_only_when_set(
    bodies: list[tuple[str, dict[str, Any]]],
) -> None:
    async with _agent() as a:
        for include_hidden in (False, True):
            await a.knowledge.search("notes", include_hidden=include_hidden)
            await a.knowledge.get("guide.md", include_hidden=include_hidden)
            await a.knowledge.grep("notes", include_hidden=include_hidden)
    assert [(op, body.get("include_hidden")) for op, body in bodies] == [
        ("knowledge.search", None),
        ("knowledge.get", None),
        ("knowledge.grep", None),
        ("knowledge.search", True),
        ("knowledge.get", True),
        ("knowledge.grep", True),
    ]


async def test_a_search_hit_carries_why_the_original_hid_its_text(
    bodies: list[tuple[str, dict[str, Any]]],
) -> None:
    async with _agent() as a:
        hits = await a.knowledge.search("notes")
    assert [(h.source_uri, h.hidden) for h in hits] == [
        ("deck.pptx", "hidden_slide"),
        ("guide.md", ""),
    ]
