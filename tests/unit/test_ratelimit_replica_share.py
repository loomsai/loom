"""Each replica's copy of a bucket when a load balancer deals requests at random."""

from __future__ import annotations

import random

import pytest

from server.core import instances
from server.core import runtime_overrides as ro
from server.core.ratelimit import DEFAULT_LIMITS, Limit, Limiter, Slot, TokenBucket
from tests.unit.clock_fake import ManualClock


@pytest.mark.parametrize(("replicas", "workers"), [(50, 1), (4, 2)])
def test_each_replica_keeps_the_capacity_and_divides_the_rate(
    settings_override, replicas: int, workers: int
) -> None:
    """With per-process buckets every web process holds a full-capacity copy."""
    settings_override(replica_count=replicas, web_workers=workers, ratelimit_shared="off")
    lim = Limiter(clock=ManualClock())
    for op_class in ("memory", "memory.read"):
        base = DEFAULT_LIMITS[op_class]
        limit = lim._ns_limit_for("ns", op_class)
        assert limit.capacity == base.capacity
        assert limit.rate == base.rate / (replicas * workers)


def test_a_namespace_at_its_limit_is_admitted_across_randomly_dealt_replicas(
    settings_override,
) -> None:
    """One namespace sends `memory` ops at exactly its limit, each to a random one of
    50 replicas. Each copy starts at a random fill, as after a while of such traffic."""
    settings_override(replica_count=50, web_workers=1, ratelimit_shared="off")
    clock = ManualClock()
    limit = Limiter(clock=clock)._ns_limit_for("ns", "memory")
    rng = random.Random(1)
    replicas = [TokenBucket(limit, clock=clock) for _ in range(50)]
    for bucket in replicas:
        bucket.tokens = rng.uniform(0, bucket.capacity)
    sent = admitted = 0
    while clock.t < 5000:
        clock.advance(rng.expovariate(DEFAULT_LIMITS["memory"].rate))
        sent += 1
        admitted += rng.choice(replicas).try_acquire()
    assert admitted / sent >= 0.99


@pytest.mark.parametrize(("replicas", "burst"), [(5, 2), (50, 1)])
def test_a_skill_delete_divides_its_capacity_too(
    settings_override, replicas: int, burst: int
) -> None:
    """Each delete queues a rewrite of the one skills table: a replica's copy holds its
    share of the 10-delete burst, never under one."""
    settings_override(replica_count=replicas, web_workers=1, ratelimit_shared="off")
    lim = Limiter(clock=ManualClock())
    allowed = [lim.check("ns", "skill.delete", org="o").allowed for _ in range(burst + 1)]
    assert allowed == [True] * burst + [False]
    assert lim._org_limit_for("o", "skill.delete").capacity == max(1, 30 / replicas)
    lim.set_namespace_limit("ns", "skill.delete", Limit(capacity=20, rate=1))
    assert lim._ns_buckets[("o", "ns", "skill.delete")].capacity == max(1, 20 / replicas)


@pytest.mark.parametrize("replicas", [1, 2])
def test_a_stored_override_below_one_token_keeps_throttling_at_one(
    settings_override, replicas: int
) -> None:
    """A call costs one token: a stored row below it holds one, so it admits a call and
    still throttles the namespace, here when it replaces a looser row with a live bucket."""
    settings_override(replica_count=replicas, web_workers=1, ratelimit_shared="off")
    lim = Limiter(clock=ManualClock())

    def adopt(capacity: float) -> None:
        row = {"capacity": capacity, "rate": 0.01}
        lim.adopt({ro.RATELIMIT_NAMESPACE: {("ns", "memory"): row}})

    adopt(2)
    assert lim.check("ns", "memory.set", org="o").limit == 2
    adopt(0.5)
    first = lim.check("ns", "memory.set", org="o")
    assert first.allowed
    assert first.limit == 1
    assert not lim.check("ns", "memory.set", org="o").allowed


def test_a_live_slot_follows_a_replica_joining(
    settings_override, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a slot keeps the rate it was made with as a replica joins: its rate is
    the deployment's, shared by the replicas, and its capacity is each replica's, as a
    namespace's bucket."""
    settings_override(replica_count=1, web_workers=1, ratelimit_shared="off")
    lim = Limiter(clock=ManualClock())
    slot = Slot("mcp-session-end", "o", "alice")
    assert lim.check(slot, "run.complete", org="o").limit == 50
    bucket = lim._slot_buckets[("o", "mcp-session-end", "o", "alice", "default")]
    assert bucket.rate == 10
    monkeypatch.setattr(instances, "live_hosts", lambda: 2)
    res = lim.check(slot, "run.complete", org="o")
    assert bucket.rate == 5
    assert res.limit == 50
