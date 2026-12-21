"""The early rate charge: a call's org bucket and its credential's subject bucket,
drawn from the token before any gate work, both or neither. A call refused before its
handler gets its org token back and keeps its subject token spent, so a credential
that earns only refusals empties its own bucket and leaves its org's full. The
namespace tier then draws without the org tier. Every in-process map evicts its least
recently used bucket."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.core import ratelimit
from server.core.errors import RateLimitedError
from server.core.ratelimit import DEFAULT_ORG_LIMITS, Limit, Limiter, Slot
from server.core.ratelimit_shared import MAX_MEMO, SharedBucketStore
from server.operations.base import Role


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def _auth(subject: str = "sa:bot", org: str = "acme", **kw: Any) -> AuthInfo:
    return AuthInfo(
        subject=subject, org=org, namespaces=(), roles=(Role.WRITER,), is_service_account=True, **kw
    )


@pytest.fixture
def limiter(monkeypatch: pytest.MonkeyPatch, settings_override: Any) -> Limiter:
    settings_override(
        ratelimit_shared="off", ratelimit_subject_fraction=1.0, replica_count=1, web_workers=1
    )
    lim = Limiter(clock=FakeClock())
    lim.set_org_limit("acme", "default", Limit(capacity=4, rate=0))
    monkeypatch.setattr(ratelimit, "_limiter", lim)
    return lim


def _org_tokens(lim: Limiter, org: str = "acme", op_class: str = "default") -> float:
    return lim._org_buckets[(org, op_class)].tokens


def test_the_early_charge_draws_the_org_and_the_subject_together(limiter: Limiter) -> None:
    for _ in range(4):
        assert limiter.check_caller("acme", "sa:bot", "task.list").allowed
    refused = limiter.check_caller("acme", "sa:bot", "task.list")
    assert refused is not None and not refused.allowed
    # At fraction 1.0 the subject bucket is the org bucket's size: no new cap.
    assert limiter._subject_buckets[("acme", "sa:bot", "default")].capacity == 4
    assert limiter.check_caller(None, None, "task.list") is None  # no token: no tier


def test_a_credential_over_its_subject_tier_leaves_its_org_to_another(
    limiter: Limiter, settings_override: Any
) -> None:
    settings_override(ratelimit_subject_fraction=0.5)
    assert limiter.check_caller("acme", "sa:one", "task.list").allowed
    assert limiter.check_caller("acme", "sa:one", "task.list").allowed
    assert not limiter.check_caller("acme", "sa:one", "task.list").allowed
    assert limiter.check_caller("acme", "sa:two", "task.list").allowed


@pytest.mark.parametrize("fraction", [1.0, 0.5])
def test_a_token_earning_only_refusals_empties_its_own_bucket_not_its_orgs(
    limiter: Limiter, settings_override: Any, fraction: float
) -> None:
    settings_override(ratelimit_subject_fraction=fraction)
    refused_calls = 0
    for _ in range(10):
        charge = ratelimit.charge_caller(
            "task.list", org="acme", credential="sa:prober", traffic_class=""
        )
        if charge.refused:
            break
        with ratelimit.charged(charge):
            refused_calls += 1  # refused by the gate: the handler never starts
    assert refused_calls == int(4 * fraction)
    assert _org_tokens(limiter) == 4  # every org token came back
    # The org's other credentials keep its whole budget.
    for _ in range(int(4 * fraction)):
        assert limiter.check_caller("acme", "sa:worker", "task.list").allowed


def test_a_call_whose_handler_started_keeps_its_org_token(limiter: Limiter) -> None:
    with ratelimit.charged(ratelimit.charge_caller("task.list", org="acme", credential="sa:a")):
        ratelimit.keep_charge()
    assert _org_tokens(limiter) == 3


def test_the_namespace_tier_after_an_early_charge_draws_no_org_token(limiter: Limiter) -> None:
    limiter.set_namespace_limit("n", "default", Limit(capacity=1, rate=0))
    with ratelimit.charged(ratelimit.charge_caller("task.list", org="acme", credential="sa:a")):
        assert ratelimit.org_charged()
        assert limiter.check("n", "task.list", org="acme", org_tier=False).allowed
        # Retrying into the empty namespace: 429s that spend no org token.
        for _ in range(5):
            assert not limiter.check("n", "task.list", org="acme", org_tier=False).allowed
        assert _org_tokens(limiter) == 3
        # The org's other namespace is admitted.
        assert limiter.check("m", "task.list", org="acme", org_tier=False).allowed


def test_a_wildcard_org_token_draws_its_subject_early_and_its_org_later(limiter: Limiter) -> None:
    auth = _auth(org="*")
    assert ratelimit.caller_org(auth) is None
    charge = ratelimit.charge_caller(
        "task.list", org=None, credential=ratelimit.caller_credential(auth)
    )
    assert charge.result is not None and charge.result.allowed and not charge.drew_org
    assert ("*", "sa:bot", "default") in limiter._subject_buckets
    assert ("acme", "default") not in limiter._org_buckets
    with ratelimit.charged(charge):
        assert not ratelimit.org_charged()  # the namespace tier draws the target org
        assert limiter.check("n", "task.list", org="acme", org_tier=True).allowed
    assert _org_tokens(limiter) == 3


def test_the_credential_is_the_bearer_never_a_name_a_gateway_sends(
    settings_override: Any,
) -> None:
    settings_override(trusted_callers="sa:gateway")
    # A trusted caller acts for its users: no subject tier, the org tier bounds it.
    acting = _auth(subject="alice", impersonated_by="sa:gateway")
    assert ratelimit.caller_credential(acting) is None
    assert ratelimit.caller_credential(_auth(subject="sa:gateway")) is None
    # An end user's token is keyed on its issuer, so rotating user ids shares one bucket.
    end_user = _auth(subject="user:u1", impersonated_by="https://chat.example")
    assert ratelimit.caller_credential(end_user) == "https://chat.example"
    assert ratelimit.caller_credential(_auth(subject="sa:bot")) == "sa:bot"
    assert ratelimit.caller_credential(None) is None


def test_a_trusted_caller_rotating_end_users_creates_no_subject_bucket(
    limiter: Limiter, settings_override: Any
) -> None:
    settings_override(trusted_callers="sa:gateway")
    admitted = 0
    for i in range(1000):
        auth = _auth(subject=f"person-{i}", impersonated_by="sa:gateway")
        charge = ratelimit.charge_caller(
            "task.list", org="acme", credential=ratelimit.caller_credential(auth)
        )
        admitted += not charge.refused
        charge.kept = True
    assert limiter._subject_buckets == {}
    assert admitted == 4  # the org bucket bounds the whole front end


def test_bench_traffic_draws_the_bench_org_bucket(limiter: Limiter) -> None:
    # The bench bucket is the org's times LOOM_RATELIMIT_CLASS_FRACTIONS' 0.5.
    for _ in range(2):
        assert limiter.check_caller("acme", "sa:bench", "task.list", traffic_class="bench").allowed
    assert ("acme", "default", "bench") in limiter._org_buckets
    assert ("acme", "default") not in limiter._org_buckets


def test_charge_route_refuses_with_rate_limited(limiter: Limiter) -> None:
    for _ in range(4):
        ratelimit.charge_route("task.watch", _auth()).kept = True
    with pytest.raises(RateLimitedError) as caught:
        ratelimit.charge_route("task.watch", _auth())
    assert caught.value.code == "RATE_LIMITED"
    assert caught.value.to_detail()["tier"] == "org"  # a tie with the subject reads as the org


def test_the_shared_table_refunds_the_org_token(settings_override: Any, tmp_path: Path) -> None:
    settings_override(
        ratelimit_shared="on",
        ratelimit_shared_path=str(tmp_path / "rl.buckets"),
        ratelimit_shared_slots=256,
        ratelimit_subject_fraction=1.0,
        replica_count=1,
        web_workers=1,
    )
    lim = Limiter(clock=FakeClock())
    lim.set_org_limit("acme", "default", Limit(capacity=2, rate=0))
    assert lim.check_caller("acme", "sa:p", "task.list").allowed
    assert lim.check_caller("acme", "sa:p", "task.list").allowed
    assert not lim.check_caller("acme", "sa:p", "task.list").allowed
    lim.refund("acme", "task.list")
    lim.refund("acme", "task.list")
    lim.refund("acme", "task.list")  # capped at the bucket's size
    store = lim._store()
    assert store is not None
    assert store.peek("org\0acme\0default") == (2.0, 0.0)
    assert not lim.check_caller("acme", "sa:p", "task.list").allowed  # its subject is spent
    assert lim.check_caller("acme", "sa:q", "task.list").allowed
    lim.refund("other", "task.list")  # never drawn: nothing to give back
    assert store.peek("org\0other\0default") is None


def test_the_in_process_maps_evict_the_least_recently_used(
    limiter: Limiter, monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    settings_override(ratelimit_actor_fraction=0.5)  # below 1.0 the actor tier has buckets
    monkeypatch.setattr(ratelimit, "MAX_BUCKETS", 3)
    hot_slot = Slot("kind", "o1", "sa:hot")
    limiter.check("hot", "task.list", org="o1", actor="a")
    limiter.check(hot_slot, "task.list", org="o1")
    limiter.check_caller("o1", "sa:hot", "task.list")
    hot = [
        (limiter._ns_buckets, ("o1", "hot", "default")),
        (limiter._slot_buckets, ("o1", "kind", "o1", "sa:hot", "default")),
        (limiter._org_buckets, ("o1", "default")),
        (limiter._actor_buckets, ("o1", "hot", "a", "default")),
        (limiter._subject_buckets, ("o1", "sa:hot", "default")),
    ]
    before = [buckets[key] for buckets, key in hot]
    for i in range(10):
        limiter.check(f"churn-{i}", "task.list", org=f"o-{i}", actor="a")
        limiter.check(Slot("kind", f"o-{i}", f"sa:{i}"), "task.list", org=f"o-{i}")
        limiter.check_caller(f"o-{i}", f"sa:{i}", "task.list")
        limiter.check("hot", "task.list", org="o1", actor="a")
        limiter.check(hot_slot, "task.list", org="o1")
        limiter.check_caller("o1", "sa:hot", "task.list")
    # Used on every call, each hot bucket is the one it was, never evicted and made again
    # full, as first-in-first-out eviction would.
    assert [buckets.get(key) for buckets, key in hot] == before
    assert len(limiter._ns_buckets) == 3
    assert ("o-0", "churn-0", "default") not in limiter._ns_buckets  # least recently used
    assert len(limiter._slot_buckets) == 3
    assert ("o-0", "kind", "o-0", "sa:0", "default") not in limiter._slot_buckets


def test_a_large_shared_table_keeps_a_bounded_memo(tmp_path: Path) -> None:
    store = SharedBucketStore(str(tmp_path / "big"), 1_048_576)
    for i in range(MAX_MEMO + 5):
        store._remember(f"k{i}", i + 1, i)
    assert len(store._memo) <= MAX_MEMO


def test_a_live_subject_fraction_change_resizes_the_live_subject_buckets(
    limiter: Limiter, settings_override: Any
) -> None:
    limiter.check_caller("acme", "sa:a", "task.list")
    bucket = limiter._subject_buckets[("acme", "sa:a", "default")]
    assert bucket.capacity == 4
    settings_override(ratelimit_subject_fraction=0.5)
    limiter.check_caller("acme", "sa:a", "task.list")
    assert limiter._subject_buckets[("acme", "sa:a", "default")] is bucket
    assert bucket.capacity == 2


def test_a_trusted_callers_refused_call_keeps_its_org_token(
    limiter: Limiter, settings_override: Any
) -> None:
    settings_override(trusted_callers="sa:gateway")
    auth = _auth(subject="alice", impersonated_by="sa:gateway")
    for _ in range(4):
        charge = ratelimit.charge_caller(
            "task.list", org="acme", credential=ratelimit.caller_credential(auth)
        )
        with ratelimit.charged(charge):
            pass  # refused by a gate: the handler never starts
    assert _org_tokens(limiter) == 0


def test_an_org_override_resizes_the_subject_buckets(limiter: Limiter) -> None:
    limiter.check_caller("acme", "sa:a", "task.list")
    limiter.set_org_limit("acme", "default", Limit(capacity=10, rate=1))
    assert limiter._subject_buckets[("acme", "sa:a", "default")].capacity == 10
    limiter.clear_org_limit("acme", "default")
    bucket = limiter._subject_buckets[("acme", "sa:a", "default")]
    assert bucket.capacity == DEFAULT_ORG_LIMITS["default"].capacity


def test_churn_of_namespace_names_evicts_no_slot(
    limiter: Limiter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the slots share the map of the namespace buckets: that map evicting
    its least recently used bucket evicts no slot, which keeps its fill."""
    monkeypatch.setattr(ratelimit, "MAX_BUCKETS", 3)
    limiter.check(Slot("kind", "o1", "sa:idle"), "task.list", org="o1")
    slots = dict(limiter._slot_buckets)
    for i in range(10):
        limiter.check(f"churn-{i}", "task.list", org="o1")
    assert len(limiter._ns_buckets) == 3  # the sentinel: the namespace map evicted
    assert limiter._slot_buckets == slots
    assert slots[("o1", "kind", "o1", "sa:idle", "default")].tokens == 49
