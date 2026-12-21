"""`server.clients.upstream_draw`: a draw outside a scope fails closed, a refusal is waited
out only while it fits the scope, a step's own deadline and batch, a store that does not
answer stops every later draw of the scope, the declared and documented rates, the
principal a scope draws as, what an answer reports and the pause it keeps on the store's
clock, what each draw and answer counts, and the credential a budget names.
The budgets live in the unit suite's in-memory store (`upstream_budgets`), whose waits
move the clock a deadline is read on."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from server.clients import upstream_draw
from server.clients.upstream_draw import BudgetDenied
from server.core import gcra, upstream_budget
from server.core.upstream_budget import BudgetKey, Declared
from tests.unit.upstream_budget_fake import FakeBudgets

ORG, CRED, UPSTREAM = "acme", "source:s-1", "notion"
KEY = BudgetKey(ORG, CRED, UPSTREAM, "default")
# (budget, whether the answer was a throttle, the declared rate) of each report sent.
Reports = list[tuple[BudgetKey, bool, Declared | None]]


@pytest.fixture
def reports(monkeypatch: pytest.MonkeyPatch) -> Reports:
    sent: Reports = []
    report = upstream_budget.report

    async def counted(key, obs, *, declared=None):
        sent.append((key, obs.throttled, declared))
        return await report(key, obs, declared=declared)

    monkeypatch.setattr(upstream_budget, "report", counted)
    return sent


def _pause(budgets: FakeBudgets, key: BudgetKey, seconds: float) -> None:
    budgets.rows[key] = replace(gcra.EMPTY, paused_until=budgets.now + seconds)


def _scope(**kw):
    kw.setdefault("credential_id", CRED)
    kw.setdefault("upstream", UPSTREAM)
    kw.setdefault("principal", "sync")
    return upstream_draw.scope(ORG, kw.pop("cls", "sync"), **kw)


async def test_a_draw_outside_a_scope_fails_closed(upstream_budgets: FakeBudgets) -> None:
    with pytest.raises(RuntimeError):
        await upstream_draw.draw()
    assert upstream_budgets.log == []


async def test_a_refusal_that_fits_the_deadline_is_waited_out(
    upstream_budgets: FakeBudgets, budget_waits: list[float]
) -> None:
    _pause(upstream_budgets, KEY, 0.4)
    with _scope(deadline=time.monotonic() + 5) as s:
        await upstream_draw.draw()
    assert budget_waits == [pytest.approx(0.4)]
    assert upstream_budgets.grants(KEY) == 1
    assert s.paused_until is None  # a pause waited out is no time ahead


async def test_a_refusal_past_the_deadline_raises_with_the_pause(
    upstream_budgets: FakeBudgets, budget_waits: list[float]
) -> None:
    _pause(upstream_budgets, KEY, 30)
    with _scope(deadline=time.monotonic() + 5) as s, pytest.raises(BudgetDenied) as denied:
        await upstream_draw.draw()
    until = datetime.fromtimestamp(upstream_budgets.now + 30, tz=UTC)
    assert (denied.value.reason, denied.value.paused_until) == ("paused", until)
    assert denied.value.retry_after_s == pytest.approx(30)
    assert s.paused_until == until
    assert budget_waits == [] and upstream_budgets.grants(KEY) == 0


async def test_a_rate_refusal_given_up_on_records_when_the_next_call_may_go_out(
    upstream_budgets: FakeBudgets,
) -> None:
    every_ten_seconds = Declared(0.1, burst=1)
    before = datetime.now(UTC)
    with _scope(max_wait_s=5) as s:
        await upstream_draw.draw(documented=every_ten_seconds)
        with pytest.raises(BudgetDenied) as denied:
            await upstream_draw.draw(documented=every_ten_seconds)
    # No pause is stored: the time is the end of the refusal's wait.
    assert denied.value.reason == "rate_limited" and upstream_budgets.paused(KEY) is None
    assert s.paused_until == denied.value.paused_until
    assert s.paused_until is not None
    assert (s.paused_until - before).total_seconds() == pytest.approx(10, abs=1)


async def test_a_refusal_longer_than_the_longest_wait_raises(
    upstream_budgets: FakeBudgets, budget_waits: list[float]
) -> None:
    _pause(upstream_budgets, KEY, 12)
    with _scope(max_wait_s=10), pytest.raises(BudgetDenied):
        await upstream_draw.draw()
    _pause(upstream_budgets, KEY, 8)
    with _scope(max_wait_s=10):
        await upstream_draw.draw()
    assert budget_waits == [pytest.approx(8)]


async def test_the_waits_of_a_scope_count_toward_its_deadline(
    upstream_budgets: FakeBudgets, budget_waits: list[float]
) -> None:
    one_at_a_time = Declared(2.0, burst=1)
    with _scope(deadline=upstream_draw._monotonic() + 1.0), pytest.raises(BudgetDenied):
        for _ in range(3):
            await upstream_draw.draw(documented=one_at_a_time)
    # The second draw waited half a second; the third would not have been sent in time.
    assert budget_waits == [pytest.approx(0.5)] and upstream_budgets.grants(KEY) == 2


async def test_a_step_bounds_the_waits_by_its_own_deadline_until_it_ends(
    upstream_budgets: FakeBudgets, budget_waits: list[float]
) -> None:
    with _scope() as s:
        with upstream_draw.step(deadline=upstream_draw._monotonic() + 1.0):
            _pause(upstream_budgets, KEY, 2)
            with pytest.raises(BudgetDenied):
                await upstream_draw.draw()
        assert s.deadline is None
        await upstream_draw.draw()
    assert budget_waits == [pytest.approx(2)]


async def test_a_batch_goes_out_together_and_the_next_draw_waits_it_out(
    upstream_budgets: FakeBudgets, budget_waits: list[float]
) -> None:
    one_at_a_time = Declared(1.0, burst=1)
    with _scope() as s:
        with upstream_draw.step(batch=5):
            for _ in range(5):
                await upstream_draw.draw(documented=one_at_a_time)
        assert budget_waits == [] and s.batch == 1
        await upstream_draw.draw(documented=one_at_a_time)
    # At one a second, the batch's five calls are paid back five seconds later.
    assert budget_waits == [pytest.approx(5)] and upstream_budgets.grants(KEY) == 6


async def test_after_the_store_fails_every_draw_of_the_scope_raises_without_asking(
    monkeypatch: pytest.MonkeyPatch, upstream_budgets: FakeBudgets
) -> None:
    reads: list[BudgetKey] = []
    read = upstream_budgets.read

    async def counted(key: BudgetKey):
        reads.append(key)
        return await read(key)

    monkeypatch.setattr(upstream_budgets, "read", counted)
    upstream_budgets.down = True
    with _scope() as s:
        with pytest.raises(upstream_budget.Unavailable):
            await upstream_draw.draw()
        assert s.unavailable and len(reads) == 1
        upstream_budgets.down = False
        with pytest.raises(upstream_budget.Unavailable):
            await upstream_draw.draw("other")
        assert len(reads) == 1
    # A new scope asks the store again.
    with _scope():
        await upstream_draw.draw()
    assert len(reads) == 2


async def test_the_declared_rate_of_a_class_wins_over_the_documented_one(
    upstream_budgets: FakeBudgets,
) -> None:
    documented = Declared(1.0, burst=1)
    with _scope(declared={"history": Declared(2.0, burst=1)}):
        await upstream_draw.draw("history", documented=documented)
        await upstream_draw.draw("info", documented=documented)
    assert upstream_budgets.state(replace(KEY, method_class="history")).declared_rps == 2.0
    assert upstream_budgets.state(replace(KEY, method_class="info")).declared_rps == 1.0


async def test_a_scope_draws_as_its_principal_in_its_class(upstream_budgets: FakeBudgets) -> None:
    with _scope(cls="live", principal="alice"):
        await upstream_draw.draw()
    with _scope(principal="push"):
        await upstream_draw.draw()
    assert upstream_budgets.share(KEY, "alice").cls == "live"
    assert upstream_budgets.share(KEY, "push").cls == "sync"


async def test_an_answer_without_a_limit_or_the_same_limit_again_reports_nothing(
    reports: Reports, upstream_budgets: FakeBudgets
) -> None:
    with _scope():
        await upstream_draw.observed(200, {"content-type": "application/json"})
        assert reports == []
        await upstream_draw.observed(200, {"RateLimit-Policy": "100;w=60"})
        await upstream_draw.observed(200, {"RateLimit-Policy": "100;w=60"})
        assert [throttled for _, throttled, _ in reports] == [False]
        # A changed limit is reported at once.
        await upstream_draw.observed(200, {"RateLimit-Policy": "50;w=60"})
    assert len(reports) == 2
    assert upstream_budgets.state(KEY).header_rps == pytest.approx(50 / 60)


async def test_a_throttled_answer_pauses_the_scope_at_the_stores_instant(
    reports: Reports, upstream_budgets: FakeBudgets
) -> None:
    """The scope keeps the pause the store holds, on the store's clock: the instant the
    budget's surfaces read (`states_for`), never this process's own."""
    documented = Declared(3.0)
    with _scope() as s:
        await upstream_draw.observed(429, {"Retry-After": "30"}, documented=documented)
    assert reports == [(KEY, True, documented)]
    until = datetime.fromtimestamp(upstream_budgets.now + 30, tz=UTC)
    assert s.paused_until == until
    states = await upstream_budget.states_for(ORG, [(CRED, UPSTREAM, "default")])
    assert [b.paused_until for b in states[(CRED, UPSTREAM)]] == [until]


async def test_a_throttle_the_store_did_not_take_pauses_the_scope_on_this_clock(
    upstream_budgets: FakeBudgets,
) -> None:
    upstream_budgets.down = True
    before = datetime.now(UTC)
    with _scope() as s:
        await upstream_draw.observed(429, {"Retry-After": "30"})
    assert s.paused_until is not None
    assert 29 <= (s.paused_until - before).total_seconds() <= 31


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Each draw outcome and each answer the scope's clients count, in order."""
    seen: list[tuple[str, ...]] = []

    def draw(*, kind: str, method_class: str, principal_class: str, outcome: str) -> None:
        seen.append(("draw", kind, method_class, principal_class, outcome))

    def answer(*, kind: str, method_class: str, throttled: bool, unparsed: int) -> None:
        seen.append(("answer", kind, method_class, str(throttled), str(unparsed)))

    monkeypatch.setattr(upstream_draw, "record_upstream_draw", draw)
    monkeypatch.setattr(upstream_draw, "record_upstream_answer", answer)
    return seen


async def test_each_draw_counts_its_outcome(
    counted: list[tuple[str, ...]], upstream_budgets: FakeBudgets, budget_waits: list[float]
) -> None:
    with _scope(deadline=time.monotonic() + 5):
        await upstream_draw.draw()
        _pause(upstream_budgets, KEY, 0.4)
        await upstream_draw.draw()
        _pause(upstream_budgets, KEY, 30)
        with pytest.raises(BudgetDenied):
            await upstream_draw.draw()
    upstream_budgets.down = True
    with _scope(), pytest.raises(upstream_budget.Unavailable):
        await upstream_draw.draw("search")
    outcomes = [(c[2], c[3], c[4]) for c in counted]
    assert outcomes == [
        ("default", "sync", "granted"),
        ("default", "sync", "waited"),
        ("default", "sync", "refused"),
        ("search", "sync", "unavailable"),
    ]
    assert {c[1] for c in counted} == {UPSTREAM}


async def test_each_answer_counts_a_throttle_and_its_unreadable_headers(
    counted: list[tuple[str, ...]], upstream_budgets: FakeBudgets
) -> None:
    with _scope():
        await upstream_draw.observed(429, {"Retry-After": "30"}, "search")
        await upstream_draw.observed(200, {"X-RateLimit-Limit": "many"})
    assert counted == [
        ("answer", UPSTREAM, "search", "True", "0"),
        ("answer", UPSTREAM, "default", "False", "1"),
    ]


async def test_an_answer_outside_a_scope_reports_nothing(reports: Reports) -> None:
    await upstream_draw.observed(429, {"Retry-After": "30"})
    assert reports == []


def test_a_budget_names_a_credential_by_its_id_never_its_secret() -> None:
    ref = upstream_draw.credential_ref
    assert ref(connection_id="c-1", source_id="s-1", sealed_id="sealed-1") == "sealed-1"
    assert ref(connection_id="c-1", source_id="s-1") == "connection:c-1"
    assert ref(connection_id="", source_id="s-1") == "source:s-1"


def test_denial_finds_the_refusal_a_client_error_was_raised_from() -> None:
    refused = BudgetDenied(3.0, datetime.now(UTC), "rate_limited")
    try:
        try:
            raise refused
        except BudgetDenied as e:
            raise LookupError("rate_limited") from e
    except LookupError as outer:
        assert upstream_draw.denial(outer) is refused
    assert upstream_draw.denial(LookupError("other")) is None
