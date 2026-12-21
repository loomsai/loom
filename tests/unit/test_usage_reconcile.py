"""The usage reconcile walk against stub stores: when a walk starts and with what window,
how its cursor moves through orgs and slices across ticks, and which counter rows it sends
`pg_memory.fold_usage`."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory.store import pg_memory
from server.memory.store import usage as usage_store
from server.memory.workers import usage_reconcile
from server.memory.workers.usage_reconcile import Position, cursor_text, parse_cursor
from server.settings import settings
from server.workers import pass_context, status_store

DAY = 86_400
NOW = 1_800_000_000
U1 = NOW - 300  # the fold's saved cursor
MID = "6b47c9b7-0000-0000-0000-000000000001"
MID2 = "6b47c9b7-0000-0000-0000-000000000002"


def _at(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, UTC).replace(tzinfo=None)


def _row(mid: str, *, recall: int = 3, evidence: int = 0, ns: str = "ns") -> dict[str, Any]:
    """A slice totals row, as ClickHouse answers it."""
    return {
        "namespace": ns,
        "mid": mid,
        "recall_total": recall,
        "evidence_total": evidence,
        "last_recalled": _at(U1 - 60) if recall else datetime(1970, 1, 1),
        "bumped": _at(U1 - 60),
    }


class Totals:
    """loom.memory_usage_totals as the walk reads it: each org's slices, a slice ending
    at its last row's key."""

    def __init__(self, orgs: dict[str, list[list[dict[str, Any]]]]) -> None:
        self.orgs = orgs
        self.reads: list[dict[str, Any]] = []
        self.slice_rows: list[int] = []
        self.fail_reads = 0

    @staticmethod
    def _end(rows: list[dict[str, Any]]) -> tuple[str, str]:
        return str(rows[-1]["namespace"]), str(rows[-1]["mid"])

    def _index(self, org: str, after: tuple[str, str] | None) -> int:
        if after is None:
            return 0
        ends = [self._end(rows) for rows in self.orgs[org]]
        return ends.index(after) + 1

    async def next_usage_org(self, after: str) -> str | None:
        return next((org for org in sorted(self.orgs) if org > after), None)

    async def usage_slice_end(self, org: str, after: Any, *, rows: int) -> Any:
        self.slice_rows.append(rows)
        i = self._index(org, after)
        return None if i == len(self.orgs[org]) - 1 else self._end(self.orgs[org][i])

    async def usage_slice_totals(
        self, org: str, after: Any, upto: Any, *, since: datetime, before: datetime
    ) -> list[dict[str, Any]]:
        self.reads.append(
            {"org": org, "after": after, "upto": upto, "since": since, "before": before}
        )
        if self.fail_reads:
            self.fail_reads -= 1
            raise RuntimeError("Code: 210. Connection refused")
        return self.orgs[org][self._index(org, after)]


class Counters:
    """loom.memory_usage_counters as `fold_usage` sees it: the targets it is sent, and the
    keys whose rows already cover them, which it does not write."""

    def __init__(self) -> None:
        self.covered: set[tuple[str, str, str]] = set()
        self.folds: list[list[Any]] = []

    async def fold_usage(self, targets: Any) -> int:
        self.folds.append(list(targets))
        return sum(t[:3] not in self.covered for t in targets)


@pytest.fixture
def counters(monkeypatch: pytest.MonkeyPatch) -> Counters:
    store = Counters()
    monkeypatch.setattr(pg_memory, "fold_usage", store.fold_usage)
    return store


@pytest.fixture(autouse=True)
def _walk_state(monkeypatch: pytest.MonkeyPatch) -> Any:
    usage_reconcile.reset()
    monkeypatch.setattr(usage_reconcile, "_now", lambda: NOW)
    fold_cursor = {"text": json.dumps((_at(U1).replace(tzinfo=UTC).isoformat(), "", "", ""))}

    async def _resume_cursor(worker: str, **_: Any) -> str:
        assert worker == "usage_fold"
        return fold_cursor["text"]

    monkeypatch.setattr(status_store, "resume_cursor", _resume_cursor)
    yield fold_cursor
    usage_reconcile.reset()


def _install(monkeypatch: pytest.MonkeyPatch, totals: Totals) -> Totals:
    for name in ("next_usage_org", "usage_slice_end", "usage_slice_totals"):
        monkeypatch.setattr(usage_store, name, getattr(totals, name))
    return totals


async def _tick(cursor: str) -> tuple[str, dict[str, int], pass_context.PassContext]:
    """One supervised pass: the cursor it leaves (the supervisor keeps the one it resumed
    from when it leaves none), its outcome and its context."""
    ctx = pass_context.begin("usage_reconcile", resume_cursor=cursor)
    try:
        outcome = await usage_reconcile.run_pass()
    finally:
        pass_context.clear()
    return ctx.cursor or cursor, outcome, ctx


def test_the_cursor_text_round_trips() -> None:
    for position in (
        Position(1, 2, 3, None),
        Position(1, 2, 3, "o"),
        Position(1, 2, 3, "o", ("ns", MID)),
    ):
        assert parse_cursor(cursor_text(position)) == position
    assert json.loads(cursor_text(Position(1, 2, 3, "o"))) == [1, 2, 3, "o"]
    assert parse_cursor("") is None and parse_cursor("[]") is None
    for broken in ("[1, 2]", '[1, 2, 3, "o", "ns"]', '["1", 2, 3]', "[1, 2, 3, 4]"):
        with pytest.raises(ValueError):
            parse_cursor(broken)


async def test_an_ended_walk_younger_than_the_interval_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    totals = _install(monkeypatch, Totals({"o": [[_row(MID)]]}))
    ended = cursor_text(Position(NOW - 3600, NOW - 2 * DAY, NOW - DAY, None))
    cursor, _, ctx = await _tick(ended)
    assert cursor == ended and ctx.idle
    assert totals.reads == []


async def test_a_walk_takes_its_window_from_the_ended_walk_and_the_fold_cursor(
    monkeypatch: pytest.MonkeyPatch, counters: Counters
) -> None:
    totals = _install(monkeypatch, Totals({"o": [[_row(MID)]]}))
    started, upto = NOW - DAY - 10, NOW - DAY - 400
    cursor, _, _ = await _tick(cursor_text(Position(started, 0, upto, None)))
    since = min(started, upto) - settings.usage_reconcile_interval_seconds
    assert totals.reads[0]["since"] == datetime.fromtimestamp(since, UTC)
    assert totals.reads[0]["before"] == datetime.fromtimestamp(U1, UTC)
    assert json.loads(cursor) == [NOW, since, U1]


async def test_a_long_walk_still_covers_a_late_miss(
    monkeypatch: pytest.MonkeyPatch, counters: Counters
) -> None:
    """Walk k began at S and ended at S + 2.5 days; M's totals row stamped S + 0.2 days
    appeared after walk k read its slice. The next walk's window starts an interval before
    walk k's window ended, so it still checks M."""
    start = NOW - int(2.5 * DAY)
    stamped = start + int(0.2 * DAY)
    totals = _install(monkeypatch, Totals({"o": [[{**_row(MID), "bumped": _at(stamped)}]]}))
    _, outcome, _ = await _tick(cursor_text(Position(start, start - 2 * DAY, start - 120, None)))
    since = totals.reads[0]["since"]
    assert since <= datetime.fromtimestamp(start - DAY, UTC) < datetime.fromtimestamp(stamped, UTC)
    assert [t[2] for t in counters.folds[0]] == [MID]
    assert outcome["raised"] == 1


async def test_no_fold_cursor_starts_no_walk(
    monkeypatch: pytest.MonkeyPatch, _walk_state: dict[str, str]
) -> None:
    totals = _install(monkeypatch, Totals({"o": [[_row(MID)]]}))
    _walk_state["text"] = ""
    ended = cursor_text(Position(NOW - 2 * DAY, 0, NOW - 2 * DAY, None))
    cursor, _, _ = await _tick(ended)
    assert cursor == ended and totals.reads == []


async def test_an_org_s_late_totals_raise_its_counter_rows(
    monkeypatch: pytest.MonkeyPatch, counters: Counters
) -> None:
    """Every target reaches fold_usage as usage_fold._counters makes it, and `raised` is
    the count fold_usage returns: one row already covers its totals, the other is short."""
    totals = _install(
        monkeypatch, Totals({"o": [[_row(MID, recall=2, evidence=1), _row(MID2, recall=5)]]})
    )
    counters.covered.add(("o", "ns", MID))
    _, outcome, _ = await _tick("")
    recalled = _at(U1 - 60).replace(tzinfo=UTC)
    assert counters.folds == [[("o", "ns", MID, 2, 2, recalled), ("o", "ns", MID2, 1, 5, recalled)]]
    assert outcome == {"orgs": 1, "slices": 1, "checked": 2, "raised": 1}
    first = totals.reads[0]
    assert (first["org"], first["after"], first["upto"]) == ("o", None, None)
    assert first["since"] == datetime.fromtimestamp(
        U1 - settings.usage_reconcile_interval_seconds, UTC
    )


async def test_an_org_spans_ticks(monkeypatch: pytest.MonkeyPatch, counters: Counters) -> None:
    """A budget spent after each step: every tick reads the next slice with the window the
    walk started with, and the walk ends after the org's last slice."""
    monkeypatch.setattr(settings, "memory_usage_fold_pass_time_budget_s", 0.0)
    slices = [[_row(MID, ns="a")], [_row(MID2, ns="b")], [_row(MID, ns="c")]]
    totals = _install(monkeypatch, Totals({"o": slices}))
    cursor, _, _ = await _tick("")
    head = [NOW, U1 - settings.usage_reconcile_interval_seconds, U1]
    assert json.loads(cursor) == [*head, "o", "a", MID]
    monkeypatch.setattr(usage_reconcile, "_now", lambda: NOW + 600)
    cursor, _, _ = await _tick(cursor)
    assert json.loads(cursor) == [*head, "o", "b", MID2]
    assert totals.reads[1]["after"] == ("a", MID)
    cursor, _, _ = await _tick(cursor)
    assert json.loads(cursor) == [*head, "o"]
    cursor, _, _ = await _tick(cursor)
    assert json.loads(cursor) == head
    assert len({(r["since"], r["before"]) for r in totals.reads}) == 1
    assert [r["after"] for r in totals.reads] == [None, ("a", MID), ("b", MID2)]


async def test_each_step_reads_a_slice_of_usage_reconcile_slice_rows(
    monkeypatch: pytest.MonkeyPatch, counters: Counters
) -> None:
    monkeypatch.setattr(settings, "usage_reconcile_slice_rows", 2)
    # Three rows, as the store cuts them two to a slice.
    slices = [[_row(MID, ns="a"), _row(MID2, ns="a")], [_row(MID, ns="b")]]
    totals = _install(monkeypatch, Totals({"o": slices}))
    await _tick("")
    assert totals.slice_rows == [2, 2]


async def test_an_interrupted_first_step_starts_the_walk_again(
    monkeypatch: pytest.MonkeyPatch, counters: Counters
) -> None:
    totals = _install(monkeypatch, Totals({"o": [[_row(MID)]]}))
    totals.fail_reads = 1
    ended = cursor_text(Position(NOW - 2 * DAY, NOW - 4 * DAY, NOW - 2 * DAY - 300, None))
    ctx = pass_context.begin("usage_reconcile", resume_cursor=ended)
    try:
        with pytest.raises(RuntimeError, match="Connection refused"):
            await usage_reconcile.run_pass()
    finally:
        pass_context.clear()
    assert ctx.cursor == ""  # the supervisor keeps the ended walk's cursor
    usage_reconcile.reset()  # a new leader
    cursor, _, _ = await _tick(ended)
    assert totals.reads[0] == totals.reads[1]  # the same first slice, the same window
    assert json.loads(cursor)[1:3] == [
        NOW - 2 * DAY - 300 - settings.usage_reconcile_interval_seconds,
        U1,
    ]


async def test_the_time_budget_saves_the_next_org(
    monkeypatch: pytest.MonkeyPatch, counters: Counters
) -> None:
    monkeypatch.setattr(settings, "memory_usage_fold_pass_time_budget_s", 0.0)
    totals = _install(monkeypatch, Totals({"o1": [[_row(MID)]], "o2": [[_row(MID2)]]}))
    cursor, _, _ = await _tick("")
    assert json.loads(cursor)[3:] == ["o1"]
    await _tick(cursor)
    assert [r["org"] for r in totals.reads] == ["o1", "o2"]


async def test_a_refused_org_is_passed_over(
    monkeypatch: pytest.MonkeyPatch, counters: Counters
) -> None:
    from server.core import org_registry

    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: org != "o1")
    totals = _install(monkeypatch, Totals({"o1": [[_row(MID)]], "o2": [[_row(MID2)]]}))
    cursor, outcome, _ = await _tick("")
    assert [r["org"] for r in totals.reads] == ["o2"]
    assert outcome["orgs"] == 1 and len(json.loads(cursor)) == 3


async def test_an_org_suspended_inside_the_walk_is_passed_over_on_resume(
    monkeypatch: pytest.MonkeyPatch, counters: Counters
) -> None:
    from server.core import org_registry

    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: org != "o1")
    totals = _install(monkeypatch, Totals({"o1": [[_row(MID)], [_row(MID2)]], "o2": [[_row(MID)]]}))
    inside = cursor_text(Position(NOW - 60, NOW - DAY, U1, "o1", ("ns", MID)))
    await _tick(inside)
    assert [r["org"] for r in totals.reads] == ["o2"]


async def test_a_shut_gate_keeps_the_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import org_registry

    async def _shut() -> None:
        return None

    monkeypatch.setattr(org_registry, "work_refused", _shut)
    totals = _install(monkeypatch, Totals({"o": [[_row(MID)]]}))
    inside = cursor_text(Position(NOW - 60, NOW - DAY, U1, "o", ("ns", MID)))
    cursor, _, _ = await _tick(inside)
    assert cursor == inside and totals.reads == []


async def test_a_cursor_past_max_cursor_is_kept_in_process(
    monkeypatch: pytest.MonkeyPatch, counters: Counters
) -> None:
    """An org as long as the status row's cursor: the row keeps the last text that fitted,
    and the process goes on from its own position."""
    monkeypatch.setattr(settings, "memory_usage_fold_pass_time_budget_s", 0.0)
    long = "o" * pass_context.MAX_CURSOR
    totals = _install(monkeypatch, Totals({long: [[_row(MID, ns="a")], [_row(MID2, ns="b")]]}))
    cursor, _, _ = await _tick("")
    assert cursor == ""  # nothing that fits was left
    cursor, _, _ = await _tick(cursor)
    assert [r["after"] for r in totals.reads] == [None, ("a", MID)]
    cursor, _, _ = await _tick(cursor)
    assert json.loads(cursor)[3:] == []  # the walk ended, which fits again
