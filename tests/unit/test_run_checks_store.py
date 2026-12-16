"""`loom.run_checks` statements on clickhouse-local against the production table: a
replayed check id reads once, the limit read counts the ids a run holds, and the summaries
read folds each check name's streaks in SQL as a pure reference computes them."""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.tasks.domain.run_states import check_summaries, coverage
from server.tasks.store import run_checks as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.schema_ddl import column_names

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")

ORG, NS = "o", "n"
START = datetime(2030, 1, 1, 12, 0, 0)
_EPOCH = datetime(1970, 1, 1)


def _row(run_id: str, check_id: str, result: str, at: datetime, **over: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": NS,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "run_id": run_id,
        "check_id": check_id,
        "actor": "human:ana@x.io",
        "source_class": "asserted",
        "name": "pytest",
        "command": "pytest -q",
        "result": result,
        "summary": "",
        "requirement": "",
        "source": "agent",
        "subagent": "",
        "ran_at": at,
        "duration_ms": 0,
        "recorded_at": at,
        "version": 1,
        **over,
    }


def _kept(tmp_path: Path) -> KeptCH:
    return KeptCH(tmp_path, ddl("run_checks"))


async def _insert(ch: KeptCH, rows: list[dict[str, Any]]) -> None:
    """The rows a few hundred to an insert, within a statement's size: KeptCH's own
    insert writes one statement a row."""
    cols = ", ".join(rows[0])
    for at in range(0, len(rows), 300):
        data = "\n".join(json.dumps(r, default=str) for r in rows[at : at + 300])
        await ch.execute(
            f"INSERT INTO loom.run_checks ({cols}) "
            f"SELECT {cols} FROM format(JSONEachRow, $${data}$$)"
        )


@pytest.mark.asyncio
async def test_a_replayed_check_reads_once_and_counts_once(tmp_path: Path) -> None:
    ch = _kept(tmp_path)
    first = _row("r1", "c1", "fail", START)
    await store.insert_checks(ch, [first, _row("r1", "c2", "pass", START + timedelta(1))])
    await store.insert_checks(ch, [{**first, "summary": "replayed", "version": 2}])
    rows = await store.recent(ch, ORG, NS, "r1")
    assert [(r["check_id"], r["summary"]) for r in rows] == [("c2", ""), ("c1", "replayed")]
    # Unmerged, c1 has two versions: the count is of ids, not of rows.
    assert await store.counts(ch, ORG, NS, "r1", ["c1", "c3"]) == (2, 1)
    assert await store.counts(ch, ORG, NS, "other", ["c1"]) == (0, 0)


@pytest.mark.asyncio
async def test_recent_answers_the_newest_first_up_to_its_limit(tmp_path: Path) -> None:
    ch = _kept(tmp_path)
    await _insert(ch, [_row("r1", f"c{i}", "pass", START + timedelta(seconds=i)) for i in range(5)])
    rows = await store.recent(ch, ORG, NS, "r1", limit=3)
    assert [r["check_id"] for r in rows] == ["c4", "c3", "c2"]


@pytest.mark.asyncio
async def test_a_row_reads_back_every_column_recent_lists(tmp_path: Path) -> None:
    ch = _kept(tmp_path)
    at = START + timedelta(milliseconds=123)
    row = _row(
        "r1",
        "c1",
        "error",
        at,
        command="make test",
        summary="1 error",
        requirement="R1",
        source="ci",
        subagent="tester",
        duration_ms=900,
        actor="svc:ci",
    )
    await store.insert_checks(ch, [row])
    (got,) = await store.recent(ch, ORG, NS, "r1")
    assert list(store.RUN_CHECK_COLUMNS) == column_names("run_checks")
    assert got == {k: row[k] for k in got}
    assert set(got) == {c.strip() for c in store._RECENT.split(",")}


async def _summaries(ch: KeptCH, run_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for r in await store.summaries(ch, ORG, [(NS, rid) for rid in run_ids]):
        out.setdefault(r["run_id"], []).append(r)
    return out


@pytest.mark.asyncio
async def test_ten_failures_then_a_pass_read_as_one_passing_name(tmp_path: Path) -> None:
    ch = _kept(tmp_path)
    results = ["fail"] * 10 + ["pass"]
    await _insert(
        ch,
        [_row("r1", f"c{i}", r, START + timedelta(minutes=i)) for i, r in enumerate(results)],
    )
    (row,) = (await _summaries(ch, ["r1"]))["r1"]
    (summary,) = check_summaries([row])[(NS, "r1")]
    assert (summary.latest, summary.streak, summary.failing_streak, summary.failures) == (
        "pass",
        1,
        0,
        10,
    )
    assert summary.failing_since is None
    assert summary.last_failed_at == START + timedelta(minutes=9)
    assert summary.last_ran_at == START + timedelta(minutes=10)


def _reference(results: list[tuple[datetime, str]]) -> tuple[str, int, int, int, int]:
    """A check name's latest result, streak, failing streak, failures and the
    milliseconds its failing streak started at (0 for none), over its 50 newest results
    with `skipped` ones removed (failures over all of them)."""
    newest = sorted(results, reverse=True)[: store.SUMMARY_DEPTH]
    kept = [(at, r) for at, r in newest if r != "skipped"]
    latest = kept[0][1] if kept else "skipped"
    streak = next((i for i, (_, r) in enumerate(kept) if r != latest), len(kept))
    failing = next((i for i, (_, r) in enumerate(kept) if r not in ("fail", "error")), len(kept))
    since = int((kept[failing - 1][0] - _EPOCH).total_seconds() * 1000) if failing else 0
    failures = sum(r in ("fail", "error") for _, r in results)
    return latest, streak, failing, failures, since


def _sequences() -> list[list[str]]:
    """200 result sequences, oldest first: a single result, all skipped, skips between
    passes and failures, and runs longer than the summaries read keeps."""
    rng = random.Random(3498)
    fixed = [["pass"], ["fail"], ["skipped"], ["skipped"] * 4, ["fail", "skipped", "fail"]]
    fixed.append(["pass"] * 3 + ["skipped"] * store.SUMMARY_DEPTH)
    fixed.append(["fail"] * 60 + ["error"] * 5)
    weights = {"pass": 4, "fail": 3, "error": 1, "skipped": 2}
    while len(fixed) < 200:
        n = rng.choice([1, 2, 5, 12, 49, 50, 51, 70])
        fixed.append(rng.choices(list(weights), weights=list(weights.values()), k=n))
    return fixed


@pytest.mark.asyncio
async def test_the_streaks_folded_in_sql_equal_the_reference(tmp_path: Path) -> None:
    ch = _kept(tmp_path)
    sequences = _sequences()
    rows, expected = [], {}
    for n, results in enumerate(sequences):
        run_id = f"r{n:03d}"
        timed = [
            (START + timedelta(seconds=i, milliseconds=7 * n), r) for i, r in enumerate(results)
        ]
        rows += [_row(run_id, f"c{i}", r, at) for i, (at, r) in enumerate(timed)]
        expected[run_id] = _reference(timed)
    await _insert(ch, rows)
    got = await _summaries(ch, list(expected))
    assert set(got) == set(expected)
    for run_id, (row,) in got.items():
        actual = (
            row["latest_result"],
            int(row["streak_n"]),
            int(row["failing_n"]),
            int(row["failures"]),
            int(row["failing_since_ms"]),
        )
        assert actual == expected[run_id], (run_id, sequences[int(run_id[1:])])


@pytest.mark.asyncio
async def test_summaries_read_each_name_of_each_run_asked(tmp_path: Path) -> None:
    ch = _kept(tmp_path)
    await _insert(
        ch,
        [
            _row("r1", "a", "pass", START, name="pytest"),
            _row("r1", "b", "fail", START, name="ruff"),
            _row("r2", "c", "pass", START, name="pytest"),
            _row("r3", "d", "pass", START, name="pytest"),
            _row("r1", "e", "pass", START, name="pytest", org="other"),
        ],
    )
    got = await _summaries(ch, ["r1", "r2"])
    assert {rid: sorted(r["name"] for r in rows) for rid, rows in got.items()} == {
        "r1": ["pytest", "ruff"],
        "r2": ["pytest"],
    }
    assert await store.summaries(ch, ORG, []) == []


async def _covered(ch: KeptCH, run_id: str, ids: list[str]) -> dict[str, bool]:
    found = check_summaries(await store.summaries(ch, ORG, [(NS, run_id)]))
    return coverage(ids, found.get((NS, run_id), []))


@pytest.mark.asyncio
async def test_the_pass_times_and_the_last_failure_drive_coverage(tmp_path: Path) -> None:
    ch = _kept(tmp_path)
    at = [START + timedelta(minutes=i) for i in range(4)]
    await _insert(
        ch,
        [
            # R1 passed, then pytest failed: uncovered.
            _row("r1", "a", "pass", at[0], requirement="R1"),
            _row("r1", "b", "fail", at[1]),
            # R2 failed under ruff, then passed under it: covered.
            _row("r1", "c", "fail", at[0], name="ruff", requirement="R2"),
            _row("r1", "d", "pass", at[1], name="ruff", requirement="R2"),
            # R3 passed under mypy; pytest's failure is another name's: covered.
            _row("r1", "e", "pass", at[2], name="mypy", requirement="R3"),
            # R4 only skipped: uncovered.
            _row("r1", "f", "skipped", at[3], name="mypy", requirement="R4"),
        ],
    )
    covered = await _covered(ch, "r1", ["R1", "R2", "R3", "R4", "R5"])
    assert covered == {"R1": False, "R2": True, "R3": True, "R4": False, "R5": False}
    by_name = {
        c.name: c for c in check_summaries(await store.summaries(ch, ORG, [(NS, "r1")]))[(NS, "r1")]
    }
    assert by_name["mypy"].requirements == ("R3", "R4")
    assert by_name["mypy"].last_failed_at is None
