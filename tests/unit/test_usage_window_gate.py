"""The usage-window gate (`bench/usage_window_gate.py`) on synthetic dumps: it can fail,
it refuses a verdict on data the window never cuts, and it runs the fold's own statement
in clickhouse-local and the fact leg's own boost."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bench import usage_window_gate as gate
from tests.unit.clickhouse_local import CLICKHOUSE

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

NOW = datetime(2026, 6, 1, 12, 0, 0)
START = NOW - timedelta(days=400)


def _mid(i: int) -> str:
    return f"6b47c9b7-0000-0000-0000-{i:012d}"


def _dump(path: Path, credits: dict[int, list[datetime]], *, memories: int = 200) -> Path:
    """`memories` memories written at START, each with one `acted` event at NOW (its last
    refold), and the `used_cited` credits `credits` gives it."""
    events: list[dict[str, Any]] = []
    for i in range(memories):
        events.append(_event(i, "acted", NOW))
        events += [_event(i, "used_cited", at) for at in credits.get(i, [])]
    rows = {
        "memory_usage_events": events,
        # The totals view maps none of these kinds: a zero row, bumped by each event.
        "memory_usage_totals": [
            {"org": "o", "namespace": "n", "memory_id": _mid(i), "bumped_at": str(NOW)}
            for i in range(memories)
        ],
        "memory": [
            {
                "org": "o",
                "namespace": "n",
                "agent": "bot",
                "user_id": "-",
                "session_id": "-",
                "memory_key": f"k{i}",
                "memory_id": _mid(i),
                "version": 1,
                "reinforcement_count": 1,
                "last_reinforced_at": str(START),
                "created_at": str(START),
            }
            for i in range(memories)
        ],
    }
    path.mkdir()
    for table, items in rows.items():
        (path / f"{table}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in items))
    return path


def _event(i: int, kind: str, at: datetime) -> dict[str, Any]:
    return {
        "memory_id": _mid(i),
        "org": "o",
        "namespace": "n",
        "event_type": kind,
        "event_count": 1,
        "ts": str(at),
        "credited_at": str(at),
    }


def _run(dump: Path, **kw: Any) -> dict[str, Any]:
    return gate.run(dump, candidates=(31,), queries=200, pool=50, **kw)["candidates"][0]


def test_credits_that_leave_the_window_and_decide_the_top_ten_fail(tmp_path: Path) -> None:
    """Each memory's boost comes from old credits alone, a different number each: under
    31 days they all leave the window, every memory reads its base, and the order moves."""
    old = {i: [START + timedelta(days=1, minutes=k) for k in range(1 + i % 25)] for i in range(200)}
    verdict = _run(_dump(tmp_path / "d", old))
    assert verdict["verdict"] == "fail", verdict
    assert verdict["credits_outside"] >= 1000 and verdict["pools_touched"] == 200
    assert verdict["pools_same_top"] < 0.99 * 200


def test_old_credits_too_few_to_move_the_order_pass(tmp_path: Path) -> None:
    """Hundreds of credits ten days back, and five old ones on each memory: the window
    cuts 1,000 credits and moves every fold, and the top ten stays."""
    heavy = {
        i: [NOW - timedelta(days=10, minutes=k) for k in range(200 + i)]
        + [START + timedelta(days=1, minutes=k) for k in range(5)]
        for i in range(200)
    }
    verdict = _run(_dump(tmp_path / "d", heavy))
    assert (verdict["credits_outside"], verdict["memories_outside"]) == (1000, 200)
    assert verdict["pools_touched"] == 200
    assert verdict["verdict"] == "pass", verdict
    zero = gate.run(_dump(tmp_path / "z", heavy), candidates=(0,), queries=200, pool=50)
    assert zero["candidates"][0]["pools_same_top"] == 200  # N = 0 against itself


def test_a_dump_shorter_than_the_window_gets_no_verdict(tmp_path: Path) -> None:
    short = {i: [NOW - timedelta(days=5, minutes=k) for k in range(1 + i % 25)] for i in range(200)}
    verdict = _run(_dump(tmp_path / "d", short))
    assert verdict["verdict"] == "no verdict"
    assert any("spans" in r for r in verdict["reasons"])


def test_too_few_credits_outside_the_window_get_no_verdict(tmp_path: Path) -> None:
    few = {i: [START + timedelta(days=1)] for i in range(50)}
    verdict = _run(_dump(tmp_path / "d", few))
    assert verdict["verdict"] == "no verdict"
    assert any("credits over" in r for r in verdict["reasons"])


def test_the_gate_folds_through_the_fold_and_ranks_through_the_boost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"fold": 0, "boost": 0}
    real_targets, real_boost = gate.usage_fold._targets, gate.apply_folded_reinforcement

    def targets(*a: Any) -> Any:
        calls["fold"] += 1
        return real_targets(*a)

    def boost(*a: Any, **kw: Any) -> Any:
        calls["boost"] += 1
        return real_boost(*a, **kw)

    monkeypatch.setattr(gate.usage_fold, "_targets", targets)
    monkeypatch.setattr(gate, "apply_folded_reinforcement", boost)
    statements: list[str] = []
    real_bound = gate.Local.bound

    def bound(self: Any, sql: str, batches: list[dict[str, Any]]) -> Any:
        statements.append(sql)
        return real_bound(self, sql, batches)

    monkeypatch.setattr(gate.Local, "bound", bound)
    old = {i: [START + timedelta(days=1)] for i in range(10)}
    gate.run(_dump(tmp_path / "d", old, memories=10), candidates=(31,), queries=3, pool=5)
    assert statements == [gate.usage_fold.IDENTITY_STATEMENT] * 2
    assert calls["fold"] == 2 and calls["boost"] == 6
