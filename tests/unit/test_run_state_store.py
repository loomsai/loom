"""`loom.run_state` statements on clickhouse-local against the production table: the
version rule keeps a begin or a close over a late report whatever the insert order, and
turn values follow the client's signal, not arrival."""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from itertools import permutations
from pathlib import Path
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now_ms
from server.tasks.domain.run_states import merge_progress
from server.tasks.store import run_state as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.schema_ddl import column_names

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")

ORG, NS = "o", "n"


def _row(run_id: str, version: int, **over: Any) -> dict[str, Any]:
    now = naive_utc_now_ms()
    return {
        "org": ORG,
        "namespace": NS,
        "agent": "a",
        "run_id": run_id,
        "actor": "human:ana@x.io",
        "status": "active",
        "turn_open": True,
        "signal_seq": 98,
        "live_signal_at": now,
        "last_activity_at": now,
        "started_at": now - timedelta(minutes=5),
        "updated_at": now,
        "version": version,
        **over,
    }


def _kept(tmp_path: Path) -> KeptCH:
    return KeptCH(tmp_path, ddl("run_state"))


@pytest.mark.asyncio
async def test_fetch_state_returns_the_highest_version(tmp_path: Path) -> None:
    ch = _kept(tmp_path)
    for version, doing in ((5, "first"), (9, "newest"), (7, "middle")):
        await store.insert_state(ch, _row("r1", version, doing=doing))
    row = await store.fetch_state(ch, ORG, NS, "r1")
    assert row is not None and (row["doing"], row["version"]) == ("newest", 9)
    assert await store.fetch_state(ch, ORG, NS, "absent") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("progress_first", [True, False])
async def test_a_late_report_never_undoes_a_close(tmp_path: Path, progress_first: bool) -> None:
    """A report built from the row before the close takes stored + 1; the close takes
    max(clock, stored + 1): under FINAL the close stands whatever lands first."""
    ch = _kept(tmp_path)
    stored = _row("r1", 1_000)
    await store.insert_state(ch, stored)
    report, _ = merge_progress(stored, {"doing": "late"}, naive_utc_now_ms())
    closed = {**stored, "status": "completed", "turn_open": False}
    closed["version"] = max(time.time_ns(), stored["version"] + 1)
    for row in (report, closed) if progress_first else (closed, report):
        await store.insert_state(ch, row)
    row = await store.fetch_state(ch, ORG, NS, "r1")
    assert row is not None and row["status"] == "completed" and row["doing"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("order", list(permutations(["tool", "stop"])))
async def test_a_turn_closed_by_a_newer_signal_stays_closed(
    tmp_path: Path, order: tuple[str, str]
) -> None:
    """The last tool's report (99, turn open) and the Stop's (100, turn closed) both read
    the row stamped 98: in either insert order the turn reads closed."""
    ch = _kept(tmp_path)
    stored = _row("r1", 50, signal_seq=98)
    await store.insert_state(ch, stored)
    now = naive_utc_now_ms()
    reports = {
        "tool": merge_progress(stored, {"turn_open": True}, now, signal_seq=99)[0],
        "stop": merge_progress(stored, {"turn_open": False}, now, signal_seq=100)[0],
    }
    for name in order:
        await store.insert_state(ch, reports[name])
    row = await store.fetch_state(ch, ORG, NS, "r1")
    assert row is not None and row["turn_open"] is False and row["signal_seq"] == 100


@pytest.mark.asyncio
async def test_states_of_with_a_live_window_drops_closed_and_silent_runs(tmp_path: Path) -> None:
    ch = _kept(tmp_path)
    old = naive_utc_now_ms() - timedelta(hours=3)
    await store.insert_state(ch, _row("live", 1))
    await store.insert_state(ch, _row("closed", 1, status="completed"))
    await store.insert_state(ch, _row("silent", 1, last_activity_at=old))
    pairs = [(NS, "live"), (NS, "closed"), (NS, "silent"), ("other", "live")]
    every = await store.states_of(ch, ORG, pairs)
    assert sorted(r["run_id"] for r in every) == ["closed", "live", "silent"]
    live = await store.states_of(ch, ORG, pairs, live_within_s=3600)
    assert [r["run_id"] for r in live] == ["live"]
    assert await store.states_of(ch, ORG, []) == []


@pytest.mark.asyncio
async def test_insert_state_refuses_a_row_without_a_version(tmp_path: Path) -> None:
    ch = _kept(tmp_path)
    row = _row("r1", 1)
    del row["version"]
    with pytest.raises(ValueError, match="version"):
        await store.insert_state(ch, row)
    assert await store.fetch_state(ch, ORG, NS, "r1") is None


@pytest.mark.asyncio
async def test_a_row_reads_back_every_column(tmp_path: Path) -> None:
    ch = _kept(tmp_path)
    at = datetime(2030, 1, 1, 12, 0, 0, 123000)
    row = {
        **_row("r1", 3),
        "user_id": "u",
        "session_id": "s",
        "source_class": "observed",
        "client": "claude-code",
        "repo_id": "e1dcaa3496",
        "repo_name": "acme/api",
        "branch": "main",
        "head_sha": "abc",
        "base_commit": "def",
        "task_id": "T-1",
        "task_inbox": "inbox",
        "closed_at": None,
        "presence": "on",
        "turn_changed_at": at,
        "waiting": "permission",
        "waiting_since": at,
        "doing": "editing",
        "last_action": "ran pytest",
    }
    await store.insert_state(ch, row)
    got = await store.fetch_state(ch, ORG, NS, "r1")
    # Every writer re-inserts the row it read: a column the set left out would fall back
    # to its default on the next write.
    assert list(store.RUN_STATE_COLUMNS) == column_names("run_state")
    assert got is not None and set(got) == set(store.RUN_STATE_COLUMNS)
    assert {k: got[k] for k in row} == row


async def _fleet(ch: KeptCH, now: datetime) -> None:
    """Runs of namespace `n`: two active, one closed a minute ago over an older active row,
    one closed two hours ago, one closed and begun again, and an active run of namespace
    `other`."""

    def minutes(n: float) -> datetime:
        return now - timedelta(minutes=n)

    await store.insert_state(ch, _row("old", 1, last_activity_at=minutes(9)))
    await store.insert_state(ch, _row("new", 1))
    await store.insert_state(ch, _row("closed", 1, last_activity_at=minutes(2)))
    closed = {"status": "completed", "closed_at": minutes(1), "last_activity_at": minutes(1)}
    await store.insert_state(ch, _row("closed", 2, **closed))
    long_closed = {"status": "failed", "closed_at": minutes(120), "last_activity_at": minutes(120)}
    await store.insert_state(ch, _row("long-closed", 1, **long_closed))
    await store.insert_state(ch, _row("again", 1, status="completed", closed_at=minutes(4)))
    await store.insert_state(ch, _row("again", 2, last_activity_at=minutes(3)))
    elsewhere = _row("elsewhere", 1, namespace="other", last_activity_at=minutes(0.5))
    await store.insert_state(ch, elsewhere)


@pytest.mark.asyncio
async def test_namespace_states_lists_active_runs_newest_first(tmp_path: Path) -> None:
    """Status and close time are the run's newest row's: a run closed over an older active
    row is not active, and one closed and begun again is."""
    ch = _kept(tmp_path)
    await _fleet(ch, naive_utc_now_ms())
    rows = await store.namespace_states(ch, ORG, [NS])
    assert [r["run_id"] for r in rows] == ["new", "again", "old"]
    within = await store.namespace_states(ch, ORG, [NS, "other"], closed_within_s=3600)
    assert [r["run_id"] for r in within] == [
        "new",
        "elsewhere",
        "closed",
        "again",
        "old",
    ], "a run closed two hours ago is outside the hour"
    assert await store.namespace_states(ch, ORG, ["absent"]) == []


@pytest.mark.asyncio
async def test_namespace_states_keeps_the_filtered_runs(tmp_path: Path) -> None:
    """Each filter reads the run's newest row: a run that moved to another task or
    repository is listed under the new one."""
    ch = _kept(tmp_path)
    ben = "human:ben@x.io"
    await store.insert_state(ch, _row("r1", 1, task_id="T-1", client="codex", repo_id="r-a"))
    await store.insert_state(ch, _row("r1", 2, task_id="T-2", client="codex", repo_id="r-b"))
    await store.insert_state(ch, _row("r2", 1, actor=ben, task_id="T-1", client="claude-code"))

    async def ids(**filters: Any) -> list[str]:
        return sorted(r["run_id"] for r in await store.namespace_states(ch, ORG, [NS], **filters))

    assert await ids(task_id="T-1") == ["r2"]
    assert await ids(task_id="T-2") == ["r1"]
    assert await ids(clients=["codex"]) == ["r1"]
    assert await ids(actors=[ben]) == ["r2"]
    assert await ids(repo_ids=["r-a"]) == []
    assert await ids(repo_ids=["r-b", "r-c"]) == ["r1"]
    assert await ids(clients=["codex", "claude-code"], actors=["human:ana@x.io"]) == ["r1"]


@pytest.mark.asyncio
async def test_namespace_states_reads_one_row_past_its_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One row more than FLEET_ROWS tells the caller more runs matched."""
    monkeypatch.setattr(store, "FLEET_ROWS", 2)
    ch = _kept(tmp_path)
    for n in range(4):
        await store.insert_state(ch, _row(f"r{n}", 1))
    assert len(await store.namespace_states(ch, ORG, [NS])) == 3
