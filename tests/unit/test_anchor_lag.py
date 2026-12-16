"""The `document_anchors_behind` health warning and the anchor gauges: a repository
holding document anchors whose checked commit stays behind its indexed head for longer
than an anchor pass may take, the gate's wait included.

A defect these fail on: a warning before a pass could have caught up, one for a
repository that holds no anchor, a warning that names a repository on `/v1/health`, a
failed read that clears the snapshot, a corrupt pass detail that fails the read, and a
p95 over nothing."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.knowledge.app import anchor_lag
from server.knowledge.domain.anchor_check import FETCH_TRAIL_S, PASS_KEY, PassDetail
from server.observability.problems import HealthState, collect_problems, derive_status
from server.settings import settings
from tests.unit.clock_fake import ManualClock

A, B = ("o", "code-a"), ("o", "code-b")


class _Reads:
    def __init__(self) -> None:
        self.unchecked = {A: "c1", B: "c1"}
        self.passes: dict[tuple[str, str], dict[str, Any]] = {
            A: {"value": "ok", "detail": PassDetail(anchored=True).to_json()},
            B: {"value": "failed", "detail": PassDetail().to_json()},  # holds no anchor
        }
        self.fail = False

    async def unchecked_heads(self, ch: Any = None, *, mark: str = "") -> dict[Any, str]:
        if self.fail:
            raise TimeoutError("read timed out")
        return dict(self.unchecked)

    async def state_rows_for_keys(self, keys: Any, ch: Any = None) -> tuple[Any, Any]:
        return {PASS_KEY: dict(self.passes)}, None


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(anchor_lag.time, "monotonic", clock.monotonic)
    return clock


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Reads]:
    reads = _Reads()
    monkeypatch.setattr(anchor_lag.code, "unchecked_heads", reads.unchecked_heads)
    monkeypatch.setattr(anchor_lag.code, "state_rows_for_keys", reads.state_rows_for_keys)
    monkeypatch.setattr(anchor_lag, "registry_unread", lambda: False)
    monkeypatch.setattr(settings, "code_doc_anchors_enabled", True)
    monkeypatch.setattr(settings, "code_doc_anchors_interval_seconds", 60)
    monkeypatch.setattr(settings, "code_doc_anchors_max_pass_seconds", 120.0)
    anchor_lag.reset_for_tests()
    yield reads
    anchor_lag.reset_for_tests()


def _problems() -> list[Any]:
    st = HealthState(document_anchors_behind=anchor_lag.behind())
    return [p for p in collect_problems(settings, st) if p.code == "document_anchors_behind"]


async def test_anchors_behind_longer_than_a_pass_may_take_are_a_warning(
    reads: _Reads, clock: ManualClock
) -> None:
    assert anchor_lag.behind() is None and _problems() == []  # not read yet
    await anchor_lag.refresh()
    clock.advance(60 + 120 + FETCH_TRAIL_S)  # a gated pass may still be running
    await anchor_lag.refresh()
    assert anchor_lag.behind() == 0 and _problems() == []
    clock.advance(1)
    (problem,) = _problems()
    assert problem.severity == "warn" and problem.source == "workers"
    assert problem.message.startswith("The document anchors of 1 repository have trailed")
    assert "code-a" not in problem.message + problem.fix  # a count, never which one
    assert derive_status(True, [problem]) == "ok"
    assert anchor_lag.failing() == 1


async def test_a_failed_read_keeps_the_last_snapshot(reads: _Reads, clock: ManualClock) -> None:
    await anchor_lag.refresh()
    clock.advance(10_000)
    reads.fail = True
    await anchor_lag.refresh()
    assert anchor_lag.behind() == 1


async def test_a_pass_detail_that_does_not_decode_is_left_out(
    reads: _Reads, clock: ManualClock
) -> None:
    """Boot and the refresh timer run this read: one corrupt row never fails it."""
    reads.passes[B] = {"value": "ok", "detail": "not json"}
    await anchor_lag.refresh()
    clock.advance(10_000)
    assert (anchor_lag.behind(), anchor_lag.failing()) == (1, 0)


async def test_with_the_worker_off_nothing_is_reported(
    reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    await anchor_lag.refresh()
    monkeypatch.setattr(settings, "code_doc_anchors_enabled", False)
    await anchor_lag.refresh()
    assert (anchor_lag.behind(), anchor_lag.failing()) == (None, None)


def test_the_mark_lag_p95_reads_this_processs_last_lags(reads: _Reads) -> None:
    assert anchor_lag.mark_lag_p95() is None
    for s in range(1, 101):
        anchor_lag.note_lag(float(s))
    p95 = anchor_lag.mark_lag_p95()
    assert p95 is not None and 94 <= p95 <= 96
