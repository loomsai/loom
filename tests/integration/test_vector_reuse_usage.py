"""A source's sync books its embedding spend to the source and its namespace in
`cost.summary`, and an unchanged re-sync books none: it writes every document again and
reuses each window's stored vector.

A fixture source of 20 documents is synced in this process from a fake Drive folder,
by a counting embedder that reports its tokens as a provider's call does
(`cost_accumulator.report_embed`). The re-sync comes from another replica: no process
embedding cache, a new connection. The summary is the server's answer.

Skips without LOOM_BASE_URL and LOOM_CH_HOST."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org
from tests.integration._sources import CONFIG, put_source
from tests.unit.embedder_tokens import TokenEmbedder

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "team-usage"
NAME = "handbook-folder"
DOCUMENTS = 20
FOLDER = CONFIG["folder_ids"][0]
KEY = '{"type": "service_account", "client_email": "a@b", "private_key": "k"}'


class _Billed(TokenEmbedder):
    """A counting embedder that books the tokens of each call as a provider's call does."""

    def __init__(self, dim: int) -> None:
        super().__init__(limit=8192, dim=dim)
        self.tokens = 0

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        from server.observability import cost_accumulator

        vectors = await super().embed_many(texts)
        spent = sum(map(self.count_tokens, texts))
        self.tokens += spent
        cost_accumulator.report_embed(self.model_name, spent)
        return vectors


class _Folder:
    """A shared Drive folder of native documents, listed at revision `revision`."""

    def __init__(self) -> None:
        self.texts = {
            f"1{uuid.uuid4().hex}": (
                f"# Returns {n}\n\nRefunds for order class {n} are issued within 14 days.\n\n"
                f"# Shipping {n}\n\nParcels of class {n} leave the warehouse in 2 days.\n"
            )
            for n in range(DOCUMENTS)
        }
        self.revision = 1
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.answer))

    def answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/drive/v3/files/{FOLDER}":
            return httpx.Response(200, json={"mimeType": "application/vnd.google-apps.folder"})
        if path == "/drive/v3/files":
            listed = [
                {
                    "id": file_id,
                    "name": f"Page {n}",
                    "mimeType": "application/vnd.google-apps.document",
                    "modifiedTime": f"2026-01-0{self.revision}T00:00:00.000Z",
                    "webViewLink": f"https://docs.example.com/document/d/{file_id}/edit",
                }
                for n, file_id in enumerate(self.texts)
            ]
            return httpx.Response(200, json={"files": listed})
        file_id = path.split("/")[-2] if path.endswith("/export") else ""
        if file_id in self.texts:
            return httpx.Response(200, text=self.texts[file_id])
        return httpx.Response(404)


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    from server.core import pg
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()
        if pg.enabled():
            await pg.close_pool()


@pytest.fixture
async def folder(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Folder]:
    from server.clients import gdrive

    async def _token(account: Any) -> str:
        return "tok"

    served = _Folder()
    monkeypatch.setattr(gdrive, "access_token", _token)
    monkeypatch.setattr(gdrive, "get_client", lambda: served.client)
    yield served
    await served.client.aclose()


def _summary(url: str, token: str, org: str, group_by: list[str]) -> list[dict[str, Any]]:
    today = datetime.now(UTC).date().isoformat()
    body = {"org": org, "namespace": NS, "from_date": today, "to_date": today}
    answer = httpx.post(
        f"{url}/v1/cost.summary",
        json={**body, "group_by": group_by},
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
    )
    assert answer.status_code == 200, answer.text[:300]
    return list(answer.json()["rows"])


def _turns(ch_client: Any, org: str, source_id: str) -> list[int]:
    """The embedding tokens of each of the source's sync turns, in order."""
    return [
        int(tokens)
        for (tokens,) in ch_client.query(
            "SELECT embedding_tokens FROM loom.agent_events WHERE org = {org:String}"
            " AND kind = 'worker' AND endsWith(operation, '.turn')"
            " AND args['source_id'] = {id:String} ORDER BY ts",
            parameters={"org": org, "id": source_id},
        ).result_rows
    ]


async def test_a_sync_books_its_embedding_spend_and_an_unchanged_resync_none(
    ch: Any,
    ch_client: Any,
    folder: _Folder,
    control_plane_url: str,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the first sync's embedding tokens are not booked, exactly, to the source
    and to its namespace, or when a re-sync of the same texts at a new revision calls the
    embedder or books a token."""
    from server.core.secrets_at_rest import seal
    from server.embedding import _cache
    from server.embedding import embedder as served
    from server.knowledge.app.source_sync import run_sync
    from server.observability import events
    from server.settings import settings

    billed = _Billed(settings.embedding_dim)
    monkeypatch.setattr(served, "_cached", billed)
    org, source_id = unique_org("vector-reuse-usage"), str(uuid.uuid4())
    put_source(
        ch_client,
        {
            "org": org,
            "namespace": NS,
            "name": NAME,
            "source_id": source_id,
            "kind": "gdrive",
            "config_json": json.dumps(CONFIG),
            "credential_enc": seal("knowledge_sources.credential", KEY),
            "created_by": "ana@example.com",
            "active": True,
            # The decisions pass would spend tokens of its own on the documents.
            "options_json": json.dumps({"mine_decisions": False}),
        },
    )
    token = mint_test_token(org=org, namespaces=[NS])

    first = await run_sync(org=org, namespace=NS, only=NAME)
    assert (first.changed, first.failed) == (DOCUMENTS, 0), first.errors
    assert billed.calls and billed.tokens > 0
    await events.get_emitter().flush_now()
    assert _turns(ch_client, org, source_id) == [billed.tokens]
    [by_source] = [r for r in _summary(control_plane_url, token, org, ["source"]) if r["source"]]
    assert (by_source["source"], by_source["embed_tokens"]) == (source_id, billed.tokens)
    [by_namespace] = _summary(control_plane_url, token, org, ["namespace"])
    assert (by_namespace["namespace"], by_namespace["embed_tokens"]) == (NS, billed.tokens)

    # Another replica, the same texts at a new revision.
    _cache.clear_for_model_transition()
    await ch.disconnect()
    await ch.connect()
    booked, billed.calls = billed.tokens, []
    folder.revision = 2
    again = await run_sync(org=org, namespace=NS, only=NAME)
    assert (again.changed, again.failed) == (DOCUMENTS, 0), again.errors
    assert billed.calls == []
    await events.get_emitter().flush_now()
    assert _turns(ch_client, org, source_id) == [booked, 0]
    [by_source] = [r for r in _summary(control_plane_url, token, org, ["source"]) if r["source"]]
    assert by_source["embed_tokens"] == booked
