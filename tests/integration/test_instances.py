"""`loom.instances` under ClickHouse-only, against a live ClickHouse: the leader's sweep of
the KeeperMap (`server/core/instances.py`). The Postgres authority's table is
tests/integration/test_instances_pg.py's."""

from __future__ import annotations

import math
import secrets

import pytest

from server.core import election_fence, instances, pg
from server.core.ch import get_client

pytestmark = pytest.mark.destructive


@pytest.mark.asyncio
async def test_the_leader_keeps_the_newest_beat_of_each_schema_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A walk counts only after an older build's last beat: the leader's sweep of
    `loom.instances` keeps that beat however long ago it stopped."""
    if pg.enabled():
        pytest.skip("the KeeperMap's sweep, which ClickHouse-only runs")
    c = get_client()
    await c.connect()
    tag = secrets.token_hex(4)
    # Versions no real build runs, so no other process's row is the newest of them.
    old, newer = 4_000_000_000, 4_000_000_001
    rows = {f"it-{tag}-last": (old, 2), f"it-{tag}-first": (old, 3), f"it-{tag}-n": (newer, 2)}
    try:
        for instance_id, (version, hours) in rows.items():
            await c.execute(
                "INSERT INTO loom.instances (instance_id, schema_version, heartbeat_at, stopped)"
                " VALUES ({id:String}, {v:UInt32}, now64(3) - toIntervalHour({h:UInt8}), 1)",
                params={"id": instance_id, "v": version, "h": hours},
            )
        monkeypatch.setattr(instances, "_pruned_at", -math.inf)
        await instances._prune(c, election_fence.UNFENCED)
        kept = await c.query_all(
            "SELECT instance_id FROM loom.instances WHERE has({ids:Array(String)}, instance_id)",
            params={"ids": list(rows)},
        )
        assert {r["instance_id"] for r in kept} == {f"it-{tag}-last", f"it-{tag}-n"}
    finally:
        await c.execute(
            "ALTER TABLE loom.instances DELETE WHERE has({ids:Array(String)}, instance_id)",
            params={"ids": list(rows)},
        )
        await c.disconnect()
