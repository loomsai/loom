"""A source circuit reads its thresholds at each decision, tells an observer of each
transition once, and an observer that fails changes no outcome."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from server.tracker.domain import source_circuit
from server.tracker.domain.source_circuit import SourceCircuit
from tests.unit.clock_fake import ManualClock


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    manual = ManualClock(t=100.0)
    monkeypatch.setattr(source_circuit, "time", SimpleNamespace(monotonic=manual.monotonic))
    return manual


def test_thresholds_are_read_at_each_decision(clock: ManualClock) -> None:
    limits = [(2, 10.0)]
    circuit = SourceCircuit(name="t", thresholds=lambda: limits[0])
    circuit.record(False)
    assert circuit.state == "CLOSED"
    limits[0] = (1, 10.0)
    circuit.record(False)
    assert circuit.state == "OPEN" and not circuit.allow()
    limits[0] = (1, 5.0)
    clock.advance(6)
    assert circuit.allow() and circuit.state == "HALF_OPEN"


def test_each_transition_is_told_once(clock: ManualClock) -> None:
    seen: list[tuple[str, str]] = []
    circuit = SourceCircuit(
        name="t", thresholds=lambda: (2, 10.0), on_change=lambda *t: seen.append(t)
    )
    for _ in range(4):
        circuit.record(False)
    clock.advance(11)
    assert circuit.allow()
    assert not circuit.allow()  # one probe at a time
    circuit.record(True)
    circuit.record(True)
    assert seen == [("CLOSED", "OPEN"), ("OPEN", "HALF_OPEN"), ("HALF_OPEN", "CLOSED")]


def test_a_failing_observer_changes_no_outcome(clock: ManualClock) -> None:
    def broken(old: str, new: str) -> None:
        raise RuntimeError("observer")

    circuit = SourceCircuit(name="t", thresholds=lambda: (1, 10.0), on_change=broken)
    circuit.record(False)
    assert circuit.state == "OPEN" and not circuit.allow()


def test_the_wait_left_follows_the_state(clock: ManualClock) -> None:
    circuit = SourceCircuit(name="t", thresholds=lambda: (1, 60.0))
    assert circuit.retry_after_s() == 0.0
    circuit.record(False)
    clock.advance(20)
    assert circuit.retry_after_s() == pytest.approx(40.0)
    clock.advance(41)
    assert circuit.allow()
    assert circuit.retry_after_s() == 1.0


def test_without_thresholds_the_tracker_settings_apply(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "tracker_circuit_failure_threshold", 2)
    circuit = SourceCircuit()
    circuit.record(False)
    assert circuit.state == "CLOSED"
    circuit.record(False)
    assert circuit.state == "OPEN"
