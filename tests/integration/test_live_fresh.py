"""A fresh read against the stores: the source and its sealed credential come from the
registry, the read leaves one audit row that names the item, and a page found in the
trash asks its source's sync, which records a request with no delivery time. No
document row is written."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from tests.fixtures.live.registrations import reach
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

CREDENTIAL = "read-only-source-credential"


def _rows(ch_client: Any, sql: str, **params: Any) -> list[tuple[Any, ...]]:
    return list(ch_client.query(sql, parameters=params).result_rows)


async def _leg_rows(ch_client: Any, org: str, namespace: str) -> list[dict[str, Any]]:
    """The `live.leg` audit rows of `namespace`, once ClickHouse took them."""
    for _ in range(100):
        rows = _rows(
            ch_client,
            "SELECT subject FROM loom.audit_log WHERE org = {org:String} "
            "AND namespace = {ns:String} AND event_type = 'live.leg'",
            org=org,
            ns=namespace,
        )
        if rows:
            return [json.loads(subject) for (subject,) in rows]
        await asyncio.sleep(0.1)
    return []


async def test_a_trashed_page_reads_gone_and_asks_its_sync(
    ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.clients import notion
    from server.core import background
    from server.core.ch import set_query_tag
    from server.core.fresh import Fresh, FreshItem
    from server.knowledge.app import source_probes
    from server.live.app import fresh
    from server.main import app
    from server.settings import settings

    set_query_tag("test.live_fresh")
    org, namespace, page_id = unique_org("fresh-read"), "fresh-read", str(uuid.uuid4())
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(
        source_probes, "probe", AsyncMock(return_value=source_probes.Probe(documents=0, items=[]))
    )
    read_with: list[str] = []

    async def page(token: Any, asked: str) -> dict[str, Any]:
        read_with.append(token)
        return {"in_trash": True, "last_edited_time": "2026-03-01T09:00:00.000Z"}

    monkeypatch.setattr(notion, "page", page)
    token = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    headers = {"Authorization": f"Bearer {token}"}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=30
        ) as client:
            for op, body in (
                ("namespace.register", {"owner_email": "owner@example.com"}),
                (
                    "knowledge.source.add",
                    {
                        "name": "pages",
                        "kind": "notion",
                        "items": [{"type": "page", "id": page_id}],
                        "credential": CREDENTIAL,
                    },
                ),
            ):
                response = await client.post(
                    f"/v1/{op}", headers=headers, json={"org": org, "namespace": namespace, **body}
                )
                assert response.status_code == 200, response.text
        uri = f"https://notion.example.com/Plan-{page_id}"
        item = FreshItem(
            org=org,
            namespace=namespace,
            source_name="pages",
            kind="notion",
            upstream_id=page_id,
            stored_revision="2026-02-01T09:00:00.000Z",
            stored_sha256="",
            mirrored=False,
            range=None,
            source_uri=uri,
        )
        got = await fresh.verify(item, reach(org=org), deadline=time.monotonic() + 10)
        assert await background.drain_task_sets(timeout_s=10)

    assert isinstance(got, Fresh)
    assert (got.state, got.status, got.changed) == ("gone", "deleted", True)
    assert read_with == [CREDENTIAL]
    [(detail,)] = _rows(
        ch_client,
        "SELECT detail FROM loom.code_index_state FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND state_key = 'knowledge_source:pages'",
        org=org,
        ns=namespace,
    )
    state = json.loads(detail)
    assert state["requested_at"] and "push_delivered_at" not in state
    [leg] = await _leg_rows(ch_client, org, namespace)
    assert (leg["operation_id"], leg["state"], leg["locators"]) == ("notion", "searched", [uri])
    [(documents,)] = _rows(
        ch_client, "SELECT count() FROM loom.documents WHERE org = {org:String}", org=org
    )
    assert documents == 0
