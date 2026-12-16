"""breadth_within: a policy leaf over the exposure ledger —
how many distinct memory keys the pinned principal has been shown."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime

import pytest

from server.core.event_source import ALL_EVENTS
from server.identity.app import history_policy as pol
from server.identity.domain import policy_rules as rules


def _ctx(**kw) -> rules.CallContext:
    base = dict(
        org="acme",
        namespace="shop",
        agent="webshop",
        user_id="-",
        session_id="-",
        operation="memory.search",
        actor="sa:shop-bot",
        now=datetime(2026, 9, 12, 12, 0, tzinfo=UTC),
    )
    base.update(kw)
    return rules.CallContext(**base)


class _CH:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    async def query_all(self, sql, params):
        self.calls.append((sql, params))
        return self.rows


class _Counted(_CH):
    """`_CH`, and the namespace's live-row count, recorded apart from the leaf's read."""

    def __init__(self, rows, total):
        super().__init__(rows)
        self.total, self.counts = total, []

    async def query_one(self, sql, params=None):
        self.counts.append((sql, params))
        await asyncio.sleep(0)
        return {"n": self.total}


@pytest.fixture
def clock(monkeypatch):
    """An empty live-row count cache with a 30 s TTL, on a clock the test moves."""
    from server.settings import settings
    from tests.unit.clock_fake import ManualClock

    pol._row_counts.clear()
    pol._count_tasks.clear()
    monkeypatch.setattr(settings, "policy_namespace_rows_ttl_seconds", 30)
    c = ManualClock(t=1000.0)
    monkeypatch.setattr(pol.time, "monotonic", c.monotonic)
    yield c
    pol._row_counts.clear()
    pol._count_tasks.clear()


def test_rule_parses_and_counts_as_one_leaf():
    rule = rules.parse_rule(
        {
            "policy_id": "breadth-5pct",
            "effect": "forbid",
            "actions": ["memory.*"],
            "condition": {"op": "breadth_within", "within": "1h", "cmp": "gt", "fraction": 0.05},
        }
    )
    assert rule.leaf_count() == 1
    assert rule.condition.key == "actor" and rule.condition.operation == []


def test_exactly_one_of_value_or_fraction():
    with pytest.raises(ValueError):
        rules.BreadthWithin(op="breadth_within", within="1h", cmp="gt")
    with pytest.raises(ValueError):
        rules.BreadthWithin(op="breadth_within", within="1h", cmp="gt", value=5, fraction=0.1)


def test_compiles_to_uniqexact_over_the_ledger_pinned_on_the_actor():
    leaf = rules.BreadthWithin(
        op="breadth_within",
        within="1h",
        cmp="gt",
        value=200,
        operation=["memory.search", "memory.list"],
    )
    c = rules.compile_breadth(leaf, _ctx())
    assert c is not None and c.kind == "breadth_within"
    assert "uniqExact(k)" in c.sql and "ARRAY JOIN returned_keys AS k" in c.sql
    assert rules.EXPOSURES_TABLE in c.sql
    assert "actor = {p_actor:String}" in c.sql and c.params["p_actor"] == "sa:shop-bot"
    assert "operation IN {p_ops:Array(String)}" in c.sql
    assert c.params["p_ops"] == ["memory.search", "memory.list"]
    assert c.params["p_secs"] == 3600


def test_other_pins_use_the_ledger_identity_columns():
    for key, col in (
        ("agent", "agent = {p_agent:String}"),
        ("session", "session_id = {p_session:String}"),
        ("user", "user_id = {p_user:String}"),
    ):
        leaf = rules.BreadthWithin(op="breadth_within", within="1h", cmp="gt", value=1, key=key)
        c = rules.compile_breadth(leaf, _ctx())
        assert c is not None and col in c.sql and "actor =" not in c.sql


def test_actor_pin_without_a_token_cannot_hold():
    leaf = rules.BreadthWithin(op="breadth_within", within="1h", cmp="gt", value=1)
    assert rules.compile_breadth(leaf, _ctx(actor="")) is None
    out: list = []
    holds = asyncio.run(pol._eval_leaf(leaf, _ctx(actor=""), _CH([]), out))
    assert holds is False and out[0].skipped == "no actor on this call"


def test_evaluates_count_and_fraction_forms(clock):
    ch = _Counted([{"protected_history": 0, "n": 120}], total=1500)
    out: list = []
    leaf = rules.BreadthWithin(op="breadth_within", within="1h", cmp="gt", value=100)
    assert asyncio.run(pol._eval_leaf(leaf, _ctx(), ch, out)) is True
    assert out[-1].value == {"distinct_keys": 120}
    leaf_f = rules.BreadthWithin(op="breadth_within", within="1h", cmp="gt", fraction=0.05)
    assert asyncio.run(pol._eval_leaf(leaf_f, _ctx(), ch, out)) is True
    assert out[-1].value["fraction"] == 0.08
    leaf_f2 = rules.BreadthWithin(op="breadth_within", within="1h", cmp="gt", fraction=0.10)
    assert asyncio.run(pol._eval_leaf(leaf_f2, _ctx(), ch, out)) is False


def test_forbid_rule_denies_when_breadth_exceeds_the_budget(clock):
    rule = rules.parse_rule(
        {
            "policy_id": "breadth-5pct",
            "effect": "forbid",
            "actions": ["memory.*"],
            "condition": {"op": "breadth_within", "within": "1h", "cmp": "gt", "fraction": 0.05},
        }
    )
    verdict = asyncio.run(
        pol.evaluate_rule(rule, _ctx(), _Counted([{"protected_history": 0, "n": 90}], 1000))
    )
    assert verdict.denies is True
    verdict2 = asyncio.run(
        pol.evaluate_rule(rule, _ctx(), _Counted([{"protected_history": 0, "n": 40}], 1000))
    )
    assert verdict2.denies is False


def test_gate_context_carries_the_verified_actor():
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.identity.app.policy_gate import context_for
    from server.memory.api.ops_memory import OPERATIONS

    op = next(o for o in OPERATIONS if o.name == "memory.search")
    ident = {"org": "acme", "namespace": "shop", "agent": "webshop"}
    assert context_for(op, ident, {}).actor == ""
    set_current_auth(
        AuthInfo(
            subject="sa:shop-bot",
            org="acme",
            namespaces=("shop",),
            roles=(),
            is_service_account=True,
        )
    )
    try:
        assert context_for(op, ident, {}).actor == "sa:shop-bot"
    finally:
        set_current_auth(None)


_FRACTION = rules.BreadthWithin(op="breadth_within", within="1h", cmp="gt", fraction=0.05)


def test_the_leaf_reads_only_the_exposures_and_the_events():
    c = rules.compile_breadth(_FRACTION, _ctx())
    assert c is not None
    tables = re.compile(r"\bFROM (loom\.\w+)")
    assert set(tables.findall(c.sql)) == {*tables.findall(ALL_EVENTS), rules.EXPOSURES_TABLE}
    assert "count()" not in c.sql and "FINAL" not in c.sql


def test_the_denominator_is_read_once_per_ttl_and_the_verdict_holds(clock):
    ch = _Counted([{"protected_history": 0, "n": 120}], total=1500)
    out: list = []

    async def three_calls():
        return await asyncio.gather(*(pol._eval_leaf(_FRACTION, _ctx(), ch, out) for _ in range(3)))

    assert asyncio.run(three_calls()) == [True, True, True]
    assert len(ch.counts) == 1 and len(ch.calls) == 3
    assert out[-1].value == {"distinct_keys": 120, "namespace_rows": 1500, "fraction": 0.08}
    sql, params = ch.counts[0]
    assert "FINAL" in sql and "tombstoned_at IS NULL" in sql
    assert params == {"org": "acme", "ns": "shop"}
    clock.advance(29)
    asyncio.run(pol._eval_leaf(_FRACTION, _ctx(), ch, out))
    assert len(ch.counts) == 1
    clock.advance(31)  # two TTLs old: the call waits for the recount
    ch.total = 3000  # 120 / 3000 = 0.04, under the budget
    assert asyncio.run(pol._eval_leaf(_FRACTION, _ctx(), ch, out)) is False
    assert len(ch.counts) == 2


def test_each_org_and_namespace_has_its_own_count(clock):
    totals = {("acme", "shop"): 1500, ("acme", "other"): 10, ("globex", "shop"): 20}

    class _PerScope(_Counted):
        async def query_one(self, sql, params=None):
            self.counts.append((sql, params))
            return {"n": totals[(params["org"], params["ns"])]}

    ch = _PerScope([{"protected_history": 0, "n": 1}], total=0)
    out: list = []
    for org, ns in totals:
        asyncio.run(pol._eval_leaf(_FRACTION, _ctx(org=org, namespace=ns), ch, out))
    assert [leaf.value["namespace_rows"] for leaf in out] == [1500, 10, 20]
    assert [params for _, params in ch.counts] == [{"org": org, "ns": ns} for org, ns in totals]


def test_a_count_leaf_reads_no_denominator(clock):
    ch = _Counted([{"protected_history": 0, "n": 120}], total=1500)
    out: list = []
    leaf = rules.BreadthWithin(op="breadth_within", within="1h", cmp="gt", value=100)
    assert asyncio.run(pol._eval_leaf(leaf, _ctx(), ch, out)) is True
    assert ch.counts == [] and out[-1].value == {"distinct_keys": 120}


def test_a_fraction_with_no_keys_shown_reads_no_count(clock):
    ch = _Counted([{"protected_history": 0, "n": 0}], total=1500)
    out: list = []
    assert asyncio.run(pol._eval_leaf(_FRACTION, _ctx(), ch, out)) is False
    assert ch.counts == [] and out[-1].value == {"distinct_keys": 0, "fraction": 0.0}


def test_a_count_of_0_cannot_turn_the_rule_off_as_the_namespace_fills(clock):
    ch = _Counted([{"protected_history": 0, "n": 1}], total=0)
    out: list = []

    async def calls():
        assert await pol._eval_leaf(_FRACTION, _ctx(), ch, out) is True  # a count of 0
        ch.rows, ch.total = [{"protected_history": 0, "n": 120}], 10_000
        assert await pol._eval_leaf(_FRACTION, _ctx(), ch, out) is True  # the cached 0

    asyncio.run(calls())
    assert len(ch.counts) == 1
    assert out[-1].value == {"distinct_keys": 120, "namespace_rows": 0, "fraction": 1.0}


class _CountUnavailable(OSError):
    pass


class _Fails(_Counted):
    """Counts fail while `down` is set."""

    down = True

    async def query_one(self, sql, params=None):
        self.counts.append((sql, params))
        await asyncio.sleep(0)
        if self.down:
            raise _CountUnavailable("count unavailable")
        return {"n": self.total}


def test_a_failed_count_is_the_leaf_error_and_the_next_call_counts_again(clock):
    rule = rules.parse_rule(
        {
            "policy_id": "p",
            "effect": "forbid",
            "actions": ["memory.*"],
            "condition": {"op": "breadth_within", "within": "1h", "cmp": "gt", "fraction": 0.05},
        }
    )
    ch = _Fails([{"protected_history": 0, "n": 120}], total=1500)

    async def calls():
        verdict = await pol.evaluate_rule(rule, _ctx(), ch)
        assert verdict.holds is None and verdict.errors
        # The caller sees the error's kind only; the text stays in the log.
        assert verdict.leaves[0].error == "breadth_within: _CountUnavailable"
        ch.down = False
        assert (await pol.evaluate_rule(rule, _ctx(), ch)).denies is True

    asyncio.run(calls())
    assert len(ch.counts) == 2


def test_a_failed_recount_is_logged_and_the_next_call_counts_again(clock, caplog):
    ch = _Fails([{"protected_history": 0, "n": 120}], total=1500)
    ch.down = False

    async def calls():
        assert await pol._eval_leaf(_FRACTION, _ctx(), ch, []) is True
        clock.advance(30)
        ch.down, ch.total = True, 3000
        assert await pol._eval_leaf(_FRACTION, _ctx(), ch, []) is True  # 120 / 1500
        await asyncio.wait(list(pol._count_tasks.values()))
        assert "count of acme/shop failed: count unavailable" in caplog.text
        ch.down = False
        assert await pol._eval_leaf(_FRACTION, _ctx(), ch, []) is True  # served, recounting
        await asyncio.wait(list(pol._count_tasks.values()))
        assert await pol._eval_leaf(_FRACTION, _ctx(), ch, []) is False  # 120 / 3000

    asyncio.run(calls())
    assert len(ch.counts) == 3


def test_the_count_runs_outside_the_callers_context(clock):
    from server.core import ch as ch_mod

    seen: dict = {}

    class _Seen(_Counted):
        async def query_one(self, sql, params=None):
            seen.update(
                quota=ch_mod.quota_key_var.get(),
                tag=ch_mod.current_query_tag(),
                timeout=ch_mod.statement_timeout_var.get(),
            )
            return await super().query_one(sql, params)

    async def call():
        ch_mod.set_quota_key("acme:alice")
        ch_mod.set_query_tag("memory.search req-1")
        with ch_mod.statement_timeout(0.5):
            await pol._eval_leaf(
                _FRACTION, _ctx(), _Seen([{"protected_history": 0, "n": 1}], 10), []
            )
        return ch_mod.current_query_tag()

    assert asyncio.run(call()) == "memory.search req-1"
    # The caller's deadline stays behind: the count sees the default.
    assert seen == {"quota": "acme:", "tag": "policy.namespace_rows", "timeout": 0.0}


def test_a_cancelled_caller_leaves_the_shared_count_to_the_others(clock):
    counting, released = asyncio.Event(), asyncio.Event()

    class _Blocked(_Counted):
        async def query_one(self, sql, params=None):
            self.counts.append((sql, params))
            counting.set()
            await released.wait()
            return {"n": self.total}

    ch = _Blocked([{"protected_history": 0, "n": 120}], total=1500)

    async def two_calls():
        first = asyncio.create_task(pol._eval_leaf(_FRACTION, _ctx(), ch, []))
        second = asyncio.create_task(pol._eval_leaf(_FRACTION, _ctx(), ch, []))
        await counting.wait()
        assert len(ch.calls) == 2  # both wait on the one count
        first.cancel()
        await asyncio.sleep(0)
        released.set()
        assert await second is True
        assert first.cancelled()

    asyncio.run(two_calls())
    assert len(ch.counts) == 1


def test_a_recount_serves_the_count_in_hand_under_two_ttls(clock):
    counting, released = asyncio.Event(), asyncio.Event()

    class _Slow(_Counted):
        async def query_one(self, sql, params=None):
            self.counts.append((sql, params))
            if len(self.counts) == 2:
                counting.set()
                clock.advance(20)  # the recount takes 20 s
                await released.wait()
            return {"n": self.total}

    ch = _Slow([{"protected_history": 0, "n": 120}], total=1500)

    async def calls():
        out: list = []
        await pol._eval_leaf(_FRACTION, _ctx(), ch, out)
        clock.advance(30)
        ch.total = 3000
        assert await pol._eval_leaf(_FRACTION, _ctx(), ch, out) is True  # 120 / 1500
        await counting.wait()
        assert await pol._eval_leaf(_FRACTION, _ctx(), ch, out) is True  # no second recount
        released.set()
        await asyncio.wait(list(pol._count_tasks.values()))
        assert await pol._eval_leaf(_FRACTION, _ctx(), ch, out) is False  # 120 / 3000
        clock.advance(15)  # 35 s after the recount started, 15 s after it ended
        assert await pol._eval_leaf(_FRACTION, _ctx(), ch, out) is False
        await asyncio.wait(list(pol._count_tasks.values()))
        assert len(ch.counts) == 3  # the count is aged from its start
        clock.advance(60)  # two TTLs: the next call waits for its recount
        ch.total = 1500
        assert await pol._eval_leaf(_FRACTION, _ctx(), ch, out) is True

    asyncio.run(calls())
    assert len(ch.counts) == 4
