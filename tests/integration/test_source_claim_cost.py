"""What the source's claim adds to a document write, on the test ClickHouse: one claim
taken, the head read under it and the claim released, 200 times. Prints the
percentiles, which set the write ops' budgets (`OP_BUDGETS_P99_MS`), and fails only far
past them."""

from __future__ import annotations

import statistics
import time
import uuid

import pytest

from server.core.ch import get_client
from server.knowledge.app import source_claims
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

CYCLES = 200
P99_BOUND_MS = 250  # loose: a shared CI runner must not flake on it


@pytest.mark.asyncio
async def test_a_claim_and_the_head_read_under_it_are_cheap() -> None:
    org, ns = unique_org("kclaimcost"), f"kcc-{uuid.uuid4().hex[:8]}"
    took: list[float] = []
    client = get_client()
    await client.connect()
    try:
        for i in range(CYCLES):
            uri = f"doc://cost-{i % 10}"
            started = time.perf_counter()
            async with source_claims.holding_source(org, ns, uri):
                await source_claims.heads_under_claim(org, ns, {uri: None})
            took.append((time.perf_counter() - started) * 1000)
    finally:
        await client.disconnect()
    cuts = statistics.quantiles(took, n=100)
    p50, p95, p99 = cuts[49], cuts[94], cuts[98]
    print(f"source claim + head read: p50 {p50:.1f} ms, p95 {p95:.1f} ms, p99 {p99:.1f} ms")
    assert p99 <= P99_BOUND_MS
