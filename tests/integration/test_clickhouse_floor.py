"""The ClickHouse floor and the decision statements against a live store: the
deployment's settings and its readiness report the running ClickHouse as admitted, and
the erasure residue census, the revocation refresh and a statement run inside
`ch.decision_reads()` reach ClickHouse with the query condition cache off.

The funnels run in this process: each opens its own `decision_reads()` scope, so a
server's call sends what this one does. On a server, the census runs under the tag an
earlier erasure step set and repeats the text of the steps' own counts, so
`system.query_log` cannot tell its statements apart there."""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from server.auth import revocation
from server.core import ch
from server.core.schema import preflight
from server.erasure.store import census
from server.settings import settings
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")


@pytest.fixture
async def connected() -> AsyncIterator[ch.CHClient]:
    client = ch.get_client()
    await client.connect()
    yield client
    await client.disconnect()


async def test_the_settings_list_reports_the_running_clickhouse_as_admitted(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    operator = mint_test_token(org="*", roles=["platform_admin"], subject="floor-operator")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as client:
        r = await client.post(
            "/v1/admin/settings.list",
            json={"prefix": "clickhouse"},
            headers={"Authorization": f"Bearer {operator}"},
        )
    assert r.status_code == 200, r.text[:400]
    version = preflight.oldest_version(ch_client, strict=True)
    assert r.json()["clickhouse"] == {
        "version": version,
        "floor": preflight.floor_of(version),
        "admitted": True,
    }


async def test_readiness_reports_the_floor_check_passing(control_plane_url: str) -> None:
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as client:
        r = await client.get("/v1/health/ready")
    assert r.json()["checks"]["clickhouse_floor"] == {"ok": True}


async def test_decision_statements_reach_clickhouse_with_the_condition_cache_off(
    connected: ch.CHClient, ch_client: Any
) -> None:
    tag = f"it.decision-reads.{secrets.token_hex(4)}"
    ch.set_query_tag(tag)
    try:
        # Funnels that wrap themselves, and a statement the caller wraps.
        await census.residue_census(unique_org("floor"), "user_id", "ada", spellings=["ada"])
        await revocation.refresh()  # under the Postgres authority, it reads Postgres
        with ch.decision_reads():
            await connected.query_all("SELECT 1", settings={"use_query_condition_cache": 1})
    finally:
        ch.set_query_tag("")
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    rows = ch_client.query(
        "SELECT query, Settings['use_query_condition_cache'] FROM system.query_log"
        " WHERE type = 'QueryFinish' AND event_date >= yesterday()"
        " AND startsWith(log_comment, {tag:String})",
        parameters={"tag": tag},
    ).result_rows
    assert len(rows) > 1, rows
    if settings.storage_authority != "postgres":
        assert any("loom.revoked_tokens" in query for query, _ in rows), rows
    assert [query for query, cache in rows if cache != "0"] == []
