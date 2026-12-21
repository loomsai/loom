"""Schema checks under the Postgres authority (`server/knowledge/store/pg_schema_checks.py`):
the definitions are Postgres rows and the results stay ClickHouse rows; a set decides and
writes in one transaction holding the namespace's lock, with no lease, and refuses text
Postgres cannot store before that transaction; the first boot's step walks the ClickHouse
definitions once, in pages, keeping each target's newest; the erasure has a Postgres-only
step a Postgres restore replays alone. The ClickHouse authority reads the definitions
from ClickHouse alone and opens no Postgres pool. The statements run on Postgres in
tests/integration/test_schema_checks_pg.py."""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server import boot
from server.core import authority_copy, leases, pg
from server.core.errors import ValidationError
from server.erasure.app import replay
from server.erasure.app.saga_steps import (
    NAMESPACE_STEPS,
    PG_ONLY_STEPS,
    USER_STEPS,
    authority_steps,
)
from server.erasure.domain.scopes import ERASED, Unfinished
from server.erasure.store import org_scope, steps_pg
from server.erasure.store.predicates import label_actors
from server.knowledge.api.models_schema_checks import SchemaCheckSetInput
from server.knowledge.app import gaps, schema_checks_boot
from server.knowledge.app import schema_checks as app
from server.knowledge.domain import schema_checks as rules
from server.knowledge.store import pg_schema_checks
from server.knowledge.store import schema_checks as store
from server.memory.domain.stewardship import Head
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.principals import acting_as, principal

ORG, NS, SHA, KEY = "acme", "team", "a" * 64, "recipes/orders"
STEP = "heads_copied:knowledge_schema_checks"
BO = principal("admin", subject="Bo@Example.com", service_account=False, namespaces=(NS,))
OBJECTS = [{"database": "sales", "table": "orders", "column": "id"}]

# The ClickHouse authority's statements, pinned whole.
CH_NEWEST = """
        SELECT event, event_id, definition_id, at, target_sha256, target_version,
               source_name, objects, actor
        FROM loom.knowledge_schema_checks
        WHERE org = {org:String} AND namespace = {ns:String}
          AND target_kind = {kind:String} AND target_key = {key:String}
          AND agent = {agent:String} AND event IN ('define', 'remove')
        ORDER BY at DESC, event_id DESC
        LIMIT 1
        """
CH_ATTACHED = """
        SELECT target_kind, target_key, agent,
               argMaxIf((toString(event), event_id, at, target_sha256, target_version,
                         source_name),
                        (at, event_id), event IN ('define', 'remove')) AS d,
               argMaxIf((event_id, at, definition_id, target_sha256, outcome, reason),
                        at, event = 'result') AS r
        FROM loom.knowledge_schema_checks
        WHERE org = {org:String} AND namespace = {ns:String}
          AND event IN ('define', 'remove', 'result')
        GROUP BY target_kind, target_key, agent
        HAVING tupleElement(d, 1) = 'define'
        ORDER BY target_kind, target_key, agent
        LIMIT {cap:UInt32}
        SETTINGS optimize_aggregation_in_order = 1
        """


def _no_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any Postgres statement or session."""

    def refuse(*_: Any, **__: Any) -> Any:
        raise AssertionError("the ClickHouse authority sent a Postgres statement")

    for name in ("fetch", "fetchrow", "fetchval", "execute", "transaction", "dedicated"):
        monkeypatch.setattr(pg, name, refuse)


def test_the_clickhouse_authority_reads_definitions_from_clickhouse_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    _no_postgres(monkeypatch)
    ch = RecordingCH().on("FROM loom.knowledge_schema_checks", [])

    assert asyncio.run(store.newest_definition_event(ORG, NS, "memory", KEY, "-", ch=ch)) is None
    assert asyncio.run(store.attached(ORG, NS, 501, ch=ch)) == []

    assert [s.sql for s in ch.calls] == [CH_NEWEST, CH_ATTACHED]


def _definition(target: tuple[str, str, str], at: datetime) -> dict[str, Any]:
    return {
        "target_kind": target[0],
        "target_key": target[1],
        "agent": target[2],
        "definition_id": uuid.uuid4(),
        "at": at,
        "target_sha256": SHA,
        "target_version": 7,
        "source_name": "warehouse",
    }


def test_under_postgres_the_definitions_are_read_from_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A target's definition sends ClickHouse nothing; the list reads the definitions from
    Postgres and only the newest results from ClickHouse, in the ClickHouse list's row
    shape, a target never run carrying the zero UUID."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    at = datetime(2026, 1, 1, tzinfo=UTC)
    run_one, never_run = ("memory", "a", "-"), ("memory", "b", "-")
    newest = {"event": "define", "definition_id": uuid.uuid4()}
    asked: list[Any] = []

    async def pg_newest(org: str, ns: str, target: tuple[str, str, str]) -> Any:
        asked.append((org, ns, target))
        return newest

    async def pg_attached(org: str, ns: str, cap: int) -> list[dict[str, Any]]:
        asked.append(cap)
        return [_definition(run_one, at), _definition(never_run, at)]

    monkeypatch.setattr(pg_schema_checks, "newest", pg_newest)
    monkeypatch.setattr(pg_schema_checks, "attached", pg_attached)
    result = (uuid.uuid4(), at, uuid.uuid4(), SHA, "passed", "")
    ch = RecordingCH().on(
        "argMax((event_id",
        [{"target_kind": "memory", "target_key": "a", "agent": "-", "r": result}],
    )

    assert asyncio.run(store.newest_definition_event(ORG, NS, "memory", KEY, "-", ch=ch)) is newest
    assert not ch.calls
    rows = asyncio.run(store.attached(ORG, NS, 501, ch=ch))

    assert asked == [(ORG, NS, ("memory", KEY, "-")), 501]
    (read,) = ch.calls
    assert "event = 'result'" in read.sql and "define" not in read.sql
    assert [(r["target_key"], r["d"][0], r["r"][0]) for r in rows] == [
        ("a", "define", result[0]),
        ("b", "define", store.ZERO_UUID),
    ]


def test_under_postgres_a_namespace_with_no_check_reads_no_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)

    async def none(*_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(pg_schema_checks, "attached", none)
    ch = RecordingCH()
    assert asyncio.run(store.attached(ORG, NS, 501, ch=ch)) == []
    assert not ch.calls


_SEED_COLUMNS = (
    "org, namespace, agent, target_kind, target_key, at, event, event_id, definition_id, "
    "target_sha256, source_name, objects, outcome, reason, actor, source_class"
)


def _seed(rows: list[tuple[Any, ...]]) -> list[str]:
    """The table and the rows (target_key, at, event, event_id, outcome) of namespace
    `team`."""
    values = ", ".join(
        f"('{ORG}', '{NS}', '-', 'memory', '{key}', '{at}', '{event}', '{eid}', '{eid}', "
        f"'{SHA}', 'warehouse', '[]', '{outcome}', '', 'human:bo', 'asserted')"
        for key, at, event, eid, outcome in rows
    )
    return [
        ddl("knowledge_schema_checks"),
        f"INSERT INTO loom.knowledge_schema_checks ({_SEED_COLUMNS}) VALUES {values}",
    ]


def _uuid(i: int) -> str:
    return str(uuid.UUID(int=i))


# Three targets: `a` run twice, detached and attached again; `b` never run; `c` detached.
# Two of `a`'s definitions share an `at`, so `event_id` orders them.
_ROWS = [
    ("a", "2026-01-01 00:00:00.000", "define", _uuid(1), ""),
    ("a", "2026-01-01 00:00:01.000", "result", _uuid(2), "passed"),
    ("a", "2026-01-01 00:00:02.000", "remove", _uuid(3), ""),
    ("a", "2026-01-01 00:00:03.000", "define", _uuid(5), ""),
    ("a", "2026-01-01 00:00:03.000", "define", _uuid(4), ""),
    ("a", "2026-01-01 00:00:04.000", "result", _uuid(6), "drift"),
    ("b", "2026-01-01 00:00:00.000", "define", _uuid(7), ""),
    ("c", "2026-01-01 00:00:00.000", "define", _uuid(8), ""),
    ("c", "2026-01-01 00:00:01.000", "result", _uuid(9), "passed"),
    ("c", "2026-01-01 00:00:02.000", "remove", _uuid(10), ""),
]


def _local(setup: list[str]) -> RecordingCH:
    """A recorder that answers each read with clickhouse-local over `setup`."""

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return run(setup, sql, params)

    return RecordingCH().on("loom.knowledge_schema_checks", answer)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_newest_results_are_the_results_the_clickhouse_list_reads() -> None:
    ch = _local(_seed(_ROWS))
    listed = {r["target_key"]: r["r"] for r in asyncio.run(_attached_on_clickhouse(ch))}
    newest = asyncio.run(store.newest_results(ORG, NS, ch=ch))

    assert set(listed) == {"a", "b"}
    assert newest[("memory", "a", "-")] == listed["a"]
    assert listed["a"][0] == _uuid(6)
    # A target never run has no result row, and the list's tuple holds the zero UUID.
    assert ("memory", "b", "-") not in newest and listed["b"][0] == store.ZERO_UUID


async def _attached_on_clickhouse(ch: RecordingCH) -> list[dict[str, Any]]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pg, "enabled", lambda: False)
        return await store.attached(ORG, NS, 501, ch=ch)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_copy_walks_every_definition_once_and_no_result() -> None:
    """Pages of two from each page's last key read every `define` and `remove` row once,
    in the order of the sort key and `event_id`, ties in `at` included."""
    ch = _local(_seed(_ROWS))
    seen: list[str] = []
    after = None
    while True:
        rows = asyncio.run(store.definition_events(after, 2, ch=ch))
        for r in rows:
            r["at"] = datetime.fromisoformat(r["at"])
        seen += [r["event_id"] for r in rows]
        if len(rows) < 2:
            break
        after = store.walk_key(rows[-1])

    definitions = [r for r in _ROWS if r[2] != "result"]
    assert sorted(seen) == sorted(r[3] for r in definitions) and len(seen) == len(set(seen))
    assert seen[:5] == [_uuid(1), _uuid(3), _uuid(4), _uuid(5), _uuid(7)]
    first = ch.calls[0]
    assert "event IN ('define', 'remove')" in first.sql and "k0" not in first.params
    # The third page starts inside the tie: past (3 s, uuid 5), so at the same time only by
    # a later event id.
    paged = ch.calls[2]
    assert "event_id > {k6:UUID}" in paged.sql
    assert paged.params["k5"] == datetime(2026, 1, 1, 0, 0, 3)
    assert paged.params["k6"] == _uuid(5)


def _event(key: str, at: int, *, objects: str = "[]", event: str = "define") -> dict[str, Any]:
    eid = uuid.uuid4()
    return {
        "org": ORG,
        "namespace": NS,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "target_kind": "memory",
        "target_key": key,
        "at": datetime(2026, 1, 1) + timedelta(seconds=at),
        "event": event,
        "event_id": eid,
        "definition_id": eid,
        "target_sha256": SHA,
        "target_version": 1,
        "source_name": "warehouse",
        "objects": objects,
        "actor": "human:bo",
        "source_class": "asserted",
    }


class _Conn:
    """A connection that records `executemany`."""

    def __init__(self) -> None:
        self.many: list[tuple[str, list[tuple[Any, ...]]]] = []

    async def executemany(self, sql: str, args: list[tuple[Any, ...]]) -> None:
        self.many.append((sql, args))


def test_a_copy_page_writes_each_attached_target_and_drops_the_rest(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A target whose last row of the page is a storable `define` is written; a detached
    one, or one whose newest definition Postgres cannot store, gets no row, so an earlier
    page's copy of it goes; a key Postgres cannot store has no row to drop. Each skipped
    definition is logged by its key once its target ends, and the walk's end logs the
    count. A full page names its last key, a short one ends the walk. The rows of an
    unfinished erasure's scope are copied."""
    first = [
        _event("a", 0),
        _event("a", 1),
        _event("b", 0, objects="[\x00]"),
        _event("c\x00", 0),
        _event("e", 0, event="remove"),
        _event("f", 0, objects="[\x00]"),
    ]
    # `f` goes on in the second page, where its newest definition is storable.
    pages = [first + [_event("f", 1)], [_event("f", 1), _event("g", 0, objects="[\x00]")]]
    asked: list[Any] = []

    async def events(after: Any, limit: int, *, ch: Any) -> list[dict[str, Any]]:
        asked.append((after, limit))
        return pages[len(asked) - 1]

    monkeypatch.setattr(store, "definition_events", events)
    monkeypatch.setattr(schema_checks_boot, "_PAGE", 6)
    step = schema_checks_boot.mode_step(None, Unfinished(orgs=frozenset({ORG})))
    assert step.clear is None

    with caplog.at_level("WARNING", logger="loom.knowledge.schema_checks_boot"):
        page = asyncio.run(step.page(None))
        conn = _Conn()
        assert page.insert is not None and asyncio.run(page.insert(conn)) == 1
        assert page.last == store.walk_key(first[-1])
        (put, written), (drop, dropped) = conn.many
        assert put.startswith("INSERT INTO loom.knowledge_schema_checks") and "DO UPDATE" in put
        # The upsert binds the key, then user_id, session_id and definition_id.
        assert [w[7] for w in written] == [first[1]["definition_id"]]
        assert drop.startswith("DELETE FROM loom.knowledge_schema_checks")
        assert dropped == [(ORG, NS, "memory", k, "-") for k in ("b", "e", "f")]
        skipped = [r.getMessage() for r in caplog.records]
        assert skipped == [
            f"schema checks copy: the definition of {key!r} holds text Postgres cannot "
            "store; left in ClickHouse"
            for key in [(ORG, NS, "memory", "b", "-"), (ORG, NS, "memory", "c\x00", "-")]
        ]

        short = asyncio.run(step.page(page.last))
        assert short.last is None and asked == [(None, 7), (page.last, 7)]
        conn = _Conn()
        assert short.insert is not None and asyncio.run(short.insert(conn)) == 1
        assert caplog.records[-1].getMessage() == (
            "schema checks copy: 3 definition(s) Postgres cannot store left in ClickHouse"
        )


def test_the_walk_key_takes_any_text_through_jsonb() -> None:
    """The cursor is one JSON string of ASCII escapes, which a jsonb column holds whatever
    a key's text is, and `definition_events` reads it back."""
    row = _event("k\x00\ud800", 0)
    key = store.walk_key(row)
    assert isinstance(key, str) and key.isascii() and "\x00" not in key
    assert json.loads(key)[3] == "k\x00\ud800"


def test_the_step_is_one_of_the_first_boot_s_and_the_table_is_registered() -> None:
    assert STEP in boot.MODE_STEPS
    assert authority_copy.TABLE_CLASSES["knowledge_schema_checks"] == "empty by design"
    (batch,) = [b for b in org_scope.PG_ORG_BATCHES if b.table == "loom.knowledge_schema_checks"]
    assert [c for c, _ in batch.keys] == ["namespace", "target_kind", "target_key", "agent"]


def test_a_definition_holding_text_postgres_cannot_store_is_refused() -> None:
    with pytest.raises(ValidationError, match="target_key holds a NUL"):
        pg_schema_checks.refuse_unstorable({"org": ORG, "target_key": "k\x00"})
    with pytest.raises(ValidationError, match="objects holds"):
        pg_schema_checks.refuse_unstorable({"objects": '[{"type":"\ud800"}]'})
    pg_schema_checks.refuse_unstorable({"org": ORG, "target_key": KEY, "objects": "[]"})


def test_a_read_binding_text_postgres_cannot_store_finds_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_postgres(monkeypatch)
    assert asyncio.run(pg_schema_checks.newest(ORG, NS, ("memory", "k\x00", "-"))) is None
    assert asyncio.run(pg_schema_checks.attached(ORG, "n\x00", 10)) == []


class _Postgres:
    """The definitions as a dict by target, behind the turn's locks."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.turns: list[tuple[str, str]] = []
        self.calls: list[str] = []
        self.erased = False

    @contextlib.asynccontextmanager
    async def turn(self, org: str, ns: str) -> AsyncIterator[str]:
        self.turns.append((org, ns))
        self.calls.append("turn")
        yield "conn"
        self.calls.append("commit")

    async def newest(self, org: str, ns: str, target: Any, *, conn: Any = None) -> Any:
        assert conn == "conn"
        self.calls.append("newest")
        return self.rows.get(tuple(target))

    async def attached_count(self, conn: Any, org: str, ns: str, cap: int) -> int:
        self.calls.append("count")
        return min(cap, len(self.rows))

    async def put(self, conn: Any, row: dict[str, Any]) -> None:
        self.calls.append("put")
        self.rows[(row["target_kind"], row["target_key"], row["agent"])] = row

    async def drop(self, conn: Any, org: str, ns: str, target: Any) -> bool:
        assert conn == "conn"
        self.calls.append("drop")
        return self.rows.pop(tuple(target), None) is not None


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> _Postgres:
    """The Postgres authority with a registration, a memory head and a fleet that holds
    the table; no lease and no ClickHouse definition read or insert."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    db = _Postgres()
    for name in ("turn", "newest", "attached_count", "put", "drop"):
        monkeypatch.setattr(pg_schema_checks, name, getattr(db, name))

    async def find(*_: Any) -> dict[str, Any]:
        return {"databases": ["sales"], "tombstoned_at": None}

    async def heads(org: str, ns: str, targets: list[Any]) -> dict[Any, Head]:
        # A key Postgres cannot store reads as absent, as `pg_memory.heads_by_keys` reads it.
        return {
            t: Head(unavailable="absent")
            if pg.unstorable(t)
            else Head(content_sha256=SHA, version=7)
            for t in targets
        }

    async def results(*_: Any, **__: Any) -> list[dict[str, Any]]:
        db.calls.append("results")
        return []

    async def fleet_at(*_: Any) -> bool:
        return True

    async def erasure_since(*_: Any, conn: Any = None) -> bool:
        # The ledger is read on the turn's connection: a set holds one, not two.
        assert conn == "conn"
        db.calls.append("erasure")
        return db.erased

    def refuse(*_: Any, **__: Any) -> Any:
        raise AssertionError("no lease, no ClickHouse definition statement under Postgres")

    monkeypatch.setattr(app.registrations, "find", find)
    monkeypatch.setattr(app, "stewardship_heads", heads)
    monkeypatch.setattr(app.store, "results", results)
    monkeypatch.setattr(app, "get_client", lambda: object())
    monkeypatch.setattr("server.auth.machines.fleet_at", fleet_at)
    monkeypatch.setattr(app, "erasure_since", erasure_since)
    monkeypatch.setattr(leases, "holding", refuse)
    monkeypatch.setattr(app.store, "insert_event", refuse)
    monkeypatch.setattr(app.store, "newest_definition_event", refuse)
    monkeypatch.setattr(app.store, "attached", refuse)
    return db


def _set(key: str = KEY, **fields: Any) -> Any:
    body = {
        "target_kind": "memory",
        "target_key": key,
        "if_match_sha256": SHA,
        "source": "warehouse",
        "objects": OBJECTS,
        **fields,
    }
    with acting_as(BO):
        return asyncio.run(
            app.handle_schema_checks_set(SchemaCheckSetInput(org=ORG, namespace=NS, **body))
        )


def _detach(key: str = KEY) -> Any:
    return _set(key, objects=[], if_match_sha256=None, source="")


def test_under_postgres_a_set_decides_and_writes_in_one_turn(postgres: _Postgres) -> None:
    out = _set()

    assert out.changed and out.item.defined_by == "human:bo@example.com"
    # The newest result is read before the transaction; the erasure check is the last
    # read before the write, inside it.
    assert postgres.calls == ["results", "turn", "newest", "count", "erasure", "put", "commit"]
    assert postgres.turns == [(ORG, NS)]
    row = postgres.rows[("memory", KEY, "-")]
    assert (row["event"], row["source_name"], row["target_sha256"]) == ("define", "warehouse", SHA)

    postgres.calls.clear()
    again = _set()
    assert not again.changed and again.item.definition_id == out.item.definition_id
    assert postgres.calls == ["results", "turn", "newest", "commit"]

    # A detach only deletes: it writes nothing an erasure would have to reach.
    postgres.calls.clear()
    assert _detach().changed
    assert postgres.calls == ["turn", "drop", "commit"] and not postgres.rows
    postgres.calls.clear()
    assert not _detach().changed and postgres.calls == ["turn", "drop", "commit"]


def test_under_postgres_an_erasure_since_the_call_began_refuses_the_write(
    postgres: _Postgres,
) -> None:
    postgres.erased = True
    with pytest.raises(ValidationError, match="an erasure reached"):
        _set()
    assert not postgres.rows


def test_under_postgres_a_user_erasure_is_matched_on_the_turn_s_connection(
    postgres: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ledger and the caller's spellings are read in the turn, on its connection:
    another person's erasure lets the set write, and the caller's own, under a spelling
    only the directory ties to the caller, or a directory that cannot be read refuses
    it."""
    erasures = [{"scope_type": "user_id", "scope_value": "ana"}]
    directory: dict[str, Any] = {"down": False}

    async def reaching(*_: Any, conn: Any = None, **__: Any) -> list[dict[str, Any]]:
        assert conn == "conn"
        postgres.calls.append("ledger")
        return erasures

    async def spellings(org: str, subject: str, *, conn: Any = None) -> list[str]:
        assert conn == "conn"
        postgres.calls.append("directory")
        if directory["down"]:
            raise RuntimeError("directory down")
        return [subject, "bo"]

    monkeypatch.setattr(app, "erasure_since", gaps.erasure_since)
    monkeypatch.setattr("server.erasure.app.ledger_reads.unfinished_reaching", reaching)
    monkeypatch.setattr("server.auth.aliases.spellings", spellings)

    assert _set().changed
    decide = ["results", "turn", "newest", "count", "ledger", "directory"]
    assert postgres.calls == [*decide, "put", "commit"]

    erasures.append({"scope_type": "user_id", "scope_value": "BO"})
    postgres.calls.clear()
    with pytest.raises(ValidationError, match="an erasure reached"):
        _set("other")
    assert postgres.calls == decide

    erasures.pop()
    directory["down"] = True
    with pytest.raises(ValidationError, match="an erasure reached"):
        _set("other")
    assert list(postgres.rows) == [("memory", KEY, "-")]


def test_under_postgres_the_ceiling_counts_inside_the_turn(postgres: _Postgres) -> None:
    for i in range(rules.MAX_CHECKS):
        postgres.rows[("memory", f"k{i}", "-")] = {}
    with pytest.raises(ValidationError, match=f"has {rules.MAX_CHECKS} schema checks"):
        _set()
    assert "put" not in postgres.calls


def test_under_postgres_text_postgres_cannot_store_is_refused_before_any_read(
    postgres: _Postgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A set naming such a key answers 422, not the 404 of the head that reads as absent,
    and reads neither the registration nor the head; so does such a source."""

    async def no_read(*_: Any) -> Any:
        raise AssertionError("a set naming text Postgres cannot store read the registration")

    monkeypatch.setattr(app.registrations, "find", no_read)
    with pytest.raises(ValidationError, match="target_key holds a NUL"):
        _set("k\x00")
    with pytest.raises(ValidationError, match="source holds a NUL"):
        _set(source="ware\x00house")
    with pytest.raises(ValidationError, match="target_key holds a NUL"):
        _detach("k\x00")
    assert not postgres.turns and not postgres.calls


def test_the_postgres_step_erases_the_definitions_after_the_clickhouse_step() -> None:
    """In both scopes, a Postgres-only step that a Postgres restore replays alone and a
    ClickHouse restore leaves out, which the ClickHouse authority never runs."""
    for steps, clickhouse_step in (
        (NAMESPACE_STEPS, "schema_checks.delete"),
        (USER_STEPS, "schema_checks.scrub"),
    ):
        names = [n for n, _ in steps]
        assert names.index("pg_schema_checks.erase") > names.index(clickhouse_step)
    assert "pg_schema_checks.erase" in PG_ONLY_STEPS
    for scope_type in ("namespace", "user_id"):
        assert "pg_schema_checks.erase" in [n for n, _ in replay._replayed(scope_type, "postgres")]
        assert "pg_schema_checks.erase" not in [
            n for n, _ in replay._replayed(scope_type, "clickhouse")
        ]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pg, "enabled", lambda: False)
        assert "pg_schema_checks.erase" not in [n for n, _ in authority_steps(NAMESPACE_STEPS)]


def test_the_census_counts_the_definitions_and_they_hold_a_name_in_use() -> None:
    table = "pg:loom.knowledge_schema_checks"
    assert steps_pg.PG_CENSUS[table] == "pg_schema_checks.erase"
    assert table in steps_pg.pg_census("user_id") and table in steps_pg.pg_census("namespace")
    assert "loom.knowledge_schema_checks" in steps_pg.PG_IN_USE_TABLES
    assert steps_pg._WRITE_TIMES["loom.knowledge_schema_checks"] == "at"


class _Session:
    """A dedicated session that records each statement and answers counts."""

    def __init__(self) -> None:
        self.sql: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.sql.append((sql, args))
        return "UPDATE 2" if sql.startswith("UPDATE") else "DELETE 3"

    async def fetchval(self, sql: str, *args: Any) -> int:
        self.sql.append((sql, args))
        return 2

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        # The user scope's page of curator drafts: none.
        self.sql.append((sql, args))
        return []

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        yield


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> _Session:
    conn = _Session()

    @contextlib.asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[_Session]:
        yield conn

    monkeypatch.setattr(pg, "dedicated", dedicated)
    return conn


def test_the_erasers_take_the_org_s_lock_exclusive_before_they_change_a_row(
    session: _Session,
) -> None:
    assert asyncio.run(steps_pg.delete_pg_schema_checks_by_namespace(ORG, ["a", "b\x00"])) == 3
    assert asyncio.run(steps_pg.scrub_pg_schema_checks_by_user(ORG, ["bo"])) == 2

    (lock, held), (delete, scope), (lock2, _), (scrub, user) = session.sql
    assert (
        lock
        == lock2
        == ("SELECT pg_advisory_xact_lock(hashtextextended('loom.schema_checks/' || $1::text, 0))")
    )
    assert held == (ORG,)
    assert "DELETE FROM loom.knowledge_schema_checks" in delete and scope == (ORG, ["a"])
    assert "SET actor = $3" in scrub and user == (ORG, label_actors(["bo"]), ERASED)
    session.sql.clear()
    assert asyncio.run(steps_pg.delete_pg_schema_checks_by_namespace(ORG, ["b\x00"])) == 0
    assert asyncio.run(steps_pg.scrub_pg_schema_checks_by_user("o\x00", ["bo"])) == 0
    assert not session.sql


def test_a_user_scope_counts_the_definitions_by_who_wrote_them(
    session: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The residue and a failover reconcile's later writes count the rows whose actor is one
    of the user's label spellings, which the user step rewrites: a schema check's `user_id`
    is always '-'. Both are bitmap reads of an index, as the counts by `person_keys` are,
    and a user id Postgres cannot store is still counted through the user's other
    spellings."""
    after = datetime(2026, 1, 1, tzinfo=UTC)
    written = asyncio.run(
        steps_pg.pg_written_after(
            ORG, "user_id", "bo", after, {"pg_schema_checks.erase"}, spellings=["bo"]
        )
    )
    assert written == 2
    sql, args = session.sql.pop()
    assert sql == (
        "SELECT count(*) FROM loom.knowledge_schema_checks WHERE org = $1 "
        "AND actor = ANY($2::text[]) AND at > $3"
    )
    assert args == (ORG, label_actors(["bo"]), after)
    assert session.sql.pop() == (steps_pg._BITMAP_READ, ())
    asyncio.run(
        steps_pg.pg_written_after(ORG, "namespace", ["a"], after, {"pg_schema_checks.erase"})
    )
    sql, args = session.sql.pop()
    assert "namespace = ANY($2::text[]) AND at > $3" in sql and args == (ORG, ["a"], after)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    count = (
        "SELECT count(*) FROM loom.knowledge_schema_checks WHERE org = $1 "
        "AND actor = ANY($2::text[])",
        (ORG, label_actors(["bo"])),
    )
    for user_id in ("bo", "bo\x00"):
        session.sql.clear()
        residue = asyncio.run(
            steps_pg.pg_residue(ORG, "user_id", user_id, spellings=[user_id, "bo"])
        )
        assert residue["pg:loom.knowledge_schema_checks"] == 2
        assert [s for s in session.sql if "loom.knowledge_schema_checks" in s[0]] == [count]
        assert session.sql[session.sql.index(count) - 1] == (steps_pg._BITMAP_READ, ())
