"""knowledge.get — fetch a single document by source_uri."""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))


from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("kget")


@pytest.mark.asyncio
async def test_get_returns_document(control_plane_url: str) -> None:
    from loom import Agent

    ns = f"kg-{uuid.uuid4().hex[:6]}"
    src = f"doc://kg-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.knowledge.add(
            content="Loom integrates memory and knowledge.",
            source_uri=src,
            title="intro",
            tags=["doc"],
            metadata={"author": "loom"},
        )
        result = await a.knowledge.get(src)
    assert result is not None
    assert result["source_uri"] == src
    assert result["title"] == "intro"
    assert result["content"] == "Loom integrates memory and knowledge."
    assert "doc" in result["tags"]
    assert result["metadata"]["author"] == "loom"
    assert result["superseded"] is False


@pytest.mark.asyncio
async def test_get_missing_returns_none(control_plane_url: str) -> None:
    from loom import Agent

    ns = f"kg-miss-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        assert await a.knowledge.get(f"doc://ghost-{uuid.uuid4().hex[:6]}") is None


@pytest.mark.asyncio
async def test_get_excludes_deleted_by_default(control_plane_url: str) -> None:
    from loom import Agent

    ns = f"kg-del-{uuid.uuid4().hex[:6]}"
    src = f"doc://del-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.knowledge.add(content="x", source_uri=src, title="t")
        await a.knowledge.delete(src)
        # Default: superseded hidden
        assert await a.knowledge.get(src) is None
        # include_superseded=True surfaces the tombstoned row
        row = await a.knowledge.get(src, include_superseded=True)
    assert row is not None
    assert row["superseded"] is True


@pytest.mark.asyncio
async def test_get_returns_latest_after_upsert(control_plane_url: str) -> None:
    from loom import Agent

    ns = f"kg-up-{uuid.uuid4().hex[:6]}"
    src = f"doc://up-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.knowledge.add(content="v1 content", source_uri=src, title="v1")
        await a.knowledge.upsert(content="v2 content", source_uri=src, title="v2")
        result = await a.knowledge.get(src)
    assert result is not None
    assert result["title"] == "v2"
    assert result["content"] == "v2 content"


@pytest.mark.asyncio
async def test_get_cross_namespace_isolation(control_plane_url: str) -> None:
    from loom import Agent

    ns_a = f"kg-a-{uuid.uuid4().hex[:6]}"
    ns_b = f"kg-b-{uuid.uuid4().hex[:6]}"
    src = "doc://shared-uri"  # same uri, different namespaces

    async with Agent(org=ORG, namespace=ns_a, agent="w", base_url=control_plane_url) as a:
        await a.knowledge.add(content="A", source_uri=src, title="A")
    async with Agent(org=ORG, namespace=ns_b, agent="w", base_url=control_plane_url) as a:
        # ns_b doesn't see ns_a's doc
        assert await a.knowledge.get(src) is None
        await a.knowledge.add(content="B", source_uri=src, title="B")
        assert (await a.knowledge.get(src))["title"] == "B"


@pytest.mark.asyncio
async def test_get_chars_serves_exactly_that_span(control_plane_url: str) -> None:
    """`chars` answers those characters of the stored text and says where they lie in
    it, how long it is and that the read is partial. Fails when the span is shifted or
    the evidence names another one."""
    from loom import Agent

    ns = f"kg-chars-{uuid.uuid4().hex[:6]}"
    src = f"doc://chars-{uuid.uuid4().hex[:6]}"
    text = "".join(f"Gate {n} opens at {n} o'clock.\n" for n in range(1, 40))
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.knowledge.add(content=text, source_uri=src, title="gates")
        stored = (await a.knowledge.get(src))["content"]
        part = await a.knowledge.get(src, chars=(100, 200))
    assert part is not None and part["content"] == stored[100:200]
    assert (part["range"]["char_start"], part["range"]["char_end"]) == (100, 200)
    assert (part["body_total"], part["complete"], part["evidence"]) == (
        len(stored),
        False,
        "partial",
    )
    assert part["namespace"] == ns


@pytest.mark.asyncio
async def test_get_pages_past_reply_chars_join_to_the_document(control_plane_url: str) -> None:
    """With `reply_chars` at a third of the document, the read comes in pages, each
    within the budget, whose `cut.next` reads on; joined they are the stored text byte
    for byte, and only the last page says the read is complete."""
    from loom import Agent

    ns = f"kg-pages-{uuid.uuid4().hex[:6]}"
    src = f"doc://pages-{uuid.uuid4().hex[:6]}"
    text = "".join(f"Rota {n}: the north gate shift {n} starts at dawn.\n" for n in range(1, 600))
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.knowledge.add(content=text, source_uri=src, title="rota")
        stored = (await a.knowledge.get(src))["content"]
        budget = len(stored) // 3
        pages = [p async for p in a.knowledge.get_pages(src, reply_chars=budget)]
    assert len(pages) > 3
    assert "".join(p["content"] for p in pages) == stored
    assert [p["complete"] for p in pages] == [False] * (len(pages) - 1) + [True]
    assert all(len(json.dumps(p)) <= budget for p in pages)
    assert all(p["cut"]["next"]["arguments"]["reply_chars"] == budget for p in pages[:-1])
