"""Session word statistics against live ClickHouse: the views, the per-month backfill
and the rebuild agree, and running the backfill again leaves df, N and avgdl as they were.

Skips cleanly when LOOM_CH_HOST is unset. Each test writes under its own namespace.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("LOOM_CH_HOST"),
    reason="LOOM_CH_HOST not set — integration tests require a live CH",
)

ORG = "itest-org"
TOKENS = ["deploy", "econnreset", "proxy", "canary"]
TURNS = [
    ("user", "deploy the proxy"),
    ("assistant", "the deploy failed with ECONNRESET"),
    ("user", "retry the canary deploy"),
    ("tool", "deploy deploy deploy"),  # never counted
]


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


async def _stats(ch: Any, namespace: str) -> tuple[int, float, dict[str, int]]:
    from server.knowledge.app import bm25

    bm25.reset_cache()
    stats = await bm25.session_stats(
        ch,
        org=ORG,
        namespaces=[namespace],
        corpora=("conversation",),
        floor_months={},
        tokens=TOKENS,
    )
    assert stats is not None
    return stats.n, round(stats.avgdl, 6), stats.df


async def _refill_by_month(ch: Any, namespace: str) -> None:
    """What `loom lexical-stats-rebuild --backfill` runs for one namespace."""
    from server.memory.store.term_freq import _session_insert

    params = {"org": ORG, "ns": namespace}
    months = await ch.query_all(
        "SELECT DISTINCT toYYYYMM(ts) AS m FROM loom.conversations "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        params=params,
    )
    for m in months:
        await ch.execute(
            _session_insert("conversation", by_month=True), params={**params, "month": m["m"]}
        )


@pytest.mark.asyncio
async def test_the_backfill_matches_the_views_and_a_rerun_changes_nothing(ch: Any) -> None:
    from server.memory.store.term_freq import rebuild

    namespace = f"itest-session-df-{uuid.uuid4().hex[:12]}"
    await ch.insert(
        "loom.conversations",
        [
            {
                "org": ORG,
                "namespace": namespace,
                "agent": "a",
                "thread_id": "t1",
                "msg_id": f"m{i}",
                "role": role,
                "content": text,
            }
            for i, (role, text) in enumerate(TURNS)
        ],
    )
    from_views = await _stats(ch, namespace)
    # three user and assistant turns of 3, 5 and 4 words of three bytes or more
    assert from_views == (
        3,
        round(12 / 3, 6),
        {"deploy": 3, "econnreset": 1, "proxy": 1, "canary": 1},
    )

    await ch.execute(
        "ALTER TABLE loom.session_term_freq DELETE "
        "WHERE org = {org:String} AND namespace = {ns:String} SETTINGS mutations_sync = 2",
        params={"org": ORG, "ns": namespace},
    )
    await _refill_by_month(ch, namespace)
    assert await _stats(ch, namespace) == from_views
    await _refill_by_month(ch, namespace)
    assert await _stats(ch, namespace) == from_views

    deleted = await rebuild(ch, org=ORG, namespace=namespace, planes=("sessions",))
    assert deleted["sessions"] > 0
    assert await _stats(ch, namespace) == from_views
