"""The runtime overrides under the Postgres authority (`server.core.pg_overrides`): a write
upserts its row and bumps the deployment's `config` generation in one transaction, with no
ClickHouse statement; a read reads that generation first and the table only when it moved;
the first boot's copy takes ClickHouse's rows once; and ClickHouse-only sends what it
always sent, with no Postgres statement."""

from __future__ import annotations

import ast
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from server import boot
from server.core import grant_cache, pg, pg_generations, pg_overrides
from server.core import runtime_overrides as ro
from server.core.mode_steps import Page
from server.erasure.domain.scopes import Unfinished

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ro, "_own", {})
    monkeypatch.setattr(ro, "_read_at", None)


class _Refusing:
    """A ClickHouse client no statement may reach."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"a ClickHouse call under Postgres: {name}")


class _Postgres:
    """The table and the generation rows, with every statement logged in order; a
    transaction's statements are logged as one entry."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.generations: dict[tuple[str, str], int] = {}
        self.log: list[Any] = []
        self.clock = 10**18

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if sql == pg_generations._KIND_OF:
            kind, orgs = args
            self.log.append(("generation", kind))
            return [
                {"org": o, "generation": self.generations[(o, kind)]}
                for o in orgs
                if (o, kind) in self.generations
            ]
        assert sql == pg_overrides._ROWS
        self.log.append("rows")
        return [dict(r) for r in self.rows.values()]

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[_Conn]:
        conn = _Conn(self)
        yield conn
        self.log.append(conn.sent)


class _Conn:
    def __init__(self, db: _Postgres) -> None:
        self.db = db
        self.sent: list[tuple[str, ...]] = []

    async def fetchval(self, sql: str, *args: Any) -> int:
        if sql == pg_overrides._UPSERT:
            kind, key, value, deleted = args
            self.sent.append(("upsert", kind, key))
            old = self.db.rows.get((kind, key), {"version": 0})["version"]
            self.db.clock += 1
            version = max(old + 1, self.db.clock)
            self.db.rows[(kind, key)] = {
                "kind": kind,
                "key": key,
                "value": value,
                "deleted": deleted,
                "version": version,
            }
            return version
        assert sql == pg_generations._BUMP
        org, kind = args
        self.sent.append(("bump", org, kind))
        generation = self.db.generations.get((org, kind), 0) + 1
        self.db.generations[(org, kind)] = generation
        return generation

    async def execute(self, sql: str, *args: Any) -> str:
        assert sql == pg_overrides._COPY
        added = 0
        for kind, key, value, deleted, version in zip(*args, strict=True):
            self.sent.append(("copy", kind, key))
            if (kind, key) not in self.db.rows:
                self.db.rows[(kind, key)] = {
                    "kind": kind,
                    "key": key,
                    "value": value,
                    "deleted": deleted,
                    "version": version,
                }
                added += 1
        return f"INSERT 0 {added}"


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> _Postgres:
    db = _Postgres()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", db.fetch)
    monkeypatch.setattr(pg, "transaction", db.transaction)
    return db


async def test_a_write_upserts_and_bumps_config_in_one_transaction(db: _Postgres) -> None:
    await ro.put(ro.SETTING, ("k",), 5, ch=_Refusing())
    await ro.clear(ro.BUDGET_OP, ("memory.get",), ch=_Refusing())
    assert db.log == [
        [("upsert", ro.SETTING, '["k"]'), ("bump", "", "config")],
        [("upsert", ro.BUDGET_OP, '["memory.get"]'), ("bump", "", "config")],
    ]
    assert db.rows[(ro.SETTING, '["k"]')]["value"] == "5"
    assert db.rows[(ro.BUDGET_OP, '["memory.get"]')]["deleted"] is True
    # The own write's version is the one Postgres returned.
    assert ro._own[(ro.SETTING, ("k",))][1] == db.rows[(ro.SETTING, '["k"]')]["version"]


async def test_a_write_postgres_refuses_is_a_409_and_changes_nothing(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncpg

    @asynccontextmanager
    async def refused() -> AsyncIterator[Any]:
        raise asyncpg.exceptions.InsufficientPrivilegeError("permission denied")
        yield

    monkeypatch.setattr(pg, "transaction", refused)
    with pytest.raises(ro.OverrideNotStoredError) as e:
        await ro.put(ro.BUDGET_OP, ("memory.get",), 7)
    assert e.value.status_code == 409 and "permission" not in e.value.message
    assert ro._own == {} and db.rows == {}


async def test_the_table_is_read_again_only_once_config_moved(db: _Postgres) -> None:
    await ro.put(ro.BUDGET_OP, ("memory.get",), 40)
    db.log.clear()
    first = await ro.load(ch=_Refusing())
    second = await ro.load(ch=_Refusing())
    assert first == second == {ro.BUDGET_OP: {("memory.get",): 40}}
    assert db.log == [("generation", "config"), "rows", ("generation", "config")]

    db.log.clear()
    await ro.put(ro.BUDGET_OP, ("memory.set",), 9)
    assert await ro.load() == {ro.BUDGET_OP: {("memory.get",): 40, ("memory.set",): 9}}
    # The generation is read before the rows: a write between the two is seen next time.
    assert db.log[1:] == [("generation", "config"), "rows"]


async def test_a_write_from_another_process_is_read_at_the_next_load(db: _Postgres) -> None:
    assert await ro.load() == {}
    db.rows[(ro.SETTING, '["k"]')] = {
        "kind": ro.SETTING,
        "key": '["k"]',
        "value": "7",
        "deleted": False,
        "version": 5,
    }
    assert await ro.load() == {}  # not bumped: not read
    db.generations[("", "config")] = 1
    assert await ro.load() == {ro.SETTING: {("k",): 7}}


async def test_a_providers_bump_alone_reads_no_override_row(db: _Postgres) -> None:
    db.generations[("", "providers")] = 7
    await ro.load()
    db.generations[("", "providers")] = 8  # a rebuild checkpoint
    db.log.clear()
    await ro.load()
    assert db.log == [("generation", "config")]


async def test_a_failed_generation_read_reads_no_row_and_raises(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refresh loop keeps the overrides it adopted, as on a failed table read."""
    await ro.put(ro.SETTING, ("k",), 1)
    assert await ro.load() == {ro.SETTING: {("k",): 1}}

    async def down(sql: str, *args: Any) -> Any:
        if sql == pg_generations._KIND_OF:
            raise pg.PostgresUnavailableError("Postgres did not answer")
        return await db.fetch(sql, *args)

    monkeypatch.setattr(pg, "fetch", down)
    db.log.clear()
    with pytest.raises(pg.PostgresUnavailableError):
        await ro.load()
    assert db.log == []


async def test_a_caller_changing_its_snapshot_leaves_the_kept_one(db: _Postgres) -> None:
    await ro.put(ro.SETTING, ("k",), 1)
    ro._own.clear()
    got = await ro.load()
    got[ro.SETTING][("other",)] = 2
    got.pop(ro.SETTING)
    assert await ro.load() == {ro.SETTING: {("k",): 1}}


async def test_the_own_write_overlay_changes_no_postgres_answer(db: _Postgres) -> None:
    await ro.put(ro.SETTING, ("k",), 1)
    await ro.clear(ro.SETTING, ("gone",))
    assert len(ro._own) == 2
    assert await ro.load() == {ro.SETTING: {("k",): 1}}
    assert ro._own == {}  # the read showed both


def test_the_listeners_whole_read_of_the_deployment_kinds_moves_no_grant_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A listen session that opens reads every generation row, `config` and `providers`
    on org '' among them: no grant-cache entry reads those marks, and no registry hook
    hears of them."""
    monkeypatch.setattr(grant_cache, "_seen", {})
    monkeypatch.setattr(grant_cache, "_marks", {})
    heard: list[Any] = []
    monkeypatch.setattr(grant_cache, "_namespace_hooks", [lambda *a: heard.append(a)])
    grant_cache.generations_read([("", "config", 3), ("", "providers", 7)])
    kinds = (grant_cache.GRANTS, grant_cache.GROUPS, grant_cache.COLLECTIONS)
    assert all(grant_cache.mark("", kind) == 0 for kind in kinds)
    assert all(kind not in kinds for _org, kind in grant_cache._marks)
    assert heard == []


async def test_clickhouse_only_reads_and_writes_clickhouse_and_no_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.test_runtime_overrides import _CH

    async def refused(*args: Any) -> Any:
        raise AssertionError("a Postgres statement under ClickHouse-only")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    for name in ("fetch", "fetchval", "fetchrow", "execute", "transaction"):
        monkeypatch.setattr(pg, name, refused)
    ch = _CH()
    await ro.put(ro.SETTING, ("k",), 3, ch=ch)
    assert await ro.load(ch=ch) == {ro.SETTING: {("k",): 3}}
    assert ro._read_at is None


# -- the first boot's copy ------------------------------------------------------------------


class _ClickHouse:
    """The ClickHouse table, answering the copy's page read in key order."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = sorted(rows, key=lambda r: (r["kind"], r["key"]))
        self.reads: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert "FROM loom.runtime_overrides FINAL" in sql and "ORDER BY kind, key" in sql
        self.reads.append(params)
        after = (params["kind"], params["key"])
        return [r for r in self.rows if (r["kind"], r["key"]) > after][: params["n"]]


def _ch_row(
    kind: str, key: str, value: str = "1", deleted: int = 0, version: int = 5
) -> dict[str, Any]:
    return {"kind": kind, "key": key, "value": value, "deleted": deleted, "version": version}


async def _run(step: Any, db: _Postgres) -> int:
    """The pages of a step as `mode_steps.run_once` runs them, each in a transaction, the
    cursor through JSON, as a resumed run reads it from `loom.mode_step_passes`."""
    after, copied = None, 0
    while True:
        read: Page = await step.page(after)
        async with db.transaction() as conn:
            if read.insert is not None:
                copied += await read.insert(conn)
        if read.last is None:
            return copied
        after = json.loads(json.dumps(read.last))


async def test_the_copy_takes_every_row_page_by_page_and_bumps_config(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ro, "_COPY_PAGE", 2)
    ch = _ClickHouse(
        [
            _ch_row(ro.SETTING, '["a"]', "3", version=11),
            _ch_row(ro.SETTING, '["b"]', "null", deleted=1, version=12),
            _ch_row(ro.BUDGET_OP, '["memory.get"]', "40", version=13),
        ]
    )
    # A row an earlier pass copied, which the copy leaves as it is.
    db.rows[(ro.SETTING, '["a"]')] = _ch_row(ro.SETTING, '["a"]', "4", version=20)
    copied = await _run(boot.MODE_STEPS[boot.COPY_OVERRIDES](ch, Unfinished()), db)
    assert copied == 2
    assert db.rows[(ro.SETTING, '["a"]')]["version"] == 20
    assert db.rows[(ro.SETTING, '["b"]')]["deleted"] is True
    assert db.rows[(ro.BUDGET_OP, '["memory.get"]')]["version"] == 13
    # The cursor past the full page is the last key, and each page that added a row bumps.
    assert [(r["kind"], r["key"]) for r in ch.reads] == [("", ""), (ro.SETTING, '["a"]')]
    assert db.generations[("", "config")] == 2
    assert await ro.load() == {ro.SETTING: {("a",): 4}, ro.BUDGET_OP: {("memory.get",): 40}}

    # A page run a second time (the last one may be, after a stop) adds and bumps nothing.
    assert await _run(ro.copy_step(ch), db) == 0
    assert db.generations[("", "config")] == 2


async def test_a_copy_of_nothing_bumps_nothing(db: _Postgres) -> None:
    assert await _run(ro.copy_step(_ClickHouse([])), db) == 0
    assert db.generations == {}


# -- censuses ---------------------------------------------------------------------------------


def _bump_sites() -> dict[str, list[str]]:
    """Each server function that calls `pg_generations.bump`, with its arguments' text."""
    found: dict[str, list[str]] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for call in ast.walk(fn):
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "bump"
                    and ast.unparse(call.func.value) == "pg_generations"
                ):
                    site = f"{path.relative_to(ROOT).as_posix()}::{fn.name}"
                    found.setdefault(site, []).extend(ast.unparse(a) for a in call.args)
    return found


def test_only_the_override_writes_bump_config() -> None:
    """A `config` bump makes every process read the whole table again: the overrides'
    write and copy alone take it."""
    config = {
        site
        for site, args in _bump_sites().items()
        if any("CONFIG" in a or "'config'" in a for a in args)
    }
    assert config == {
        "server/core/pg_overrides.py::write",
        "server/core/pg_overrides.py::copy_rows",
    }


def test_the_postgres_table_has_the_clickhouse_columns() -> None:
    schema = (ROOT / "schemas/schema.sql").read_text()
    clickhouse = schema.split("CREATE TABLE IF NOT EXISTS loom.runtime_overrides\n(\n", 1)[1]
    names = [line.split("`")[1] for line in clickhouse.split("\n)", 1)[0].splitlines()]
    migration = (ROOT / "schemas/pg_migrations/117_runtime_overrides.sql").read_text()
    body = migration.split("CREATE TABLE IF NOT EXISTS loom.runtime_overrides (", 1)[1]
    columns = [line.split()[0] for line in body.split("\n)", 1)[0].strip().splitlines()]
    assert columns == [*names, "PRIMARY"]
    assert "PRIMARY KEY (kind, key)" in migration
