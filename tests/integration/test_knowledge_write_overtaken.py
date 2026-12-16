"""A document write a delete overtook, against a real store: once the write has
returned, a search of the deleted address finds nothing and none of its chunks is live.
Every write of a source holds its claim, so only a write that takes none (one of a build
a release behind, during a rolling upgrade) can be overtaken: the write here takes none."""

from __future__ import annotations

import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from server.core import leases  # noqa: E402
from server.core.ch import get_client  # noqa: E402
from server.knowledge.api.models_knowledge import (  # noqa: E402
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import writes as kh  # noqa: E402
from server.knowledge.domain.live_chunks import live_chunk_sql  # noqa: E402
from server.knowledge.store import chunks as knowledge_repo  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("kovertaken")
TEXT = "Amber herons nest beside the tidal marsh."


def _live_chunks(ch_client: Any, ns: str, uri: str) -> int:
    rows = ch_client.query(
        "SELECT count() FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String}"
        " AND source_uri = {uri:String} AND " + live_chunk_sql(namespace="ns"),
        parameters={"org": ORG, "ns": ns, "uri": uri},
    ).result_rows
    return int(rows[0][0])


def _deleted(ch_client: Any, ns: str, uri: str) -> bool:
    """Whether the row `FINAL` keeps of the address is a tombstone."""
    rows = ch_client.query(
        "SELECT superseded_at IS NOT NULL FROM loom.documents FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND source_uri = {uri:String}",
        parameters={"org": ORG, "ns": ns, "uri": uri},
    ).result_rows
    return bool(rows[0][0])


@asynccontextmanager
async def _no_claim(names: list[str], **_: Any) -> AsyncIterator[bool]:
    """A claim that holds nothing: the write in this process takes none."""
    yield True


async def _write(op: str, ns: str, uri: str) -> None:
    """One write of `TEXT` at the address, by the handler of `op` in this process."""
    doc = {"source_uri": uri, "content": TEXT, "title": "herons"}
    if op == "knowledge.add":
        await kh.handle_knowledge_add(KnowledgeAddInput(org=ORG, namespace=ns, **doc))
    elif op == "knowledge.upsert":
        await kh.handle_knowledge_upsert(KnowledgeUpsertInput(org=ORG, namespace=ns, **doc))
    else:
        await kh.handle_knowledge_bulk_add(
            KnowledgeBulkAddInput(org=ORG, namespace=ns, entries=[doc])
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["knowledge.add", "knowledge.upsert", "knowledge.bulk_add"])
async def test_a_search_finds_nothing_of_a_document_deleted_while_it_was_written(
    control_plane_url: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when a write leaves its chunks live at an address whose delete landed once
    the write had stamped its version and before its chunks were in: the write runs in
    this process, and the server deletes the address inside the write's chunk insert."""
    from loom import Agent

    ns = f"ko-{uuid.uuid4().hex[:6]}"
    uri = f"doc://o-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.knowledge.add(content="Slate otters fish at dusk.", source_uri=uri, title="o")
        insert_chunks = knowledge_repo.insert_chunks
        deletes: list[dict[str, Any]] = []

        async def deleted_before(rows: list[Any], **kw: Any) -> int:
            deletes.append(await a.knowledge.delete(uri))
            return await insert_chunks(rows, **kw)

        monkeypatch.setattr(knowledge_repo, "insert_chunks", deleted_before)
        monkeypatch.setattr(leases, "holding_all", _no_claim)
        client = get_client()
        await client.connect()
        try:
            await _write(op, ns, uri)
        finally:
            await client.disconnect()

        assert [d["deleted"] for d in deletes] == [True]
        assert _deleted(ch_client, ns, uri)
        assert _live_chunks(ch_client, ns, uri) == 0
        assert await a.knowledge.search("amber herons tidal marsh") == []
        assert await a.knowledge.search("slate otters fish at dusk") == []
