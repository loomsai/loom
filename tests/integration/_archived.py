"""An archived source beside the source that replaces it, on the test's own ClickHouse,
through the real HTTP router and MCP endpoint in this process on a server that requires a
token: namespace A
holds the sources `old-wiki` and `new-wiki`, each with a card and one document a search for
the world's word finds, and A's admin archives `old-wiki` through `knowledge.source.update`,
naming `new-wiki` and B's `handbook` as its replacements."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio

from tests.integration import _in_process
from tests.integration._mirrored_copy import document
from tests.integration._resources import unique_org

ARCHIVED_ON = "2026-01-31"
OLD, NEW = "old-wiki", "new-wiki"


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The real operations, gates, handlers and request tail, over HTTP and MCP, on a
    server that requires a token, in this process, beside this process's ClickHouse
    client; every replica runs this build's migrations."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    import httpx
    from fastapi import FastAPI

    from server.auth import machines, revocation
    from server.auth.context import set_current_auth
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport import mcp as mcp_transport

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    monkeypatch.setattr(machines, "fleet_state", every_replica_current)
    async with _in_process.stores():
        await revocation.refresh()
        app = FastAPI()
        http_transport.attach(app)
        mcp_transport.attach(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    set_current_auth(None)


def token(mint: Any, org: str, namespaces: list[str], role: str, *, person: bool = False) -> str:
    subject = f"{role}-{'-'.join(namespaces)}@example.com"
    if person:
        return mint(
            org=org, namespaces=namespaces, roles=[role], subject=subject, is_service_account=False
        )
    return mint(org=org, namespaces=namespaces, roles=[role], subject=subject)


async def post(client: Any, bearer: str, op: str, body: dict[str, Any]) -> Any:
    return await client.post(
        f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"}, timeout=60.0
    )


@dataclass(frozen=True)
class World:
    org: str
    a: str  # holds both sources
    b: str  # holds the replacement only some readers reach
    word: str  # what a search for both documents asks


async def _source(org: str, namespace: str, name: str, content: str) -> None:
    """An active source of `namespace` with a card, and one document its sync wrote."""
    from server.knowledge.app import catalog_admin
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
    from server.knowledge.store import sources

    src = KnowledgeSource(
        org=org,
        namespace=namespace,
        name=name,
        kind="slack",
        source_id=str(uuid.uuid4()),
        items=[{"type": "channel", "id": "C1"}],
        credential_enc="not-a-sealed-value",
        created_at=datetime.now(UTC).replace(microsecond=0),
        active=True,
    )
    await sources.insert_source(src)
    await catalog_admin.insert_add_card(src, {"description": f"The team's {name} pages."})
    await document(
        org,
        namespace,
        f"slack://T1/C1/{name}",
        content,
        title=name,
        tags=(f"source:{name}",),
        actor=SYNC_WORKER_ACTOR,
    )


async def archived(client: Any, mint: Any, label: str) -> World:
    """The world, with `old-wiki` archived by A's admin."""
    tag = uuid.uuid4().hex[:6]
    world = World(unique_org(label), f"wiki-a-{tag}", f"wiki-b-{tag}", f"zqarch{tag}")
    # The archived page matches the query best, so a down-rank is what moves it.
    await _source(world.org, world.a, OLD, f"{world.word} runbook {world.word}")
    await _source(world.org, world.a, NEW, f"{world.word} runbook, rewritten for the new rota")
    sent = {"archived_on": ARCHIVED_ON, "preferred_sources": [NEW, f"{world.b}/handbook"]}
    r = await update(client, mint, world, **sent)
    assert r.json()["card"]["lifecycle"] == {
        "status": "archived",
        "archived_on": ARCHIVED_ON,
        "preferred": [f"{world.a}/{NEW}"],
    }, r.text[:500]
    return world


async def mcp(client: Any, bearer: str, method: str, params: dict[str, Any]) -> Any:
    """The `result` of one MCP request, answered without an error."""
    r = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers={
            "Authorization": f"Bearer {bearer}",
            "Accept": "application/json, text/event-stream",
            "Mcp-Session-Id": uuid.uuid4().hex,
        },
        timeout=60.0,
    )
    assert r.status_code == 200 and "error" not in r.json(), r.text[:500]
    return r.json()["result"]


async def update(client: Any, mint: Any, world: World, **sent: Any) -> Any:
    """`knowledge.source.update` of `old-wiki` by A's admin, answered 200."""
    body = {"org": world.org, "namespace": world.a, "name": OLD, **sent}
    r = await post(
        client, token(mint, world.org, [world.a], "admin"), "knowledge.source.update", body
    )
    assert r.status_code == 200, r.text[:500]
    return r
