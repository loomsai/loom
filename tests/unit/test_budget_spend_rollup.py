"""The cost-cap reads come from the hourly spend rollup plus the ledger rows past its
mark, not from a scan of a namespace's day of events, and a user erasure removes the
user's rollup rows once no refresh that read them before the scrub is still running."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.core.ch import sequential_reads_active
from server.core.naming import ANONYMOUS_IDS, named
from server.core.paths import MIGRATIONS_DIR
from server.erasure.store import steps_memory
from server.observability import budget, otel_probes
from server.settings import settings
from tests.unit.budget_fake import spend_rows

_MIGRATION = MIGRATIONS_DIR / "170_agent_spend_hourly.sql"


def _flat(sql: str) -> str:
    return " ".join(sql.split())


def _code(sql: str) -> str:
    return "\n".join(line.split("--", 1)[0] for line in sql.splitlines())


def test_every_mark_read_is_a_key_prefix_read() -> None:
    """The sentinel rows sit under org '' and namespace '', so every read of the mark
    names the whole (org, namespace, scope) prefix: the view's floor, the budget
    reads' tail and the missed-spend probe. The spend read's rollup side is the
    (org, namespace) prefix too."""
    texts = {
        "view": _code(_MIGRATION.read_text()),
        "spend": budget.spend_sql(with_users=True),
        "spend under Postgres": budget._SPEND_SQL,
        "probe": otel_probes._SPEND_MISSED_SQL,
    }
    for name, sql in texts.items():
        flat = _flat(sql)
        assert "scope = 'w'" in flat, name
        assert flat.count("scope = 'w'") == flat.count(
            "WHERE org = '' AND namespace = '' AND scope = 'w'"
        ), name
    for spend in (_flat(budget.spend_sql(with_users=True)), _flat(budget._SPEND_SQL)):
        assert (
            "FROM loom.agent_spend_hourly WHERE (org, namespace) IN "
            "{pairs:Array(Tuple(String, String))}" in spend
        )


def test_both_sides_of_the_spend_read_start_at_the_hour_a_day_ago() -> None:
    """The rollup keeps two days of hours, so its side and the ledger's tail are each
    bounded to the day's window, from the start of the hour a day ago, in both modes'
    statements."""
    for spend in (_flat(budget.spend_sql(with_users=True)), _flat(budget._SPEND_SQL)):
        assert "toStartOfHour(now() - INTERVAL 1 DAY) AS since" in spend
        assert "AND hour >= since" in spend and "AND ts >= since" in spend


def test_a_user_is_held_to_their_cap_across_operations() -> None:
    snap = budget.BudgetSnapshot(
        cap=0.0,
        cap_source="uncapped",
        user_cap=2.0,
        user_cap_source="global_user",
        user_spent=2.0,
    )
    assert snap.over("alice", "", 1.0) and snap.over("alice", "worker.curator", 0.5)
    assert not snap.over("", "", 1.0)


class _SnapshotCH:
    def __init__(self) -> None:
        self.sql: list[str] = []
        self.params: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.sql.append(sql)
        self.params.append(params)
        policy = {"daily_cost_cap_usd": 5.0, "daily_user_cost_cap_usd": 1.0}
        ops = {"": 1.5, "worker.curator": 0.5}
        return spend_rows(("o", "n"), params, policy=policy, ops=ops, users={"alice": 1.0})


def test_budget_snapshot_reads_the_rollup(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _SnapshotCH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    snap = asyncio.run(
        budget.budget_snapshot("o", "n", operation="worker.curator", user_id="alice")
    )
    assert (snap.spent, snap.own, snap.user_spent) == (2.0, 0.5, 1.0)
    assert len(ch.sql) == 1 and "loom.agent_spend_hourly" in ch.sql[0]
    assert ch.params[0] == {"pairs": [("o", "n")], "users": False}
    # An anonymous caller's user figure is never read.
    snap = asyncio.run(budget.budget_snapshot("o", "n", user_id="-", for_status=True))
    assert snap.user_spent == 0.0 and len(ch.sql) == 1


def test_namespaces_over_cap_reads_the_rollup() -> None:
    class CH:
        sql = ""
        params: dict[str, Any] = {}

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            CH.sql, CH.params = sql, params
            return spend_rows(("o", "n"), params, policy={"daily_cost_cap_usd": 2.0},
                              ops={"": 3.0})  # fmt: skip

    over = asyncio.run(budget.namespaces_over_cap([("o", "n"), ("o", "m")], ch=CH()))
    assert over == {("o", "m"): False, ("o", "n"): True}
    assert "loom.agent_spend_hourly" in CH.sql and "FROM loom.namespaces FINAL" in CH.sql
    # It reads no user's spend.
    assert CH.params == {"pairs": [("o", "m"), ("o", "n")]} and "scope = 'u' AND 0" in CH.sql


def test_the_view_and_named_agree_on_who_names_no_user() -> None:
    ddl = _MIGRATION.read_text()
    lists = set(re.findall(r"if\(user_id IN \(([^)]*)\), '', user_id\)", ddl))
    assert lists == {", ".join(f"'{v}'" for v in ANONYMOUS_IDS)}
    assert all(named(v) is None for v in ANONYMOUS_IDS)


def test_the_storage_probe_publishes_the_missed_spend_as_budget_rollup_missed_usd(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Res:
        def __init__(self, rows: list[Any]) -> None:
            self.result_rows = rows

    # The missed-row probes are aggregates: each answers one row.
    rows = {otel_probes._SPEND_MISSED_SQL: [(1.25,)], otel_probes._COST_MISSED_SQL: [(0,)]}

    class _Sync:
        def query(self, sql: str, parameters: dict[str, Any] | None = None) -> _Res:
            return _Res(rows.get(sql, []))

    monkeypatch.setattr(otel_probes, "_probe_client", lambda: _Sync())
    assert otel_probes._probe_storage()["budget_rollup_missed_usd"] == [(1.25, {})]


class _ScrubCH:
    """Each count finds one row and records whether it read with sequential
    consistency; every mutation is done at the first poll. The wait answers
    `wait_code` as a server error when it is set."""

    def __init__(self, wait_code: int | None = None) -> None:
        self.wait_code = wait_code
        self.executed: list[str] = []
        self.sequential: list[bool] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.sequential.append(sequential_reads_active())
        return {"n": 1}

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.executed.append(_flat(sql))
        if sql.startswith("SYSTEM WAIT VIEW") and self.wait_code is not None:
            raise DatabaseError(f"Code: {self.wait_code}. DB::Exception: refused")

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        return [{"mutation_id": "m", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}]


def test_the_scrub_waits_for_the_running_refresh_then_deletes_the_users_rows() -> None:
    ch = _ScrubCH()
    assert asyncio.run(steps_memory.scrub_events_by_user("o", "alice", ch=ch)) == 3
    *scrubs, wait, delete = ch.executed
    assert [m.split()[2] for m in scrubs] == ["loom.agent_events", "loom.agent_events_private"]
    assert wait == "SYSTEM WAIT VIEW loom.agent_spend_hourly_refresh"
    assert delete.startswith(
        "ALTER TABLE loom.agent_spend_hourly DELETE WHERE "
        "(org = {org:String} AND scope = 'u' AND user_id = {uid:String})"
    )
    # The waited-for refresh may have committed on another replica.
    assert ch.sequential == [False, False, True]


def test_a_failed_latest_refresh_ends_the_wait_and_other_errors_fail_the_step() -> None:
    """REFRESH_FAILED says no refresh is running, so the delete goes ahead."""
    ch = _ScrubCH(wait_code=steps_memory._REFRESH_FAILED)
    assert asyncio.run(steps_memory.scrub_events_by_user("o", "alice", ch=ch)) == 3
    assert ch.executed[-1].startswith("ALTER TABLE loom.agent_spend_hourly DELETE")
    ch = _ScrubCH(wait_code=241)  # MEMORY_LIMIT_EXCEEDED
    with pytest.raises(DatabaseError, match="Code: 241"):
        asyncio.run(steps_memory.scrub_events_by_user("o", "alice", ch=ch))
    assert not ch.executed[-1].startswith("ALTER TABLE loom.agent_spend_hourly")


def test_a_revoked_refresh_grant_fails_the_step_and_names_the_grant() -> None:
    """Boot refuses without SYSTEM REFRESH VIEW, so a 497 here means it was revoked
    since: the error names the GRANT and not the erased user or org, the ledger only
    the class."""
    from server.erasure.app.saga import _gives_back_attempt
    from server.erasure.app.saga_steps import ErasureStepError

    ch = _ScrubCH(wait_code=497)
    with pytest.raises(steps_memory.RefreshGrantMissing) as e:
        asyncio.run(steps_memory.scrub_events_by_user("org-7f3", "alice", ch=ch))
    assert isinstance(e.value.__cause__, DatabaseError)
    assert not ch.executed[-1].startswith("ALTER TABLE loom.agent_spend_hourly")
    line = str(e.value)
    assert f"{settings.ch_user!r} is missing SYSTEM REFRESH VIEW on loom.*" in line
    assert f"GRANT CURRENT GRANTS ON loom.* TO `{settings.ch_user}`" in line
    assert "alice" not in line
    assert "org-7f3" not in line
    step = ErasureStepError("agent_events.scrub", e.value)
    # The ledger's failure_reason and the erasure.failed audit row.
    assert str(step) == "agent_events.scrub: RefreshGrantMissing"
    # The attempt counts: a saga that keeps meeting it is abandoned for a person.
    assert not _gives_back_attempt(step)
