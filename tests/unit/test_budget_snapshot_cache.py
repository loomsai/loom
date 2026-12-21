"""A paid call reads its namespace's caps and spend, its users included, from one
per-process entry read in one statement, not from a read per call: a fresh entry
answers every check, a fail-open check is also answered from an older one while one
background read refreshes it, and a read that fails backs its namespace off."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.observability import budget, metrics
from server.settings import settings
from tests.unit.budget_fake import age_entry, spend_rows
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

Pair = tuple[str, str]


class _CH:
    """Answers the spend statement from `policy` (a `loom.namespaces` row), `ops` and
    `users` per namespace (`spend_rows`) as they are when it starts; each read is kept.
    `gate` holds the answers until set, and `down` then fails them."""

    def __init__(self) -> None:
        self.policy: dict[Pair, dict[str, Any]] = {}
        self.ops: dict[Pair, dict[str, float]] = {}
        self.users: dict[Pair, dict[str, float]] = {}
        self.reads: list[dict[str, Any]] = []
        self.sequential: list[bool] = []
        self.down = False
        self.gate: asyncio.Event | None = None

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.reads.append(params)
        self.sequential.append(sequential_reads_active())
        rows: list[dict[str, Any]] = []
        for pair in params["pairs"]:
            rows += spend_rows(
                pair,
                params,
                policy=self.policy.get(pair),
                ops=self.ops.get(pair),
                users=self.users.get(pair),
            )
        if self.gate is not None:
            await self.gate.wait()
        if self.down:
            raise RuntimeError("ch down")
        return rows

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        # The status's count of unpriced ops, which no cap check reads.
        assert "unpriced_calls > 0" in sql
        return {"unpriced_ops": 0}


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> _CH:
    client = _CH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr(settings, "default_daily_cost_cap_usd", 0.0)
    monkeypatch.setattr(settings, "default_daily_user_cost_cap_usd", 0.0)
    monkeypatch.setattr(settings, "budget_spend_cache_seconds", 60.0)
    monkeypatch.setattr(settings, "budget_spend_stale_seconds", 600.0)
    monkeypatch.setattr(budget, "_GATHER_S", 0.0)
    return client


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    counts = {"backoff": 0, "unverified": 0}

    def tick(name: str) -> Any:
        return lambda: counts.__setitem__(name, counts[name] + 1)

    monkeypatch.setattr(metrics, "record_budget_backoff_served", tick("backoff"))
    monkeypatch.setattr(metrics, "record_budget_unverified", tick("unverified"))
    return counts


def _caps(cap: float, user_cap: float = 0.0, inbox: str = "") -> dict[str, Any]:
    return {
        "daily_cost_cap_usd": cap,
        "daily_user_cost_cap_usd": user_cap,
        "budget_alert_inbox": inbox,
    }


def _past_the_inline_wait(pair: Pair) -> None:
    """Make the last failed read of `pair` older than the in-line wait; its background
    backoff holds on."""
    budget._failed_at.put(pair, time.monotonic() - budget._INLINE_RETRY_S, ttl_s=60.0)


async def _settle() -> None:
    """Let the background reads started so far finish."""
    if budget._refresher is not None:
        await budget._refresher


@pytest.fixture
def status(ch: _CH, monkeypatch: pytest.MonkeyPatch) -> Any:
    """`cost.budget_status` as a platform admin of org 'o'."""
    from server.auth.jwt import AuthInfo
    from server.insights.api.models_cost import BudgetStatusInput
    from server.insights.app import cost
    from server.operations.base import Role

    auth = AuthInfo(
        subject="operator",
        org="o",
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)
    monkeypatch.setattr(cost, "get_client", lambda: ch)

    async def call(namespace: str, user_id: str = "") -> Any:
        return await cost.handle_budget_status(
            BudgetStatusInput(org="o", namespace=namespace, user_id=user_id or None)
        )

    return call


async def test_a_namespaces_paid_calls_read_it_once_per_ttl(ch: _CH) -> None:
    """100 paid calls by 100 named users read the namespace's caps, spend and users in
    one statement; the same calls again read nothing."""
    ch.policy[("o", "n")] = _caps(10.0, 1.0)
    ch.ops[("o", "n")] = {"": 2.0, "code.ask": 1.0}
    ch.users[("o", "n")] = {f"u{i}": i / 100 for i in range(100)}
    for _ in range(2):
        for i in range(100):
            uid = f"u{i}"
            assert await budget.namespace_over_cap("o", "n", user_id=uid) is False
            assert await budget.namespace_budget_ratio("o", "n", user_id=uid) == max(0.3, i / 100)
            assert await budget.operation_over_share("o", "n", user_id=uid) is False
    assert len(ch.reads) == 1


async def test_users_are_read_only_where_a_user_cap_applies_or_status_asks(ch: _CH) -> None:
    ch.policy[("o", "n")] = _caps(10.0)
    ch.ops[("o", "n")] = {"": 2.0}
    ch.users[("o", "n")] = {"alice": 1.5, "bob": 0.5}
    await budget.namespace_over_cap("o", "n", user_id="alice")
    assert budget._entries.get(("o", "n")).users is None  # type: ignore[union-attr]
    # A status call that asks for a user reads them once, and the guards use that read.
    status = await budget.budget_snapshot("o", "n", user_id="alice", for_status=True)
    assert (status.user_spent, status.user_cap) == (1.5, 0.0)
    bob = await budget.budget_snapshot("o", "n", user_id="bob", for_status=True)
    assert bob.user_spent == 0.5
    await budget.namespace_over_cap("o", "n", user_id="bob")
    assert [r["users"] for r in ch.reads] == [False, True]


async def test_a_user_cap_reads_the_users_figure_and_a_share_its_operations(ch: _CH) -> None:
    ch.policy[("o", "n")] = _caps(10.0, 1.0)
    ch.ops[("o", "n")] = {"": 2.0, "worker.curator": 3.0}
    ch.users[("o", "n")] = {"alice": 1.0}
    assert await budget.namespace_over_cap("o", "n", user_id="alice") is True
    assert await budget.namespace_over_cap("o", "n", user_id="bob") is False
    assert await budget.namespace_over_cap("o", "n", operation="worker.curator", share=0.3)
    assert not await budget.namespace_over_cap("o", "n", operation="assistant.ask", share=0.3)
    snapshot = await budget.budget_snapshot("o", "n", operation="worker.curator")
    assert (snapshot.spent, snapshot.own) == (5.0, 3.0)
    assert not hasattr(snapshot, "user_own")
    assert len(ch.reads) == 1


async def test_a_cap_written_in_this_process_is_read_at_the_next_check(ch: _CH) -> None:
    from server.identity.app.namespace import _forget_cached_settings

    ch.policy[("o", "n")] = _caps(10.0)
    ch.ops[("o", "n")] = {"": 2.0}
    assert await budget.namespace_over_cap("o", "n") is False
    ch.policy[("o", "n")] = _caps(1.0)
    assert await budget.namespace_over_cap("o", "n") is False  # this entry
    _forget_cached_settings("o", "n")  # what namespace.register does after its write
    assert await budget.namespace_over_cap("o", "n") is True
    assert len(ch.reads) == 2


@pytest.mark.parametrize("background", [False, True])
async def test_a_read_in_flight_when_a_cap_is_written_keeps_no_entry(
    ch: _CH, background: bool
) -> None:
    """A read that began before the write answers the check that was waiting on it, and
    the next check reads again: in line or in the background, the old row is not kept."""
    ch.policy[("o", "n")] = _caps(10.0)
    ch.ops[("o", "n")] = {"": 2.0}
    if background:
        await budget.namespace_over_cap("o", "n")
        age_entry(("o", "n"), 61)
        ch.gate = asyncio.Event()
        assert await budget.namespace_over_cap("o", "n") is False  # starts the background read
        await asyncio.sleep(0.01)
        waiting = asyncio.create_task(budget.operation_over_share("o", "n"))  # joins it
    else:
        ch.gate = asyncio.Event()
        waiting = asyncio.create_task(budget.namespace_over_cap("o", "n"))
    await asyncio.sleep(0.01)
    ch.policy[("o", "n")] = _caps(1.0)
    budget.forget("o", "n")
    ch.gate.set()
    assert await waiting is False
    await _settle()
    assert ("o", "n") not in budget._entries
    assert await budget.namespace_over_cap("o", "n") is True
    assert len(ch.reads) == 2 + background


async def test_concurrent_misses_share_one_read_and_a_cancelled_one_fails_none(ch: _CH) -> None:
    ch.policy[("o", "n")] = _caps(1.0)
    ch.ops[("o", "n")] = {"": 2.0}
    ch.gate = asyncio.Event()
    calls = [asyncio.create_task(budget.namespace_over_cap("o", "n")) for _ in range(5)]
    await asyncio.sleep(0.01)
    calls[0].cancel()
    ch.gate.set()
    assert await asyncio.gather(*calls[1:]) == [True] * 4
    assert len(ch.reads) == 1


async def test_a_stale_entry_answers_at_once_while_one_background_read_runs(ch: _CH) -> None:
    ch.policy[("o", "n")] = _caps(1.0)
    ch.ops[("o", "n")] = {"": 0.5}
    assert await budget.namespace_over_cap("o", "n") is False
    ch.ops[("o", "n")] = {"": 2.0}  # another process's spend
    age_entry(("o", "n"), 61)
    ch.gate = asyncio.Event()
    assert await budget.namespace_over_cap("o", "n") is False  # not waiting for the read
    assert await budget.namespace_budget_ratio("o", "n") == 0.5
    await asyncio.sleep(0.01)
    assert len(ch.reads) == 2  # one background read for both
    ch.gate.set()
    await _settle()
    assert await budget.namespace_over_cap("o", "n") is True
    assert len(ch.reads) == 2


async def test_stale_keys_of_one_second_are_read_in_one_statement(ch: _CH) -> None:
    for ns in ("a", "b", "c"):
        ch.policy[("o", ns)] = _caps(1.0)
        await budget.namespace_over_cap("o", ns)
        age_entry(("o", ns), 61)
    for ns in ("a", "b", "c"):
        await budget.namespace_over_cap("o", ns)
    await _settle()
    assert [len(r["pairs"]) for r in ch.reads] == [1, 1, 1, 3]


async def test_only_a_fail_open_check_is_answered_from_a_stale_entry(ch: _CH, status: Any) -> None:
    """The assistant's share and status read again in line once the entry is past its
    TTL, and a failed read raises; a background spender reads every time."""
    ch.policy[("o", "n")] = _caps(1.0)
    await budget.namespace_over_cap("o", "n")
    await budget.namespace_over_cap("o", "n", fail_open=False)
    assert len(ch.reads) == 2
    age_entry(("o", "n"), 61)
    ch.down = True
    with pytest.raises(RuntimeError, match="ch down"):
        await budget.operation_over_share("o", "n", operation="assistant.ask", share=0.5)
    _past_the_inline_wait(("o", "n"))
    with pytest.raises(RuntimeError, match="ch down"):
        await status("n")
    assert await budget.namespace_over_cap("o", "n", fail_open=False) is True
    assert len(ch.reads) == 5


async def test_a_check_that_names_no_user_reads_no_users_uncached(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A background spender's uncached read is kept for no other check, so with no user
    named it reads no user's spend, even where a user cap applies."""
    monkeypatch.setattr(settings, "default_daily_user_cost_cap_usd", 1.0)
    ch.policy[("o", "n")] = _caps(1.0, 1.0)
    ch.users[("o", "n")] = {"alice": 2.0}
    assert await budget.namespace_over_cap("o", "n", fail_open=False) is False
    assert await budget.namespace_over_cap("o", "n", fail_open=False, user_id="alice") is True
    assert ["users" in r for r in ch.reads] == [False, True]


async def test_a_failed_read_backs_its_namespace_off(
    ch: _CH, counted: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    ch.policy[("o", "n")] = _caps(1.0)
    ch.ops[("o", "n")] = {"": 2.0}
    assert await budget.namespace_over_cap("o", "n") is True
    age_entry(("o", "n"), 61)
    ch.down = True
    draws: list[tuple[float, float]] = []
    monkeypatch.setattr(budget.random, "uniform", lambda a, b: draws.append((a, b)) or b)
    assert await budget.namespace_over_cap("o", "n") is True
    await _settle()
    assert draws == [(30.0, 60.0)] and ("o", "n") in budget._failed_at
    reads = len(ch.reads)
    # Within a second of the failure: no read, the stale entry answers a fail-open check
    # and counts, and a check that must read in line refuses.
    monkeypatch.setattr(budget, "_INLINE_RETRY_S", 60.0)  # however slow this test runs
    assert await budget.namespace_over_cap("o", "n") is True
    assert await budget.namespace_budget_ratio("o", "n") == 2.0
    with pytest.raises(budget.BudgetUnread):
        await budget.operation_over_share("o", "n")
    assert len(ch.reads) == reads and counted == {"backoff": 2, "unverified": 0}
    # With no entry, a fail-open check goes ahead unread and counts that.
    budget._entries.pop(("o", "n"))
    assert await budget.namespace_over_cap("o", "n") is False
    assert len(ch.reads) == reads and counted["unverified"] == 1
    # Past the in-line wait, a check with no entry reads again while the background
    # backoff still holds, and a good read ends the backoff.
    _past_the_inline_wait(("o", "n"))
    ch.down = False
    assert await budget.namespace_over_cap("o", "n") is True
    assert len(ch.reads) == reads + 1 and ("o", "n") not in budget._failed_at


async def test_status_during_a_backoff_answers_503_and_reads_again_after_a_second(
    ch: _CH, status: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.errors import BackendUnavailableError

    ch.policy[("o", "n")] = _caps(1.0)
    ch.ops[("o", "n")] = {"": 0.5}
    ch.down = True
    with pytest.raises(RuntimeError, match="ch down"):
        await status("n")
    monkeypatch.setattr(budget, "_INLINE_RETRY_S", 60.0)  # however slow this test runs
    with pytest.raises(BackendUnavailableError) as refused:
        await status("n")
    assert refused.value.status_code == 503 and refused.value.extra["retry_after_s"] == 1
    assert len(ch.reads) == 1
    ch.down = False
    _past_the_inline_wait(("o", "n"))
    assert (await status("n")).spent_24h_usd == 0.5
    assert len(ch.reads) == 2


async def test_an_in_line_read_joins_the_background_read_of_its_namespace(ch: _CH) -> None:
    ch.policy[("o", "n")] = _caps(1.0)
    ch.ops[("o", "n")] = {"": 0.5}
    await budget.namespace_over_cap("o", "n")
    age_entry(("o", "n"), 61)
    ch.ops[("o", "n")] = {"": 2.0}
    ch.gate = asyncio.Event()
    assert await budget.namespace_over_cap("o", "n") is False  # starts the background read
    await asyncio.sleep(0.01)
    share = asyncio.create_task(budget.operation_over_share("o", "n"))
    await asyncio.sleep(0.01)
    ch.gate.set()
    assert await share is True
    await _settle()
    assert len(ch.reads) == 2


async def test_a_backoff_lasts_half_to_one_ttl_and_at_least_a_second(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    for ttl in (60.0, 1.0, 0.0):
        monkeypatch.setattr(settings, "budget_spend_cache_seconds", ttl)
        budget._back_off(("o", "n"))
        left = budget._failed_at._items[("o", "n")].expires - time.monotonic()
        assert max(1.0, ttl / 2) - 0.5 <= left <= max(1.0, ttl)


async def test_past_the_stale_window_each_caller_keeps_its_contract(
    ch: _CH, counted: dict[str, int]
) -> None:
    ch.down = True
    assert await budget.namespace_over_cap("o", "n") is False
    budget._failed_at.clear()
    assert await budget.namespace_budget_ratio("o", "n") == 0.0
    budget._failed_at.clear()
    assert await budget.namespace_over_cap("o", "n", fail_open=False) is True
    with pytest.raises(RuntimeError):
        await budget.operation_over_share("o", "n")
    assert counted["unverified"] == 2


async def test_a_zero_ttl_reads_on_every_call(ch: _CH, monkeypatch: pytest.MonkeyPatch) -> None:
    ch.policy[("o", "n")] = _caps(1.0)
    await budget.namespace_over_cap("o", "n")
    monkeypatch.setattr(settings, "budget_spend_cache_seconds", 0.0)
    for _ in range(3):
        await budget.namespace_over_cap("o", "n")
    assert len(ch.reads) == 4


async def test_the_ttl_is_read_at_each_check(ch: _CH, monkeypatch: pytest.MonkeyPatch) -> None:
    ch.policy[("o", "n")] = _caps(1.0)
    await budget.operation_over_share("o", "n")
    age_entry(("o", "n"), 30)
    await budget.operation_over_share("o", "n")
    monkeypatch.setattr(settings, "budget_spend_cache_seconds", 20.0)
    await budget.operation_over_share("o", "n")
    assert len(ch.reads) == 2


async def test_no_budget_read_is_sequentially_consistent(ch: _CH) -> None:
    await budget.namespace_over_cap("o", "n")
    await budget.namespace_over_cap("o", "n", fail_open=False)
    await budget.namespaces_over_cap([("o", "m")])
    assert ch.sequential == [False, False, False]


async def test_status_reports_the_figures_the_guard_used_without_a_read(
    ch: _CH, status: Any
) -> None:
    ch.policy[("o", "n")] = _caps(10.0, 2.0)
    ch.ops[("o", "n")] = {"": 4.0}
    ch.users[("o", "n")] = {"alice": 1.5}
    assert await budget.namespace_over_cap("o", "n", user_id="alice") is False
    out = await status("n", "alice")
    assert (out.spent_24h_usd, out.cap_usd, out.namespace_over_cap) == (1.5, 2.0, False)
    namespace = await status("n")
    assert namespace.spent_24h_usd == 4.0
    assert len(ch.reads) == 1


async def test_the_entry_cache_is_bounded_by_its_user_figures(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each entry weighs one plus its user figures; past the bound in total the least
    recently used entries leave, and an entry heavier than the bound stays alone."""
    assert budget._entries.maxweight == 500_000
    monkeypatch.setattr(budget._entries, "maxweight", 4)
    two = budget._Entry(time.monotonic(), {}, {}, {"a": 1.0, "b": 1.0})
    budget._entries.put(("o", "a"), two)
    budget._entries.put(("o", "b"), replace(two, users=None))
    assert budget._entries.weight == 4
    budget._entries.put(("o", "c"), replace(two, users=None))
    assert [p for p in (("o", "a"), ("o", "b"), ("o", "c")) if p in budget._entries] == [
        ("o", "b"),
        ("o", "c"),
    ]
    budget._entries.put(("o", "d"), replace(two, users=dict.fromkeys("abcde", 1.0)))
    assert len(budget._entries) == 1 and ("o", "d") in budget._entries


async def test_a_user_erasure_drops_the_orgs_entries_in_its_process(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.erasure.app import saga_steps
    from server.erasure.store import steps_memory

    async def scrub(org: str, user_id: str) -> int:
        return 3

    monkeypatch.setattr(steps_memory, "scrub_events_by_user", scrub)
    for pair in (("o", "a"), ("o", "b"), ("p", "a")):
        await budget.namespace_over_cap(*pair)
    assert await saga_steps._step_scrub_events_by_user("o", "alice") == 3
    assert [p for p in (("o", "a"), ("o", "b"), ("p", "a")) if p in budget._entries] == [("p", "a")]


async def test_each_check_warns_for_the_namespace_and_its_calling_user(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The warning is checked on every call, on the entry's figures, for the namespace
    and the calling user."""
    from server.observability import budget_notifications

    seen: list[str] = []
    monkeypatch.setattr(budget_notifications, "_observer", lambda w: seen.append(w.user_id))
    monkeypatch.setattr(settings, "cost_budget_alert_share", 0.5)
    ch.policy[("o", "n")] = _caps(10.0, 1.0, "inbox")
    ch.ops[("o", "n")] = {"": 6.0}
    ch.users[("o", "n")] = {"alice": 0.75, "bob": 0.25}
    for uid in ("alice", "bob", "alice"):
        await budget.namespace_over_cap("o", "n", user_id=uid)
    assert seen == ["", "alice", "", "", "alice"]
    assert len(ch.reads) == 1


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_spend_statement_reads_caps_rollup_and_tail_in_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On real SQL: the caps of each namespace, its rollup hours since the hour a day
    ago, and the ledger rows past the mark, by operation and, where a user cap applies
    or a status asks, by named user; a row that names no user counts in its namespace
    only."""
    monkeypatch.setattr(settings, "default_daily_user_cost_cap_usd", 0.0)
    rollup = "loom.agent_spend_hourly (org, namespace, scope, user_id, operation, hour, "
    rollup += "cost_usd, ingested_hwm)"
    ledger = "(ts, ingested_at, org, namespace, user_id, operation, upstream_cost_usd)"
    hour = "toStartOfHour(now() - INTERVAL 2 HOUR)"
    mark = "now64(3) - INTERVAL 2 MINUTE"
    ch = LocalCH(
        *(ddl(t) for t in ("namespaces", "agent_events", "agent_events_private")),
        ddl("agent_spend_hourly"),
        "INSERT INTO loom.namespaces (org, namespace, daily_cost_cap_usd, "
        "daily_user_cost_cap_usd, budget_alert_inbox) VALUES "
        "('o', 'n', 5, 1, 'warnings'), ('o', 'm', 0, 0, '')",
        f"INSERT INTO {rollup} VALUES ('', '', 'w', '', '', {hour}, 0, {mark}), "
        f"('o', 'n', 'n', '', 'memory.ask', {hour}, 1, {mark}), "
        f"('o', 'n', 'n', '', 'code.ask', {hour}, 0.5, {mark}), "
        f"('o', 'n', 'u', 'alice', '', {hour}, 0.75, {mark}), "
        f"('o', 'n', 'n', '', 'code.ask', toStartOfHour(now() - INTERVAL 30 HOUR), 9, {mark}), "
        f"('o', 'm', 'n', '', 'code.ask', {hour}, 2, {mark}), "
        f"('o', 'm', 'u', 'carol', '', {hour}, 2, {mark}), "
        f"('o', 'x', 'n', '', 'code.ask', {hour}, 7, {mark})",
        f"INSERT INTO loom.agent_events {ledger} VALUES "
        "(now(), now64(3), 'o', 'n', 'alice', 'memory.ask', 0.125), "
        "(now(), now64(3), 'o', 'n', '-', 'code.ask', 0.25), "
        "(now(), now64(3), 'o', 'm', 'carol', 'code.ask', 0.5), "
        "(now(), now64(3) - INTERVAL 10 MINUTE, 'o', 'n', 'alice', 'memory.ask', 8)",
        f"INSERT INTO loom.agent_events_private {ledger} VALUES "
        "(now(), now64(3), 'o', 'n', 'bob', 'memory.ask', 0.0625)",
    )
    pairs = [("o", "n"), ("o", "m"), ("o", "z")]
    read = await budget._read(pairs, users="capped", ch=ch)
    n, m, z = (read[p] for p in pairs)
    assert n.policy == {
        "daily_cost_cap_usd": 5.0,
        "daily_user_cost_cap_usd": 1.0,
        "budget_alert_inbox": "warnings",
    }
    assert n.ops == {"memory.ask": 1.1875, "code.ask": 0.75}
    assert n.users == {"alice": 0.875, "bob": 0.0625}
    assert (m.ops, m.users) == ({"code.ask": 2.5}, None)
    assert (z.policy, z.ops, z.users) == ({}, {}, None)
    read = await budget._read(pairs, users="all", ch=ch)
    assert read[("o", "m")].users == {"carol": 2.5}
    read = await budget._read(pairs, users="none", ch=ch)
    assert read[("o", "n")].ops == n.ops and read[("o", "n")].users is None
