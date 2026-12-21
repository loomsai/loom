"""Sign-in state under the Postgres authority (`server/auth/claims.py` over
`server/auth/pg_claims.py`): every read and change goes to Postgres and none to ClickHouse
or Keeper, a change answers from its own statement, a cancelled swap is undone and an
advance kept, a command refuses while the upgrade's step that copies the KeeperMap has not
passed, and a failing Postgres is Busy. Device starts are bounded by `claims.DEVICE_STARTS`,
reported as `oauth_signin_state_full` with the Postgres text and never as
`auth_attempts_full`. Under ClickHouse-only the statements are main's. The statements
themselves run on a real Postgres in tests/integration/test_oauth_signin_state_pg.py; here
`pg_claims` is faked."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

import pytest

from server.auth import attempts, claims, pg_claims
from server.cli import secrets as secrets_cli
from server.core import mode_steps, pg, shielded
from server.observability.problems import HealthState, collect_problems
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]


class _Postgres:
    """pg_claims in memory, each call recorded; `hold` makes the next change wait."""

    def __init__(self) -> None:
        self.rows: dict[str, tuple[str, int]] = {}
        self.calls: list[str] = []
        self.hold: asyncio.Event | None = None
        self.held = asyncio.Event()
        self.fail = False

    async def _pause(self) -> None:
        if self.hold is not None:
            hold, self.hold = self.hold, None
            self.held.set()
            await hold.wait()

    def _call(self, name: str) -> None:
        self.calls.append(name)
        if self.fail:
            raise ConnectionError("Postgres went away")

    async def get(self, key: str) -> str | None:
        self._call("get")
        row = self.rows.get(key)
        return row[0] if row else None

    async def get_many(self, keys: list[str]) -> dict[str, str]:
        self._call("get_many")
        return {k: self.rows[k][0] for k in keys if k in self.rows}

    async def create(self, key: str, value: str, expires_at: int) -> bool:
        self._call("create")
        await self._pause()
        if key in self.rows:
            return False
        self.rows[key] = (value, expires_at)
        return True

    async def replace(self, key: str, old: str, new: str, expires_at: int) -> bool:
        self._call("replace")
        await self._pause()
        if self.rows.get(key, ("",))[0] != old:
            return False
        self.rows[key] = (new, expires_at)
        return True

    async def drop(self, key: str, value: str) -> None:
        self._call("drop")
        if self.rows.get(key, ("",))[0] == value:
            del self.rows[key]


class _NoClickHouse:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"a ClickHouse or Keeper call under Postgres: {name}")


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> _Postgres:
    fake = _Postgres()
    for name in ("get", "get_many", "create", "replace", "drop"):
        monkeypatch.setattr(pg_claims, name, getattr(fake, name))
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(claims, "_copied", True)
    return fake


CH = _NoClickHouse()
EXP = 2_000_000_000


async def test_reads_and_changes_go_to_postgres_alone(postgres: _Postgres) -> None:
    assert await claims.swap(CH, "code:a", None, "v1", EXP) == "v1"
    assert await claims.get(CH, "code:a") == "v1"
    assert await claims.swap(CH, "code:a", "v1", "v2", EXP) == "v2"
    assert await claims.advance(CH, "family:f", None, "1:ended", EXP) == "1:ended"
    assert await claims.get_many(CH, ["code:a", "family:f", "x"]) == {
        "code:a": "v2",
        "family:f": "1:ended",
    }
    await claims._drop(CH, "code:a", "v2")
    assert await claims.get(CH, "code:a") is None
    # A change that landed answers from its own statement: no read-back.
    assert postgres.calls == ["create", "get", "replace", "create", "get_many", "drop", "get"]


async def test_a_lost_change_reads_the_value_that_won(postgres: _Postgres) -> None:
    postgres.rows["code:a"] = ("theirs", EXP)
    assert await claims.swap(CH, "code:a", None, "mine", EXP) == "theirs"
    assert await claims.swap(CH, "code:a", "stale", "mine", EXP) == "theirs"
    assert postgres.rows["code:a"][0] == "theirs"


async def test_two_swaps_from_one_value_land_once(postgres: _Postgres) -> None:
    postgres.rows["family:f"] = ("0:t", EXP)
    got = await asyncio.gather(
        claims.swap(CH, "family:f", "0:t", "a", EXP), claims.swap(CH, "family:f", "0:t", "b", EXP)
    )
    winner = postgres.rows["family:f"][0]
    assert sorted(got) == [winner, winner]


async def test_a_key_put_back_since_the_lost_write_is_written_again(
    postgres: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    postgres.rows["family:f"] = ("0:t", EXP)
    replace = postgres.replace
    lost = []

    async def replace_once_lost(key: str, old: str, new: str, expires_at: int) -> bool:
        if not lost:  # another request's change, undone before this one reads
            lost.append(True)
            return False
        return await replace(key, old, new, expires_at)

    monkeypatch.setattr(pg_claims, "replace", replace_once_lost)
    assert await claims.swap(CH, "family:f", "0:t", "1:t", EXP) == "1:t"


async def test_a_cancelled_change_is_undone_and_an_advance_kept(postgres: _Postgres) -> None:
    for advance, kept in ((False, "0:t"), (True, "1:ended")):
        postgres.rows["family:f"] = ("0:t", EXP)
        postgres.held.clear()
        hold = postgres.hold = asyncio.Event()
        change = claims.advance if advance else claims.swap
        task = asyncio.create_task(change(CH, "family:f", "0:t", "1:ended", EXP))
        await postgres.held.wait()
        task.cancel()
        await asyncio.sleep(0)
        hold.set()  # the write lands after the cancellation
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await shielded.drain() == []
        assert postgres.rows["family:f"][0] == kept


async def test_a_new_key_cancelled_while_written_is_dropped(postgres: _Postgres) -> None:
    hold = postgres.hold = asyncio.Event()
    task = asyncio.create_task(claims.swap(CH, "code:a", None, "mine", EXP))
    await postgres.held.wait()
    task.cancel()
    await asyncio.sleep(0)
    hold.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await shielded.drain() == []
    assert "code:a" not in postgres.rows and postgres.calls[-1] == "drop"


async def test_postgres_failing_is_busy(postgres: _Postgres) -> None:
    postgres.fail = True
    with pytest.raises(claims.Busy):
        await claims.get(CH, "code:a")
    with pytest.raises(claims.Busy):
        await claims.swap(CH, "code:a", None, "v", EXP)
    with pytest.raises(claims.Busy):
        await claims.get_many(CH, ["code:a"])


async def test_a_command_refuses_until_the_copy_step_passed(
    postgres: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claims, "_copied", False)
    passed = [False]
    reads: list[list[str]] = []

    async def open_steps(steps: list[str]) -> list[str]:
        reads.append(steps)
        return [] if passed[0] else steps

    monkeypatch.setattr(mode_steps, "open_steps", open_steps)
    with pytest.raises(mode_steps.StepOpen, match="loom migrate"):
        await claims.swap(CH, "connected-account-generation:x", None, "v", EXP)
    assert postgres.calls == []
    passed[0] = True
    assert await claims.get(CH, "code:a") is None
    assert await claims.get(CH, "code:a") is None
    # Once found passed, never read again.
    assert reads == [["table_copied:oauth_signin_state"]] * 2


# -- ClickHouse-only keeps main's statements --------------------------------------------


class _Recorder:
    """Keeper as ClickHouse answers it, every statement recorded."""

    def __init__(self) -> None:
        self.value: str | None = None
        self.sql: list[str] = []

    async def execute(self, sql: str, params: dict[str, Any]) -> None:
        self.sql.append(sql)
        if sql.startswith("INSERT"):
            self.value = params["v"]
        elif "DELETE" in sql:
            self.value = None
        else:
            self.value = params["v"]

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
        self.sql.append(sql)
        return {"value": self.value} if self.value is not None else None

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.sql.append(sql)
        return []


async def test_clickhouse_only_sends_mains_statements(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)

    async def no_postgres(*_: Any) -> Any:
        raise AssertionError("a Postgres statement under ClickHouse-only")

    for name in ("get", "get_many", "create", "replace", "drop"):
        monkeypatch.setattr(pg_claims, name, no_postgres)
    monkeypatch.setattr(mode_steps, "open_steps", no_postgres)
    ch = _Recorder()
    assert await claims.swap(ch, "code:a", None, "v1", EXP) == "v1"
    assert await claims.swap(ch, "code:a", "v1", "v2", EXP) == "v2"
    await claims.get_many(ch, ["code:a"])
    await claims._drop(ch, "code:a", "v2")
    assert ch.sql == [
        "INSERT INTO loom.oauth_signin_state (claim_key, value, expires_at) "
        "SETTINGS keeper_map_strict_mode = 1, max_execution_time = 5 "
        "VALUES ({k:String}, {v:String}, {e:UInt32})",
        "SELECT value FROM loom.oauth_signin_state WHERE claim_key = {k:String}",
        "ALTER TABLE loom.oauth_signin_state UPDATE value = {v:String}, expires_at = {e:UInt32} "
        "WHERE claim_key = {k:String} AND value = {old:String} "
        "SETTINGS keeper_map_strict_mode = 1, max_execution_time = 5",
        "SELECT value FROM loom.oauth_signin_state WHERE claim_key = {k:String}",
        "SELECT claim_key, value FROM loom.oauth_signin_state "
        "WHERE claim_key IN {keys:Array(String)}",
        "ALTER TABLE loom.oauth_signin_state DELETE WHERE claim_key = {k:String} "
        "AND value = {v:String} SETTINGS keeper_map_strict_mode = 1, max_execution_time = 5",
    ]


# -- the device starts' bound and /v1/health ---------------------------------------------


def _signin_problem(state: HealthState) -> Any:
    found = [p for p in collect_problems(settings, state) if p.code == "oauth_signin_state_full"]
    return found[0] if found else None


async def test_a_refused_device_start_is_sign_in_states_problem_with_the_postgres_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "oauth_enabled", True)
    monkeypatch.setattr(attempts, "_refused_at", {})
    assert not claims.full()
    monkeypatch.setattr(attempts, "_refused_at", {claims.DEVICE_STARTS: 0.0})
    monkeypatch.setattr(attempts.time, "monotonic", lambda: 60.0)
    assert claims.full()
    problem = _signin_problem(HealthState(oauth_signin_state_full=True))
    assert "LOOM_OAUTH_DEVICE_STARTS_PER_WINDOW" in problem.message
    assert "429" in problem.message and "Keeper" not in problem.message
    monkeypatch.setattr(pg, "enabled", lambda: False)
    problem = _signin_problem(HealthState(oauth_signin_state_full=True))
    assert "key limit" in problem.message


async def test_health_reports_the_device_bound_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from server import health

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "oauth_enabled", True)
    monkeypatch.setattr(attempts.time, "monotonic", lambda: 60.0)
    monkeypatch.setattr(attempts, "_refused_at", {claims.DEVICE_STARTS: 0.0, "oidc.start": 0.0})
    problems = {p["code"]: p for p in health._health_provider_fields(ch_ok=True)["problems"]}
    assert "LOOM_OAUTH_DEVICE_STARTS_PER_WINDOW" in problems["oauth_signin_state_full"]["message"]
    attempts_full = problems["auth_attempts_full"]["message"]
    assert "oidc.start" in attempts_full and claims.DEVICE_STARTS not in attempts_full


# -- `loom secrets reseal`'s sign-ins in flight ------------------------------------------


async def test_reseal_reads_the_sealing_keys_from_postgres_by_prefix_in_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(claims, "_copied", True)
    monkeypatch.setattr(secrets_cli, "_PG_BATCH", 2)
    stored = {f"{p}{i}": f"{p}{i}" for p in ("code:", "device:", "pending:") for i in range(3)}
    reads: list[tuple[str, str]] = []

    async def live_under(prefix: str, after: str, limit: int) -> list[dict[str, Any]]:
        reads.append((prefix, after))
        keys = sorted(k for k in stored if k.startswith(prefix) and k > max(after, prefix))
        return [{"claim_key": k, "value": stored[k], "expires_at": 9} for k in keys[:limit]]

    monkeypatch.setattr(pg_claims, "live_under", live_under)
    monkeypatch.setattr(secrets_cli, "_sealed_under_previous", lambda v: v.endswith("1"))
    assert await secrets_cli.in_flight(CH) == (3, 9)
    # Two keys a page: the second page, short, is the last.
    assert reads == [
        ("code:", ""),
        ("code:", "code:1"),
        ("device:", ""),
        ("device:", "device:1"),
        ("pending:", ""),
        ("pending:", "pending:1"),
    ]


async def test_in_flight_raises_step_open_while_the_copy_step_is_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(claims, "_copied", False)

    async def open_steps(steps: list[str]) -> list[str]:
        return steps

    async def no_read(*_: Any) -> list[Any]:
        raise AssertionError("read before the copy step passed")

    monkeypatch.setattr(mode_steps, "open_steps", open_steps)
    monkeypatch.setattr(pg_claims, "live_under", no_read)
    with pytest.raises(mode_steps.StepOpen):
        await secrets_cli.in_flight(CH)


# -- the table: no row counts, an absolute vacuum threshold --------------------------------


def test_no_statement_counts_rows_or_analyzes() -> None:
    text = (ROOT / "server/auth/pg_claims.py").read_text()
    for banned in ("pg_class", "reltuples", "ANALYZE", "count(*) FROM loom.oauth_signin_state"):
        assert banned not in text, banned


def test_the_migration_vacuums_by_dead_rows_with_the_default_fillfactor() -> None:
    (sql,) = (ROOT / "schemas/pg_migrations").glob("*_oauth_signin_state.sql")
    text = re.sub(r"--[^\n]*", "", sql.read_text())
    assert "autovacuum_vacuum_scale_factor = 0" in text
    assert "autovacuum_vacuum_threshold = 5000" in text
    assert "fillfactor" not in text and "analyze" not in text.lower()
    assert 'claim_key text COLLATE "C" PRIMARY KEY' in text
    assert "ON loom.oauth_signin_state (expires_at)" in text


def test_the_sweeps_move_to_postgres() -> None:
    from server.auth import pg_retention_sweep
    from server.workers import registry

    sweep = next(s for s in pg_retention_sweep.sweeps() if s.table == "oauth_signin_state")
    assert (sweep.delete, sweep.due_age) == (pg_claims.expire, pg_claims.expired_age)
    assert "oauth_signin_state" in pg_retention_sweep.TABLES
    row = next(w for w in registry._WORKERS if w.name == "oauth_signin_state_sweep")
    assert row.runs_under == "clickhouse"


async def test_the_boot_copies_the_keeper_map_in_one_step_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The step carries every key in its one page call, records no key and clears nothing."""
    from server import boot
    from server.erasure.domain.scopes import Unfinished

    carried: list[Any] = []

    async def copy_keeper(ch: Any) -> int:
        carried.append(ch)
        return 3

    monkeypatch.setattr(claims, "copy_keeper", copy_keeper)
    step = boot.MODE_STEPS[claims.STEP](CH, Unfinished())
    assert step.clear is None
    assert await step.page(None) == mode_steps.Page(None, None)
    assert carried == [CH]


def _keeper(rows: list[dict[str, Any]], log: list[Any]) -> Any:
    """The KeeperMap's stream over `rows`, its reads and its close logged."""

    async def stream(ch: Any) -> Any:
        assert ch is CH
        try:
            for r in rows:
                log.append(("read", r["claim_key"]))
                yield r
        finally:
            log.append("closed")

    return stream


async def test_each_page_is_dropped_from_keeper_once_its_insert_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page is inserted, then dropped from Keeper, before the next is read, and the count
    is the keys inserted, not read."""
    log: list[Any] = []
    rows = [{"claim_key": f"k{i}", "value": "v", "expires_at": 0} for i in range(5)]

    async def copy_rows(page: list[dict[str, Any]]) -> int:
        log.append(("insert", [r["claim_key"] for r in page]))
        return len(page) - 1  # one key of each page had expired

    async def forget(ch: Any, page: list[dict[str, Any]]) -> None:
        assert ch is CH
        log.append(("drop", [r["claim_key"] for r in page]))

    monkeypatch.setattr(claims, "_keeper_keys", _keeper(rows, log))
    monkeypatch.setattr(claims, "_COPY_PAGE", 2)
    monkeypatch.setattr(pg_claims, "copy_rows", copy_rows)
    monkeypatch.setattr(claims, "_forget", forget)
    assert await claims.copy_keeper(CH) == 2
    assert log == [
        ("read", "k0"),
        ("read", "k1"),
        ("insert", ["k0", "k1"]),
        ("drop", ["k0", "k1"]),
        ("read", "k2"),
        ("read", "k3"),
        ("insert", ["k2", "k3"]),
        ("drop", ["k2", "k3"]),
        ("read", "k4"),
        "closed",  # read to its end
        ("insert", ["k4"]),
        ("drop", ["k4"]),
    ]


async def test_a_failed_insert_drops_nothing_and_closes_the_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stream holds more than a page, so only the copy's close on the failed insert can
    log "closed", and k1 is never read."""
    log: list[Any] = []

    async def copy_rows(page: list[dict[str, Any]]) -> int:
        raise ConnectionError("Postgres went away")

    async def forget(ch: Any, page: list[dict[str, Any]]) -> None:
        raise AssertionError("a key dropped that Postgres may not hold")

    rows = [{"claim_key": f"k{i}", "value": "v", "expires_at": 0} for i in range(2)]
    monkeypatch.setattr(claims, "_keeper_keys", _keeper(rows, log))
    monkeypatch.setattr(claims, "_COPY_PAGE", 1)
    monkeypatch.setattr(pg_claims, "copy_rows", copy_rows)
    monkeypatch.setattr(claims, "_forget", forget)
    with pytest.raises(ConnectionError):
        await claims.copy_keeper(CH)
    assert log == [("read", "k0"), "closed"]


async def test_the_copy_drops_a_page_from_keeper_500_keys_to_a_plain_delete() -> None:
    """One process runs the step and nothing else changes the keys during the full stop,
    so the delete checks no version."""
    sent: list[tuple[str, list[str]]] = []

    class Keeper:
        async def execute(self, sql: str, params: dict[str, Any]) -> None:
            sent.append((sql, params["keys"]))

    await claims._forget(Keeper(), [{"claim_key": f"k{i}"} for i in range(1200)])
    assert [len(keys) for _, keys in sent] == [500, 500, 200]
    assert all("strict" not in sql and "DELETE" in sql for sql, _ in sent)
