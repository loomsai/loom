"""`expected_revision` guards knowledge writes against a real server: of two writes that
name one revision the second answers `conflict` and stores nothing, `0` creates only, the
repeat of a stored write answers `unchanged`, and of fifty concurrent guarded upserts
from one revision exactly one is stored, under each storage authority."""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import overrides_adopted  # noqa: E402
from tests.integration._resources import past_rate_limit, unique_org  # noqa: E402

ORG = unique_org("kguard")


class _Writer:
    """Raw calls to one namespace, so no answer is hidden by a retry the SDK made; only a
    429, which the rate limiter answers before the call reads a store, is sent again."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.scope = {"org": ORG, "namespace": f"kg-{uuid.uuid4().hex[:8]}"}

    async def post(self, op: str, body: dict[str, Any]) -> httpx.Response:
        sent = {**self.scope, **body}
        return await past_rate_limit(lambda: self.client.post(f"/v1/{op}", json=sent))

    async def call(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await self.post(op, body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
        return dict(r.json())

    async def get(self, uri: str) -> dict[str, Any]:
        return await self.call("knowledge.get", {"source_uri": uri})

    async def _write_caps(self, operator: str, cap: dict[str, Any]) -> None:
        for scope in ({"namespace": self.scope["namespace"]}, {"org": ORG}):
            r = await self.client.post(
                "/v1/admin/ratelimit.set",
                json={**scope, "op_class": "knowledge.add", **cap},
                headers={"Authorization": f"Bearer {operator}"},
            )
            assert r.status_code == 200, r.text[:300]

    @asynccontextmanager
    async def all_at_once(self, operator: str) -> AsyncIterator[None]:
        """The namespace's and the org's `knowledge.add` buckets (a burst of ten and of
        thirty) raised by the operator's override, so fifty writes sent at once all reach
        the handler at once; restored after."""
        await self._write_caps(operator, {"capacity": 100, "rate": 50})
        await overrides_adopted()
        try:
            yield
        finally:
            await self._write_caps(operator, {"clear": True})


@pytest.fixture
async def writer(control_plane_url: str) -> Any:
    key = os.environ.get("LOOM_API_KEY", "")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    async with httpx.AsyncClient(base_url=control_plane_url, headers=headers, timeout=60) as c:
        yield _Writer(c)


def _uri() -> str:
    return f"doc://guard-{uuid.uuid4().hex[:8]}"


async def _at_revision_3(w: _Writer, uri: str) -> dict[str, Any]:
    """A document written three times; its answers say revision 3."""
    await w.call("knowledge.add", {"source_uri": uri, "content": "one", "title": "T"})
    await w.call("knowledge.upsert", {"source_uri": uri, "content": "two", "title": "T"})
    out = await w.call("knowledge.upsert", {"source_uri": uri, "content": "three", "title": "T"})
    assert out["revision"] == 3
    return await w.get(uri)


def _answer(out: dict[str, Any]) -> tuple[str, int, bool, bool]:
    return out["outcome"], out["revision"], out["written"], out["conflict"]


async def test_second_writer_of_one_revision_gets_conflict(writer: _Writer) -> None:
    """AC 27: two upserts naming revision 3; the first is stored as revision 4, the second
    answers `conflict` naming revision 4 and stores nothing."""
    uri = _uri()
    await _at_revision_3(writer, uri)
    mine = {
        "source_uri": uri,
        "content": "four, by the first writer",
        "title": "First",
        "description": "the first writer's",
        "tags": ["first"],
        "metadata": {"by": "first"},
        "expected_revision": 3,
    }
    first = await writer.call("knowledge.upsert", mine)
    assert _answer(first) == ("published", 4, True, False)
    assert first["current"] is None and first["note"] == ""
    theirs = {"source_uri": uri, "content": "four, by the second", "expected_revision": 3}
    second = await writer.call("knowledge.upsert", theirs)
    assert _answer(second) == ("conflict", 4, False, True)
    assert second["chunks_created"] == 0 and second["doc_id"] == first["doc_id"]
    doc = await writer.get(uri)
    current = second["current"]
    assert (current["revision"], current["content_sha256"]) == (4, doc["content_sha256"])
    assert current["written_at"] is not None
    assert second["note"].startswith(f"Not written: {uri} is at revision 4 (")
    assert second["note"].endswith(
        "; you read 3. Read it again (knowledge.get) and redo your edit on it."
    )
    assert (doc["revision"], doc["doc_id"]) == (4, first["doc_id"])
    fields = ("content", "title", "description", "tags", "metadata")
    assert [doc[f] for f in fields] == [mine[f] for f in fields]


async def test_create_only_on_a_live_document_stores_nothing(writer: _Writer) -> None:
    """AC 28."""
    uri = _uri()
    before = await _at_revision_3(writer, uri)
    out = await writer.call(
        "knowledge.add", {"source_uri": uri, "content": "a new one", "expected_revision": 0}
    )
    assert _answer(out) == ("conflict", 3, False, True)
    assert out["current"]["revision"] == 3
    assert out["note"] == f"Not written: a document already exists at {uri} (revision 3)."
    after = await writer.get(uri)
    assert (after["revision"], after["content"], after["doc_id"]) == (
        3,
        "three",
        before["doc_id"],
    )


async def test_create_only_creates_and_after_delete(writer: _Writer) -> None:
    uri = _uri()
    created = await writer.call(
        "knowledge.upsert", {"source_uri": uri, "content": "first", "expected_revision": 0}
    )
    assert _answer(created) == ("published", 1, True, False)
    deleted = await writer.call("knowledge.delete", {"source_uri": uri, "expected_revision": 1})
    assert _answer(deleted) == ("deleted", 0, True, False)
    again = await writer.call(
        "knowledge.upsert", {"source_uri": uri, "content": "second", "expected_revision": 0}
    )
    assert _answer(again) == ("published", 2, True, False)
    doc = await writer.get(uri)
    assert (doc["revision"], doc["content"]) == (2, "second")


async def test_retry_of_a_stored_write_answers_unchanged(writer: _Writer) -> None:
    """FR-27: the repeat of a guarded write whose answer was lost gets its revision."""
    uri = _uri()
    await _at_revision_3(writer, uri)
    body = {"source_uri": uri, "content": "four", "title": "T", "expected_revision": 3}
    stored = await writer.call("knowledge.upsert", body)
    assert _answer(stored) == ("published", 4, True, False)
    repeat = await writer.call("knowledge.upsert", body)
    assert _answer(repeat) == ("unchanged", 4, False, False)
    assert repeat["doc_id"] == stored["doc_id"] and repeat["current"] is None
    report = await writer.call("knowledge.inspect", {"source_uri": uri})
    [listed] = report["listed"]
    assert sorted(r["revision"] for r in listed["revisions"]) == [1, 2, 3, 4]


async def test_a_whitespace_only_edit_is_stored(writer: _Writer) -> None:
    """D-29: an edit the content hash folds away is still an edit."""
    uri = _uri()
    await _at_revision_3(writer, uri)
    body = {"source_uri": uri, "content": "three ", "title": "T", "expected_revision": 3}
    out = await writer.call("knowledge.upsert", body)
    assert _answer(out) == ("published", 4, True, False)
    assert (await writer.get(uri))["content"] == "three "


async def _fifty_guarded_upserts(writer: _Writer, operator: str) -> None:
    """Fifty upserts naming revision 3 at once, past the rate limits: one is stored as
    revision 4, forty-nine answer `conflict` naming it, none is refused, and no loser's
    text is searchable."""
    uri = _uri()
    await _at_revision_3(writer, uri)
    tokens = [f"zqguard{uuid.uuid4().hex[:10]}" for _ in range(50)]
    async with writer.all_at_once(operator):
        answers = await asyncio.gather(
            *(
                writer.post(
                    "knowledge.upsert",
                    {"source_uri": uri, "content": f"four by {t}", "expected_revision": 3},
                )
                for t in tokens
            )
        )
    assert [r.status_code for r in answers] == [200] * 50, [r.text[:200] for r in answers]
    outs = [r.json() for r in answers]
    won = [i for i, out in enumerate(outs) if out["outcome"] == "published"]
    assert len(won) == 1 and outs[won[0]]["revision"] == 4
    lost = [out for i, out in enumerate(outs) if i not in won]
    assert {(o["outcome"], o["revision"], o["current"]["revision"]) for o in lost} == {
        ("conflict", 4, 4)
    }
    doc = await writer.get(uri)
    assert (doc["revision"], doc["content"]) == (4, f"four by {tokens[won[0]]}")

    async def lexical(words: list[str]) -> list[str]:
        query = {"query": " ".join(words), "search_mode": "lexical", "top_k": 5}
        return [h["source_uri"] for h in (await writer.call("knowledge.search", query))["results"]]

    assert await lexical([tokens[won[0]]]) == [uri]
    losers = [t for i, t in enumerate(tokens) if i not in won]
    for at in range(0, len(losers), 7):  # a chunk holding any of the words is a hit
        assert await lexical(losers[at : at + 7]) == [], losers[at : at + 7]


async def _authority(writer: _Writer) -> str:
    return str((await writer.client.get("/v1/health")).json().get("storage_authority", ""))


@pytest.fixture
def operator(mint_test_token: Callable[..., str]) -> str:
    """A platform admin's token: a rate limit override is the deployment's."""
    return mint_test_token(org="*", roles=["platform_admin"], subject="kguard-operator")


async def test_fifty_guarded_upserts_store_one(writer: _Writer, operator: str) -> None:
    """FR-29 under the ClickHouse authority: the claim serializes the checks."""
    if await _authority(writer) == "postgres":
        pytest.skip("the Postgres authority has its own case")
    await _fifty_guarded_upserts(writer, operator)


async def test_fifty_guarded_upserts_store_one_under_postgres(
    writer: _Writer, operator: str
) -> None:
    """FR-29 under the Postgres authority."""
    if await _authority(writer) != "postgres":
        pytest.skip("the server under test is not of the Postgres authority")
    await _fifty_guarded_upserts(writer, operator)


async def test_bulk_add_mixed_outcomes(writer: _Writer) -> None:
    """FR-26: a stale entry answers `conflict`, the others are written, in input order."""
    stale, fresh, same = _uri(), _uri(), _uri()
    for uri in (stale, same):
        await writer.call("knowledge.add", {"source_uri": uri, "content": f"{uri} one"})
    entries = [
        {"source_uri": stale, "content": "changed", "expected_revision": 2},
        {"source_uri": fresh, "content": "new", "expected_revision": 0},
        {"source_uri": same, "content": f"{same} one", "expected_revision": 1},
    ]
    out = await writer.call("knowledge.bulk_add", {"entries": entries})
    assert [
        (o["source_uri"], o["outcome"], o["revision"], o["written"], o["conflict"])
        for o in out["outcomes"]
    ] == [
        (stale, "conflict", 1, False, True),
        (fresh, "published", 1, True, False),
        (same, "unchanged", 1, False, False),
    ]
    assert out["outcomes"][0]["current"]["revision"] == 1
    assert [w["source_uri"] for w in out["written"]] == [fresh] and out["unchanged"] == []
    assert (await writer.get(stale))["content"] == f"{stale} one"
    assert (await writer.get(fresh))["content"] == "new"


async def test_guarded_delete_and_metadata_edit(writer: _Writer) -> None:
    """FR-25: a guard that names another revision keeps the document as it is; one that
    names the live revision applies."""
    uri = _uri()
    before = await _at_revision_3(writer, uri)
    edit = {"source_uri": uri, "title": "Edited", "expected_revision": 2}
    stale_edit = await writer.call("knowledge.update_metadata", edit)
    assert _answer(stale_edit) == ("conflict", 3, False, True)
    assert stale_edit["current"]["revision"] == 3 and stale_edit["title"] == "T"
    stale_delete = await writer.call(
        "knowledge.delete", {"source_uri": uri, "expected_revision": 2}
    )
    assert _answer(stale_delete) == ("conflict", 3, False, True)
    assert stale_delete["deleted"] is False
    doc = await writer.get(uri)
    assert (doc["revision"], doc["title"], doc["doc_id"]) == (3, "T", before["doc_id"])
    edited = await writer.call("knowledge.update_metadata", {**edit, "expected_revision": 3})
    assert _answer(edited) == ("updated", 3, True, False)
    assert (await writer.get(uri))["title"] == "Edited"
    deleted = await writer.call("knowledge.delete", {"source_uri": uri, "expected_revision": 3})
    assert _answer(deleted) == ("deleted", 0, True, False)
    assert (await writer.get(uri))["found"] is False
