"""A document delete that a write raced, against a real store: once both have returned,
a search of the deleted address finds nothing, none of its chunks is live, and a restore
brings back the deleted document alone. Every write of a source holds its claim, so only
a write that takes none (one of a build a release behind, during a rolling upgrade) can
race a delete: the claims here hold nothing."""

from __future__ import annotations

import asyncio
import contextvars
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
    KnowledgeBulkDeleteInput,
    KnowledgeDeleteInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import writes as kh  # noqa: E402
from server.knowledge.domain.live_chunks import live_chunk_sql  # noqa: E402
from server.knowledge.store import chunks as knowledge_repo  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("kdlooks")
FIRST = "Slate otters fish at dusk."
SECOND = "Amber herons nest beside the tidal marsh."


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
    """A claim that holds nothing: the racing write takes none."""
    yield True


async def _delete(op: str, ns: str, uri: str) -> int:
    """One delete of the address, by the handler of `op` in this process: how many
    chunks it answers it retired."""
    if op == "knowledge.delete":
        one = await kh.handle_knowledge_delete(
            KnowledgeDeleteInput(org=ORG, namespace=ns, source_uri=uri)
        )
        return one.chunks_tombstoned
    many = await kh.handle_knowledge_bulk_delete(
        KnowledgeBulkDeleteInput(org=ORG, namespace=ns, source_uris=[uri])
    )
    return many.total_chunks_tombstoned


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["knowledge.delete", "knowledge.bulk_delete"])
async def test_a_search_finds_nothing_of_a_document_whose_delete_a_write_raced(
    control_plane_url: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when a delete leaves live the chunks a write stored between the delete's
    retirement and its row. Both run in this process, in that order: the write stamps
    its version, the delete retires the stored chunks, the write stores its chunks and
    its row and reads the address, and only then does the delete's row land."""
    from loom import Agent

    ns = f"kd-{uuid.uuid4().hex[:6]}"
    uri = f"doc://o-{uuid.uuid4().hex[:6]}"
    retired, wrote = asyncio.Event(), asyncio.Event()
    deleting: list[asyncio.Task[int]] = []
    insert_chunks = knowledge_repo.insert_chunks
    mark_docs_superseded = knowledge_repo.mark_docs_superseded

    async def then_hold_the_row(*a: Any, **kw: Any) -> None:
        await mark_docs_superseded(*a, **kw)
        if deleting and asyncio.current_task() is deleting[0]:
            retired.set()
            await wrote.wait()

    async def after_the_retirement(rows: list[Any], **kw: Any) -> int:
        # The version is stamped; the delete is another request, with a context of its own.
        delete = _delete(op, ns, uri)
        deleting.append(asyncio.create_task(delete, context=contextvars.Context()))
        await asyncio.wait_for(retired.wait(), 30)
        return await insert_chunks(rows, **kw)

    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.knowledge.add(content=FIRST, source_uri=uri, title="otters")
        monkeypatch.setattr(knowledge_repo, "insert_chunks", after_the_retirement)
        monkeypatch.setattr(knowledge_repo, "mark_docs_superseded", then_hold_the_row)
        monkeypatch.setattr(leases, "holding_all", _no_claim)
        client = get_client()
        await client.connect()
        try:
            await kh.handle_knowledge_upsert(
                KnowledgeUpsertInput(
                    org=ORG, namespace=ns, source_uri=uri, content=SECOND, title="herons"
                )
            )
            assert not _deleted(ch_client, ns, uri)  # the write read no delete's row
            wrote.set()
            tombstoned = await deleting[0]
        finally:
            await client.disconnect()

        assert _deleted(ch_client, ns, uri)
        assert _live_chunks(ch_client, ns, uri) == 0
        assert tombstoned == 2  # the first version's chunk and the racing write's
        assert await a.knowledge.search("amber herons tidal marsh") == []
        assert await a.knowledge.search("slate otters fish at dusk") == []

        restored = await a.knowledge.restore(uri)
        assert restored["restored"] is True and restored["chunks_restored"] == 1
        back = await a.knowledge.search("slate otters fish at dusk")
        assert [h.content for h in back] == [FIRST]
