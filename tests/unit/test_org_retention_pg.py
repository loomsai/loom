"""An org's default retention under the Postgres authority (`server.core.pg_org_retention`):
`org.set_retention` upserts the org's row with a version Postgres sets, the stamper, the
handlers, the backfill and the TTL plan read Postgres, and the three cell-wide retention
passes bind the head's rows in place of `loom.org_retention FINAL`, each statement then
naming one mirror, `namespaces`, which its patch block covers. The upgrade's copy takes
ClickHouse's rows once, leaving out the orgs deleting or deleted. ClickHouse-only sends the
statements it always sent, with no Postgres statement.

The passes run on clickhouse-local over the production table definitions, behind the
mirror guard the ClickHouse client runs in Postgres mode."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_bind_value

from server import boot
from server.core import (
    boot_copies,
    ch_params,
    governance_journal,
    pg,
    pg_mirrors,
    pg_org_retention,
    pg_registry,
)
from server.erasure.domain.scopes import Unfinished
from server.erasure.store import retention_backfill, retention_recalc, retention_restamp
from server.identity.api.models_org_retention import OrgRetentionInput, OrgSetRetentionInput
from server.identity.app import org_retention, retention_stamp
from server.identity.store import retention as repo
from server.storage import retention_admission, retention_overrides, retention_state
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, run
from tests.unit.org_copy_fake import Walk, run_pages

ROOT = Path(__file__).resolve().parents[2]
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# A change time with milliseconds, which every read keeps.
CHANGED = datetime(2026, 3, 4, 5, 6, 7, 123000, tzinfo=UTC)
# The namespace rows' times, whole seconds as the registry's patch binds them.
NS_CHANGED = datetime(2026, 3, 4, 5, 0, 0, tzinfo=UTC)
TABLE = "loom.conversations"
_RETIRED_SQL = "FROM loom.orgs WHERE org = ANY($1::text[]) AND state = ANY($2::text[])"
# The governance journal's read of the stored rows a write compares.
_STORED = "SELECT * FROM loom.org_retention WHERE (org::text) IN "
# The read the unit conftest replaces (`_no_governance_reads`), put back where a test needs it.
HELD = governance_journal._held


class _Refusing:
    """A ClickHouse client no statement may reach."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"a ClickHouse call under Postgres: {name}")


NO_CH: Any = _Refusing()


def _org(days: int, changed: datetime, lowered: datetime, lengthened: datetime) -> dict[str, Any]:
    return {
        "retention_days": days,
        "retention_changed_at": changed,
        "retention_lowered_at": lowered,
        "retention_lengthened_at": lengthened,
        "updated_by": "admin",
        "updated_at": changed,
        "version": 5,
    }


def _matches(row: dict[str, Any], where: str) -> bool:
    """`where`, one `<column> > 'epoch'` or `<column> > 0` term, on `row`."""
    found = re.fullmatch(r"\(?(\w+) > ('epoch'|0)\)?", where.strip())
    assert found is not None, where
    column, bound = found.groups()
    return bool(row[column] > (EPOCH if bound == "'epoch'" else 0))


class _Postgres:
    """loom.org_retention, the registry's head, the orgs owing a mirror delivery and the
    org states, with every statement logged in order. Any other statement fails."""

    def __init__(self) -> None:
        self.orgs: dict[str, dict[str, Any]] = {}
        self.namespaces: list[dict[str, Any]] = []
        self.owing: list[str] = []
        self.org_states: dict[str, str] = {}
        self.log: list[Any] = []
        self.clock = 10**18

    async def execute(self, sql: str, *args: Any) -> str:
        assert sql == pg_org_retention._UPSERT, sql
        org, days, changed, lowered, lengthened, by, at = args
        self.log.append(("upsert", org))
        self.clock += 1
        old = self.orgs.get(org, {"version": 0})["version"]
        self.orgs[org] = {
            **_org(days, changed, lowered, lengthened),
            "updated_by": by,
            "updated_at": at,
            "version": max(old + 1, self.clock),
        }
        return "INSERT 0 1"

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if sql == pg_org_retention._ROW:
            self.log.append(("row", args[0]))
            found = self.orgs.get(args[0])
            return [] if found is None else [{k: v for k, v in found.items() if k != "version"}]
        if sql == pg_org_retention._DAYS:
            self.log.append(("days", args[0]))
            return [{"org": o, **self.orgs[o]} for o in args[0] if o in self.orgs]
        if sql == pg_org_retention._DEFAULTS:
            self.log.append("defaults")
            return [{"org": o, **r} for o, r in sorted(self.orgs.items()) if r["retention_days"]]
        if sql.startswith(pg_org_retention._PAGE):
            self.log.append(("page", sql.removeprefix(pg_org_retention._PAGE), args))
            return [{"org": o, **r} for o, r in sorted(self.orgs.items()) if o >= args[0]]
        if sql.startswith(_STORED):
            self.log.append(("stored", args[0]))
            return [{"org": o, **self.orgs[o]} for o in args[0] if o in self.orgs]
        if " FROM loom.org_retention WHERE " in sql:  # `source`
            where = sql.split(" WHERE ", 1)[1].removesuffix(" ORDER BY org")
            self.log.append(("source", where))
            return [{"org": o, **r} for o, r in sorted(self.orgs.items()) if _matches(r, where)]
        if sql == pg_mirrors._OWING:
            self.log.append("owing")
            return [{"org": o} for o in self.owing]
        if " FROM loom.namespaces WHERE org = ANY($1::text[]) AND " in sql:  # a patch read
            where = sql.split(" AND ", 1)[1]
            self.log.append(("patch", args[0], where))
            return [r for r in self.namespaces if r["org"] in args[0] and _matches(r, where)]
        if " FROM loom.namespaces WHERE (org, namespace) IN " in sql:  # the stamper
            self.log.append(("namespace_days", args[0], args[1]))
            keys = set(zip(args[0], args[1], strict=True))
            return [r for r in self.namespaces if (r["org"], r["namespace"]) in keys]
        assert _RETIRED_SQL in sql, sql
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
        assert sql == pg_org_retention._COPY, sql
        added = 0
        for org, days, changed, lowered, lengthened, by, at, version in zip(*args, strict=True):
            self.sent.append(("copy", org))
            if org not in self.db.orgs:
                self.db.orgs[org] = {
                    **_org(days, changed, lowered, lengthened),
                    "updated_by": by,
                    "updated_at": at,
                    "version": version,
                }
                added += 1
        return f"INSERT 0 {added}"


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Postgres]:
    from server.auth import grant_claims

    @asynccontextmanager
    async def held(*args: Any) -> AsyncIterator[None]:
        yield

    db = _Postgres()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "execute", db.execute)
    monkeypatch.setattr(pg, "fetch", db.fetch)
    monkeypatch.setattr(grant_claims, "org_retention_change", held)
    monkeypatch.setattr(grant_claims, "retention_clauses_change", held)
    monkeypatch.setattr(pg_mirrors, "_mirrors", {pg_registry.TABLE: pg_registry.MIRROR})
    monkeypatch.setattr("server.core.ch.get_client", lambda: NO_CH)
    monkeypatch.setattr("server.core.repo_base._default_client", lambda: NO_CH)
    yield db


# -- the writes and the keyed reads ----------------------------------------------------------


async def test_a_change_upserts_the_orgs_row_and_reads_it_back_from_postgres(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    admitted: list[str] = []

    async def no_older_build(ch: Any) -> bool:
        return False

    async def admit(ch: Any, org: str, namespace: str | None) -> None:
        admitted.append(org)

    async def applies_by(ch: Any, org: str, *, lowers: bool, lengthens: bool) -> None:
        return None

    monkeypatch.setattr(retention_state, "older_build_live", no_older_build)
    monkeypatch.setattr(retention_admission, "admit", admit)
    monkeypatch.setattr(retention_admission, "applies_by", applies_by)
    monkeypatch.setattr(org_retention, "one_org", lambda org: None)
    monkeypatch.setattr(org_retention, "caller", lambda: ("admin", None))
    monkeypatch.setattr(org_retention, "get_client", lambda: NO_CH)

    async def set_days(days: int) -> dict[str, Any]:
        db.log.clear()
        await org_retention.handle_org_set_retention(
            OrgSetRetentionInput(org="acme", retention_days=days)
        )
        # The claim's read, then the upsert: no mirror delivery, no ClickHouse statement.
        assert db.log == [("row", "acme"), ("upsert", "acme")]
        return dict(db.orgs["acme"])

    first = await set_days(90)
    assert first["retention_days"] == 90 and first["version"] > 10**18
    assert first["retention_changed_at"] > EPOCH and first["retention_changed_at"].tzinfo is UTC
    assert first["retention_changed_at"].microsecond % 1000 == 0  # the column's precision
    read = await org_retention.handle_org_retention(OrgRetentionInput(org="acme"))
    assert read.retention_days == 90 and read.updated_by == "admin"
    assert read.retention_changed_at == first["retention_changed_at"]

    # A lowering keeps the last lengthening's time, a lengthening the last lowering's, and
    # each versions above the row it replaces.
    lowered = await set_days(30)
    assert lowered["retention_lowered_at"] == lowered["retention_changed_at"] > EPOCH
    assert lowered["retention_lengthened_at"] == first["retention_lengthened_at"]
    assert lowered["version"] > first["version"]
    admitted.clear()
    lengthened = await set_days(60)
    assert lengthened["retention_lengthened_at"] == lengthened["retention_changed_at"]
    assert lengthened["retention_lowered_at"] == lowered["retention_lowered_at"]
    assert admitted == ["acme"]  # checked against the hold lists


@pytest.fixture
def journal(db: _Postgres, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The governance journal's records, logged in `db.log` with the statements; the stored
    rows are read from `db` as in a deployment."""
    changes: list[Any] = []

    async def record(found: list[Any], *, pg_conn: Any = None) -> list[str]:
        changes.extend(found)
        db.log.append(("record", [c.effect for c in found]))
        return [c.record_id for c in found]

    monkeypatch.setattr(governance_journal, "record", record)
    monkeypatch.setattr(governance_journal, "_held", HELD)
    monkeypatch.setattr(governance_journal, "_actor", lambda: "user:ops")
    return changes


async def test_text_postgres_cannot_store_is_refused_before_any_statement(
    db: _Postgres, journal: list[Any]
) -> None:
    from server.core.errors import ValidationError

    db.orgs["acme"] = _org(90, CHANGED, EPOCH, EPOCH)
    row = {**_org(30, CHANGED, CHANGED, EPOCH), "org": "acme", "updated_by": "a\x00b"}
    with pytest.raises(ValidationError):
        await repo.insert_org_row(row)
    # No stored read and no restrictive record of a lowering that did not happen.
    assert db.log == [] and journal == []
    assert db.orgs["acme"]["retention_days"] == 90


async def test_a_lowered_default_is_journalled_against_the_postgres_row(
    db: _Postgres, journal: list[Any]
) -> None:
    db.orgs["acme"] = _org(90, CHANGED, EPOCH, EPOCH)
    await repo.insert_org_row({**_org(30, CHANGED, CHANGED, EPOCH), "org": "acme"})
    # The stored row is Postgres's, and the restriction is recorded before the write.
    assert db.log == [("stored", ["acme"]), ("record", ["restrictive"]), ("upsert", "acme")]
    (change,) = journal
    assert change.kind == "org_retention" and change.org == "acme"
    (entry,) = change.body["rows"]
    assert entry["key"] == {"org": "acme"} and set(entry["fields"]) == {"retention_days"}


async def test_the_stamper_reads_postgres_alone(db: _Postgres) -> None:
    db.namespaces = [{"org": "acme", "namespace": "ns", "retention_days": 5, "warm_days": 2}]
    db.orgs["acme"] = _org(90, CHANGED, EPOCH, CHANGED)
    try:
        read = await retention_stamp._read([("acme", "ns"), ("beta", "ns")], NO_CH)
    finally:
        retention_stamp.forget_org("acme")
        retention_stamp.forget_org("beta")
    assert {k: (s.retention_days, s.org_retention_days, s.warm_days) for k, s in read.items()} == {
        ("acme", "ns"): (5, 90, 2),
        ("beta", "ns"): (0, 0, 0),
    }
    assert db.log == [
        ("namespace_days", ["acme", "beta"], ["ns", "ns"]),
        ("days", ["acme", "beta"]),
    ]


async def test_only_row_and_select_read_the_org_days(db: _Postgres) -> None:
    # Not a head column: a sort or a count on it is refused before any statement.
    with pytest.raises(ValueError, match="no column"):
        await pg_registry.select(("org",), "true", order=(pg_registry.ORG_DAYS,))
    with pytest.raises(ValueError, match="no column"):
        await pg_registry.count_first(pg_registry.ORG_DAYS, "true", limit=1)
    assert db.log == []


@pytest.mark.stamp_clauses
async def test_the_backfill_pages_and_the_ttl_plan_read_postgres(db: _Postgres) -> None:
    db.orgs = {"acme": _org(90, CHANGED, EPOCH, CHANGED), "beta": _org(0, CHANGED, CHANGED, EPOCH)}
    items = await retention_backfill._org_items(("acme", ""), None, NO_CH)
    assert [(i.org, i.namespace, i.days) for i in items] == [("acme", "", 90), ("beta", "", 0)]
    assert items[0].changed_at == CHANGED.replace(tzinfo=None)
    await retention_backfill._org_items(("acme", "x"), ("beta", "ns"), NO_CH)
    assert [entry[1:] for entry in db.log if entry[0] == "page"] == [
        (" ORDER BY org LIMIT $2", ("acme", retention_backfill._READ_ROWS)),
        (
            " AND (org, ''::text) < ($2, $3) ORDER BY org LIMIT $4",
            ("acme", "beta", "ns", retention_backfill._READ_ROWS),
        ),
    ]
    assert await retention_overrides.fetch_org_defaults(NO_CH) == {"acme": 90}


# -- the three cell-wide passes ---------------------------------------------------------------


class _GuardedCH(KeptCH):
    """clickhouse-local behind the mirror guard, as the client runs a statement in Postgres
    mode, keeping each statement and its parameters."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> list[Any]:
        if pg.enabled():
            settings = await pg_mirrors.guard(sql, None, settings)
        self.sent.append((sql, dict(params or {})))
        return await super().query_all(sql, params, settings=settings)


def _ch_time(at: datetime) -> str:
    return at.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _tables(path: Path) -> _GuardedCH:
    """The mirror, the frozen org_retention and the restamp ledger. ClickHouse's `a` says
    30 days, changed and lengthened before the head's change; its `b` namespace row is
    behind the head's."""
    old = _ch_time(datetime(2026, 3, 1))
    ns = _ch_time(NS_CHANGED)
    return _GuardedCH(
        path,
        ddl("namespaces"),
        ddl("org_retention"),
        ddl("retention_restamps"),
        "INSERT INTO loom.namespaces (org, namespace, retention_days, retention_changed_at,"
        f" retention_lengthened_at) VALUES ('a', 'n1', 0, '{ns}', '{ns}'), ('b', 'n2', 10, 0, 0)",
        "INSERT INTO loom.org_retention (org, retention_days, retention_changed_at,"
        " retention_lowered_at, retention_lengthened_at, updated_by, updated_at, version)"
        f" VALUES ('a', 30, '{old}', '{old}', '{old}', 'ops', '{old}', 1)",
    )


def _head(db: _Postgres) -> None:
    """The heads: `a` lengthened to 90, `c` lowered to 7 and `b` owing its namespace row."""
    db.orgs = {"a": _org(90, CHANGED, EPOCH, CHANGED), "c": _org(7, CHANGED, CHANGED, EPOCH)}
    db.namespaces = [
        {
            "org": "b",
            "namespace": "n2",
            "retention_days": 40,
            "warm_days": 0,
            "retention_changed_at": NS_CHANGED,
            "retention_lowered_at": EPOCH,
            "retention_lengthened_at": NS_CHANGED,
        }
    ]
    db.owing = ["b"]


def _no_org_retention(ch: _GuardedCH) -> None:
    """No statement names the frozen table, and none waited undeclared."""
    for sql, _ in ch.sent:
        assert "loom.org_retention" not in sql, sql


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_passes_bind_the_heads_defaults_and_patch_the_owing_orgs(
    db: _Postgres, tmp_path: Path
) -> None:
    ch = _tables(tmp_path)
    _head(db)
    undeclared = pg_mirrors.undeclared()

    held = (await retention_state.holds(ch, [TABLE]))[TABLE]
    assert [(p.org, p.namespace, p.own_days, p.org_days) for p in held.pairs] == [
        ("a", "n1", 0, 90),
        ("b", "n2", 40, 0),
    ]
    assert [(o.org, o.org_days) for o in held.orgs] == [("a", 90)]

    pending = await retention_restamp.pending(TABLE, ch=ch)  # type: ignore[arg-type]
    assert [(e.org, e.namespace, e.days, e.changed_at) for e in pending] == [
        ("a", "n1", 0, NS_CHANGED.replace(tzinfo=None)),
        ("b", "n2", 40, NS_CHANGED.replace(tzinfo=None)),
        ("a", "", 90, CHANGED.replace(tzinfo=None)),
        ("c", "", 7, CHANGED.replace(tzinfo=None)),
    ]
    assert pending[2].lengthened_at == CHANGED.replace(tzinfo=None)

    due = await retention_recalc.due([TABLE], ch=ch)  # type: ignore[arg-type]
    assert [(e.org, e.namespace, e.days, e.lowered_at) for e in due[TABLE]] == [
        ("c", "", 7, CHANGED.replace(tzinfo=None))
    ]

    _no_org_retention(ch)
    assert pg_mirrors.undeclared() == undeclared
    # Each statement that read the mirror patched `b` from the head.
    patched = [entry[1] for entry in db.log if entry[0] == "patch"]
    assert patched == [["b"], ["b"], ["b"]]
    assert [entry[1] for entry in db.log if entry[0] == "source"] == [
        "retention_days > 0",
        "retention_lengthened_at > 'epoch'",
        "retention_changed_at > 'epoch'",
        "retention_lowered_at > 'epoch'",
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_with_no_default_set_the_bound_source_is_one_empty_parameter(
    db: _Postgres, tmp_path: Path
) -> None:
    ch = _tables(tmp_path)
    held = (await retention_state.holds(ch, [TABLE]))[TABLE]
    assert [(p.org, p.namespace, p.org_days) for p in held.pairs] == [("a", "n1", 0)]
    assert held.orgs == ()
    assert await retention_restamp.pending(TABLE, ch=ch) != []  # type: ignore[arg-type]
    assert await retention_recalc.due([TABLE], ch=ch) == {}  # type: ignore[arg-type]
    for sql, params in ch.sent:
        bound = [v for k, v in params.items() if k.startswith("org_")]
        assert bound == [[]], sql
    _no_org_retention(ch)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_twenty_thousand_defaults_are_bound_a_form_field_at_a_time(db: _Postgres) -> None:
    db.orgs = {f"org-{i:05d}": _org(90, CHANGED, EPOCH, CHANGED) for i in range(20_000)}
    params: dict[str, Any] = {}
    columns = ("org", "retention_days", "retention_lengthened_at")
    where = "retention_lengthened_at > 'epoch'"
    source = await pg_org_retention.source(params, "org_lengthened", columns, where)
    assert len(params) > 1
    assert all(len(format_bind_value(v).encode()) <= ch_params.FIELD_BYTES for v in params.values())
    (row,) = run(
        [], f"SELECT count() AS n, max(retention_lengthened_at) AS at FROM {source}", params
    )
    assert int(row["n"]) == 20_000 and row["at"] == _ch_time(CHANGED)


# -- the upgrade's copy -----------------------------------------------------------------------


_KEY = ("org",)
# The step's ClickHouse client, which it hands to walk.
_CH = object()


async def test_the_copy_leaves_out_the_orgs_deleting_or_deleted(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    naive = CHANGED.replace(tzinfo=None)
    rows = {
        "acme": {**_org(90, naive, naive, naive), "updated_by": "ops\x00"},
        "beta": _org(30, naive, naive, naive),
        "gone": _org(1, naive, naive, naive),  # deleted, with no deletion record
        "leaving": _org(1, naive, naive, naive),  # deleting, its deletion open
        "zeta": _org(10, naive, naive, naive),
    }
    walk = Walk([{"org": org, **row} for org, row in rows.items()], _KEY)
    monkeypatch.setattr(boot_copies, "walk", walk)
    db.org_states = {"acme": "active", "gone": "deleted", "leaving": "deleting"}
    # A row an earlier pass copied, which the copy leaves as it is.
    db.orgs["zeta"] = {**_org(20, CHANGED, EPOCH, EPOCH), "version": 20}
    copied = await run_pages(boot.MODE_STEPS[boot.COPY_ORG_RETENTION](_CH, Unfinished()), db)
    assert copied == 2
    assert sorted(db.orgs) == ["acme", "beta", "zeta"]
    acme = db.orgs["acme"]
    assert (acme["retention_days"], acme["updated_by"], acme["version"]) == (90, "ops\ufffd", 5)
    assert acme["retention_changed_at"] == CHANGED and acme["updated_at"] == CHANGED
    assert db.orgs["zeta"]["retention_days"] == 20 and db.orgs["zeta"]["version"] == 20
    assert walk.calls == {(_CH, "loom.org_retention", _KEY, pg_org_retention.COLUMNS, ())}
    assert walk.reads == [None, ["beta"], ["leaving"]]
    retired = [entry for entry in db.log if isinstance(entry, tuple) and entry[0] == "retired"]
    assert retired == [
        ("retired", ["acme", "beta"]),
        ("retired", ["gone", "leaving"]),
        ("retired", ["zeta"]),
    ]


# -- ClickHouse-only --------------------------------------------------------------------------


@pytest.fixture
def clickhouse_only(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(*args: Any) -> Any:
        raise AssertionError("a Postgres statement under ClickHouse-only")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    for name in ("fetch", "fetchval", "fetchrow", "execute", "transaction", "fetch_rows"):
        monkeypatch.setattr(pg, name, refused)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.usefixtures("clickhouse_only")
async def test_clickhouse_only_passes_read_the_clickhouse_table(tmp_path: Path) -> None:
    ch = _tables(tmp_path)
    held = (await retention_state.holds(ch, [TABLE]))[TABLE]
    assert [(p.org, p.namespace, p.own_days, p.org_days) for p in held.pairs] == [
        ("a", "n1", 0, 30)
    ]
    assert [(o.org, o.org_days) for o in held.orgs] == [("a", 30)]
    pending = await retention_restamp.pending(TABLE, ch=ch)  # type: ignore[arg-type]
    assert [(e.org, e.namespace, e.days) for e in pending] == [("a", "", 30), ("a", "n1", 0)]
    due = await retention_recalc.due([TABLE], ch=ch)  # type: ignore[arg-type]
    assert [(e.org, e.namespace, e.days) for e in due[TABLE]] == [("a", "", 30)]
    # Each statement reads the table as it always did, and binds nothing for it.
    assert len(ch.sent) == 4
    for sql, params in ch.sent:
        assert "FROM loom.org_retention FINAL" in sql and "{" + "orgs}" not in sql
        assert not [k for k in params if k.startswith("org_")]


@pytest.mark.stamp_clauses
@pytest.mark.usefixtures("clickhouse_only")
async def test_clickhouse_only_keyed_reads_and_the_write_go_to_clickhouse() -> None:
    class _Table:
        def __init__(self) -> None:
            self.sql: list[str] = []
            self.inserted: list[str] = []

        async def query_one(self, sql: str, **_: Any) -> None:
            self.sql.append(sql)

        async def query_all(self, sql: str, **_: Any) -> list[dict[str, Any]]:
            self.sql.append(sql)
            return [{"org": "acme", "retention_days": 90}]

        async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
            self.inserted.append(table)

    table = _Table()
    assert await repo.org_days(["acme"], ch=table) == {"acme": 90}  # type: ignore[arg-type]
    assert await repo.org_row("acme", ch=table) is None  # type: ignore[arg-type]
    await repo.insert_org_row({"org": "acme"}, ch=table)  # type: ignore[arg-type]
    assert await retention_overrides.fetch_org_defaults(table) == {"acme": 90}
    assert all("FROM loom.org_retention FINAL" in sql for sql in table.sql)
    assert table.inserted == ["loom.org_retention"]


# -- the table --------------------------------------------------------------------------------


def test_the_postgres_table_has_the_clickhouse_columns() -> None:
    schema = (ROOT / "schemas/schema.sql").read_text()
    clickhouse = schema.split("CREATE TABLE IF NOT EXISTS loom.org_retention\n(\n", 1)[1]
    names = [line.split("`")[1] for line in clickhouse.split("\n)", 1)[0].splitlines()]
    migration = (ROOT / "schemas/pg_migrations/123_org_retention.sql").read_text()
    body = migration.split("CREATE TABLE IF NOT EXISTS loom.org_retention (", 1)[1]
    columns = [line.split()[0] for line in body.split("\n)", 1)[0].strip().splitlines()]
    assert sorted(columns) == sorted(names)
    assert 'org text COLLATE "C" PRIMARY KEY' in migration
    assert "CHECK (retention_days BETWEEN 0 AND 65535)" in migration  # the UInt16's range
