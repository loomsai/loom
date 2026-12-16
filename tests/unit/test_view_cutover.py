"""The view-cutover hook: which statements of a migration it claims, how the
runner hands them over, and how it stops, drains and starts the view on each
database engine. CH-free: a fake client answers the system tables."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.core.paths import MIGRATIONS_DIR
from server.core.schema import migrate, view_cutover
from server.core.schema.journal import split_statements

FILE = """-- loom: view-cutover loom.v_refresh
ALTER TABLE loom.t ADD COLUMN IF NOT EXISTS c UInt8;

INSERT INTO loom.t (c) SELECT 1;

ALTER TABLE loom.v_refresh MODIFY QUERY
SELECT 1 AS c;
"""


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self.result_rows = rows


class _CH:
    """`engine` of the database; `running`: the count each refresh poll answers
    (the last repeats); `live`: the view's columns."""

    def __init__(self, engine: str = "Atomic", running: list[int] | None = None, live=None):
        self.engine = engine
        self.running = list(running or [0])
        self.live = live if live is not None else ["old"]
        self.commands: list[str] = []
        self.queries: list[str] = []

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> _Rows:
        self.queries.append(sql)
        if "system.databases" in sql:
            return _Rows([(self.engine,)])
        if "view_refreshes" in sql:
            n = self.running.pop(0) if len(self.running) > 1 else self.running[0]
            return _Rows([(n,)])
        if "as_select" in sql:
            return _Rows([("LIVE",)])
        if sql == "DESCRIBE TABLE (LIVE)":
            return _Rows([(c, "UInt8") for c in self.live])
        if sql.startswith("DESCRIBE"):
            return _Rows([("c", "UInt8")])
        raise AssertionError(sql)

    def command(self, sql: str, settings: dict[str, int] | None = None) -> None:
        self.commands.append(" ".join(sql.split()))


def test_the_insert_and_the_modify_query_are_claimed() -> None:
    stmts = split_statements(FILE)
    claimed = view_cutover.targets_in(FILE, stmts)
    assert list(claimed.values()) == ["v_refresh", "v_refresh"]
    assert [s.split()[0] for s in claimed] == ["INSERT", "ALTER"]
    assert not any("ADD COLUMN" in s for s in claimed)


def test_a_file_without_the_directive_claims_nothing() -> None:
    sql = FILE.split("\n", 1)[1]
    assert view_cutover.targets_in(sql, split_statements(sql)) == {}


def test_a_directive_without_its_modify_query_fails() -> None:
    sql = FILE.replace("loom.v_refresh MODIFY", "loom.other MODIFY")
    with pytest.raises(ValueError, match="no MODIFY QUERY"):
        view_cutover.targets_in(sql, split_statements(sql))


def test_the_runner_hands_the_claimed_statements_over_once(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "999_cutover.sql"
    path.write_text(FILE)
    handed: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(
        view_cutover, "apply", lambda ch, view, stmts, **kw: handed.append((view, stmts))
    )
    ch = _CH()
    migrate._apply_file(ch, path, dry=False)
    assert [v for v, _ in handed] == ["v_refresh"]
    assert [s.split()[0] for s in handed[0][1]] == ["INSERT", "ALTER"]
    assert ch.commands == ["ALTER TABLE loom.t ADD COLUMN IF NOT EXISTS c UInt8"]


def test_atomic_stops_the_view_on_this_server_and_runs_the_statements(monkeypatch) -> None:
    monkeypatch.setattr(view_cutover, "_POLL_S", 0.0)
    ch = _CH(running=[1, 1, 0])
    stmts = list(view_cutover.targets_in(FILE, split_statements(FILE)))
    view_cutover.apply(ch, "v_refresh", stmts, settings_for=lambda _: {})
    assert ch.commands == [
        "SYSTEM PAUSE VIEW loom.v_refresh",
        "INSERT INTO loom.t (c) SELECT 1",
        "ALTER TABLE loom.v_refresh MODIFY QUERY SELECT 1 AS c",
        "SYSTEM START VIEW loom.v_refresh",
    ]
    polls = [q for q in ch.queries if "view_refreshes" in q]
    assert len(polls) == 3 and "clusterAllReplicas" not in polls[0]


@pytest.mark.parametrize(("engine", "cluster"), [("Replicated", "'loom'"), ("Shared", "'default'")])
def test_a_shared_database_stops_the_view_on_every_replica(engine: str, cluster: str) -> None:
    ch = _CH(engine=engine)
    stmts = list(view_cutover.targets_in(FILE, split_statements(FILE)))
    view_cutover.apply(ch, "v_refresh", stmts, settings_for=lambda _: {})
    assert ch.commands[0] == "SYSTEM STOP REPLICATED VIEW loom.v_refresh"
    assert ch.commands[-1] == "SYSTEM START REPLICATED VIEW loom.v_refresh"
    poll = next(q for q in ch.queries if "view_refreshes" in q)
    assert f"clusterAllReplicas({cluster}, system.view_refreshes)" in poll


def test_a_shared_database_with_no_cluster_waits_on_this_server(monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_cluster", "")
    ch = _CH(engine="Shared")
    stmts = list(view_cutover.targets_in(FILE, split_statements(FILE)))
    view_cutover.apply(ch, "v_refresh", stmts, settings_for=lambda _: {})
    poll = next(q for q in ch.queries if "view_refreshes" in q)
    assert "FROM system.view_refreshes" in poll and "clusterAllReplicas" not in poll


def test_a_refresh_still_running_at_the_timeout_fails_with_the_view_stopped(monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "migrate_view_drain_timeout_s", 0)
    ch = _CH(running=[2])
    stmts = list(view_cutover.targets_in(FILE, split_statements(FILE)))
    with pytest.raises(view_cutover.DrainTimeout, match="2 replica"):
        view_cutover.apply(ch, "v_refresh", stmts, settings_for=lambda _: {})
    assert ch.commands == ["SYSTEM PAUSE VIEW loom.v_refresh"]


def test_a_view_already_on_the_new_query_skips_the_statements() -> None:
    ch = _CH(live=["c"])
    stmts = list(view_cutover.targets_in(FILE, split_statements(FILE)))
    view_cutover.apply(ch, "v_refresh", stmts, settings_for=lambda _: {})
    assert ch.commands == ["SYSTEM PAUSE VIEW loom.v_refresh", "SYSTEM START VIEW loom.v_refresh"]


def test_the_cost_rollup_migration_declares_its_cutover() -> None:
    sql = (MIGRATIONS_DIR / "168_cost_rollup_ingested_at.sql").read_text()
    claimed = view_cutover.targets_in(sql, split_statements(sql))
    assert set(claimed.values()) == {"agent_cost_rollup_refresh"}
    assert [s.split()[0] for s in claimed] == ["INSERT", "ALTER"]
