"""The SDK's publication helper against a real server: a publication whose last part's
answer was lost stores each part once, reads as absent until a re-run completes it, and
answers the stored results on that re-run; a part sent again with another body is refused;
another caller's or another org's run of the same publication id never replays this one's
answers and never reads its marker."""

from __future__ import annotations

import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

PARTS = {
    "guide/install": "Install the agent with one command and check its version.",
    "guide/configure": "Point the agent at the server and pick a namespace.",
    "guide/upgrade": "Upgrade one replica at a time; both builds serve meanwhile.",
}


class _LostAnswer(httpx.AsyncBaseTransport):
    """Sends every request; the `lose`-th `knowledge.add` is read whole on the server's
    side, then raised to the caller as a read timeout: stored, and the answer lost."""

    def __init__(self, lose: int) -> None:
        self._inner = httpx.AsyncHTTPTransport()
        self._lose = lose
        self._adds = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._inner.handle_async_request(request)
        if request.url.path.endswith("/knowledge.add"):
            self._adds += 1
            if self._adds == self._lose:
                await response.aread()
                await response.aclose()
                raise httpx.ReadTimeout("the answer was lost", request=request)
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


def _agent(url: str, org: str, ns: str, token: str, **kw: Any) -> Any:
    from loom import Agent

    return Agent(org, ns, "publisher", base_url=url, api_key=token, coalesce_sets=False, **kw)


async def _tagged_hits(agent: Any, publication_id: str, expected: int) -> list[Any]:
    """The search hits tagged with the publication, once every part is searchable."""

    async def found() -> list[Any]:
        hits = await agent.knowledge.search(
            "agent", tags=[f"publication:{publication_id}"], top_k=20
        )
        return hits if len({h.source_uri for h in hits}) >= expected else []

    return await eventually(found, description=f"{expected} documents of {publication_id}")


def _head_revision(ch_client: Any, org: str, ns: str, uri: str) -> int:
    """The revision of the address's latest row: revisions count up, so 1 means the
    address was stored once."""
    rows = ch_client.query(
        "SELECT revision FROM loom.documents FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}",
        parameters={"org": org, "ns": ns, "uri": uri},
    ).result_rows
    return int(rows[0][0])


@pytest.fixture
def ns() -> str:
    return f"pub-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def org() -> str:
    return unique_org("pub")


@pytest.mark.asyncio
async def test_a_lost_answer_leaves_the_set_absent_until_a_rerun_completes_it(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any, org: str, ns: str
) -> None:
    """Fails when a part whose answer was lost is stored twice, when a reader sees the
    parts before the marker, or when the re-run answers other documents than the first."""
    from loom.errors import LoomError
    from loom.publication import PublicationError

    writer = mint_test_token(org=org, namespaces=[ns], subject="writer@acme.example.com")
    viewer = mint_test_token(
        org=org, namespaces=[ns], roles=["viewer"], subject="reader@acme.example.com"
    )
    first: dict[str, Any] = {}
    async with (
        _agent(control_plane_url, org, ns, writer, retry={"max_attempts": 1}) as agent,
        _agent(control_plane_url, org, ns, viewer) as reader,
    ):
        kept = agent.transport._client
        agent.transport._client = httpx.AsyncClient(
            base_url=control_plane_url, headers=dict(kept.headers), transport=_LostAnswer(3)
        )
        pub = agent.publication("handbook")
        for uri, text in list(PARTS.items())[:2]:
            first[uri] = await pub.add(uri, text)
        with pytest.raises(LoomError):
            await pub.add("guide/upgrade", PARTS["guide/upgrade"])
        await agent.transport._client.aclose()
        agent.transport._client = kept
        with pytest.raises(PublicationError):
            await pub.complete()

        assert await agent.publication("handbook").read() is None
        hits = await _tagged_hits(reader, "handbook", expected=3)
        assert await reader.published_only(hits) == []
        stored = {
            uri: (await agent.call("knowledge.get", {"source_uri": uri}))["doc_id"] for uri in PARTS
        }
        assert all(first[uri].doc_id == stored[uri] for uri in first)

        rerun = agent.publication("handbook", retry={"max_attempts": 3})
        again = [await rerun.add(uri, text) for uri, text in PARTS.items()]
        done = await rerun.complete()
        for part in again:
            assert (part.revision, part.doc_id) == (1, stored[part.source_uri]), part
            assert _head_revision(ch_client, org, ns, part.source_uri) == 1
        assert [p.part for p in done.parts] == sorted(PARTS)

        got = await reader.publication("handbook").read()
        assert got is not None and [p.part for p in got.parts] == sorted(PARTS)
        assert [p.revision for p in got.parts] == [1, 1, 1] and got.revision == done.revision
        hits = await _tagged_hits(reader, "handbook", expected=4)
        assert {h.source_uri for h in await reader.published_only(hits)} == {
            *PARTS,
            "publication/handbook",
        }


@pytest.mark.asyncio
async def test_a_part_sent_again_with_another_body_is_refused(
    control_plane_url: str, mint_test_token: Callable[..., str], org: str, ns: str
) -> None:
    from loom.errors import IdempotentConflict

    writer = mint_test_token(org=org, namespaces=[ns], subject="writer@acme.example.com")
    async with _agent(control_plane_url, org, ns, writer) as agent:
        async with agent.publication("handbook") as pub:
            for uri, text in PARTS.items():
                await pub.add(uri, text)
        before = await agent.publication("handbook").read()
        with pytest.raises(IdempotentConflict):
            await agent.publication("handbook").add("guide/configure", "another text")
        after = await agent.publication("handbook").read()
        assert before is not None and after is not None and after.revision == before.revision


@pytest.mark.asyncio
async def test_another_callers_run_never_replays_and_another_orgs_reads_its_own_marker(
    control_plane_url: str, mint_test_token: Callable[..., str], org: str, ns: str
) -> None:
    """Keys are scoped by the caller: a second writer that sends the same bodies stores
    its own revisions, and while its set is incomplete readers see no set. An org that
    writes the same publication id reads only its own marker."""
    a = mint_test_token(org=org, namespaces=[ns], subject="writer@acme.example.com")
    b = mint_test_token(org=org, namespaces=[ns], subject="second@acme.example.com")
    other = unique_org("pub")
    c = mint_test_token(org=other, namespaces=[ns], subject="writer@acme.example.com")
    async with (
        _agent(control_plane_url, org, ns, a) as first,
        _agent(control_plane_url, org, ns, b) as second,
        _agent(control_plane_url, other, ns, c) as elsewhere,
    ):
        async with first.publication("handbook") as pub:
            for uri, text in PARTS.items():
                await pub.add(uri, text)

        assert await elsewhere.publication("handbook").read() is None
        theirs = elsewhere.publication("handbook")
        for uri, text in PARTS.items():
            await theirs.add(uri, text)
        hits = await _tagged_hits(elsewhere, "handbook", expected=3)
        assert await elsewhere.published_only(hits) == []
        await theirs.complete()
        assert len(await elsewhere.published_only(hits)) == len(hits)

        rerun = second.publication("handbook")
        parts = [await rerun.add(uri, text) for uri, text in PARTS.items()]
        assert not any(p.replayed for p in parts)
        assert all(p.revision == 2 for p in parts)
        assert await first.publication("handbook").read() is None
        done = await rerun.complete()
        assert not done.replayed
        got = await first.publication("handbook").read()
        assert got is not None and [p.revision for p in got.parts] == [2, 2, 2]
        theirs_read = await elsewhere.publication("handbook").read()
        assert theirs_read is not None and [p.revision for p in theirs_read.parts] == [1, 1, 1]
