"""The Python SDK's built-from fields: `add` and `upsert` send `derived_from` only when it
is given (`[]` ends every link, so it is sent), and a search hit carries the page's changed
sources in `derived_from_changes`.

A defect these fail on: an omitted list sent as `[]`, which ends every link the page holds;
a hit that drops the changed sources, so a program never sees why the page may be stale."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from loom import Agent

SOURCE = {"source_uri": "kb/refunds.md", "revision": 3}


def _call(method: str, answer: dict[str, Any], *args: Any, **kwargs: Any) -> tuple[Any, Any]:
    """What `agent.knowledge.<method>` returns for the server's `answer`, and the body it
    sent."""
    agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://x")
    sent: list[dict[str, Any]] = []

    async def fake_post(op_path, payload, idempotency_key=None, *, timeout_s=None):
        sent.append(payload)
        return answer

    agent.transport.post = fake_post  # type: ignore[method-assign]
    try:
        return asyncio.run(getattr(agent.knowledge, method)(*args, **kwargs)), sent[0]
    finally:
        asyncio.run(agent.close())


@pytest.mark.parametrize("method", ["add", "upsert"])
def test_a_write_sends_derived_from_only_when_given(method: str) -> None:
    answer = {"outcome": "published"}
    _, named = _call(method, answer, "text", source_uri="kb/faq.md", derived_from=[SOURCE])
    _, ended = _call(method, answer, "text", source_uri="kb/faq.md", derived_from=[])
    _, kept = _call(method, answer, "text", source_uri="kb/faq.md")
    assert named["derived_from"] == [SOURCE] and ended["derived_from"] == []
    assert "derived_from" not in kept


def test_a_hit_carries_its_changed_sources() -> None:
    change = {"readable": True, "state": "revised", **SOURCE, "revision_now": 4}
    hit = {"source_uri": "kb/faq.md", "chunk_idx": 0, "content": "c", "tags": []}
    hit |= {"distance": 0.1, "similarity": 0.9}
    answer = {"results": [hit | {"derived_from_changes": [change]}, hit]}
    (changed, plain), _ = _call("search", answer, "refunds")
    assert changed.derived_from_changes == [change]
    assert plain.derived_from_changes == []
