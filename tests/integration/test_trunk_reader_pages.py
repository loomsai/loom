"""A repository's reader on its trunk code namespace, over HTTP on a server that requires a
token, against a real ClickHouse: the reads the dashboard's Memories and Documents pages make
there answer, and the writes answer as the dashboard shows them. A reader edits and deletes
the rows they wrote (the code member rule); pinning, judging and changing another member's
row need the repository's maintainer.

The repository is a row of `loom.code_repos` read into the registry, its reader holds a
viewer grant, and its maintainer an admin grant, as a join and an admin's grant write them.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.core.ch import get_client
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

AGENT = "pr-reader"
# What the Memories page sends for a link to the trunk's undecided PR decisions.
PR_TAG = "source-kind:pr_description"
DOC = "docs/setup.md"


@dataclass
class Trunk:
    client: httpx.AsyncClient
    org: str
    namespace: str
    reader: str  # a viewer token of a member of the repository
    maintainer: str  # an admin token on the trunk

    async def call(self, token: str, op: str, **body: Any) -> httpx.Response:
        return await self.client.post(
            f"/v1/{op}",
            json={"org": self.org, "namespace": self.namespace, **body},
            headers={"Authorization": f"Bearer {token}"},
        )

    async def ok(self, token: str, op: str, **body: Any) -> dict[str, Any]:
        r = await self.call(token, op, **body)
        assert r.status_code == 200, (op, r.status_code, r.text[:400])
        answer: dict[str, Any] = r.json()
        return answer

    async def remember(self, token: str, key: str) -> dict[str, Any]:
        return await self.ok(
            token, "memory.set", agent=AGENT, memory_key=key, value=f"{key}: keep retries bounded"
        )


async def _grant(org: str, namespace: str, subject: str, role: str) -> None:
    from server.core.datetimes import naive_utc_now
    from server.identity.store import grants

    await grants.insert_row(
        {
            "org": org,
            "namespace": namespace,
            "subject": subject,
            "role": role,
            "granted_at": naive_utc_now().replace(microsecond=0),
            "granted_by": "trunk-pages-suite",
            "revoked_at": None,
            "version": 1,
            "status": "active",
        }
    )


@pytest.fixture
async def trunk(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Trunk]:
    """A fresh org's repository registered at its trunk, served in this process with sign-in
    required: the real operations, gates, grant cache and member rule."""
    from fastapi import FastAPI

    from server.auth import revocation
    from server.auth.context import set_current_auth
    from server.auth.jwt import mint_token
    from server.code.app.index import repo_registry
    from server.code.domain.index.repos import set_registry_repos
    from server.identity.domain.read_scope import WHOLE_NAMESPACE, bind_request_read_filters
    from server.settings import settings
    from server.transport import http as http_transport

    client = get_client()
    await client.connect()
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    org = unique_org("trunk-pages")
    tag = uuid.uuid4().hex[:6]
    namespace = f"code-shop-{tag}"
    await repo_registry.insert_entry(
        org=org,
        namespace=namespace,
        repo=f"acme/shop-{tag}",
        branch="main",
        classification="standard",
        join_policy="open",
        github_token="",
        path_prefixes=[],
        exclude=[],
        created_by="trunk-pages-suite",
    )
    assert await repo_registry.read_registry()
    await _grant(org, namespace, "maya", "viewer")
    await _grant(org, namespace, "dana", "admin")
    await revocation.refresh()  # what every process loads before it verifies a token

    def token(subject: str, role: str) -> str:
        return mint_token(
            subject=subject,
            org=org,
            namespaces=[namespace],
            roles=[role],
            ttl_seconds=600,
            is_service_account=False,
        )

    app = FastAPI()
    app.include_router(http_transport.build_router())
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            yield Trunk(http, org, namespace, token("maya", "viewer"), token("dana", "admin"))
    finally:
        set_current_auth(None)
        bind_request_read_filters(None, WHOLE_NAMESPACE)
        set_registry_repos([], frozenset())
        await client.disconnect()


async def test_viewer_reads_on_a_trunk(trunk: Trunk) -> None:
    """Fails when a reader of the trunk is refused a read the Memories page, its drawer or
    the Documents page's review makes, or when a draft the reader may not read is anything
    but an unknown one (`draft: null`), which the review words as gone or for maintainers
    only."""
    await trunk.remember(trunk.maintainer, "rule/retries")
    await trunk.ok(
        trunk.maintainer,
        "knowledge.upsert",
        source_uri=DOC,
        title="Setup",
        content="# Setup\n\nRetries stay under the client's budget.",
    )

    listed = await trunk.ok(
        trunk.reader, "memory.list", agent="*", limit=50, tags=[PR_TAG], undecided_only=True
    )
    assert "entries" in listed
    got = await trunk.ok(trunk.reader, "memory.get", agent=AGENT, memory_key="rule/retries")
    # The drawer compares a row's writer with the caller's actor for Edit and Delete.
    assert got["found"] is True and got["actor"] == "human:dana", got
    await trunk.ok(trunk.reader, "memory.history", agent=AGENT, memory_key="rule/retries")
    await trunk.ok(trunk.reader, "memory.backlinks", agent=AGENT, memory_key="rule/retries")

    documents = await trunk.ok(trunk.reader, "knowledge.list")
    assert [row["source_uri"] for row in documents["rows"]] == [DOC], documents
    document = await trunk.ok(trunk.reader, "knowledge.get", source_uri=DOC)
    assert document["found"] is True
    await trunk.ok(trunk.reader, "knowledge.inspect")
    withheld = await trunk.ok(
        trunk.reader, "knowledge.get", source_uri=DOC, draft_id=str(uuid.uuid4())
    )
    assert withheld.get("draft") is None, withheld


async def test_viewer_writes_on_a_trunk(trunk: Trunk) -> None:
    """Fails when a reader pins or judges a trunk row, changes a row another member wrote,
    or is refused an edit or a delete of a row they wrote themselves."""
    await trunk.remember(trunk.maintainer, "rule/dana")
    mine = await trunk.remember(trunk.reader, "rule/maya")
    own = await trunk.ok(trunk.reader, "memory.get", agent=AGENT, memory_key="rule/maya")
    assert own["actor"] == "human:maya", own

    pinned = await trunk.call(
        trunk.reader, "memory.pin", agent=AGENT, memory_key="rule/dana", value="pinned"
    )
    assert pinned.status_code == 403, pinned.text[:400]
    judged = await trunk.call(
        trunk.reader, "memory.outcome", memory_id=mine["memory_id"], outcome="positive"
    )
    assert judged.status_code == 403, judged.text[:400]
    theirs = await trunk.call(
        trunk.reader, "memory.update", memory_key="rule/dana", value="changed"
    )
    assert theirs.status_code == 403, theirs.text[:400]
    assert theirs.json()["detail"]["hint"]["code"] == "TEAM_RULE_NOT_YOURS"

    updated = await trunk.ok(trunk.reader, "memory.update", memory_key="rule/maya", value="revised")
    assert updated["updated"] is True, updated
    deleted = await trunk.ok(trunk.reader, "memory.delete", agent=AGENT, memory_key="rule/maya")
    assert deleted["tombstoned"] is True, deleted
    # The maintainer's row is as it was written.
    kept = await trunk.ok(trunk.maintainer, "memory.get", agent=AGENT, memory_key="rule/dana")
    assert kept["value"] == "rule/dana: keep retries bounded", kept
