"""The instant of `namespace.rollback` is inclusive to the microsecond, against a live
Loom + ClickHouse: a rollback to the recorded time of a version keeps that version."""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("rollback-boundary")
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


async def _insert_first_version(ns: str, key: str, value: str, version: int) -> None:
    """Agent a's first version of `key` at `version`, through the memory insert funnel."""
    from server.core.ch import get_client
    from server.core.hashing import sha256_value
    from server.memory import store

    row = store.build_first_version_row(
        {
            "org": ORG,
            "namespace": ns,
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "memory_key": key,
            "memory_type": "semantic",
            "value": json.dumps(value),
            "value_json": "{}",
            "content_sha256": sha256_value(value),
            "confidence": 1.0,
            "actor": "process:itest",
            "source_class": "asserted",
            "version": version,
        },
        now=datetime.now(UTC).replace(tzinfo=None),
    )
    ch = get_client()
    await ch.connect()
    try:
        await store.insert_memory_versions([row], ch=ch)
    finally:
        await ch.disconnect()


async def test_rollback_keeps_version_at_its_recorded_time(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Two versions of a key. A rollback whose `as_of` is the recorded time of the first,
    to the microsecond, keeps the first and drops the second; one microsecond earlier
    the key did not exist yet. Fails when the threshold is floored to the microsecond:
    the first version, stamped inside it, is then above the threshold and dropped."""
    ns = f"rb-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"])
    headers = {"Authorization": f"Bearer {token}"}

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as client:

        async def call(op: str, **body: Any) -> dict[str, Any]:
            r = await client.post(
                f"/v1/{op}", json={"org": ORG, "namespace": ns, **body}, headers=headers
            )
            assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
            return dict(r.json())

        async def put(key: str, value: str) -> None:
            await call("memory.set", agent="a", memory_key=key, memory_type="semantic", value=value)

        async def versions(key: str, n: int) -> list[int]:
            async def _held() -> list[int] | None:
                rows = (await call("memory.history", agent="a", memory_key=key))["rows"]
                return [int(r["version"]) for r in rows] if len(rows) >= n else None

            return await eventually(_held, description=f"{n} versions of {key}")

        # An older key, so an instant before the key under test is inside the history.
        await put("older", "written before the key under test")
        await versions("older", 1)

        # A stamp is epoch nanoseconds; one on a whole microsecond would not tell an
        # inclusive bound from a floored one, and a clock that counts microseconds (macOS)
        # draws only those. The first version is written with a sub-microsecond part.
        key = "fact"
        first = time.time_ns() // 1_000 * 1_000 + 500
        await _insert_first_version(ns, key, "the first value", first)
        assert await versions(key, 1) == [first]
        await put(key, "the second value")
        second, held_first = await versions(key, 2)
        assert held_first == first and second > first

        recorded_at = EPOCH + timedelta(microseconds=first // 1_000)
        plan = await call("namespace.rollback", as_of=recorded_at.isoformat(), memory_keys=[key])
        assert first <= plan["version_at"] < second, plan
        assert (plan["reinstate"], plan["remove"]) == (1, 0), plan
        assert plan["sample"] == [
            {
                "memory_key": key,
                "agent": "a",
                "action": "reinstate",
                "version_from": second,
                "version_to": first,
            }
        ], plan

        earlier = recorded_at - timedelta(microseconds=1)
        before = await call("namespace.rollback", as_of=earlier.isoformat(), memory_keys=[key])
        assert before["version_at"] < first, before
        assert (before["reinstate"], before["remove"]) == (0, 1), before
        assert before["sample"][0]["action"] == "remove", before

        applied = await call(
            "namespace.rollback", as_of=recorded_at.isoformat(), memory_keys=[key], dry_run=False
        )
        assert (applied["reinstate"], applied["remove"]) == (1, 0), applied

        async def _reinstated() -> dict[str, Any] | None:
            got = await call("memory.get", agent="a", memory_key=key)
            return got if got.get("value") == "the first value" else None

        got = await eventually(_reinstated, description="the first value as the head")
        assert got["found"] is True, got
        untouched = await call("memory.get", agent="a", memory_key="older")
        assert untouched["value"] == "written before the key under test", untouched
