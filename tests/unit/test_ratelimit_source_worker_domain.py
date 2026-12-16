"""The trust-domain tier of the rate limiter: the org's limit of each worker class,
divided among the trust domains whose agents made an attempt in the last minute. It is
drawn where the org tier is drawn, for the two worker classes only, and a domain alone
in its org is admitted exactly as an org with no such tier admits it."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from server.auth import agents
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core import ratelimit
from server.core.errors import RateLimitedError
from server.core.ratelimit import (
    DEFAULT_ORG_LIMITS,
    GROUP_ACTIVE_SECONDS,
    CheckResult,
    Limit,
    Limiter,
)
from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerClaimInput
from server.knowledge.app import source_worker_turns as turns
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates
from tests.unit.clock_fake import ManualClock

ORG = "acme"
PUT = "knowledge.source.worker.put"
CLAIM = "knowledge.source.worker.claim"
WRITES = "source.worker.write"
ORG_WRITES = DEFAULT_ORG_LIMITS[WRITES]
# Writes one agent sends before the next takes over: under its namespace's burst.
PER_AGENT = 30


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def limiter(settings_override: Any, clock: ManualClock) -> Limiter:
    settings_override(ratelimit_shared="off", replica_count=1, web_workers=1)
    return Limiter(clock=clock)


def _write(lim: Limiter, trust: str, agent: str = "a0", *, grouped: bool = True) -> CheckResult:
    return lim.check(
        agents.namespace(trust, agent),
        PUT,
        org=ORG,
        actor=agents.subject(trust, agent),
        group=trust if grouped else "",
    )


class _Fleet:
    """The agents of one trust, each sending PER_AGENT writes before the next: the
    domain's writes, held by no agent's namespace bucket."""

    def __init__(self, lim: Limiter, trust: str, *, grouped: bool = True) -> None:
        self._lim, self._trust, self._grouped, self._sent = lim, trust, grouped, 0

    def write(self, through: Limiter | None = None) -> CheckResult:
        agent = f"a{self._sent // PER_AGENT}"
        self._sent += 1
        return _write(through or self._lim, self._trust, agent, grouped=self._grouped)

    def drain(self, most: int = 1000) -> int:
        """Writes admitted before the first refusal."""
        for admitted in range(most):
            if not self.write().allowed:
                return admitted
        raise AssertionError(f"no refusal in {most} writes")


def _share(lim: Limiter, trust: str) -> Limit:
    bucket = lim._group_buckets[(ORG, trust, WRITES)]
    return Limit(capacity=bucket.capacity, rate=bucket.rate)


def test_one_domain_cannot_empty_the_orgs_bucket(limiter: Limiter) -> None:
    busy, late = _Fleet(limiter, "busy"), _Fleet(limiter, "late")
    assert late.write().allowed  # both domains are active
    assert busy.drain() == ORG_WRITES.capacity / 2
    refused = busy.write()
    assert not refused.allowed and refused.limit == ORG_WRITES.capacity / 2
    assert late.write().allowed


def test_two_subjects_of_one_domain_share_one_share(limiter: Limiter) -> None:
    assert _write(limiter, "fleet", "a0").allowed
    assert _write(limiter, "fleet", "a1").allowed
    assert list(limiter._group_buckets) == [(ORG, "fleet", WRITES)]
    assert limiter._group_buckets[(ORG, "fleet", WRITES)].tokens == ORG_WRITES.capacity - 2
    assert len(limiter._ns_buckets) == 2


def test_a_single_domain_org_is_admitted_exactly_as_before(settings_override: Any) -> None:
    settings_override(ratelimit_shared="off", replica_count=1, web_workers=1)
    answers: dict[bool, list[CheckResult | None]] = {}
    for grouped in (True, False):
        clock = ManualClock()
        lim = Limiter(clock=clock)
        fleet = _Fleet(lim, "fleet", grouped=grouped)
        group = "fleet" if grouped else ""
        seen: list[CheckResult | None] = []
        for step in range(360):
            # The namespace tier's draw, then the early charge's; time moves slower
            # than the org refills, so both admit and refuse.
            seen.append(fleet.write())
            seen.append(lim.check_caller(ORG, "sa:fleet:a0", PUT, group=group))
            clock.advance(0.01 if step % 50 else 1.5)
        answers[grouped] = seen
    assert answers[True] == answers[False]
    assert {r.allowed for r in answers[True] if r is not None} == {True, False}


def test_a_domain_silent_for_a_minute_returns_its_share(
    limiter: Limiter, clock: ManualClock
) -> None:
    assert _write(limiter, "busy").allowed
    assert _write(limiter, "late").allowed
    assert _write(limiter, "busy").allowed
    assert _share(limiter, "busy").capacity == ORG_WRITES.capacity / 2
    clock.advance(GROUP_ACTIVE_SECONDS + 1)
    assert _write(limiter, "busy").allowed
    assert _share(limiter, "busy") == ORG_WRITES
    # The late domain's next attempt is judged at half, and halves the busy one's.
    assert _write(limiter, "late").allowed
    assert _share(limiter, "late").capacity == ORG_WRITES.capacity / 2
    assert _write(limiter, "busy").allowed
    assert _share(limiter, "busy") == Limit(ORG_WRITES.capacity / 2, ORG_WRITES.rate / 2)


def test_an_attempt_counts_before_it_is_refused(limiter: Limiter, clock: ManualClock) -> None:
    busy, late = _Fleet(limiter, "busy"), _Fleet(limiter, "late")
    assert busy.drain() == ORG_WRITES.capacity  # alone: the whole org bucket
    assert not late.write().allowed  # the org bucket is empty
    assert not busy.write().allowed
    assert _share(limiter, "busy") == Limit(ORG_WRITES.capacity / 2, ORG_WRITES.rate / 2)
    # A second of refill is the org's rate; each domain takes half of it.
    clock.advance(1.0)
    assert busy.drain() == ORG_WRITES.rate / 2
    assert late.drain() == ORG_WRITES.rate / 2


def test_a_subject_that_is_not_a_workload_agent_keeps_todays_tiers(limiter: Limiter) -> None:
    assert agents.trust_of("sa:fleet:a0") == "fleet"
    assert agents.trust_of("ada@example.com") == ""
    assert agents.trust_of("sa:bot") == ""
    assert agents.trust_of("") == ""
    assert limiter.check("notes", PUT, org=ORG, actor="sa:bot", group="").allowed
    assert limiter.check_caller(ORG, "sa:bot", PUT, group="").allowed
    assert limiter.check("notes", PUT, actor="sa:fleet:a0", group="fleet").allowed  # no org
    assert not limiter._group_buckets and not limiter._group_seen


def test_any_other_class_ignores_the_group(limiter: Limiter) -> None:
    assert limiter.check("notes", "knowledge.add", org=ORG, group="fleet").allowed
    assert limiter.check_caller(ORG, "sa:fleet:a0", "knowledge.add", group="fleet").allowed
    assert not limiter._group_buckets and not limiter._group_seen


def test_a_refusal_by_the_share_takes_no_token_from_the_other_tiers(limiter: Limiter) -> None:
    busy, late = _Fleet(limiter, "busy"), _Fleet(limiter, "late")
    assert late.write().allowed
    busy.drain()
    limiter.check_caller(ORG, "sa:busy:a0", PUT, group="busy")  # its subject bucket exists
    held = {
        name: {key: bucket.tokens for key, bucket in buckets.items()}
        for name, buckets in (
            ("namespace", limiter._ns_buckets),
            ("org", limiter._org_buckets),
            ("subject", limiter._subject_buckets),
            ("group", limiter._group_buckets),
        )
    }
    refused = _write(limiter, "busy", "a0")
    early = limiter.check_caller(ORG, "sa:busy:a0", PUT, group="busy")
    assert not refused.allowed and early is not None and not early.allowed
    assert held == {
        "namespace": {key: b.tokens for key, b in limiter._ns_buckets.items()},
        "org": {key: b.tokens for key, b in limiter._org_buckets.items()},
        "subject": {key: b.tokens for key, b in limiter._subject_buckets.items()},
        "group": {key: b.tokens for key, b in limiter._group_buckets.items()},
    }


def test_the_namespace_tier_draws_the_share_only_with_the_org_tier(limiter: Limiter) -> None:
    """The early charge drew the org's bucket and the domain's: the namespace tier that
    follows draws neither, and a refund gives both tokens back."""
    early = limiter.check_caller(ORG, "sa:fleet:a0", PUT, group="fleet")
    assert early is not None and early.allowed
    after = limiter.check(
        "fleet-a0", PUT, org=ORG, actor="sa:fleet:a0", org_tier=False, group="fleet"
    )
    assert after.allowed
    bucket = limiter._group_buckets[(ORG, "fleet", WRITES)]
    assert bucket.tokens == limiter._org_buckets[(ORG, WRITES)].tokens == ORG_WRITES.capacity - 1
    limiter.refund(ORG, PUT, group="fleet")
    assert bucket.tokens == limiter._org_buckets[(ORG, WRITES)].tokens == ORG_WRITES.capacity


def test_a_domain_in_a_carved_out_class_takes_no_part_of_productions_limit(
    limiter: Limiter,
) -> None:
    """Fails when a trust domain whose calls draw the `bench` buckets is counted among
    the domains that divide the production limit, or the other way round."""
    assert _write(limiter, "busy").allowed
    bench = limiter.check(
        "late-a0", PUT, org=ORG, actor="sa:late:a0", traffic_class="bench", group="late"
    )
    assert bench.allowed
    early = limiter.check_caller(ORG, "sa:late:a0", PUT, traffic_class="bench", group="late")
    assert early is not None and early.allowed
    assert _write(limiter, "busy").allowed
    assert _share(limiter, "busy") == ORG_WRITES
    carved = limiter._group_buckets[(ORG, "late", WRITES, "bench")]
    alone = limiter._org_limit_for(ORG, WRITES, "bench")
    assert (carved.capacity, carved.rate) == (alone.capacity, alone.rate)
    limiter.refund(ORG, PUT, traffic_class="bench", group="late")
    assert carved.tokens == alone.capacity - 1


def test_the_share_follows_an_org_override(limiter: Limiter) -> None:
    limiter.set_org_limit(ORG, WRITES, Limit(capacity=10, rate=1))
    assert _write(limiter, "busy").allowed
    assert _write(limiter, "late").allowed
    assert _share(limiter, "late") == Limit(capacity=5, rate=0.5)
    limiter.set_org_limit(ORG, WRITES, Limit(capacity=1, rate=1))
    assert _write(limiter, "late").allowed
    assert _share(limiter, "late") == Limit(capacity=1, rate=0.5)  # never under one token
    limiter.clear_org_limit(ORG, WRITES)
    _write(limiter, "late")  # refused: a cleared override refills no bucket
    assert _share(limiter, "late") == Limit(ORG_WRITES.capacity / 2, ORG_WRITES.rate / 2)


def test_the_bucket_follows_the_org_tier_under_two_replicas(
    limiter: Limiter, settings_override: Any
) -> None:
    assert _write(limiter, "busy").allowed
    assert _write(limiter, "late").allowed
    one = _share(limiter, "late")
    settings_override(replica_count=2)
    assert _write(limiter, "late").allowed
    assert _share(limiter, "late") == Limit(one.capacity, one.rate / 2)


def test_the_shared_table_holds_the_share(
    settings_override: Any, tmp_path: Path, clock: ManualClock
) -> None:
    settings_override(
        ratelimit_shared="on",
        ratelimit_shared_path=str(tmp_path / "rl.buckets"),
        ratelimit_shared_slots=4096,
        replica_count=1,
        web_workers=2,
    )
    one, two = Limiter(clock=clock), Limiter(clock=clock)
    store = one._store()
    assert store is not None and two._store() is not None
    try:
        for lim in (one, two):  # each process has served both domains
            assert _write(lim, "late").allowed
        busy = _Fleet(one, "busy")
        admitted = 0
        while busy.write(through=(one, two)[admitted % 2]).allowed:
            admitted += 1
        assert admitted == ORG_WRITES.capacity / 2
        tokens = store.peek(f"group\0{ORG}\0busy\0{WRITES}")
        assert tokens is not None and tokens[0] == 0
        assert _write(two, "late", "a1").allowed
        early = one.check_caller(ORG, "sa:late:a1", PUT, group="late")
        assert early is not None and early.allowed
        left = store.peek(f"group\0{ORG}\0late\0{WRITES}")
        assert left is not None and left[0] == ORG_WRITES.capacity / 2 - 2
        one.refund(ORG, PUT, group="late")
        back = store.peek(f"group\0{ORG}\0late\0{WRITES}")
        assert back is not None and back[0] == ORG_WRITES.capacity / 2 - 1
    finally:
        for lim in (one, two):
            shared = lim._store()
            if shared is not None:
                shared.close()


class _Recorder:
    """A limiter that records the group each draw names and refuses it."""

    def __init__(self) -> None:
        self.groups: list[tuple[str, str]] = []

    def check(self, namespace: str, op_name: str, *, group: str = "", **_: Any) -> CheckResult:
        self.groups.append((op_name, group))
        return CheckResult(False, 1.0, 1.0, 0.0, 1.0)

    def check_caller(
        self, org: str | None, credential: str | None, op_name: str, *, group: str = "", **_: Any
    ) -> CheckResult:
        self.groups.append((op_name, group))
        return CheckResult(False, 1.0, 1.0, 0.0, 1.0)


def _auth(subject: str, *, service_account: bool = True, org: str = ORG) -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org=org,
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=service_account,
    )


def test_the_transport_gate_and_the_claim_pass_the_trust_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _Recorder()
    monkeypatch.setattr(ratelimit, "get_limiter", lambda: seen)
    op = OPERATIONS_BY_NAME[PUT]
    target = gates.Target(
        org=ORG, namespace="fleet-a0", named_namespace="fleet-a0", register_namespace=None
    )
    agent = _auth("sa:fleet:a0")
    # A person's subject of an agent's form names no trust: only a service account's does.
    callers = [(agent, "fleet"), (_auth("sa:fleet:a0", service_account=False), ""), (None, "")]
    callers += [(_auth("sa:bot"), ""), (_auth("ada@example.com", service_account=False), "")]
    # A token of every org is no worker of the target org, whatever its subject.
    callers += [(_auth("sa:fleet:a0", org="*"), "")]
    for auth, group in callers:
        seen.groups.clear()
        gates.charge_call(PUT, auth, {"org": ORG, "namespace": "fleet-a0"})
        gates.rate_limit(op, auth, target, "interactive")
        assert seen.groups == [(PUT, group), (PUT, group)], auth

    seen.groups.clear()
    token = current_auth_var.set(agent)
    try:
        with pytest.raises(RateLimitedError):
            asyncio.run(
                turns.handle_knowledge_source_worker_claim(
                    KnowledgeSourceWorkerClaimInput(
                        org=ORG, readers=["pages"], profile_digests=["ab" * 32]
                    )
                )
            )
    finally:
        current_auth_var.reset(token)
    assert seen.groups == [(CLAIM, "fleet")]


def test_a_wildcard_org_token_is_no_worker_and_draws_no_share(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the claim of a token of every org, whatever its subject, is answered
    a turn or draws a bucket in its handler: such a token is no worker of the org, so
    no trust domain's share is its to draw."""
    seen = _Recorder()
    monkeypatch.setattr(ratelimit, "get_limiter", lambda: seen)
    wide = AuthInfo(
        subject="sa:fleet:a0",
        org="*",
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=True,
    )
    token = current_auth_var.set(wide)
    try:
        answer = asyncio.run(
            turns.handle_knowledge_source_worker_claim(
                KnowledgeSourceWorkerClaimInput(
                    org=ORG, readers=["pages"], profile_digests=["ab" * 32]
                )
            )
        )
    finally:
        current_auth_var.reset(token)
    assert (answer.status, answer.claim) == ("none", "")
    assert seen.groups == []
