"""A refusal by a token bucket names the bucket: `CheckResult.tier`, which a 429 carries
as `tier` on every transport. Each tier refuses in turn, in the per-process buckets and
in the host-shared table; an allowed check names none."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, get_args

import pytest

from server.core import ratelimit
from server.core.errors import RateLimitedError
from server.core.ratelimit import CheckResult, Limit, Limiter, Slot

ORG, NS, ACTOR, SUBJECT = "acme", "team", "sa:one", "alice"
DRY = Limit(capacity=1, rate=1e-9)  # one token, never refilled within a test
WORKER_OP = "knowledge.source.worker.claim"  # a class each trust domain has a share of


@pytest.fixture(params=["per-process", "shared"])
def limiter(request: pytest.FixtureRequest, settings_override: Any, tmp_path: Path) -> Limiter:
    shared = request.param == "shared"
    table = {"ratelimit_shared_path": str(tmp_path / "rl.buckets"), "ratelimit_shared_slots": 256}
    settings_override(
        ratelimit_shared="on" if shared else "off",
        ratelimit_actor_fraction=1.0,
        ratelimit_subject_fraction=0.5,
        replica_count=1,
        web_workers=1,
        **(table if shared else {}),
    )
    lim = Limiter()
    assert lim.shared_active is shared
    return lim


def _refused(check: Callable[[], CheckResult | None]) -> CheckResult:
    """The first refusal of `check`, called until one comes; every answer before it
    allowed and naming no tier."""
    for _ in range(1000):
        r = check()
        assert r is not None
        if not r.allowed:
            return r
        assert r.tier is None
    raise AssertionError("the check never refused")


def test_a_namespace_bucket_refuses_as_namespace(limiter: Limiter) -> None:
    limiter.set_namespace_limit(NS, "memory", DRY)
    assert _refused(lambda: limiter.check(NS, "memory.search", org=ORG)).tier == "namespace"


def test_a_slot_bucket_refuses_as_slot(limiter: Limiter) -> None:
    slot = Slot("probe", ORG, SUBJECT)
    refused = _refused(lambda: limiter.check(slot, "memory.search", org=ORG, org_tier=False))
    assert refused.tier == "slot"


def test_the_org_bucket_refuses_as_org(limiter: Limiter) -> None:
    limiter.set_org_limit(ORG, "memory", DRY)
    assert _refused(lambda: limiter.check(NS, "memory.search", org=ORG)).tier == "org"
    assert _refused(lambda: limiter.check_caller(ORG, None, "memory.search")).tier == "org"


def test_an_actor_bucket_refuses_as_actor(limiter: Limiter) -> None:
    limiter.set_actor_limit(NS, ACTOR, "memory", DRY)
    refused = _refused(lambda: limiter.check(NS, "memory.search", org=ORG, actor=ACTOR))
    assert refused.tier == "actor"


def test_a_credentials_share_refuses_as_subject(limiter: Limiter) -> None:
    limiter.set_org_limit(ORG, "memory", Limit(capacity=4, rate=1e-9))  # a share of 2
    refused = _refused(lambda: limiter.check_caller(ORG, SUBJECT, "memory.search"))
    assert refused.tier == "subject"
    assert limiter.check_caller(ORG, "bob", "memory.search").allowed  # the org has tokens


def test_a_trust_domains_share_refuses_as_trust_domain(limiter: Limiter) -> None:
    limiter.set_org_limit(ORG, "source.worker.poll", Limit(capacity=4, rate=1e-9))
    assert limiter.check_caller(ORG, None, WORKER_OP, group="other").allowed
    # Two domains are active: each has half the org's bucket, and the org has tokens left.
    refused = _refused(lambda: limiter.check_caller(ORG, None, WORKER_OP, group="fleet"))
    assert refused.tier == "trust_domain"


def test_a_route_refusal_carries_the_tier(
    limiter: Limiter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ratelimit, "_limiter", limiter)
    limiter.set_namespace_limit(NS, "memory", DRY)
    ratelimit.admit_route("memory.search", NS, org=ORG, actor=None)
    with pytest.raises(RateLimitedError) as caught:
        ratelimit.admit_route("memory.search", NS, org=ORG, actor=None)
    assert caught.value.to_detail()["tier"] == "namespace"


def test_every_shared_key_prefix_names_a_tier() -> None:
    assert set(ratelimit._KEY_TIERS) == set(get_args(ratelimit._KeyPrefix))
    assert set(ratelimit._KEY_TIERS.values()) == set(get_args(ratelimit.RateTier))
