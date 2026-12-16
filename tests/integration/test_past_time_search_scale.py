"""A search at another time against a search of today, alone and as a burst of twenty
beside a load of today's searches, over a namespace of `LOOM_PAST_TIME_KEYS` keys (5,000
unless set) with ten versions each, against the server and a ClickHouse the run started.

Each bound compares two figures of one run, taken the same way: one search with one
search, a burst with the same burst of today's searches. Run it alone for figures: it
measures latencies, so a neighbour on the same machine moves them. It prints what it
measured.

  LOOM_PAST_TIME_KEYS=250000 pytest tests/integration/test_past_time_search_scale.py -s
"""

from __future__ import annotations

import asyncio
import os
import random
import statistics
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration._resources import minted_identity

pytestmark = [pytest.mark.usefixtures("ch_target_required"), pytest.mark.slow]

KEYS = int(os.environ.get("LOOM_PAST_TIME_KEYS") or 5_000)
VERSIONS = 10
# A search at another time may take this much longer than the p95 of today's search.
OVER_TODAY_S = 1.5
# A search at another time costs about twice a search of today, so a burst of them may
# take, and may slow today's searches by, up to three times what the same burst of
# today's searches does; more than that means they hold something a search of today
# does not.
BESIDE = 3.0
BATCH = 200
AGENT = "writer"
PLACES = ("Osaka", "Lisbon", "Berlin", "Madrid", "Dublin", "Lagos", "Quito", "Hanoi")
THINGS = ("runbook", "price list", "lease", "launch plan", "roster", "audit", "budget")
SYLLABLES = (
    "ka",
    "lo",
    "mi",
    "ren",
    "tu",
    "sha",
    "vor",
    "pel",
    "dan",
    "qui",
    "zor",
    "bex",
    "fim",
    "gul",
)


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "past-search-scale")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=300,
    ) as c:
        yield c


def _text(i: int) -> str:
    """A text unlike its neighbours, so the write path judges none a near duplicate of
    another, that still holds the words the two queries ask for."""
    rng = random.Random(i)
    words = " ".join("".join(rng.choice(SYLLABLES) for _ in range(3)) for _ in range(10))
    place, thing = PLACES[i % len(PLACES)], THINGS[i % len(THINGS)]
    return f"{words}: the {thing} of the {place} office, entry {i}"


# The versions a key held before its head: the head's row an hour earlier a version,
# with another text. They go to the history alone, as an edit leaves them.
_OLDER = """
    INSERT INTO loom.memory_versions
        (org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type,
         value, content_sha256, version, created_at, updated_at, actor, source_class)
    SELECT org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type,
           concat(value, ', draft ', toString(n)) AS text, lower(hex(SHA256(text))),
           version - n * 3600000000000, created_at, updated_at - toIntervalHour(n),
           actor, source_class
    FROM loom.memory FINAL
    ARRAY JOIN range(1, {versions:UInt8}) AS n
    WHERE org = {org:String} AND namespace = {ns:String}
"""


async def _seed(client: httpx.AsyncClient, ch: Any, me: dict[str, str]) -> datetime:
    """Write `KEYS` keys through the wire, so each has its vector, give each nine older
    versions, and edit one key in twenty after the instant returned: those are found by
    their words alone."""
    scope = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    for start in range(0, KEYS, BATCH):
        entries = [
            {"memory_key": f"k{i:07d}", "value": _text(i)}
            for i in range(start, min(start + BATCH, KEYS))
        ]
        r = await client.post("/v1/memory.bulk_set", json={**scope, "entries": entries})
        assert r.status_code == 200, r.text
    ch.command(_OLDER, parameters={"org": me["org"], "ns": me["namespace"], "versions": VERSIONS})
    held_rows = ch.query(
        "SELECT count(), uniqExact(memory_key) FROM loom.memory_versions"
        " WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": me["org"], "ns": me["namespace"]},
    ).result_rows[0]
    assert tuple(held_rows) == (KEYS * VERSIONS, KEYS), held_rows
    await asyncio.sleep(1)
    held = datetime.now(UTC)
    await asyncio.sleep(1)
    for start in range(0, KEYS, BATCH * 20):
        entries = [
            {"memory_key": f"k{i:07d}", "value": f"{_text(i)}, then revised"}
            for i in range(start, min(start + BATCH * 20, KEYS), 20)
        ]
        r = await client.post("/v1/memory.bulk_set", json={**scope, "entries": entries})
        assert r.status_code == 200, r.text
    return held


async def _timed(client: httpx.AsyncClient, body: dict[str, Any]) -> float:
    """The seconds one search took. A search that is refused fails the test with the
    refusal's status and text: a figure counts answered requests only."""
    started = time.perf_counter()
    r = await client.post("/v1/memory.search", json=body)
    assert r.status_code == 200, f"{r.status_code}: {r.text}"
    return time.perf_counter() - started


def _p95(samples: list[float]) -> float:
    return statistics.quantiles(samples, n=20)[-1]


async def _beside_a_burst(
    client: httpx.AsyncClient, today: dict[str, Any], burst: dict[str, Any]
) -> tuple[list[float], list[float]]:
    """Forty of today's searches one after another, and twenty searches of `burst` sent
    at once beside them: the seconds each of the forty took, and each of the twenty."""

    async def present_load() -> list[float]:
        return [await _timed(client, today) for _ in range(40)]

    async def burst_load() -> list[float]:
        return list(await asyncio.gather(*(_timed(client, burst) for _ in range(20))))

    beside, sent_at_once = await asyncio.gather(present_load(), burst_load())
    return beside, sent_at_once


async def test_past_time_searches_do_not_slow_present_ones(client, me, ch_client) -> None:
    """One search at another time takes no longer than the p95 of today's search plus
    1.5 s. Twenty sent at once beside a load of today's searches take no more than three
    times what twenty of today's searches sent at once take beside the same load, and
    slow that load's p95 to no more than three times what those slow it to. Every
    search measured answers 200."""
    held = await _seed(client, ch_client, me)
    scope = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    today = {**scope, "query": "the lease of the Lisbon office", "auto_touch": False}
    then = {**scope, "query": "the runbook of the Osaka office", "known_as_of": held.isoformat()}

    first = await client.post("/v1/memory.search", json=then)
    assert first.status_code == 200, first.text
    out = first.json()
    assert out["results"] and out["coverage"]["namespace"] == me["namespace"]
    assert {h["matched_on"] for h in out["results"]} <= {"vector", "words"}

    for _ in range(5):  # warm both paths before either is measured
        await _timed(client, today)
        await _timed(client, then)
    alone = [await _timed(client, today) for _ in range(40)]
    then_alone = [await _timed(client, then) for _ in range(20)]
    # The control first: the same burst of today's searches, beside the same load.
    beside_today, today_burst = await _beside_a_burst(client, today, today)
    beside, past = await _beside_a_burst(client, today, then)
    figures = {
        "keys": KEYS,
        "versions_a_key": VERSIONS,
        "today_alone_p50_ms": round(statistics.median(alone) * 1000, 1),
        "today_alone_p95_ms": round(_p95(alone) * 1000, 1),
        "today_beside_p95_ms": round(_p95(beside) * 1000, 1),
        "then_alone_p50_ms": round(statistics.median(then_alone) * 1000, 1),
        "then_alone_p95_ms": round(_p95(then_alone) * 1000, 1),
        "then_20_concurrent_max_ms": round(max(past) * 1000, 1),
        "today_20_concurrent_max_ms": round(max(today_burst) * 1000, 1),
        "today_beside_today_p95_ms": round(_p95(beside_today) * 1000, 1),
    }
    print(f"\npast-time search scale: {figures}")
    assert _p95(then_alone) <= _p95(alone) + OVER_TODAY_S, figures
    assert max(past) <= BESIDE * max(today_burst), figures
    assert _p95(beside) <= BESIDE * _p95(beside_today), figures
