"""`runs.run_sessions`: a run's rows as the session timeline reads them, on clickhouse-local
over the real `agent_runs` table: the newest version of each, in (namespace, session)
order, at most 16, and only the org's."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.tasks.store import runs
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")


def _run(namespace: str, **kw: Any) -> dict[str, Any]:
    row = {
        "org": "o",
        "namespace": namespace,
        "agent": "a",
        "run_id": "r1",
        "goal": "fix the build",
        "session_id": "s1",
        "started_at": "2026-12-11 08:00:00.250",
        "version": 1,
    }
    return row | kw


@pytest.fixture
def ch(tmp_path: Path) -> KeptCH:
    return KeptCH(tmp_path, ddl("agent_runs"))


@needs_clickhouse
def test_a_runs_sessions_are_its_newest_rows_in_namespace_order(ch: KeptCH) -> None:
    rows = [
        _run("ns-b", session_id="s2"),
        _run("ns-b", session_id="s2", version=2, completed_at="2026-12-11 08:10:00.000"),
        _run("ns-a", session_id="-"),
        _run("ns-a", org="other"),
        _run("ns-a", run_id="r2"),
    ]
    asyncio.run(ch.insert("loom.agent_runs", rows))
    got = asyncio.run(runs.run_sessions(ch, "o", "r1"))
    started = datetime(2026, 12, 11, 8, 0, 0, 250000, tzinfo=UTC)
    assert got == [
        runs.RunSession(
            namespace="ns-a", session_id="-", started_at=started, completed_at=None, agent="a"
        ),
        runs.RunSession(
            namespace="ns-b",
            session_id="s2",
            started_at=started,
            completed_at=datetime(2026, 12, 11, 8, 10, tzinfo=UTC),
            agent="a",
        ),
    ]


@needs_clickhouse
def test_a_run_begun_in_many_namespaces_gives_its_first_16(ch: KeptCH) -> None:
    asyncio.run(ch.insert("loom.agent_runs", [_run(f"ns-{i:02d}") for i in range(17)]))
    got = asyncio.run(runs.run_sessions(ch, "o", "r1"))
    assert [r.namespace for r in got] == [f"ns-{i:02d}" for i in range(16)]
