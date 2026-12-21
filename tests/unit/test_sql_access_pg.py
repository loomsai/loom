"""The SQL surface's scope rows under the Postgres authority (`server.insights.store.pg_sql_access`):
a rescope reads and writes one user's rows in one transaction under a lock on the name, the
reads beside `loom sql-access` read Postgres, and the restricted namespaces are read from the
directory's and the code registry's heads. The upgrade's copy takes ClickHouse's rows once,
after the SQL surface reads Postgres. ClickHouse-only sends the statements it always sent."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server import boot
from server.core import boot_copies, pg, pg_code_repos
from server.core.errors import ValidationError
from server.erasure.domain.scopes import Unfinished
from server.insights.domain import sql_surface as surface
from server.insights.domain import sql_surface_pg as surface_pg
from server.insights.store import pg_sql_access
from server.insights.store import sql_access as store
from tests.unit.ch_fake import RecordingCH
from tests.unit.org_copy_fake import Walk, run_pages

ROOT = Path(__file__).resolve().parents[2]
AT = datetime(2026, 3, 4, 5, 6, 7, 123000, tzinfo=UTC)
_RETIRED_SQL = "FROM loom.orgs WHERE org = ANY($1::text[]) AND state = ANY($2::text[])"


class _Refusing:
    """A ClickHouse client no statement may reach."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"a ClickHouse call under Postgres: {name}")


NO_CH: Any = _Refusing()


class _Postgres:
    """loom.sql_access by (org, namespace, user_name) and the org states, with every
    statement logged in order."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.org_states: dict[str, str] = {}
        self.log: list[Any] = []

    def held(self, user: str) -> list[dict[str, Any]]:
        return [
            {"org": o, "namespace": n, "granted": r["granted"], "updated_at": r["updated_at"]}
            for (o, n, u), r in sorted(self.rows.items())
            if u == user
        ]

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if sql == pg_sql_access._HELD:
            self.log.append(("held", *args))
            return self.held(args[0])
        if sql in (pg_sql_access._GRANTS, pg_sql_access._COVERING, pg_sql_access._RESTRICTED):
            self.log.append((sql, *args))
            return []
        assert _RETIRED_SQL in sql, sql
        self.log.append(("retired", args[0]))
        return [{"org": o} for o in args[0] if self.org_states.get(o) in args[1]]

    def store(self, args: tuple[Any, ...], *, replace: bool) -> int:
        added = 0
        for org, ns, user, granted, at in zip(*args, strict=True):
            assert at.tzinfo is not None
            if replace or (org, ns, user) not in self.rows:
                self.rows[(org, ns, user)] = {"granted": granted, "updated_at": at}
                added += 1
        return added

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[_Conn]:
        conn = _Conn(self)
        try:
            yield conn
        finally:  # what the block sent, committed or not
            self.log.append(conn.sent)


class _Conn:
    def __init__(self, db: _Postgres) -> None:
        self.db = db
        self.sent: list[Any] = []

    async def execute(self, sql: str, *args: Any) -> str:
        if sql == pg_sql_access._USER_LOCK:
            self.sent.append(("lock", *args))
            return "SELECT 1"
        if sql == pg_sql_access._UPSERT:
            self.sent.append(("upsert", list(args[0])))
            return f"INSERT 0 {self.db.store(args, replace=True)}"
        assert sql == pg_sql_access._COPY, sql
        self.sent.append(("copy", list(zip(args[2], args[0], strict=True))))
        return f"INSERT 0 {self.db.store(args, replace=False)}"

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        assert sql == pg_sql_access._HELD, sql
        self.sent.append(("held", *args))
        return self.db.held(args[0])


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Postgres]:
    db = _Postgres()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", db.fetch)
    monkeypatch.setattr(pg, "transaction", db.transaction)
    monkeypatch.setattr("server.core.repo_base._default_client", lambda: NO_CH)
    yield db


def _granting(user: str, scope: surface.Scope) -> store.RowsFor:
    def rows(held: set[tuple[str, str]], last: datetime | None) -> list[dict[str, object]]:
        return surface.access_rows(user, scope, held, surface.next_version(AT, last))

    return rows


# -- the writes and the reads --------------------------------------------------------------


async def test_a_rescope_reads_and_writes_under_the_users_lock_in_one_transaction(
    db: _Postgres,
) -> None:
    db.rows[("acme", "old", "ann")] = {"granted": True, "updated_at": AT}
    held = await store.rescope("ann", _granting("ann", surface.Scope("acme", ("new",))), ch=NO_CH)
    assert held == {("acme", "old")}
    [sent] = db.log
    assert sent[:2] == [("lock", "ann"), ("held", "ann")]
    assert sent[2][0] == "upsert" and sorted(sent[2][1]) == ["acme", "acme"]
    assert db.rows[("acme", "old", "ann")]["granted"] is False
    new = db.rows[("acme", "new", "ann")]
    # Past the newest row the user held, so the revocation of `old` outranks its grant.
    assert new["granted"] is True and new["updated_at"] > AT


async def test_a_revocation_of_a_user_with_no_row_writes_nothing(db: _Postgres) -> None:
    def rows(held: set[tuple[str, str]], last: datetime | None) -> list[dict[str, object]]:
        return surface.revoke_rows("bob", held, surface.next_version(AT, last))

    assert await store.rescope("bob", rows, ch=NO_CH) == set()
    assert db.log == [[("lock", "bob"), ("held", "bob")]] and db.rows == {}


async def test_text_postgres_cannot_store_is_refused_before_the_write(db: _Postgres) -> None:
    with pytest.raises(ValidationError):
        await store.rescope("ann", _granting("ann", surface.Scope("ac\x00me", ("n",))), ch=NO_CH)
    assert db.log == [[("lock", "ann"), ("held", "ann")]] and db.rows == {}


async def test_the_listing_reads_postgres(db: _Postgres) -> None:
    assert await store.grants(ch=NO_CH) == []
    assert await store.covering("acme", "n1", ch=NO_CH) == []
    assert db.log == [
        (pg_sql_access._GRANTS,),
        (pg_sql_access._COVERING, "acme", "n1", surface.LISTED_USERS + 1),
    ]


async def test_the_restricted_namespaces_are_the_directorys_and_the_code_registrys_heads(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def head(sql: str, *args: Any) -> list[dict[str, Any]]:
        assert sql == pg_sql_access._RESTRICTED and args == ("acme",)
        return [{"org": "acme", "namespace": "secret"}]

    async def repos(org: str) -> set[tuple[str, str]]:
        assert org == "acme"
        return {("acme", "repo")}

    monkeypatch.setattr(pg, "fetch", head)
    monkeypatch.setattr(pg_code_repos, "restricted", repos)
    found = await store.restricted("acme", ch=NO_CH)
    assert found == {("acme", "secret"), ("acme", "repo")}


# -- the upgrade's copy --------------------------------------------------------------------


def _surface(scope: str) -> list[dict[str, Any]]:
    return [
        {"name": surface_pg.SCOPE, "engine_full": "", "as_select": scope},
        {"name": surface_pg.RESTRICTED, "engine_full": "", "as_select": "SELECT org, namespace"},
    ]


_KEY = ("user_name", "org", "namespace")


class _Clickhouse(RecordingCH):
    __hash__ = object.__hash__  # the walk keeps each client it was called with in a set


def _clickhouse(
    rows: list[tuple[str, str, str, bool]], scope: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[RecordingCH, Walk]:
    """The source views' bodies and whether the ClickHouse table holds a grant, and the
    copy's walk over that table."""
    table = [
        {"user_name": u, "org": o, "namespace": n, "granted": g, "updated_at": AT}
        for u, o, n, g in rows
    ]
    walk = Walk(table, _KEY)
    monkeypatch.setattr(boot_copies, "walk", walk)
    ch = _Clickhouse()
    ch.on("FROM system.tables", _surface(scope))
    ch.on("WHERE granted LIMIT 1", [{"one": 1}] if any(r["granted"] for r in table) else [])
    return ch, walk


async def test_the_copy_pages_in_key_order_and_leaves_out_retired_orgs_and_unstorable_rows(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        ("ann", "acme", "n1", True),
        ("ann", "gone", "n1", True),  # a deleted org
        ("bob", "*", "*", True),  # the whole deployment
        ("bob", "acme", "n\x00", True),  # a name Postgres cannot store
        ("cat", "acme", "n2", False),
    ]
    ch, walk = _clickhouse(rows, surface_pg.scope_sql("loom"), monkeypatch)
    db.org_states = {"gone": "deleted"}
    db.rows[("acme", "n2", "cat")] = {"granted": True, "updated_at": AT}  # copied before
    copied = await run_pages(boot.MODE_STEPS[boot.COPY_SQL_ACCESS](ch, Unfinished()), db)
    assert copied == 2
    assert sorted(db.rows) == [("*", "*", "bob"), ("acme", "n1", "ann"), ("acme", "n2", "cat")]
    assert db.rows[("acme", "n2", "cat")]["granted"] is True  # left as it was
    retired = [entry for entry in db.log if isinstance(entry, tuple) and entry[0] == "retired"]
    assert retired == [
        ("retired", ["acme", "gone"]),
        ("retired", ["*", "acme"]),
        ("retired", ["acme"]),
    ]
    columns = (*_KEY, "granted", "updated_at")
    assert walk.calls == {(ch, "loom.sql_access", _KEY, columns, ())}
    assert walk.reads == [None, ["ann", "gone", "n1"], ["bob", "acme", "n\x00"]]


@pytest.mark.parametrize(
    "scope, grants, refused",
    [
        # The views still read the ClickHouse table, which holds a grant.
        ("SELECT user_name, org, namespace FROM loom.sql_access FINAL WHERE granted", True, True),
        # ...and holds none: the first boot points the views before serving.
        ("SELECT user_name, org, namespace FROM loom.sql_access FINAL WHERE granted", False, False),
        (surface_pg.CLOSED_SCOPE, True, False),
    ],
)
async def test_the_copy_refuses_while_the_views_read_a_clickhouse_grant(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch, scope: str, grants: bool, refused: bool
) -> None:
    ch, _ = _clickhouse([("ann", "acme", "n1", grants)], scope, monkeypatch)
    step = boot.MODE_STEPS[boot.COPY_SQL_ACCESS](ch, Unfinished())
    if refused:
        with pytest.raises(RuntimeError, match="run `loom migrate`"):
            await step.page(None)
        assert db.rows == {}
    else:
        assert await run_pages(step, db) == 1


async def test_the_copy_checks_the_views_once_not_on_every_page(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [("ann", "a", "n", True), ("bob", "a", "n", True), ("cat", "a", "n", True)]
    ch, walk = _clickhouse(rows, surface_pg.scope_sql("loom"), monkeypatch)
    assert await run_pages(boot.MODE_STEPS[boot.COPY_SQL_ACCESS](ch, Unfinished()), db) == 3
    assert len(walk.reads) == 2 and len(ch.statements("FROM system.tables")) == 1


# -- ClickHouse-only -----------------------------------------------------------------------


@pytest.fixture
def clickhouse_only(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(*args: Any) -> Any:
        raise AssertionError("a Postgres statement under ClickHouse-only")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    for name in ("fetch", "fetchval", "fetchrow", "execute", "transaction", "fetch_rows"):
        monkeypatch.setattr(pg, name, refused)


@pytest.mark.usefixtures("clickhouse_only")
async def test_clickhouse_only_reads_and_writes_the_clickhouse_table() -> None:
    held = [{"org": "acme", "namespace": "old", "granted": True, "updated_at": AT}]
    ch = RecordingCH().on("FROM loom.sql_access FINAL WHERE user_name", held)
    ch.on("FROM loom.sql_access FINAL", [])
    ch.on("UNION ALL", [{"org": "acme", "namespace": "secret"}])
    pairs = await store.rescope("ann", _granting("ann", surface.Scope("acme", ("new",))), ch=ch)  # type: ignore[arg-type]
    assert pairs == {("acme", "old")}
    assert sorted(r["namespace"] for r in ch.inserted("sql_access")) == ["new", "old"]
    assert await store.grants(ch=ch) == []  # type: ignore[arg-type]
    assert await store.covering("acme", "n", ch=ch) == []  # type: ignore[arg-type]
    assert await store.restricted("acme", ch=ch) == {("acme", "secret")}  # type: ignore[arg-type]
    restricted = ch.statements("UNION ALL")[0].sql
    assert "FROM loom.namespaces FINAL" in restricted and "FROM loom.code_repos FINAL" in restricted


# -- the table -----------------------------------------------------------------------------


def test_the_postgres_table_has_the_clickhouse_columns() -> None:
    schema = (ROOT / "schemas/schema.sql").read_text()
    clickhouse = schema.split("CREATE TABLE IF NOT EXISTS loom.sql_access\n(\n", 1)[1]
    lines = clickhouse.split("PROJECTION", 1)[0].splitlines()
    names = [line.split("`")[1] for line in lines if "`" in line]
    migration = (ROOT / "schemas/pg_migrations/125_sql_access.sql").read_text()
    body = migration.split("CREATE TABLE IF NOT EXISTS loom.sql_access (", 1)[1]
    columns = [line.split()[0] for line in body.split("\n);", 1)[0].strip().splitlines()]
    assert sorted(c for c in columns if c != "PRIMARY") == sorted(names)
    assert "PRIMARY KEY (org, namespace, user_name)" in migration
