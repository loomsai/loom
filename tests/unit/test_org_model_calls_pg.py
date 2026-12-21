"""The org model-call switch under the Postgres authority (`server.core.pg_model_calls`): a
change upserts the org's row, the reads are Postgres reads, the extraction queue's drop pass
drops the jobs of the orgs Postgres has switched off past the wait, and the upgrade's copy
takes ClickHouse's rows once, leaving out the orgs deleting or deleted and those Postgres
cannot store. ClickHouse-only sends what it always sent, with no Postgres statement."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server import boot
from server.core import boot_copies, mode_steps, pg, pg_model_calls
from server.core.errors import ValidationError
from server.erasure.domain.scopes import Unfinished
from server.identity.api.models_model_calls import OrgModelCallsInput, OrgSetModelCallsInput
from server.identity.app import model_calls
from server.identity.store import model_calls as repo
from server.llm import customer
from server.memory.app import extraction_queue as q
from tests.unit.org_copy_fake import Walk, run_pages
from tests.unit.switch_state import switch_unread

ROOT = Path(__file__).resolve().parents[2]
_RETIRED_SQL = "FROM loom.orgs WHERE org = ANY($1::text[]) AND state = ANY($2::text[])"


class _Refusing:
    """A ClickHouse client no statement may reach."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"a ClickHouse call under Postgres: {name}")


class _Postgres:
    """loom.org_model_calls and the org states, with every statement logged in order."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.org_states: dict[str, str] = {}
        self.log: list[Any] = []

    async def execute(self, sql: str, *args: Any) -> str:
        assert sql == pg_model_calls._UPSERT
        org, enabled, reason, by, at, locked, locked_by = args
        self.log.append(("upsert", org))
        self.rows[org] = {
            "enabled": enabled,
            "reason": reason,
            "updated_by": by,
            "updated_at": at,
            "locked": locked,
            "locked_by": locked_by,
        }
        return "INSERT 0 1"

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if sql == pg_model_calls._ROW:
            self.log.append(("row", args[0]))
            found = self.rows.get(args[0])
            return [] if found is None else [found]
        if sql == pg_model_calls._OFF:
            self.log.append("off")
            return [{"org": o} for o, r in sorted(self.rows.items()) if not r["enabled"]]
        if sql == pg_model_calls._LONG_OFF:
            self.log.append(("long_off", args[0]))
            # Every org off is off long enough here.
            return [{"org": o} for o, r in sorted(self.rows.items()) if not r["enabled"]]
        assert _RETIRED_SQL in sql, sql
        assert not pg.unstorable(args[0])  # Postgres refuses the statement
        self.log.append(("retired", args[0]))
        return [{"org": o} for o in args[0] if self.org_states.get(o) in args[1]]

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[_Conn]:
        conn = _Conn(self)
        yield conn
        self.log.append(conn.sent)


class _Conn:
    def __init__(self, db: _Postgres) -> None:
        self.db = db
        self.sent: list[tuple[str, str]] = []

    async def execute(self, sql: str, *args: Any) -> str:
        assert sql == pg_model_calls._COPY
        added = 0
        for org, enabled, reason, by, at, locked, locked_by in zip(*args, strict=True):
            self.sent.append(("copy", org))
            if org not in self.db.rows:
                self.db.rows[org] = {
                    "enabled": enabled,
                    "reason": reason,
                    "updated_by": by,
                    "updated_at": at,
                    "locked": locked,
                    "locked_by": locked_by,
                }
                added += 1
        return f"INSERT 0 {added}"


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Postgres]:
    from server.auth import grant_claims

    @asynccontextmanager
    async def held(org: str) -> AsyncIterator[None]:
        yield

    db = _Postgres()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "execute", db.execute)
    monkeypatch.setattr(pg, "fetch", db.fetch)
    monkeypatch.setattr(grant_claims, "model_calls_change", held)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _Refusing())
    switch_unread()
    yield db
    switch_unread()


async def test_a_change_upserts_the_orgs_row_and_reads_it_back_from_postgres(
    db: _Postgres,
) -> None:
    out = await model_calls.handle_org_set_model_calls(
        OrgSetModelCallsInput(org="acme", enabled=False, reason="AI off")
    )
    assert db.log == [("row", "acme"), ("upsert", "acme")]
    stored = db.rows["acme"]
    assert stored["enabled"] is False and stored["locked"] is False
    assert (stored["reason"], stored["updated_by"], stored["locked_by"]) == ("AI off", "admin", "")
    assert stored["updated_at"].tzinfo is UTC
    read = await model_calls.handle_org_model_calls(OrgModelCallsInput(org="acme"))
    assert read == out
    assert (read.enabled, read.reason, read.updated_by, read.locked) == (
        False,
        "AI off",
        "admin",
        False,
    )

    # Still off: the time it was switched off stays.
    again = await model_calls.handle_org_set_model_calls(
        OrgSetModelCallsInput(org="acme", enabled=False, reason="still off", locked=True)
    )
    assert again.updated_at == out.updated_at and again.locked is True
    assert db.rows["acme"]["reason"] == "still off"

    never = await model_calls.handle_org_model_calls(OrgModelCallsInput(org="beta"))
    assert never.enabled is True and never.updated_at is None


async def test_text_postgres_cannot_store_is_refused_before_the_write(db: _Postgres) -> None:
    with pytest.raises(ValidationError) as e:
        await model_calls.handle_org_set_model_calls(
            OrgSetModelCallsInput(org="acme", enabled=False, reason="off\x00")
        )
    assert e.value.status_code == 422 and "reason holds a NUL" in str(e.value)
    assert db.log == [("row", "acme")] and db.rows == {}


async def test_every_process_reads_the_orgs_switched_off_from_postgres(db: _Postgres) -> None:
    await model_calls.handle_org_set_model_calls(OrgSetModelCallsInput(org="acme", enabled=False))
    await model_calls.handle_org_set_model_calls(OrgSetModelCallsInput(org="beta", enabled=True))
    db.log.clear()
    assert await customer.switched_off_orgs() == frozenset({"acme"})
    assert db.log == ["off"]


@pytest.fixture
def dropped(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The calls of the drop pass's Postgres job drop, each answering 1."""
    calls: list[dict[str, Any]] = []

    async def drop_jobs(ch: Any, **kw: Any) -> int:
        calls.append(kw)
        return 1

    monkeypatch.setattr(q, "_drop_jobs", drop_jobs)
    return calls


async def test_the_drop_pass_drops_the_jobs_of_the_orgs_postgres_has_off_past_the_wait(
    db: _Postgres, dropped: list[dict[str, Any]]
) -> None:
    db.rows["acme"] = {"enabled": False}
    db.rows["zeta"] = {"enabled": False}
    # gamma is off in this process's copy but not in Postgres: its jobs stay.
    assert (
        await q.drop_waiting(frozenset({"acme", "gamma"}), older_than_days=7, ch=_Refusing()) == 1
    )
    assert db.log == [("long_off", 7)]
    assert [(c["orgs"], c["days"]) for c in dropped] == [(["acme"], 7)]


async def test_the_drop_pass_with_no_org_off_long_enough_drops_nothing(
    db: _Postgres, dropped: list[dict[str, Any]]
) -> None:
    db.rows["acme"] = {"enabled": True}
    assert await q.drop_waiting(frozenset({"gamma"}), older_than_days=7, ch=_Refusing()) == 0
    assert db.log == [("long_off", 7)]
    db.log.clear()
    assert await q.drop_waiting(frozenset(), older_than_days=7, ch=_Refusing()) == 0
    assert db.log == [] and dropped == []


# -- the upgrade's copy -----------------------------------------------------------------------


_KEY = ("org",)
# The step's ClickHouse client, which it hands to walk.
_CH = object()


def _ch_row(org: str, enabled: int = 0, reason: str = "") -> dict[str, Any]:
    return {
        "org": org,
        "enabled": enabled,
        "reason": reason,
        "updated_by": "ops",
        "updated_at": datetime(2026, 1, 2, 3, 4, 5),
        "locked": 0,
        "locked_by": "",
    }


async def test_the_copy_leaves_out_the_orgs_deleting_or_deleted(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    walk = Walk(
        [
            _ch_row("acme", reason="AI off\x00"),
            _ch_row("beta", enabled=1),
            _ch_row("gone"),  # deleted
            _ch_row("leaving"),  # deleting
            _ch_row("zeta"),
        ],
        _KEY,
    )
    monkeypatch.setattr(boot_copies, "walk", walk)
    db.org_states = {"acme": "active", "gone": "deleted", "leaving": "deleting"}
    # A row an earlier pass copied, which the copy leaves as it is.
    db.rows["zeta"] = {**_ch_row("zeta"), "enabled": True}
    copied = await run_pages(boot.MODE_STEPS[boot.COPY_MODEL_CALLS](_CH, Unfinished()), db)
    assert copied == 2
    assert sorted(db.rows) == ["acme", "beta", "zeta"]
    acme = db.rows["acme"]
    assert acme["enabled"] is False and acme["reason"] == "AI off\ufffd"
    assert acme["updated_at"] == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert db.rows["beta"]["enabled"] is True and db.rows["zeta"]["enabled"] is True
    # The table, not partitioned, walked in org order.
    assert walk.calls == {(_CH, "loom.org_model_calls", _KEY, pg_model_calls.COLUMNS, ())}
    # A cursor past each full page, and the retired orgs asked of each page's orgs.
    assert walk.reads == [None, ["beta"], ["leaving"]]
    retired = [entry for entry in db.log if isinstance(entry, tuple) and entry[0] == "retired"]
    assert retired == [
        ("retired", ["acme", "beta"]),
        ("retired", ["gone", "leaving"]),
        ("retired", ["zeta"]),
    ]


async def test_the_copy_skips_an_org_postgres_cannot_store_and_pages_past_it(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A ClickHouse-authority switch whose org holds a NUL, last of the first full page.
    walk = Walk([_ch_row("acme"), _ch_row("b\x00d"), _ch_row("zeta")], _KEY)
    monkeypatch.setattr(boot_copies, "walk", walk)
    with caplog.at_level(logging.WARNING, logger=mode_steps.log.name):
        copied = await run_pages(boot.MODE_STEPS[boot.COPY_MODEL_CALLS](_CH, Unfinished()), db)
    assert copied == 2 and sorted(db.rows) == ["acme", "zeta"]
    assert walk.reads == [None, ["b\x00d"]]
    retired = [entry for entry in db.log if isinstance(entry, tuple) and entry[0] == "retired"]
    assert retired == [("retired", ["acme"]), ("retired", ["zeta"])]
    assert "skips org b\\x00d: Postgres cannot store its name" in caplog.text


async def test_a_copy_of_nothing_inserts_nothing(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(boot_copies, "walk", Walk([], _KEY))
    step = boot.MODE_STEPS[boot.COPY_MODEL_CALLS](_CH, Unfinished())
    assert await run_pages(step, db) == 0
    assert db.rows == {}


# -- ClickHouse-only --------------------------------------------------------------------------


def test_clickhouse_only_reads_and_writes_clickhouse_and_no_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.test_model_calls_switch import _DropCH

    async def refused(*args: Any) -> Any:
        raise AssertionError("a Postgres statement under ClickHouse-only")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    for name in ("fetch", "fetchval", "fetchrow", "execute", "transaction", "fetch_rows"):
        monkeypatch.setattr(pg, name, refused)
    ch = _DropCH([])
    asyncio.run(q.drop_waiting(frozenset({"acme"}), older_than_days=7, ch=ch))
    assert (
        "          AND org IN (\n"
        "              SELECT org FROM loom.org_model_calls FINAL\n"
        "              WHERE enabled = 0 AND updated_at < now64(3) - toIntervalDay({days:UInt32})\n"
        "          )\n"
    ) in ch.sql
    assert ch.params["orgs"] == ["acme"]

    class _Table:
        def __init__(self) -> None:
            self.sql: list[str] = []
            self.inserted: list[str] = []

        async def query_one(self, sql: str, **_: Any) -> None:
            self.sql.append(sql)

        async def query_all(self, sql: str, **_: Any) -> list[dict[str, Any]]:
            self.sql.append(sql)
            return [{"org": "acme"}]

        async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
            self.inserted.append(table)

    table = _Table()
    monkeypatch.setattr("server.core.ch.get_client", lambda: table)
    monkeypatch.setattr("server.core.repo_base._default_client", lambda: table)
    switch_unread()
    try:
        assert asyncio.run(customer.switched_off_orgs()) == frozenset({"acme"})
    finally:
        switch_unread()
    assert asyncio.run(repo.get("acme", ch=table)) is None
    asyncio.run(repo.insert_row({"org": "acme"}, ch=table))
    assert table.sql == [
        "SELECT org FROM loom.org_model_calls FINAL WHERE enabled = 0",
        "SELECT enabled, reason, updated_by, updated_at, locked, locked_by "
        "FROM loom.org_model_calls FINAL WHERE org = {org:String} LIMIT 1",
    ]
    assert table.inserted == ["loom.org_model_calls"]


# -- the table --------------------------------------------------------------------------------


def test_the_postgres_table_has_the_clickhouse_columns() -> None:
    schema = (ROOT / "schemas/schema.sql").read_text()
    clickhouse = schema.split("CREATE TABLE IF NOT EXISTS loom.org_model_calls\n(\n", 1)[1]
    names = [line.split("`")[1] for line in clickhouse.split("\n)", 1)[0].splitlines()]
    migration = (ROOT / "schemas/pg_migrations/119_org_model_calls.sql").read_text()
    body = migration.split("CREATE TABLE IF NOT EXISTS loom.org_model_calls (", 1)[1]
    columns = [line.split()[0] for line in body.split("\n)", 1)[0].strip().splitlines()]
    # An upsert replaces the org's row, so nothing reads a version.
    assert columns == [n for n in names if n != "version"]
    assert 'org text COLLATE "C" PRIMARY KEY' in migration
    assert "ON loom.org_model_calls (org) WHERE NOT enabled" in migration
    assert pg_model_calls._OFF.endswith("WHERE NOT enabled")  # the partial index's predicate
