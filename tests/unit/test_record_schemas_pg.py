"""The record schemas under the Postgres authority (`server/memory/store/pg_record_schemas.py`):
every `memory_schema.*` handler, the record write's schema reads and a kind's first use read
and write Postgres alone, sending ClickHouse no statement on loom.memory_schemas or
loom.memory_schema_fields; a proposal is one conditional upsert that answers SCHEMA_ACTIVE
when it wrote nothing; an added field is appended under the row's lock; text Postgres
cannot store is refused before any statement; the first boot copies each name's newest row
with its fields; and the instance export counts the schemas in Postgres. The ClickHouse
authority's statements are pinned in tests/unit/test_record_schemas_ch_path.py, and the
statements run on Postgres in tests/integration/test_record_schemas_pg.py."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException

from server import boot
from server.cli import instance_export
from server.core import authority_copy, mode_steps, pg, pg_code_repos
from server.core.errors import ValidationError
from server.erasure.store import org_scope, steps_pg
from server.knowledge.store import pg_sources
from server.memory.api.models_records import (
    MemoryRecordWriteInput,
    MemorySchemaDecisionInput,
    MemorySchemaListInput,
    SchemaFieldInput,
)
from server.memory.app import kind_records
from server.memory.app import record_schemas_boot as boot_copy
from server.memory.app import records as h
from server.memory.domain.record_kinds import KINDS
from server.memory.domain.record_kinds import SCHEMA_FIELDS as KIND_FIELDS
from server.memory.store import pg_record_schemas, record_schemas
from tests.unit import test_record_schemas_ch_path as ch_path
from tests.unit.ch_fake import RecordingCH

ORG, NS, SID = ch_path.ORG, ch_path.NS, ch_path.SID
TABLES = ("loom.memory_schemas", "loom.memory_schema_fields")
STEP = "heads_copied:record_schemas"
STORED = [
    {
        "field_name": "title",
        "field_type": "string",
        "required": True,
        "identity": False,
        "enum_values": [],
        "constraints": "{}",
        "description": "what it is",
    }
]
ROW = {
    "schema_id": SID,
    "name": "ticket",
    "description": json.dumps("a ticket"),
    "status": "active",
    "fields": json.dumps(STORED),
}


class FakePG:
    """Postgres's statement functions, each statement recorded with its arguments and
    answered by the first route whose text it contains."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, tuple[Any, ...]]] = []
        self.routes: list[tuple[str, Any]] = []

    def on(self, fragment: str, answer: Any) -> FakePG:
        self.routes.append((fragment, answer))
        return self

    def answer(self, kind: str, sql: str, args: tuple[Any, ...], default: Any) -> Any:
        self.calls.append((kind, sql, args))
        for fragment, answer in self.routes:
            if fragment in sql:
                return answer
        return default

    def sql(self) -> list[str]:
        return [sql for _, sql, _ in self.calls]


@pytest.fixture
def fake_pg(monkeypatch: pytest.MonkeyPatch) -> FakePG:
    fake = FakePG()
    monkeypatch.setattr(pg, "enabled", lambda: True)

    def make(kind: str, default: Any) -> Any:
        async def call(sql: str, *args: Any) -> Any:
            return fake.answer(kind, sql, args, default)

        return call

    monkeypatch.setattr(pg, "fetch", make("fetch", []))
    monkeypatch.setattr(pg, "fetchrow", make("fetchrow", None))
    monkeypatch.setattr(pg, "fetchval", make("fetchval", None))
    monkeypatch.setattr(pg, "execute", make("execute", "INSERT 0 1"))

    class _Conn:
        async def fetchval(self, sql: str, *args: Any) -> Any:
            return fake.answer("conn.fetchval", sql, args, None)

        async def execute(self, sql: str, *args: Any) -> Any:
            return fake.answer("conn.execute", sql, args, "UPDATE 1")

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[_Conn]:
        fake.calls.append(("begin", "", ()))
        yield _Conn()
        fake.calls.append(("commit", "", ()))

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(h.uuid, "uuid4", lambda: ch_path.uuid.UUID(SID))
    monkeypatch.setattr(h, "next_version", lambda: 7)
    return fake


@pytest.fixture
def no_clickhouse(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    """A ClickHouse that fails any statement naming the record schemas' tables."""

    def refuse(sql: str, _params: Any) -> list[dict[str, Any]]:
        raise AssertionError(f"a ClickHouse statement on the record schemas: {sql}")

    ch = RecordingCH(strict=False)
    for table in TABLES:
        ch.on(table, refuse)
    return ch.install(monkeypatch, "server.memory.app.records")


def test_every_path_the_clickhouse_golden_pins_reads_and_writes_postgres(
    fake_pg: FakePG, no_clickhouse: RecordingCH
) -> None:
    fake_pg.on("ORDER BY name", []).on("SELECT schema_id::text", None).on("RETURNING 1", 1)
    for label, (_make, call) in ch_path.CALLS.items():
        if label in ("propose_over_active", "export_left_behind", "schema_fields"):
            continue  # each has a case of its own below
        before = len(fake_pg.calls)
        kind_records._COMPLETE.clear()
        asyncio.run(call(no_clickhouse))
        assert len(fake_pg.calls) > before, label
    assert not any(s.table in TABLES for s in no_clickhouse.calls)


def test_a_register_writes_one_row_with_its_fields_as_json_text(fake_pg: FakePG) -> None:
    out = asyncio.run(h.handle_memory_schema_register(ch_path._register()))

    ((kind, sql, args),) = fake_pg.calls
    assert kind == "execute"
    assert sql.startswith("INSERT INTO loom.record_schemas")
    assert "ON CONFLICT (org, namespace, name) DO UPDATE SET schema_id = EXCLUDED.schema_id" in sql
    *key, schema_id, description, status, version, created_by, fields = args
    assert (*key, schema_id, status, version) == (ORG, NS, "ticket", SID, "active", 7)
    assert (json.loads(description), json.loads(created_by)) == ("a ticket", "ana")
    stored = json.loads(fields)
    assert [f["field_name"] for f in stored] == ["score", "state", "title"]
    assert set(stored[0]) == set(pg_record_schemas.FIELD_COLUMNS)
    assert stored[1]["enum_values"] == ["open", "done"] and stored[1]["identity"] is True
    assert json.loads(stored[0]["constraints"]) == {"max_value": 10.0, "min_value": 0.0}
    assert (out.schema_id, out.field_count, out.status) == (SID, 3, "active")


def test_a_proposal_over_an_active_schema_is_one_upsert_that_writes_nothing(
    fake_pg: FakePG,
) -> None:
    """The register and the proposal of one name race in Postgres, not across a read: the
    proposal's update matches no active row, so it returns none and answers 409."""
    with pytest.raises(HTTPException) as refused:
        asyncio.run(h.handle_memory_schema_propose(ch_path._register()))
    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "SCHEMA_ACTIVE"
    ((kind, sql, args),) = fake_pg.calls
    assert kind == "fetchval" and args[5] == "proposed"
    assert sql.endswith("WHERE s.status <> 'active' OR s.tombstoned_at IS NOT NULL RETURNING 1")

    fake_pg.on("RETURNING 1", 1)
    out = asyncio.run(h.handle_memory_schema_propose(ch_path._register()))
    assert (out.status, out.schema_id) == ("proposed", SID)


def test_a_proposal_with_a_bad_field_is_refused_before_any_statement(fake_pg: FakePG) -> None:
    bad = ch_path._register(fields=[SchemaFieldInput(name="a b", type="string")])
    with pytest.raises(HTTPException) as refused:
        asyncio.run(h.handle_memory_schema_propose(bad))
    assert refused.value.status_code == 400
    assert fake_pg.calls == []


def test_an_approval_is_one_update(fake_pg: FakePG) -> None:
    decision = MemorySchemaDecisionInput(org=ORG, namespace=NS, name="ticket", decision="reject")
    missing = asyncio.run(h.handle_memory_schema_approve(decision))
    assert (missing.updated, missing.status) == (False, "")

    fake_pg.on("RETURNING 1", 1)
    done = asyncio.run(h.handle_memory_schema_approve(decision))
    assert (done.updated, done.status) == (True, "rejected")
    for kind, sql, args in fake_pg.calls:
        assert kind == "fetchval" and sql.startswith("UPDATE loom.record_schemas SET status = $4")
        assert args[:5] == (ORG, NS, "ticket", "rejected", 7)
        assert json.loads(args[5]) == ""


def test_the_record_write_reads_the_schema_with_its_fields_in_one_statement(
    fake_pg: FakePG,
) -> None:
    """The fields come from the row the schema read returned, so a register between two
    reads cannot pair the schema with no fields."""
    fake_pg.on("SELECT schema_id::text", {**ROW})
    schema = asyncio.run(h._schema_by_name(ORG, NS, "ticket"))
    assert schema is not None
    fields = asyncio.run(h._schema_fields(ORG, NS, schema))

    assert schema == {"schema_id": SID, "name": "ticket", "description": "a ticket"} | {
        "status": "active",
        "fields": STORED,
    }
    assert fields == STORED
    ((kind, by_name, name_args),) = fake_pg.calls
    assert kind == "fetchrow" and by_name.startswith("SELECT schema_id::text AS schema_id")
    assert "fields FROM loom.record_schemas" in by_name
    assert "WHERE org = $1 AND namespace = $2 AND name = $3 AND tombstoned_at IS NULL" in by_name
    assert name_args == (ORG, NS, "ticket")


def test_a_record_write_naming_no_active_schema_answers_schema_not_found(
    fake_pg: FakePG, no_clickhouse: RecordingCH
) -> None:
    body = {"org": ORG, "namespace": NS, "schema_name": "ticket", "agent": "a"}
    with pytest.raises(HTTPException) as refused:
        asyncio.run(h.handle_memory_record_write(MemoryRecordWriteInput(**body, fields={})))
    assert refused.value.detail["code"] == "SCHEMA_NOT_FOUND"
    assert len(fake_pg.calls) == 1


def test_an_added_field_is_appended_under_the_row_lock(fake_pg: FakePG) -> None:
    """Two concurrent additions each append to what the other committed: the row's lock
    orders them. A name the schema holds is not written again."""
    fake_pg.on("FOR UPDATE", ROW["fields"])
    added = [
        SchemaFieldInput(name="title", type="string"),
        SchemaFieldInput(name="owner", type="string", description="who"),
    ]
    assert asyncio.run(h.add_schema_fields(ORG, NS, ROW, added)) == 1

    kinds = [kind for kind, _, _ in fake_pg.calls]
    assert kinds == ["begin", "conn.fetchval", "conn.execute", "commit"]
    (_, lock, lock_args), (_, update, update_args) = fake_pg.calls[1:3]
    assert "WHERE org = $1 AND namespace = $2 AND name = $3 AND schema_id = $4 FOR UPDATE" in lock
    assert lock_args == (ORG, NS, "ticket", SID)
    assert update.startswith("UPDATE loom.record_schemas SET fields = $4")
    assert update.endswith("WHERE org = $1 AND namespace = $2 AND name = $3")
    stored = json.loads(update_args[3])
    assert [f["field_name"] for f in stored] == ["owner", "title"]
    assert stored[1] == STORED[0]


def test_an_addition_to_a_replaced_schema_writes_nothing(fake_pg: FakePG) -> None:
    owner = [SchemaFieldInput(name="owner", type="string")]
    assert asyncio.run(h.add_schema_fields(ORG, NS, ROW, owner)) == 0
    assert [kind for kind, _, _ in fake_pg.calls] == ["begin", "conn.fetchval", "commit"]


def test_a_list_reads_every_schema_with_its_fields_in_one_statement(fake_pg: FakePG) -> None:
    other = {**ROW, "schema_id": ch_path.OTHER, "name": "bug", "status": "proposed"}
    fake_pg.on("ORDER BY name", [ROW, other])
    out = asyncio.run(
        h.handle_memory_schema_list(
            MemorySchemaListInput(org=ORG, namespace=NS, include_proposed=True, limit=5)
        )
    )
    ((_, sql, args),) = fake_pg.calls
    assert "status = 'active'" not in sql and args == (ORG, NS, 5)
    assert [(s.name, s.status, s.description) for s in out.schemas] == [
        ("ticket", "active", "a ticket"),
        ("bug", "proposed", "a ticket"),
    ]
    assert [f.name for f in out.schemas[0].fields] == ["title"]
    assert out.schemas[0].fields[0].required is True

    fake_pg.calls.clear()
    asyncio.run(h.handle_memory_schema_list(MemorySchemaListInput(org=ORG, namespace=NS)))
    ((_, sql, _),) = fake_pg.calls
    assert "AND status = 'active' ORDER BY name LIMIT $3" in sql


@pytest.mark.parametrize("bad", ["a\x00b", "a\ud800b"])
def test_text_postgres_cannot_store_is_refused_before_any_statement(
    fake_pg: FakePG, bad: str
) -> None:
    with pytest.raises(ValidationError):
        asyncio.run(h.handle_memory_schema_register(ch_path._register(name=bad)))
    with pytest.raises(ValidationError):
        asyncio.run(h.handle_memory_schema_propose(ch_path._register(name=bad)))
    with pytest.raises(ValidationError):
        asyncio.run(
            h.handle_memory_schema_approve(
                MemorySchemaDecisionInput(org=ORG, namespace=NS, name=bad, decision="approve")
            )
        )
    assert asyncio.run(h._schema_by_name(ORG, NS, bad)) is None
    added = [SchemaFieldInput(name="x")]
    assert asyncio.run(h.add_schema_fields(ORG, bad, ROW, added)) == 0
    assert asyncio.run(h.add_schema_fields(ORG, NS, {**ROW, "name": bad}, added)) == 0
    listed = asyncio.run(h.handle_memory_schema_list(MemorySchemaListInput(org=ORG, namespace=bad)))
    assert listed.schemas == []
    assert fake_pg.calls == []


def test_free_text_round_trips_byte_for_byte(fake_pg: FakePG) -> None:
    """A description or a field's text holding a NUL or a lone surrogate, which a ClickHouse
    String stores, is stored as JSON text and read back as written."""
    text = "a\x00b\ud800c"
    field = SchemaFieldInput(name="title", type="string", description=text, enum_values=[text])
    asyncio.run(
        h.handle_memory_schema_register(ch_path._register(description=text, fields=[field]))
    )
    ((_, _, args),) = fake_pg.calls
    assert not pg.unstorable(list(args[4:]))
    fake_pg.on("SELECT schema_id::text", {**ROW, "description": args[4], "fields": args[8]})
    schema = asyncio.run(h._schema_by_name(ORG, NS, "ticket"))
    assert schema is not None and schema["description"] == text
    (stored,) = schema["fields"]
    assert stored["description"] == text and stored["enum_values"] == [text]


def test_a_kind_s_first_use_registers_its_schema_in_postgres(
    fake_pg: FakePG, no_clickhouse: RecordingCH
) -> None:
    kind_records._COMPLETE.clear()
    asyncio.run(kind_records.ensure_kind_schema(ORG, NS, KINDS["decision"]))
    kinds = [kind for kind, _, _ in fake_pg.calls]
    assert kinds == ["fetchrow", "execute"]
    stored = json.loads(fake_pg.calls[1][2][8])
    assert [f["field_name"] for f in stored] == sorted(f["name"] for f in KIND_FIELDS["decision"])


def test_a_kind_s_old_schema_gains_its_missing_fields_from_one_read_of_its_row(
    fake_pg: FakePG, no_clickhouse: RecordingCH
) -> None:
    held = json.dumps([STORED[0] | {"field_name": "title", "required": False}])
    fake_pg.on("SELECT schema_id::text", {**ROW, "name": "decision", "fields": held})
    fake_pg.on("FOR UPDATE", held)
    kind_records._COMPLETE.clear()
    asyncio.run(kind_records.ensure_kind_schema(ORG, NS, KINDS["decision"]))

    kinds = [kind for kind, _, _ in fake_pg.calls]
    assert kinds == ["fetchrow", "begin", "conn.fetchval", "conn.execute", "commit"]
    assert fake_pg.calls[2][2] == (ORG, NS, "decision", SID)
    appended = {f["field_name"] for f in json.loads(fake_pg.calls[3][2][3])}
    assert "title" in appended and len(appended) > 1


def _copy_ch(
    rows: list[dict[str, Any]], fields: list[dict[str, Any]], full: bool = False
) -> RecordingCH:
    """A ClickHouse whose first page of the walk reads `rows`, and with `full` probes the
    last of them as the key a full page ends at; the walk's next page finds none."""
    probe = [{c: rows[-1][c] for c in pg_record_schemas.KEY}] if full else []
    return (
        RecordingCH()
        .on("LIMIT 1 OFFSET", probe, times=1)
        .on("LIMIT 1 OFFSET", [])
        .on("FROM loom.memory_schemas FINAL", rows, times=1)
        .on("FROM loom.memory_schemas FINAL", [])
        .on("FROM loom.memory_schema_fields FINAL", fields)
    )


async def _no_deletions() -> frozenset[str]:
    return frozenset()


def _ch_row(org: str, name: str, schema_id: str, **changes: Any) -> dict[str, Any]:
    return {
        "schema_id": schema_id,
        "org": org,
        "namespace": NS,
        "name": name,
        "description": "d",
        "status": "active",
        "version": 5,
        "created_at": datetime(2026, 1, 2, 3, 4, 5),
        "created_by": "human:ana",
        "tombstoned_at": None,
    } | changes


def _ch_field(org: str, schema_id: str, name: str) -> dict[str, Any]:
    return {"org": org, "namespace": NS, "schema_id": schema_id} | STORED[0] | {"field_name": name}


def test_a_copy_page_walks_the_names_then_reads_their_fields() -> None:
    rows = [_ch_row(ORG, "bug", ch_path.OTHER), _ch_row(ORG, "ticket", SID)]
    fields = [_ch_field(ORG, SID, "title"), _ch_field(ORG, SID, "owner")]
    ch = _copy_ch(rows, fields, full=True)

    found, last = asyncio.run(record_schemas.copy_page(json.dumps(["a", "", ""]), ch=ch))

    assert last == json.dumps([ORG, NS, "ticket"])
    assert [r["fields"] for r in found] == [[], fields]
    probe, page, read_fields = ch.calls
    assert "FROM loom.memory_schemas WHERE" in probe.sql and "FINAL" not in probe.sql
    assert probe.params == {"k0": "a", "k1": "", "k2": ""}
    assert "toString(schema_id) AS schema_id" in page.sql and "FINAL" in page.sql
    assert page.params == probe.params | {"p0": ORG, "p1": NS, "p2": "ticket"}
    assert "FINAL" in read_fields.sql
    assert read_fields.params == {"orgs": [ORG], "namespaces": [NS], "ids": [ch_path.OTHER, SID]}

    # A page whose probe finds no row is the table's last; an empty one reads no fields.
    _, last = asyncio.run(record_schemas.copy_page(None, ch=_copy_ch(rows, [])))
    assert last is None
    empty = _copy_ch([], [])
    assert asyncio.run(record_schemas.copy_page(None, ch=empty)) == ([], None)
    assert not empty.statements("loom.memory_schema_fields")


class _CopyConn:
    """A connection whose copy inserts every row but those of the names in `held`."""

    def __init__(self, held: frozenset[str] = frozenset()) -> None:
        self.held = held
        self.written: list[tuple[Any, ...]] = []
        self.sql: list[str] = []

    async def fetch(self, sql: str, *columns: list[Any]) -> list[int]:
        self.sql.append(sql)
        rows = list(zip(*columns, strict=True))
        self.written.extend(rows)
        return [1 for r in rows if r[2] not in self.held]


def _run(step: mode_steps.Step, after: Any = None) -> tuple[list[Any], Any]:
    conn = _CopyConn()
    page = asyncio.run(step.page(after))
    if page.insert is not None:
        asyncio.run(page.insert(conn))
    return conn.written, page.last


def test_a_copy_counts_the_rows_postgres_inserted() -> None:
    """A page copied again after a stop before its step passed counts no row twice."""
    rows = [_ch_row(ORG, "bug", ch_path.OTHER) | {"fields": []}]
    rows.append(_ch_row(ORG, "ticket", SID) | {"fields": [_ch_field(ORG, SID, "title")]})
    conn = _CopyConn(held=frozenset({"bug"}))

    assert asyncio.run(pg_record_schemas.copy(conn, rows)) == 1
    assert asyncio.run(pg_record_schemas.copy(conn, [])) == 0
    (sql,) = conn.sql
    assert "SELECT * FROM unnest($1::text[]" in sql
    assert sql.endswith("ON CONFLICT (org, namespace, name) DO NOTHING RETURNING 1")
    assert [r[2] for r in conn.written] == ["bug", "ticket"]


def test_the_copy_step_writes_each_name_and_leaves_an_unstorable_one_in_clickhouse(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rows = [
        _ch_row(ORG, "a\x00b", ch_path.OTHER),
        _ch_row(ORG, "ticket", SID, description="x\x00y", tombstoned_at=datetime(2026, 2, 1)),
    ]
    ch = _copy_ch(rows, [_ch_field(ORG, SID, "title")], full=True)
    step = boot_copy.mode_step(ch, _no_deletions)
    with caplog.at_level(logging.WARNING, logger="loom.memory.record_schemas_boot"):
        written, last = _run(step, json.dumps(["", "", ""]))

    ((org, namespace, name, schema_id, description, status, version, *rest),) = written
    created_by, fields, at, gone = rest
    assert (org, namespace, name, schema_id) == (ORG, NS, "ticket", SID)
    assert (status, version) == ("active", 5)
    assert json.loads(description) == "x\x00y" and json.loads(created_by) == "human:ana"
    assert [f["field_name"] for f in json.loads(fields)] == ["title"]
    assert at == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert gone == datetime(2026, 2, 1, tzinfo=UTC)
    assert last == json.dumps([ORG, NS, "ticket"])
    assert "a\\x00b" in caplog.text

    # The walk's end logs how many it left.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="loom.memory.record_schemas_boot"):
        _run(step, last)
    assert "1 schema(s) Postgres cannot store" in caplog.text


def test_the_copy_leaves_out_the_orgs_past_their_deletion_s_postgres_batches() -> None:
    """A row copied after an org's deletion passed its Postgres batches would outlive the
    deletion, and its count would send the org round again."""
    rows = [_ch_row(ORG, "ticket", SID), _ch_row("gone", "bug", ch_path.OTHER)]
    reads: list[str] = []

    async def past_batches() -> frozenset[str]:
        reads.append("read")
        return frozenset({"gone"})

    step = boot_copy.mode_step(_copy_ch(rows, [], full=True), past_batches)
    written, last = _run(step)
    assert [(org, name) for org, _, name, *_ in written] == [(ORG, "ticket")]
    _run(step, last)
    assert reads == ["read"]  # once, on the first page


def test_the_cursor_is_json_text_a_jsonb_cursor_holds() -> None:
    """A NUL in a key stays an escape inside the JSON text, never a raw NUL jsonb refuses."""
    ch = _copy_ch([_ch_row(ORG, "a\x00b", SID)], [], full=True)
    _, last = _run(boot_copy.mode_step(ch, _no_deletions))
    assert "\x00" not in last and json.loads(last) == [ORG, NS, "a\x00b"]


def test_the_first_boot_copies_the_record_schemas_after_the_sources() -> None:
    """The records' copy steps follow it (`test_records_boot.py`)."""
    steps = list(boot.MODE_STEPS)
    assert steps.index(STEP) == steps.index("heads_copied:knowledge_source_exclusions") + 1


def test_the_table_is_classified_for_erasure_the_org_deletion_and_the_copy() -> None:
    assert "loom.record_schemas" in steps_pg.PG_NO_MEMORY_CONTENT
    assert "pg:loom.record_schemas" not in steps_pg.PG_CENSUS
    assert "loom.record_schemas" not in steps_pg.PG_IN_USE_TABLES
    (batch,) = [b for b in org_scope.PG_ORG_BATCHES if b.table == "loom.record_schemas"]
    assert batch.keys == (("namespace", "text"), ("name", "text"))
    assert authority_copy.TABLE_CLASSES["record_schemas"] == "empty by design"


def test_an_export_counts_the_record_schemas_in_postgres(
    fake_pg: FakePG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ClickHouse rows are frozen at the first boot, so a count of them would report
    the schemas as that boot found them."""

    async def no_rows(*_: Any) -> list[Any]:
        return []

    # The repository and source registries' reads are read apart from these counts.
    monkeypatch.setattr(pg_code_repos, "active_entries", no_rows)
    monkeypatch.setattr(pg_sources, "resynced_tags", no_rows)
    monkeypatch.setattr(pg_sources, "to_register", no_rows)
    fake_pg.on("loom.record_schemas", [{"org": ORG, "namespace": NS, "n": 3}])
    ch = RecordingCH(strict=False).on(
        "SELECT * FROM (", [{"kind": "shared", "org": ORG, "namespace": NS, "n": 1}]
    )

    found = asyncio.run(instance_export._left_behind(ch, [ORG], {ORG: [NS]}))

    assert [(r["kind"], r["n"]) for r in found["rows"]] == [("memory_schemas", 3), ("shared", 1)]
    assert not any(t in s.sql for s in ch.calls for t in TABLES)
    (count,) = [c for c in fake_pg.calls if "loom.record_schemas" in c[1]]
    _, sql, args = count
    assert "AND status <> 'tombstoned' AND tombstoned_at IS NULL" in sql
    assert args == ([ORG], [f"{ORG}/{NS}", f"{ORG}/"])
