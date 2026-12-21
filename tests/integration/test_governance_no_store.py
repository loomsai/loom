"""With no governance journal store (`document_object_store=clickhouse`, no Postgres
authority), removals are served as before: no outbox row is written, readiness answers
200, and no health check fails for the journal (docs/architecture/governance-journal.md,
"No journal store"). Skipped where a store is configured."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from server.core import governance_journal
from tests.integration._resources import unique_org

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        governance_journal.outbox_store() is not None,
        reason="the deployment has a governance journal store",
    ),
]


ORG = unique_org("gov-nostore")


@pytest.fixture
async def client(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[httpx.AsyncClient]:
    """An admin of the test's org, who may delete a namespace and read the org's health."""
    token = mint_test_token(org=ORG, roles=["admin", "org_admin", "writer"])
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=120.0
    ) as c:
        yield c


async def _ok(client: httpx.AsyncClient, op: str, **body: Any) -> dict[str, Any]:
    r = await client.post(f"/v1/{op}", json=body)
    assert r.status_code == 200, (op, r.status_code, r.text[:500])
    return r.json()


async def test_removals_are_served_and_write_no_outbox_row(
    client: httpx.AsyncClient, ch_client: Any
) -> None:
    org, ns = ORG, f"ns-{uuid.uuid4().hex[:8]}"
    scope = {"org": org, "namespace": ns}
    await _ok(client, "memory.set", **scope, agent="planner", memory_key="doomed", value="x")
    deleted = await _ok(client, "memory.delete", **scope, agent="planner", memory_key="doomed")
    assert deleted["tombstoned"]
    await _ok(client, "namespace.register", **scope, owner_email="alice@example.com")
    assert (await _ok(client, "namespace.delete", **scope))["deleted"] is True

    count = ch_client.query(
        "SELECT count() FROM loom.governance_outbox WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows[0][0]
    assert count == 0
    assert (await client.get("/v1/health/ready")).status_code == 200
    health = await _ok(client, "ops.health", org=org)
    failed = [c["name"] for c in health["checks"] if c["status"] == "fail"]
    assert not [name for name in failed if "governance" in name or "journal" in name], failed
