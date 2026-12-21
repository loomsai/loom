"""An org's limits through the admin routes: a platform admin sets, lists and clears them
(`/v1/admin/tenant_quota.set`, `/v1/admin/tenant_quota.list`), every process lists the
stored limit at once and holds the org to it once the override refresh has passed, an org
admin may do neither, a ClickHouse-only server refuses a documents limit and changes
nothing, and under the Postgres authority the list shows a counted org's usage,
`ops.incidents` lists the org near its limit, a write past it is refused, and a revision,
a delete and an erasure at the limit go through."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from server.core import org_quota, pg
from server.core import runtime_overrides as ro
from server.core.ch import get_client
from tests.integration._eventually import eventually, overrides_adopted
from tests.integration._resources import auth_on, unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
async def _stores(control_plane_url: str) -> AsyncIterator[None]:
    """The stores the test reads the stored limits from, as another process does."""
    ch = get_client()
    await ch.connect()
    try:
        yield
    finally:
        org_quota.reset()
        await ch.disconnect()
        await pg.close_pool()


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _listed(c: httpx.AsyncClient, headers: dict[str, str], org: str) -> dict[str, Any]:
    r = await c.post("/v1/admin/tenant_quota.list", json={"orgs": [org]}, headers=headers)
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    (listed,) = body["orgs"]
    assert listed["org"] == org
    return {"authority": body["authority"], **{u["unit"]: u for u in listed["units"]}}


async def _authority(url: str) -> str:
    async with httpx.AsyncClient(base_url=url, timeout=10) as c:
        return str((await c.get("/v1/health")).json().get("storage_authority"))


async def _set(c: httpx.AsyncClient, headers: dict[str, str], body: dict[str, Any]) -> Any:
    """`tenant_quota.set`'s answer. The process that took it holds the org to it at once,
    the others at their next override refresh (`overrides_adopted`)."""
    r = await c.post("/v1/admin/tenant_quota.set", json=body, headers=headers)
    assert r.status_code == 200, r.text[:300]
    return r.json()


async def _completed(c: httpx.AsyncClient, headers: dict[str, str], saga: dict[str, Any]) -> None:
    """Wait for the erasure `saga` (`erasure.request`'s answer) to complete."""

    async def done() -> bool:
        body = {"erasure_id": saga["erasure_id"]}
        r = await c.post("/v1/erasure.status", json=body, headers=headers)
        return r.status_code == 200 and r.json()["status"] == "completed"

    if saga["status"] != "completed":
        await eventually(done, max_wait=120, description="the erasure to complete")


async def test_a_platform_admin_sets_lists_and_clears_an_orgs_repository_limit(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """The repository limit holds in both modes: set, every process lists it as the org's
    own at once, from the stored limits; cleared, the default applies again."""
    org = unique_org("quota-repos")
    admin = _bearer(mint_test_token(org=org, roles=["platform_admin"]))
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        before = await _listed(c, admin, org)
        default = before["code_repos"]["default"]
        assert before["code_repos"]["own"] is None and before["code_repos"]["limit"] == default
        set_ = await _set(c, admin, {"org": org, "unit": "code_repos", "limit": 7})
        assert set_ == {"ok": True, "org": org, "unit": "code_repos", "limit": 7, "previous": None}
        listed = (await _listed(c, admin, org))["code_repos"]
        assert listed == {
            "unit": "code_repos",
            "own": 7,
            "default": default,
            "limit": 7,
            "usage": 0,
            "usage_unread": False,
            "ratio": 0.0,
            "enforced": True,
        }
        cleared = await _set(c, admin, {"org": org, "unit": "code_repos", "clear": True})
        assert cleared["previous"] == 7
        after = (await _listed(c, admin, org))["code_repos"]
        assert (after["own"], after["limit"]) == (None, default)
    assert (org, "code_repos") not in (await ro.load()).get(ro.TENANT_QUOTA, {})


async def test_an_org_admin_may_neither_set_nor_list_its_orgs_limits(
    control_plane_url: str, mint_test_token: Any
) -> None:
    if not await auth_on(control_plane_url):
        pytest.skip("the server under test checks no bearer: every caller is its admin")
    org = unique_org("quota-org-admin")
    org_admin = _bearer(mint_test_token(org=org, roles=["org_admin"]))
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        set_ = await c.post(
            "/v1/admin/tenant_quota.set",
            json={"org": org, "unit": "code_repos", "limit": 100},
            headers=org_admin,
        )
        listed = await c.post(
            "/v1/admin/tenant_quota.list", json={"orgs": [org]}, headers=org_admin
        )
    for refused in (set_, listed):
        assert refused.status_code == 403, refused.text[:300]
        assert refused.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert (org, "code_repos") not in (await ro.load()).get(ro.TENANT_QUOTA, {})


async def test_a_clickhouse_only_server_refuses_a_documents_limit_and_changes_nothing(
    control_plane_url: str, mint_test_token: Any
) -> None:
    if await _authority(control_plane_url) == "postgres":
        pytest.skip("the server under test holds orgs to a documents limit")
    org = unique_org("quota-ch-only")
    admin = _bearer(mint_test_token(org=org, roles=["platform_admin"]))
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        r = await c.post(
            "/v1/admin/tenant_quota.set",
            json={"org": org, "unit": "documents", "limit": 5},
            headers=admin,
        )
        assert r.status_code == 409, r.text[:300]
        detail = r.json()["detail"]
        assert detail["code"] == "PRECONDITION_FAILED"
        assert "Postgres memory authority" in detail["message"]
        listed = await _listed(c, admin, org)
    assert listed["authority"] == "clickhouse"
    assert (listed["documents"]["enforced"], listed["documents"]["own"]) == (False, None)
    assert (org, "documents") not in (await ro.load()).get(ro.TENANT_QUOTA, {})


async def test_under_postgres_a_counted_org_near_its_documents_limit_is_listed_and_held(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """At 4 of 5 documents the list shows usage 4 and ratio 0.8 and `ops.incidents` lists a
    `quota` warning; the fifth is admitted and the sixth refused with the count it was
    checked against. At the limit a revision, a delete and an erasure of the namespace still
    go through, and the list follows each."""
    os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    if await _authority(control_plane_url) != "postgres":
        pytest.skip("the server under test is not of the Postgres authority")
    assert pg.enabled(), "the pytest process needs LOOM_STORAGE_AUTHORITY=postgres too"
    org = unique_org("quota-documents")
    admin = _bearer(mint_test_token(org=org, roles=["platform_admin"]))
    writer = _bearer(mint_test_token(org=org, namespaces=["*"], roles=["org_admin"]))

    async def add(c: httpx.AsyncClient, i: int, content: str = "text") -> httpx.Response:
        body = {"org": org, "namespace": "docs", "source_uri": f"doc-{i}", "content": content}
        return await c.post("/v1/knowledge.add", json=body, headers=writer)

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _set(c, admin, {"org": org, "unit": "documents", "limit": 5})
        await overrides_adopted()
        for i in range(4):
            assert (await add(c, i)).status_code == 200
        # The recount worker counts the org; the workers are off here.
        await pg.execute(
            "UPDATE loom.org_usage_counts SET counted_at = now() "
            "WHERE org = $1 AND unit = 'documents' AND shard = 0",
            org,
        )
        listed = (await _listed(c, admin, org))["documents"]
        assert (listed["usage"], listed["limit"], listed["ratio"]) == (4, 5, 0.8)
        incidents = await c.post("/v1/ops.incidents", json={"org": org}, headers=writer)
        assert incidents.status_code == 200, incidents.text[:300]
        quota = [i for i in incidents.json()["incidents"] if i["kind"] == "quota"]
        assert quota == [
            {
                "kind": "quota",
                "subject": "documents",
                "severity": "warn",
                "detail": "80% of the org's documents limit",
                "age_s": None,
            }
        ]
        assert (await add(c, 4)).status_code == 200
        refused = await add(c, 5)
        assert refused.status_code == 409, refused.text[:300]
        detail = refused.json()["detail"]
        assert detail["code"] == "QUOTA_EXCEEDED"
        assert (detail["unit"], detail["limit"], detail["usage"]) == ("documents", 5, 5)
        assert (await add(c, 0, content="revised text")).status_code == 200
        gone = {"org": org, "namespace": "docs", "source_uri": "doc-0"}
        deleted = await c.post("/v1/knowledge.delete", json=gone, headers=writer)
        assert deleted.status_code == 200 and deleted.json()["outcome"] == "deleted"
        assert (await _listed(c, admin, org))["documents"]["usage"] == 4
        assert (await add(c, 5)).status_code == 200
        erasure = {
            "org": org,
            "scope_type": "namespace",
            "scope_value": "docs",
            "requester": "ops@example.com",
        }
        erased = await c.post("/v1/erasure.request", json=erasure, headers=writer)
        assert erased.status_code == 200, erased.text[:300]
        await _completed(c, writer, erased.json())
        assert (await _listed(c, admin, org))["documents"]["usage"] == 0
