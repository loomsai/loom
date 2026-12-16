"""The entity extractor's pass rows, call rows and call concurrency are LIVE settings: a
changed value reaches the next pass, and the defaults are the sizes the extractor had as
module constants (40 rows a pass, 20 values a call, one call at a time). A pass starts no
group in the second half of its deadline (`entity_extract_max_pass_seconds`, by default four
intervals as before), cuts the calls still running at three quarters of it and writes what
the finished ones extracted, and a call cut short still records its spend. CH-free: the
reads, the write and the model are fakes, as in test_entity_extract_batched."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from server.llm import customer
from server.memory.workers import entity_extractor as ee
from server.observability import cost_accumulator
from server.settings import Settings, settings
from server.workers import registry
from tests.unit.test_entity_extract_batched import _Model, _model, _postgres, _row, _value
from tests.unit.test_entity_extract_batched import wired as wired


def test_the_defaults_are_the_sizes_the_extractor_had() -> None:
    fields = Settings.model_fields
    assert fields["entity_extract_pass_rows"].default == 40
    assert fields["entity_extract_call_rows"].default == 20
    assert fields["entity_extract_call_concurrency"].default == 1
    assert fields["entity_extract_max_pass_seconds"].default == 0
    four_intervals = registry.default_max_pass_seconds(settings.entity_extract_interval_seconds)
    assert registry.pass_deadline_seconds("entity_extractor") == four_intervals


@pytest.mark.asyncio
@pytest.mark.parametrize("postgres", [False, True])
async def test_a_changed_setting_sizes_the_next_pass(
    monkeypatch: pytest.MonkeyPatch,
    wired: dict[str, Any],
    settings_override: Callable[..., None],
    postgres: bool,
) -> None:
    if postgres:
        _postgres(monkeypatch)
    wired["rows"] = [_row(i) for i in range(60)]
    model = _model(monkeypatch, _Model())
    await ee.run_pass()
    assert [len(c) for c in model.calls] == [20, 20]

    model.calls.clear()
    settings_override(entity_extract_pass_rows=45, entity_extract_call_rows=15)
    await ee.run_pass()
    assert [len(c) for c in model.calls] == [15, 15, 15]


class _SlowModel(_Model):
    """`_Model`, whose calls yield to the loop before they answer and count the calls in
    flight; each call charges $1."""

    def __init__(self) -> None:
        super().__init__()
        self.in_flight = 0
        self.most_in_flight = 0

    async def complete(self, system: str, user: str, **kw: Any) -> Any:
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            for _ in range(3):
                await asyncio.sleep(0)
            cost_accumulator.report_charge("m", 1.0)
            return await super().complete(system, user, **kw)
        finally:
            self.in_flight -= 1


@pytest.mark.asyncio
@pytest.mark.parametrize("postgres", [False, True])
@pytest.mark.parametrize("concurrency", [1, 3])
async def test_a_pass_has_the_set_number_of_calls_in_flight(
    monkeypatch: pytest.MonkeyPatch,
    wired: dict[str, Any],
    settings_override: Callable[..., None],
    postgres: bool,
    concurrency: int,
) -> None:
    """Each call's spend goes on its own cost event, whatever else is in flight."""
    if postgres:
        _postgres(monkeypatch)
    wired["rows"] = [_row(i, namespace=f"ns{i // 10}") for i in range(50)]
    settings_override(
        entity_extract_pass_rows=50,
        entity_extract_call_rows=10,
        entity_extract_call_concurrency=concurrency,
    )
    events: list[tuple[str, int]] = []

    def emit(**kw: Any) -> None:
        acc = cost_accumulator.current()
        assert acc is not None
        events.append((kw["namespace"], acc.drain().llm_calls))

    monkeypatch.setattr(ee, "emit_worker_cost_event_for", emit)
    model = _SlowModel()
    _model(monkeypatch, model)
    result = await ee.run_pass()
    assert model.most_in_flight == concurrency
    assert sorted(events) == [(f"ns{n}", 1) for n in range(5)]
    assert len(result.extracted) == 50 and not result.failures


@pytest.mark.asyncio
async def test_a_call_that_raises_stops_the_others(
    monkeypatch: pytest.MonkeyPatch,
    wired: dict[str, Any],
    settings_override: Callable[..., None],
) -> None:
    """A failure outside a call's own handling fails the pass, and no call it started is
    left running past it."""
    wired["rows"] = [_row(i, namespace=f"ns{i}") for i in range(4)]
    settings_override(entity_extract_call_concurrency=4)
    model = _SlowModel()
    _model(monkeypatch, model)

    checks: list[str] = []

    async def switched_off(org: str) -> bool:
        checks.append(org)
        if len(checks) == 1:
            await asyncio.sleep(0)
            raise RuntimeError("switch unread")
        return False

    monkeypatch.setattr(customer, "switched_off", switched_off)
    with pytest.raises(RuntimeError, match="switch unread"):
        await ee.run_pass()
    assert model.most_in_flight == 3
    assert model.in_flight == 0
    assert not wired["applied"]


@pytest.mark.asyncio
@pytest.mark.parametrize("postgres", [False, True])
async def test_a_pass_starts_no_call_in_the_second_half_of_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
    wired: dict[str, Any],
    settings_override: Callable[..., None],
    postgres: bool,
) -> None:
    """The pass writes what its first call extracted and leaves the other rows unwritten for
    a later pass."""
    if postgres:
        _postgres(monkeypatch)
    wired["rows"] = [_row(i, namespace=f"ns{i // 10}") for i in range(30)]
    settings_override(
        entity_extract_pass_rows=30,
        entity_extract_call_rows=10,
        entity_extract_max_pass_seconds=100.0,
    )
    now = [0.0]
    monkeypatch.setattr(ee, "time", SimpleNamespace(monotonic=lambda: now[0]))

    class _Slow(_Model):
        async def complete(self, system: str, user: str, **kw: Any) -> Any:
            now[0] += 60.0  # past half of the 100 s deadline
            return await super().complete(system, user, **kw)

    model = _model(monkeypatch, _Slow())
    result = await ee.run_pass()
    assert len(model.calls) == 1
    assert result.deferred == 20
    assert {it["memory_key"] for it in wired["applied"]} == {f"k{i}" for i in range(10)}


class _Stalls(_Model):
    """`_Model`, each call charged $1; a call whose values `hangs` picks never answers."""

    def __init__(self, hangs: Callable[[list[str]], bool], **kw: Any) -> None:
        super().__init__(**kw)
        self.hangs = hangs

    async def complete(self, system: str, user: str, **kw: Any) -> Any:
        cost_accumulator.report_charge("m", 1.0)
        out = await super().complete(system, user, **kw)
        if self.hangs(self.calls[-1]):
            await asyncio.Event().wait()
        return out


@pytest.mark.asyncio
@pytest.mark.parametrize("postgres", [False, True])
@pytest.mark.parametrize("concurrency", [1, 2])
async def test_a_pass_cuts_its_calls_before_its_deadline_and_writes_the_finished_ones(
    monkeypatch: pytest.MonkeyPatch,
    wired: dict[str, Any],
    settings_override: Callable[..., None],
    postgres: bool,
    concurrency: int,
) -> None:
    """Three groups: the first one's call answers, the others hang. The pass cuts them at
    three quarters of its deadline, before the supervisor cancels it, writes the first
    group's rows, leaves the rest for a later pass and records the spend of every call it
    made."""
    if postgres:
        _postgres(monkeypatch)
    wired["rows"] = [_row(i, namespace=f"ns{i // 10}") for i in range(30)]
    settings_override(
        entity_extract_pass_rows=30,
        entity_extract_call_rows=10,
        entity_extract_call_concurrency=concurrency,
        entity_extract_max_pass_seconds=1.0,
    )
    spend: list[float] = []

    def emit(**kw: Any) -> None:
        acc = cost_accumulator.current()
        assert acc is not None
        spend.append(acc.drain().cost_usd)

    monkeypatch.setattr(ee, "emit_worker_cost_event_for", emit)
    model = _model(monkeypatch, _Stalls(lambda values: _value(0) not in values))
    async with asyncio.timeout(1.0):  # the supervisor's deadline (`_bounded_pass`)
        result = await ee.run_pass()
    assert {it["memory_key"] for it in wired["applied"]} == {f"k{i}" for i in range(10)}
    assert len(result.extracted) == 10 and result.deferred == 20
    assert len(spend) == len(model.calls) == concurrency + 1
    assert sum(spend) == len(model.calls)


@pytest.mark.asyncio
async def test_a_cut_group_writes_its_batched_answers(
    monkeypatch: pytest.MonkeyPatch,
    wired: dict[str, Any],
    settings_override: Callable[..., None],
) -> None:
    """The batched answer leaves out two values, and the first of their calls of its own
    hangs: the cut keeps the eight answers and leaves the two values for a later pass."""
    wired["rows"] = [_row(i) for i in range(10)]
    settings_override(entity_extract_max_pass_seconds=1.0)

    def without_two(reply: dict[str, Any]) -> str:
        del reply["3"], reply["7"]
        return json.dumps(reply)

    model = _model(monkeypatch, _Stalls(lambda values: len(values) == 1, answer=without_two))
    async with asyncio.timeout(1.0):  # the supervisor's deadline
        result = await ee.run_pass()
    assert {it["memory_key"] for it in wired["applied"]} == {
        f"k{i}" for i in range(10) if i not in (2, 6)
    }
    assert [len(c) for c in model.calls] == [10, 1]
    assert result.deferred == 2 and result.fallback_calls == 2


@pytest.mark.asyncio
async def test_a_cancelled_call_still_records_its_spend(
    monkeypatch: pytest.MonkeyPatch,
    wired: dict[str, Any],
) -> None:
    """The provider billed the call before the pass was cancelled at its deadline."""
    wired["rows"] = [_row(i) for i in range(2)]
    spend: list[tuple[str, float]] = []

    def emit(**kw: Any) -> None:
        acc = cost_accumulator.current()
        assert acc is not None
        spend.append((kw["namespace"], acc.drain().cost_usd))

    monkeypatch.setattr(ee, "emit_worker_cost_event_for", emit)
    billed = asyncio.Event()

    class _Hangs(_Model):
        async def complete(self, system: str, user: str, **kw: Any) -> Any:
            cost_accumulator.report_charge("m", 1.0)
            billed.set()
            await asyncio.Event().wait()

    _model(monkeypatch, _Hangs())
    task = asyncio.ensure_future(ee.run_pass())
    await billed.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert spend == [("ns", 1.0)]
    assert not wired["applied"]
