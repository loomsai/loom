"""A namespace's memory types under the Postgres authority (`server.core.pg_namespace_types`):
a write reads its type by primary key, `namespace.register` commits the types in the
transaction of the namespace's row, a restore and an import write them in Postgres, the
expiry path refuses a type it cannot read while the thresholds fall back to the
namespace's, and the upgrade's copy takes ClickHouse's rows once, leaving out the orgs
deleting or deleted. ClickHouse-only sends the statements it sent before and falls back on
every failed read."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server import boot
from server.core import boot_copies, grant_cache, pg, pg_mirrors, pg_namespace_types
from server.core.errors import ValidationError
from server.erasure.domain.scopes import Unfinished
from server.memory.app import conflicts, namespace_types, write
from server.memory.app.namespace_types import TypeConfig
from server.memory.domain.conflicts import WriteConfig
from tests.unit.org_copy_fake import Walk, run_pages

ROOT = Path(__file__).resolve().parents[2]
SNAPSHOTS = ROOT / "tests" / "snapshots" / "mode_shapes"
# The shape of the ClickHouse type read, as the ClickHouse snapshots hold it.
TYPE_READ_SHAPE = "sql:5dbcf515641e"
_RETIRED_SQL = "FROM loom.orgs WHERE org = ANY($1::text[]) AND state = ANY($2::text[])"
_AT = datetime(2026, 1, 2, 3, 4, 5)


class _Refusing:
    """A ClickHouse client no statement may reach."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"a ClickHouse call under Postgres: {name}")


def _type(org: str, ns: str, mt: str, **over: Any) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": ns,
        "memory_type": mt,
        "retention_days": 30,
        "dedup_threshold": 0.5,
        "hot_quota": 2,
        "conflict_policy": "newest_wins",
        "created_at": _AT,
        "updated_at": _AT,
        **over,
    }


class _Postgres:
    """loom.namespace_types and the org states, every statement logged in order. `busy`
    makes every read refuse as a pool with no connection free does."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.org_states: dict[str, str] = {}
        self.log: list[Any] = []
        self.busy = False

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if self.busy:
            raise pg.PgPoolBusyError("every pooled Postgres connection of this process is in use")
        if sql == pg_namespace_types._ROW:
            self.log.append(("row", *args))
            found = self.rows.get(args)
            keep = ("retention_days", "dedup_threshold", "hot_quota", "conflict_policy")
            return [] if found is None else [{k: found[k] for k in keep}]
        if sql == pg_namespace_types._LIST:
            self.log.append(("list", *args))
            return [
                {k: r[k] for k in pg_namespace_types.COLUMNS[2:7]}
                for key, r in sorted(self.rows.items())
                if key[:2] == args
            ]
        if sql == pg_namespace_types._IN_ORGS:
            self.log.append(("in_orgs", args[0]))
            return [r for key, r in sorted(self.rows.items()) if key[0] in args[0]]
        assert _RETIRED_SQL in sql, sql
        self.log.append(("retired", args[0]))
        return [{"org": o} for o in args[0] if self.org_states.get(o) in args[1]]

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[_Conn]:
        conn = _Conn(self)
        self.log.append("begin")
        try:
            yield conn
        except BaseException:
            self.log.append("rollback")
            raise
        for key, row in conn.staged.items():
            if conn.replace or key not in self.rows:
                self.rows[key] = row
        self.log.append("commit")


class _Conn:
    def __init__(self, db: _Postgres) -> None:
        self.db = db
        self.staged: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.replace = True

    async def execute(self, sql: str, *args: Any) -> str:
        if sql.startswith("INSERT INTO loom.namespaces "):
            self.db.log.append("namespaces")
            return "INSERT 0 1"
        assert sql in (pg_namespace_types._PUT, pg_namespace_types._ADD), sql
        self.replace = sql == pg_namespace_types._PUT
        self.db.log.append("put" if self.replace else "add")
        added = 0
        for values in zip(*args, strict=True):
            row = dict(zip(pg_namespace_types.COLUMNS, values, strict=True))
            key = (row["org"], row["namespace"], row["memory_type"])
            added += self.replace or (key not in self.db.rows and key not in self.staged)
            self.staged[key] = row
        return f"INSERT 0 {added}"


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Postgres]:
    db = _Postgres()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", db.fetch)
    monkeypatch.setattr(pg, "transaction", db.transaction)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _Refusing())
    yield db


# -- the reads --------------------------------------------------------------------------------


async def test_a_type_read_is_a_postgres_primary_key_read(db: _Postgres) -> None:
    db.rows[("acme", "team", "fact")] = _type("acme", "team", "fact")
    assert await namespace_types.get_type_config("acme", "team", "fact") == TypeConfig(
        retention_days=30, dedup_threshold=0.5, hot_quota=2, conflict_policy="newest_wins"
    )
    assert await namespace_types.get_type_config("acme", "team", "note") == namespace_types._EMPTY
    assert await namespace_types.list_type_configs("acme", "team") == [
        {
            "memory_type": "fact",
            "retention_days": 30,
            "dedup_threshold": 0.5,
            "hot_quota": 2,
            "conflict_policy": "newest_wins",
        }
    ]
    assert db.log == [
        ("row", "acme", "team", "fact"),
        ("row", "acme", "team", "note"),
        ("list", "acme", "team"),
    ]


async def test_the_prefetch_and_the_threshold_read_the_type_from_postgres(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.rows[("acme", "team", "fact")] = _type("acme", "team", "fact")
    _namespace_reads(monkeypatch)
    cfg = await conflicts.prefetch_write_config("acme", "team", "fact", "k")
    assert cfg.type_config.retention_days == 30 and cfg.threshold == 0.5
    assert await conflicts._resolve_threshold("acme", "team", "fact", ns_row=_NS_ROW) == 0.5
    assert db.log == [("row", "acme", "team", "fact")] * 2


# -- a failed read ----------------------------------------------------------------------------

_NS_ROW = {"conflict_threshold": 0.9, "duplicate_threshold": 0.97, "default_conflict_policy": ""}


def _namespace_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    async def ns_row(org: str, namespace: str, **_: Any) -> dict[str, Any]:
        return _NS_ROW

    async def allowlisted(org: str, namespace: str, key: str) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(conflicts._conflicts_repo, "namespace_write_row", ns_row)
    monkeypatch.setattr(conflicts, "_allowlisted_keys", allowlisted)


def _new_row(memory_type: str = "fact") -> Any:
    return SimpleNamespace(
        org="acme", namespace="team", memory_type=memory_type, clear_expiry=False, ttl_seconds=None
    )


def _done(cfg: WriteConfig) -> asyncio.Future[WriteConfig]:
    task: asyncio.Future[WriteConfig] = asyncio.get_running_loop().create_future()
    task.set_result(cfg)
    return task


async def test_a_failed_type_read_refuses_the_expiry(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The type's retention_days sets a new row's expiry: a busy pool answers 503 OVERLOADED
    before the row is built, both when the prefetch failed and the expiry reads the type
    again and when the prefetch read another type (a retype). The integration test sends a
    whole memory.set and finds no row committed."""
    db.rows[("acme", "team", "fact")] = _type("acme", "team", "fact")
    _namespace_reads(monkeypatch)
    db.busy = True
    cfg = await conflicts.prefetch_write_config("acme", "team", "fact", "k")
    # Unread, not the empty row; the thresholds take the namespace's own.
    assert cfg.type_config is None and cfg.threshold == 0.9 and cfg.policy == "auto_reinforce"
    for task in (cfg, WriteConfig(type_config=namespace_types._EMPTY, memory_type="note")):
        with pytest.raises(pg.PgPoolBusyError) as e:
            await write._set_expiry(_new_row(), None, _done(task), "fact")
        assert (e.value.status_code, e.value.code) == (503, "OVERLOADED")
    db.busy = False
    expires = await write._set_expiry(_new_row(), None, _done(cfg), "fact")
    assert expires is not None
    assert timedelta(days=29) < expires - datetime.now(UTC) <= timedelta(days=30)


async def test_a_failed_threshold_or_policy_read_falls_back_to_the_namespace(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.busy = True
    assert await conflicts._resolve_threshold("acme", "team", "fact", ns_row=_NS_ROW) == 0.9
    events: list[Any] = []

    async def record_usage_event(**kw: Any) -> None:
        events.append(kw["memory_id"])

    monkeypatch.setattr("server.memory.store.record_usage_event", record_usage_event)
    # The type's policy unread: the namespace's, `auto_reinforce`, bumps the peer.
    ident = SimpleNamespace(org="acme", namespace="team", memory_type="fact", agent="a")
    cfg = WriteConfig(policy="auto_reinforce")
    await conflicts.auto_reinforce_peer(ident, "peer", ch=None, cfg=cfg)
    assert events == ["peer"]


async def test_clickhouse_only_falls_back_on_every_failed_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Main's behaviour, kept: a failed ClickHouse read is the empty row everywhere, the
    expiry path included, and no Postgres statement is sent."""

    class _Failing:
        def __init__(self) -> None:
            self.sql: list[str] = []

        async def query_one(self, sql: str, **_: Any) -> Any:
            self.sql.append(sql)
            raise ConnectionError("ClickHouse is down")

        async def query_all(self, sql: str, **_: Any) -> Any:
            self.sql.append(sql)
            raise ConnectionError("ClickHouse is down")

    async def refused(*args: Any) -> Any:
        raise AssertionError("a Postgres statement under ClickHouse-only")

    ch = _Failing()
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(pg, "fetch", refused)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    assert await namespace_types.get_type_config("a", "n", "fact") == namespace_types._EMPTY
    assert await namespace_types.list_type_configs("a", "n") == []
    assert await write._set_expiry(_new_row(), None, _done(WriteConfig()), "fact") is None
    flat = [" ".join(sql.split()) for sql in ch.sql]
    assert flat == [_CH_TYPE, _CH_TYPES, _CH_TYPE]


# The ClickHouse statements, as main sends them.
_CH_TYPE = (
    "SELECT retention_days, dedup_threshold, hot_quota, conflict_policy "
    "FROM loom.namespace_types FINAL WHERE org = {org:String} AND namespace = {ns:String} "
    "AND memory_type = {mt:String} LIMIT 1"
)
_CH_TYPES = (
    "SELECT memory_type, retention_days, dedup_threshold, hot_quota, conflict_policy "
    "FROM loom.namespace_types FINAL WHERE org = {org:String} AND namespace = {ns:String} "
    "ORDER BY memory_type"
)


def test_the_clickhouse_shapes_keep_the_type_read_and_the_postgres_shapes_drop_it() -> None:
    def holding(authority: str) -> list[str]:
        return sorted(
            p.name
            for p in (SNAPSHOTS / authority).glob("*.txt")
            if "tables=[loom.namespace_types] written_rows=0 views=[] " in p.read_text()
        )

    clickhouse = holding("clickhouse")
    assert "memory.set.txt" in clickhouse and "memory.bulk_set.txt" in clickhouse
    for name in clickhouse:
        assert TYPE_READ_SHAPE in (SNAPSHOTS / "clickhouse" / name).read_text(), name
    assert holding("postgres") == []


# -- the writers ------------------------------------------------------------------------------


@pytest.fixture
def owing(db: _Postgres, monkeypatch: pytest.MonkeyPatch) -> _Postgres:
    """A registry write's transaction on `db`, its mirror delivery owed and never waited."""

    @contextlib.asynccontextmanager
    async def writing() -> AsyncIterator[grant_cache.Writing]:
        async with db.transaction() as conn:
            yield grant_cache.Writing(conn, [])

    async def owe(conn: Any, org: str, table: str, key: list[str]) -> int:
        return 1

    async def landed(org: str, seqs: list[int]) -> None:
        return None

    monkeypatch.setattr(grant_cache, "writing", writing)
    monkeypatch.setattr(pg_mirrors, "owe", owe)
    monkeypatch.setattr(pg_mirrors, "landed", landed)
    return db


async def test_register_commits_its_types_with_the_namespaces_row(owing: _Postgres) -> None:
    from server.identity.app import namespace

    row = {"org": "acme", "namespace": "team"}
    types = [
        _type("acme", "team", "fact", retention_days=7),
        _type("acme", "team", "note"),
        _type("acme", "team", "fact", retention_days=9),  # the last of one type wins
    ]
    await namespace._write_registered(_Refusing(), "acme", row, types, rule_changed=False)
    assert owing.log == ["begin", "namespaces", "put", "commit"]
    assert owing.rows[("acme", "team", "fact")]["retention_days"] == 9
    assert owing.rows[("acme", "team", "fact")]["created_at"] == _AT.replace(tzinfo=UTC)
    assert sorted(k[2] for k in owing.rows) == ["fact", "note"]

    # A type Postgres cannot store refuses the whole call before the namespace's row is
    # written or journalled.
    owing.log.clear()
    with pytest.raises(ValidationError) as e:
        bad = [_type("acme", "team", "bad\x00")]
        await namespace._write_registered(_Refusing(), "acme", row, bad, rule_changed=False)
    assert e.value.status_code == 422
    assert owing.log == []


async def test_a_restore_writes_the_payloads_types_in_postgres(db: _Postgres) -> None:
    from server.identity.app import namespace_snapshot

    payload = SimpleNamespace(
        types=[SimpleNamespace(**{**_type("s", "src", "fact"), "conflict_policy": None})]
    )
    restore = SimpleNamespace(org="acme", target_namespace="copy", payload=payload)
    await namespace_snapshot._restore_types(_Refusing(), restore, _AT)
    assert db.log == ["begin", "put", "commit"]
    stored = db.rows[("acme", "copy", "fact")]
    assert stored["conflict_policy"] == "" and stored["updated_at"] == _AT.replace(tzinfo=UTC)
    db.log.clear()
    await namespace_snapshot._restore_types(
        _Refusing(), SimpleNamespace(**{**vars(restore), "payload": SimpleNamespace(types=[])}), _AT
    )
    assert db.log == []


async def test_an_import_carries_the_types_into_postgres(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The types land in Postgres with the bundle's times, in one insert that leaves each
    type the target holds as it is, with no read first. The other carried tables stay in
    ClickHouse."""
    from server.cli import instance_import as imp
    from server.cli.instance_plan import NsDecision

    db.rows[("t", "team", "held")] = _type("t", "team", "held", retention_days=1)
    queried: list[str] = []
    inserted: list[str] = []
    counted: list[tuple[str, int]] = []

    async def query_all(sql: str, params: dict[str, Any]) -> list[Any]:
        queried.append(sql.split("FROM loom.", 1)[1].split()[0])
        return []

    async def insert(table: str, rows: list[Any], **_: Any) -> None:
        inserted.append(table)

    src = {"org": "s", "namespace": "n", "created_at": "2026-01-02T03:04:05"}
    records: dict[str, list[dict[str, Any]]] = {
        "namespace_types": [
            {**_type("s", "n", "held"), **src},
            {**_type("s", "n", "fact"), **src, "updated_at": "2026-01-02T03:04:05"},
        ],
        "namespace_policies": [{"org": "s", "namespace": "n", "policy_id": "p", "created_by": ""}],
        "namespace_guides": [],
        "entity_decisions": [],
    }
    run: Any = SimpleNamespace(
        ch=SimpleNamespace(query_all=query_all, insert=insert),
        bundle=SimpleNamespace(records=lambda t: iter(records[t])),
        types={"namespace_policies": {"org": "String", "namespace": "String"}},
        subject=lambda org, s: s,
        count=lambda d, table, n: counted.append((table, n)),
    )
    await imp._carry(run, NsDecision("s", "n", "t", "team", "create"))
    assert queried == ["namespace_policies", "namespace_guides", "entity_decisions"]
    assert inserted == ["loom.namespace_policies"]
    assert db.log == ["begin", "add", "commit"]
    assert counted == [("namespace_types", 1), ("namespace_policies", 1)]
    assert db.rows[("t", "team", "held")]["retention_days"] == 1
    fact = db.rows[("t", "team", "fact")]
    assert fact["created_at"] == fact["updated_at"] == _AT.replace(tzinfo=UTC)
    # A namespace whose source declares no types opens no transaction.
    db.log.clear()
    await imp._carry(run, NsDecision("s", "bare", "t", "bare", "create"))
    assert db.log == []


# -- the upgrade's copy -----------------------------------------------------------------------


_KEY = ("org", "namespace", "memory_type")
# The step's ClickHouse client, which it hands to walk.
_CH = object()


async def test_the_copy_leaves_out_the_orgs_deleting_or_deleted(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    walk = Walk(
        [
            _type("acme", "a", "fact", conflict_policy="x\x00"),
            _type("acme", "a", "note", dedup_threshold=None),
            _type("acme", "b", "fact"),
            _type("gone", "a", "fact"),  # deleted, with no deletion record
            _type("leaving", "a", "fact"),  # deleting, its deletion open
            _type("zeta", "a", "fact"),
        ],
        _KEY,
    )
    monkeypatch.setattr(boot_copies, "walk", walk)
    db.org_states = {"acme": "active", "gone": "deleted", "leaving": "deleting"}
    # A row an earlier pass copied, which the copy leaves as it is.
    db.rows[("zeta", "a", "fact")] = _type("zeta", "a", "fact", retention_days=99)
    copied = await run_pages(boot.MODE_STEPS[boot.COPY_TYPES](_CH, Unfinished()), db)
    assert copied == 3
    assert sorted(db.rows) == [
        ("acme", "a", "fact"),
        ("acme", "a", "note"),
        ("acme", "b", "fact"),
        ("zeta", "a", "fact"),
    ]
    assert db.rows[("acme", "a", "fact")]["conflict_policy"] == "x\ufffd"
    assert db.rows[("acme", "a", "note")]["dedup_threshold"] is None
    assert db.rows[("acme", "b", "fact")]["created_at"] == _AT.replace(tzinfo=UTC)
    assert db.rows[("zeta", "a", "fact")]["retention_days"] == 99
    # The table walked by its org partitions.
    assert walk.calls == {(_CH, "loom.namespace_types", _KEY, pg_namespace_types.COLUMNS, ("org",))}
    # A cursor past each full page, and the retired orgs asked of each page's orgs.
    assert walk.reads == [
        None,
        ["acme", "a", "note"],
        ["gone", "a", "fact"],
        ["zeta", "a", "fact"],
    ]
    retired = [entry for entry in db.log if isinstance(entry, tuple) and entry[0] == "retired"]
    assert retired == [
        ("retired", ["acme"]),
        ("retired", ["acme", "gone"]),
        ("retired", ["leaving", "zeta"]),
    ]


async def test_an_empty_page_at_the_end_of_an_org_and_the_copy_goes_on(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    # walk answers an empty page, its cursor the org alone, when the page before stopped at
    # the last row of the org's partition.
    pages = {
        None: ([_type("acme", "a", "fact")], json.dumps(["acme", "a", "fact"])),
        json.dumps(["acme", "a", "fact"]): ([], json.dumps(["acme"])),
        json.dumps(["acme"]): ([_type("zeta", "a", "fact")], None),
    }

    async def walk(*args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], str | None]:
        return pages[args[4]]

    monkeypatch.setattr(boot_copies, "walk", walk)
    copied = await run_pages(boot.MODE_STEPS[boot.COPY_TYPES](_CH, Unfinished()), db)
    assert copied == 2
    assert sorted(db.rows) == [("acme", "a", "fact"), ("zeta", "a", "fact")]
    # The empty page asks for no retired orgs.
    retired = [entry for entry in db.log if isinstance(entry, tuple) and entry[0] == "retired"]
    assert retired == [("retired", ["acme"]), ("retired", ["zeta"])]


async def test_a_memory_type_with_a_nul_ends_a_page_and_the_copy_goes_on(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A type ClickHouse-only registered with a NUL, last of the first full page.
    walk = Walk(
        [_type("acme", "a", "fact"), _type("acme", "a", "n\x00te"), _type("zeta", "a", "fact")],
        _KEY,
    )
    monkeypatch.setattr(boot_copies, "walk", walk)
    copied = await run_pages(boot.MODE_STEPS[boot.COPY_TYPES](_CH, Unfinished()), db)
    assert copied == 3
    assert sorted(db.rows) == [
        ("acme", "a", "fact"),
        ("acme", "a", "n\ufffdte"),
        ("zeta", "a", "fact"),
    ]
    assert walk.reads == [None, ["acme", "a", "n\x00te"]]


async def test_a_copy_of_nothing_inserts_nothing(
    db: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(boot_copies, "walk", Walk([], _KEY))
    assert await run_pages(boot.MODE_STEPS[boot.COPY_TYPES](_CH, Unfinished()), db) == 0
    assert db.rows == {}


# -- the table --------------------------------------------------------------------------------


def test_the_postgres_table_has_the_clickhouse_columns() -> None:
    schema = (ROOT / "schemas/schema.sql").read_text()
    clickhouse = schema.split("CREATE TABLE IF NOT EXISTS loom.namespace_types\n(\n", 1)[1]
    names = [line.split("`")[1] for line in clickhouse.split("\n)", 1)[0].splitlines()]
    migration = (ROOT / "schemas/pg_migrations/121_namespace_types.sql").read_text()
    body = migration.split("CREATE TABLE IF NOT EXISTS loom.namespace_types (", 1)[1]
    lines = body.split("\n);", 1)[0].strip().splitlines()
    columns = [line.split()[0] for line in lines if not line.lstrip().startswith("PRIMARY")]
    assert columns == names == list(pg_namespace_types.COLUMNS)
    assert "PRIMARY KEY (org, namespace, memory_type)" in migration
    # The UInt32 counts keep their range, so the copy takes every ClickHouse row.
    for column in ("retention_days", "hot_quota"):
        assert f"CHECK ({column} BETWEEN 0 AND 4294967295)" in migration
