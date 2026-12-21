"""The outbound host allowlist in report mode, end to end: a webhook registration naming an
unlisted host is recorded once in the ledger as the deployment's own row (org ''), Health
names the host to a platform admin and only counts it for anyone else, the analyst's
readiness probe passes beside the row, a namespace admin cannot change the list, and the
settings history names the operator who did. Report mode refuses nothing, so the rest of
the suite is unaffected while it is on."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from server.core.webhook_secrets import webhook_secret_org_prefix
from server.insights.app import analysis
from tests.integration import _in_process
from tests.integration._eventually import eventually, overrides_adopted
from tests.integration._resources import auth_on, unique_org

pytestmark = pytest.mark.asyncio

MODE, ALLOWLIST = "outbound_hosts_mode", "outbound_hosts_allowlist"
ORG = unique_org("egress")
NS = "hooks"
OPERATOR = "egress-operator"


@pytest.fixture
async def admin(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> AsyncIterator[httpx.AsyncClient]:
    """A platform admin's client, with report mode on for the test and cleared after."""
    token = mint_test_token(org="*", roles=["platform_admin"], subject=OPERATOR)
    async with httpx.AsyncClient(
        base_url=control_plane_url, timeout=30.0, headers={"Authorization": f"Bearer {token}"}
    ) as c:
        try:
            r = await c.post("/v1/admin/settings.set", json={"name": MODE, "value": "report"})
            assert r.status_code == 200, r.text
            await overrides_adopted()
            yield c
        finally:
            for name in (MODE, ALLOWLIST):
                await c.post("/v1/admin/settings.set", json={"name": name, "clear": True})
            await overrides_adopted()


async def _egress_problem(
    c: httpx.AsyncClient, host: str = "", token: str = ""
) -> dict[str, Any] | None:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    r = await c.get("/v1/health", headers=headers)
    assert r.status_code == 200, r.text
    for p in r.json().get("problems", []):
        if p["code"] == "egress_refused" and host in p["message"]:
            return p
    return None


async def _reported(c: httpx.AsyncClient, host: str, writer: str, ch_client) -> tuple[Any, ...]:
    """The ledger row a webhook registration naming `host` leaves under report mode."""
    r = await c.post(
        "/v1/webhook.register",
        json={
            "org": ORG,
            "namespace": NS,
            "url": f"https://{host}/hook",
            "secret_ref": webhook_secret_org_prefix(ORG) + "HOOK",
        },
        headers={"Authorization": f"Bearer {writer}"},
    )
    # Report mode lets the check pass; the name then fails its own lookup.
    assert r.status_code == 422, r.text
    assert "is not on the outbound host allowlist" not in r.text

    async def recorded() -> list[tuple[Any, ...]] | None:
        return (
            ch_client.query(
                "SELECT org, namespace, agent, kind, operation, args['component'], args['mode'] "
                "FROM loom.agent_events WHERE org = '' AND kind = 'egress' "
                "AND args['host'] = {host:String}",
                parameters={"host": host},
            ).result_rows
            or None
        )

    (row,) = await eventually(recorded, max_wait=60, description="the egress ledger row")
    return row


async def test_an_unlisted_host_is_reported_once_and_named_only_to_an_operator(
    admin: httpx.AsyncClient, control_plane_url: str, mint_test_token: Callable[..., str], ch_client
) -> None:
    host = f"hooks-{uuid.uuid4().hex[:10]}.invalid"
    writer = mint_test_token(org=ORG, namespaces=[NS], roles=["admin"])
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30.0) as anyone:
        row = await _reported(anyone, host, writer, ch_client)
        assert row == ("", "", "-", "egress", "egress.refused", "web", "report")

        named = await eventually(
            lambda: _egress_problem(admin, host),
            max_wait=120,
            interval=2,
            description="Health naming the host to a platform admin",
        )
        assert named["severity"] in ("info", "warn")
        assert f"{host} from web (reported)" in named["message"]

        for token in ("", writer):  # anonymous, and a namespace admin
            counted = await _egress_problem(anyone, token=token)
            assert counted is not None and "unlisted" in counted["message"]
            assert host not in counted["message"] and " from web" not in counted["message"]

        if await auth_on(control_plane_url):  # with auth off any caller passes the admin gate
            r = await anyone.post(
                "/v1/admin/settings.set",
                json={"name": ALLOWLIST, "value": host},
                headers={"Authorization": f"Bearer {writer}"},
            )
            assert r.status_code == 403, r.text


@pytest.mark.lite_differs("insights.query runs as the analyst ClickHouse user, which chDB lacks")
async def test_the_analyst_probe_passes_beside_a_refusal_row(
    admin: httpx.AsyncClient, control_plane_url: str, mint_test_token: Callable[..., str], ch_client
) -> None:
    """The row sits in the empty org and namespace, the scope of the analyst's canary; the
    probe's leak counts read none of it, so insights.query keeps answering."""
    writer = mint_test_token(org=ORG, namespaces=[NS], roles=["admin"])
    await _reported(admin, f"probe-{uuid.uuid4().hex[:10]}.invalid", writer, ch_client)
    async with _in_process.stores():
        await analysis.load_secrets(may_draw=False)
        assert await analysis._probe() == ("", False, "")

    async def answered() -> httpx.Response | None:
        r = await admin.post(
            "/v1/insights.query",
            json={"org": ORG, "namespace": NS, "sql": "SELECT 1"},
            headers={"Authorization": f"Bearer {writer}"},
        )
        # A full rate-limit bucket, or OVERLOADED before a replica's first probe answer.
        waits = r.status_code == 429 or "OVERLOADED" in r.text
        return None if waits else r

    r = await eventually(answered, max_wait=60, interval=2, description="insights.query")
    assert r.status_code == 200 and r.json()["rows"] == [[1]], r.text


async def test_enforce_needs_a_list_and_each_change_is_recorded(
    admin: httpx.AsyncClient, control_plane_url: str
) -> None:
    r = await admin.post("/v1/admin/settings.set", json={"name": MODE, "value": "enforce"})
    assert r.status_code == 422, r.text
    assert "needs outbound_hosts_allowlist" in r.text
    r = await admin.post("/v1/admin/settings.set", json={"name": ALLOWLIST, "value": "*"})
    assert r.status_code == 422, r.text
    listed = ".example.com, 198.51.100.0/24"
    r = await admin.post("/v1/admin/settings.set", json={"name": ALLOWLIST, "value": listed})
    assert r.status_code == 200, r.text

    async def recorded() -> list[dict[str, Any]] | None:
        r = await admin.post("/v1/admin/settings.history", json={"name": ALLOWLIST, "limit": 5})
        assert r.status_code == 200, r.text
        changes = [c for c in r.json()["changes"] if c["value"] == listed]
        return changes or None

    (latest, *_) = await eventually(recorded, max_wait=30, description="the allowlist change")
    assert latest["name"] == ALLOWLIST
    if await auth_on(control_plane_url):  # with auth off the change is the local admin's
        assert latest["actor"] == OPERATOR
