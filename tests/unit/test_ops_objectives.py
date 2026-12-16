"""The request objectives from `sli_minute` rows (`server.insights.domain.objectives`) judge
the scenarios of the chart's promtool cases (deploy/helm/loom/rules/tests/
objectives.test.yaml) that one class's or one org's calls hold as the rules do, on the
windows `ops_store.request_objectives` sums: every minute from the window's start, with
the rollup's newest two minutes not folded yet."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from server.insights.domain.objectives import (
    FAST_BURN,
    LATENCY,
    SERVER_FAULTS,
    SLOW_BURN,
    Calls,
    Objective,
)

ROOT = Path(__file__).resolve().parents[2]
RULES = ROOT / "deploy" / "helm" / "loom" / "rules" / "objectives.rules.yaml"
# The rollup folds a row 70 to 130 seconds after ClickHouse took it.
LAG_MIN = 2

# minute -> (calls the objective counts, calls that missed it)
Rows = dict[int, tuple[int, int]]


def _state(objective: Objective, rows: Rows, now: int) -> str:
    """The state at minute `now`, from the minutes the rollup holds by then."""

    def calls(minutes: int) -> Calls:
        held = range(max(0, now - minutes), now - LAG_MIN)
        return Calls(
            total=sum(rows.get(m, (0, 0))[0] for m in held),
            missed=sum(rows.get(m, (0, 0))[1] for m in held),
        )

    return objective.state(calls(5), calls(30), calls(60), calls(360))


def _steady(total: int, missed: int, minutes: int = 480) -> Rows:
    return dict.fromkeys(range(minutes), (total, missed))


def _every(n: int) -> Rows:
    """One call every `n` minutes, each missed."""
    return dict.fromkeys(range(0, 480, n), (1, 1))


def _phases(*phases: tuple[int, int, int]) -> Rows:
    """(minutes, calls, missed calls) a minute, one phase after another."""
    rows: Rows = {}
    for minutes, total, missed in phases:
        start = len(rows)
        rows.update(dict.fromkeys(range(start, start + minutes), (total, missed)))
    return rows


# (scenario, objective, rows, [(minute, state)]), the promtool cases' verdicts.
CASES = [
    ("latency: 20% over budget", LATENCY, _steady(100, 20), [(70, "fast_burn")]),
    ("latency: 1% over budget", LATENCY, _steady(100, 1), [(70, "within"), (420, "within")]),
    ("latency: 8% over budget", LATENCY, _steady(100, 8), [(420, "slow_burn")]),
    # 15 an hour: the 6-hour window passes 20 calls, the hour never does.
    (
        "latency: under 20 ok calls an hour",
        LATENCY,
        _every(4),
        [(70, "within"), (420, "slow_burn")],
    ),
    ("latency: under 20 ok calls in 6 hours", LATENCY, _every(100), [(420, "within")]),
    ("latency: no slow calls", LATENCY, _steady(100, 0), [(70, "within"), (420, "within")]),
    # sli_minute's ok calls leave the refusals out, so 50 ok calls a minute beside 50
    # client errors burn as 50 alone.
    ("latency: refusals beside 20% over budget", LATENCY, _steady(50, 10), [(70, "fast_burn")]),
    (
        "latency: fast burn recovery",
        LATENCY,
        _phases((70, 100, 20), (410, 100, 1)),
        [(70, "fast_burn"), (80, "slow_burn")],
    ),
    (
        "latency: 10-minute spike",
        LATENCY,
        _phases((110, 100, 1), (10, 100, 50), (40, 100, 1)),
        [(120, "within"), (140, "within")],
    ),
    (
        "latency: slow burn recovery",
        LATENCY,
        _phases((120, 100, 8), (40, 100, 1)),
        [(120, "slow_burn"), (150, "within")],
    ),
    ("faults: 2% failing", SERVER_FAULTS, _steady(100, 2), [(70, "fast_burn")]),
    (
        "faults: 0.05% failing",
        SERVER_FAULTS,
        _steady(2000, 1),
        [(70, "within"), (420, "within")],
    ),
    ("faults: 0.8% failing", SERVER_FAULTS, _steady(1000, 8), [(420, "slow_burn")]),
    # sli_minute counts a client refusal in `requests`, never in `server_errors`.
    ("faults: client refusals", SERVER_FAULTS, _steady(100, 0), [(70, "within"), (420, "within")]),
    (
        "faults: one fault on a quiet deployment",
        SERVER_FAULTS,
        {**dict.fromkeys(range(0, 120, 2), (1, 0)), 59: (1, 1)},
        [(65, "within"), (80, "within")],
    ),
    (
        "faults: 10-minute spike",
        SERVER_FAULTS,
        _phases((110, 100, 0), (10, 100, 5), (40, 100, 0)),
        [(120, "within"), (140, "within")],
    ),
    (
        "faults: recovery",
        SERVER_FAULTS,
        _phases((120, 100, 2), (40, 100, 0)),
        [(120, "fast_burn"), (130, "slow_burn"), (150, "within")],
    ),
]


@pytest.mark.parametrize(
    ("objective", "rows", "checks"),
    [(o, r, c) for _, o, r, c in CASES],
    ids=[n for n, _, _, _ in CASES],
)
def test_the_rows_give_the_verdicts_the_rules_give(
    objective: Objective, rows: Rows, checks: list[tuple[int, str]]
) -> None:
    assert [(at, _state(objective, rows, at)) for at, _ in checks] == checks


def test_a_window_with_no_calls_burns_nothing() -> None:
    none = Calls(total=0, missed=0)
    assert none.share == 0.0
    assert LATENCY.state(none, none, none, none) == "within"
    assert SERVER_FAULTS.state(none, none, none, none) == "within"
    assert LATENCY.burn(Calls(total=200, missed=40)) == 20.0
    assert SERVER_FAULTS.burn(Calls(total=1000, missed=3)) == 3.0
    assert LATENCY.burn(none) == 0.0


def test_a_burn_needs_its_floor_in_the_long_window() -> None:
    """20 ok calls for latency, 5 faults for server faults, at any share."""
    nineteen, twenty = Calls(total=19, missed=19), Calls(total=20, missed=20)
    assert LATENCY.state(nineteen, nineteen, nineteen, nineteen) == "within"
    assert LATENCY.state(twenty, twenty, twenty, twenty) == "fast_burn"
    four, six = Calls(total=40, missed=4), Calls(total=60, missed=6)
    assert SERVER_FAULTS.state(four, four, four, four) == "within"
    assert SERVER_FAULTS.state(six, six, six, six) == "fast_burn"


@pytest.mark.parametrize(
    ("objective", "fast", "slow"),
    [
        (LATENCY, "LoomLatencyBudgetFastBurn", "LoomLatencyBudgetSlowBurn"),
        (SERVER_FAULTS, "LoomServerFaultFastBurn", "LoomServerFaultSlowBurn"),
    ],
)
def test_the_thresholds_and_floors_are_the_charts(
    objective: Objective, fast: str, slow: str
) -> None:
    """Each burn compares its windows' shares with the objective's threshold and floors
    its long window: ok calls for latency, faults (a rate times the window) for faults."""
    (group,) = yaml.safe_load(RULES.read_text(encoding="utf-8"))["groups"]
    rules = {r["alert"]: r["expr"] for r in group["rules"]}

    def compared(expr: str) -> tuple[set[float], set[int]]:
        shares = {float(x) for x in re.findall(r"\)\s*> ([0-9.]+)", expr)}
        floors = {int(x) for x in re.findall(r">= ([0-9]+)", expr)}
        return shares, floors

    floor = objective.min_total or objective.min_missed
    for alert, rate in ((fast, FAST_BURN), (slow, SLOW_BURN)):
        (share,), floors = compared(rules[alert])
        assert share == pytest.approx(rate * objective.allowed), alert
        assert floors == {floor}, alert
    assert (LATENCY.min_total, LATENCY.min_missed) == (20, 0)
    assert (SERVER_FAULTS.min_total, SERVER_FAULTS.min_missed) == (0, 5)
