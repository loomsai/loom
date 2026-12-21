"""The record schemas under the Postgres authority, against Postgres on a database of the
test's own (LOOM_PG_DSN) and the ClickHouse the run names: a schema and its fields read back
field for field from Postgres and land nothing in ClickHouse; a register racing a proposal
of one name leaves the active schema and answers 409 to the proposal; two concurrent field
additions keep both; a record write reads its schema there; the instance export counts the
schemas there; and the first boot's step copies each name's newest row with its fields,
resuming after a stop and leaving every ClickHouse row in place
(server/memory/store/pg_record_schemas.py, server/memory/app/record_schemas_boot.py)."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest
from fastapi import HTTPException

from server.cli import instance_export
from server.core import boot_copies, mode_steps, pg, pg_code_repos
from server.core.errors import ValidationError
from server.erasure.store import org_deletions
from server.memory.api.models_records import (
    MemoryRecordWriteInput,
    MemorySchemaDecisionInput,
    MemorySchemaListInput,
    MemorySchemaRegisterInput,
    RecordFieldInput,
    SchemaFieldInput,
)
from server.memory.app import record_schemas_boot
from server.memory.app import records as h
from server.memory.store import pg_record_schemas, record_schemas
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "team"
STEP = "heads_copied:record_schemas"
FIELDS = [
    SchemaFieldInput(name="title", type="string", required=True, description="what it is"),
    SchemaFieldInput(name="state", type="string", enum_values=["open", "done"], identity=True),
    SchemaFieldInput(name="score", type="number", min_value=0, max_value=10),
]


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        try:
            yield target
        finally:
            await pg.close_pool()


@pytest.fixture
async def ch(dsn: str) -> AsyncIterator[Any]:
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()


def _schema(org: str, name: str = "ticket", **changes: Any) -> MemorySchemaRegisterInput:
    body = {"org": org, "namespace": NS, "name": name, "fields": FIELDS, "created_by": "ana"}
    return MemorySchemaRegisterInput(**(body | changes))


async def _ch_rows(ch: Any, org: str) -> int:
    row = await ch.query_one(
        "SELECT (SELECT count() FROM loom.memory_schemas WHERE org = {org:String}) "
        "+ (SELECT count() FROM loom.memory_schema_fields WHERE org = {org:String}) AS n",
        params={"org": org},
    )
    return int(row["n"])


async def _ch_newest(ch: Any, org: str) -> list[dict[str, Any]]:
    """The newest ClickHouse row of each schema and field key of `org`."""
    where = "WHERE org = {org:String} ORDER BY ALL"
    return [
        *await ch.query_all(
            f"SELECT * FROM loom.memory_schemas FINAL {where}", params={"org": org}
        ),
        *await ch.query_all(
            f"SELECT * FROM loom.memory_schema_fields FINAL {where}", params={"org": org}
        ),
    ]


async def test_a_schema_reads_back_field_for_field_and_lands_nothing_in_clickhouse(
    ch: Any,
) -> None:
    org = unique_org("schemas-pg")
    text = "a\x00b\ud800c"
    out = await h.handle_memory_schema_register(_schema(org, description=text))

    found = await h._schema_by_name(org, NS, "ticket")
    assert found is not None
    assert {k: v for k, v in found.items() if k != "fields"} == {
        "schema_id": out.schema_id,
        "name": "ticket",
        "description": text,
        "status": "active",
    }
    fields = await h._schema_fields(org, NS, found)
    assert fields == [
        {
            "field_name": "score",
            "field_type": "number",
            "required": False,
            "identity": False,
            "enum_values": [],
            "constraints": '{"max_value":10.0,"min_value":0.0}',
            "description": "",
        },
        {
            "field_name": "state",
            "field_type": "string",
            "required": False,
            "identity": True,
            "enum_values": ["open", "done"],
            "constraints": "{}",
            "description": "",
        },
        {
            "field_name": "title",
            "field_type": "string",
            "required": True,
            "identity": False,
            "enum_values": [],
            "constraints": "{}",
            "description": "what it is",
        },
    ]
    stored = await pg.fetchrow(
        "SELECT version, created_at, created_by, tombstoned_at FROM loom.record_schemas "
        "WHERE org = $1",
        org,
    )
    assert stored["version"] > 0 and stored["tombstoned_at"] is None
    assert json.loads(stored["created_by"]) == "ana"
    assert stored["created_at"] <= datetime.now(UTC)

    listed = await h.handle_memory_schema_list(MemorySchemaListInput(org=org, namespace=NS))
    (summary,) = listed.schemas
    assert (summary.schema_id, summary.description) == (out.schema_id, text)
    assert [(f.name, f.required, f.enum_values) for f in summary.fields] == [
        ("score", False, []),
        ("state", False, ["open", "done"]),
        ("title", True, []),
    ]
    assert summary.fields[0].constraints == {"max_value": 10.0, "min_value": 0.0}

    # A register replaces the name's schema with a new id, whose fields alone are read, and
    # an addition to the schema it replaced writes nothing.
    again = await h.handle_memory_schema_register(_schema(org, fields=FIELDS[:1]))
    assert again.schema_id != out.schema_id
    replaced = await h._schema_by_name(org, NS, "ticket")
    assert replaced is not None and replaced["schema_id"] == again.schema_id
    assert [f["field_name"] for f in replaced["fields"]] == ["title"]
    assert await h.add_schema_fields(org, NS, found, [SchemaFieldInput(name="owner")]) == 0
    replaced = await h._schema_by_name(org, NS, "ticket")
    assert replaced is not None
    assert [f["field_name"] for f in replaced["fields"]] == ["title"]

    rejected = MemorySchemaDecisionInput(org=org, namespace=NS, name="ticket", decision="reject")
    assert (await h.handle_memory_schema_approve(rejected)).updated
    assert (await h._schema_by_name(org, NS, "ticket"))["status"] == "rejected"
    missing = MemorySchemaDecisionInput(org=org, namespace=NS, name="bug", decision="approve")
    assert not (await h.handle_memory_schema_approve(missing)).updated

    with pytest.raises(ValidationError):
        await h.handle_memory_schema_register(_schema(org, name="a\x00b"))
    assert await _ch_rows(ch, org) == 0


async def test_a_register_racing_a_proposal_leaves_the_active_schema(ch: Any) -> None:
    """The register's insert holds the name; the proposal's upsert waits for it, then
    finds the committed active row and writes nothing."""
    org = unique_org("schemas-pg")
    schema = {
        "schema_id": str(uuid.uuid4()),
        "org": org,
        "namespace": NS,
        "name": "ticket",
        "description": "the admin's",
        "status": "active",
        "version": 1,
        "created_by": "admin",
    }
    conn = await asyncpg.connect(settings.pg_dsn)
    try:
        register = conn.transaction()
        await register.start()
        await conn.execute(
            pg_record_schemas._REGISTER,
            *pg_record_schemas._values(schema, [], pg_record_schemas._WRITTEN),
        )
        proposal = asyncio.create_task(
            h.handle_memory_schema_propose(_schema(org, description="the writer's"))
        )
        await asyncio.sleep(0.5)
        assert not proposal.done(), "the proposal waits for the register's insert"
        await register.commit()
        with pytest.raises(HTTPException) as refused:
            await proposal
    finally:
        await conn.close()
    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "SCHEMA_ACTIVE"
    found = await h._schema_by_name(org, NS, "ticket")
    assert found is not None
    assert (found["status"], found["description"]) == ("active", "the admin's")

    # A proposal over a proposed schema replaces it, as a ClickHouse version row does.
    await h.handle_memory_schema_propose(_schema(org, name="bug", description="first"))
    second = await h.handle_memory_schema_propose(_schema(org, name="bug", description="second"))
    found = await h._schema_by_name(org, NS, "bug")
    assert found is not None
    assert (found["schema_id"], found["status"]) == (second.schema_id, "proposed")
    assert await _ch_rows(ch, org) == 0


async def test_concurrent_field_additions_keep_both(ch: Any) -> None:
    """An addition holding the row's lock makes another wait, which then appends to what
    the first committed: neither field is lost, and a name both add is stored once."""
    org = unique_org("schemas-pg")
    await h.handle_memory_schema_register(_schema(org, fields=FIELDS[:1]))
    schema = await h._schema_by_name(org, NS, "ticket")
    assert schema is not None
    key = (org, NS, "ticket", schema["schema_id"])
    conn = await asyncpg.connect(settings.pg_dsn)
    try:
        first = conn.transaction()
        await first.start()
        held = json.loads(await conn.fetchval(pg_record_schemas._LOCK_FIELDS, *key))
        second = asyncio.create_task(
            h.add_schema_fields(
                org, NS, schema, [SchemaFieldInput(name="team"), SchemaFieldInput(name="owner")]
            )
        )
        await asyncio.sleep(0.5)
        assert not second.done(), "the second addition waits for the first's lock"
        owner = {c: "" for c in pg_record_schemas.FIELD_COLUMNS} | {"field_name": "owner"}
        await conn.execute(
            pg_record_schemas._SET_FIELDS,
            *key[:3],
            pg_record_schemas._fields_text([*held, owner]),
        )
        await first.commit()
        assert await second == 1
    finally:
        await conn.close()
    stored = await h._schema_by_name(org, NS, "ticket")
    assert stored is not None
    assert [f["field_name"] for f in stored["fields"]] == ["owner", "team", "title"]


async def test_a_record_write_reads_its_schema_from_postgres(ch: Any) -> None:
    org = unique_org("schemas-pg")
    await h.handle_memory_schema_register(_schema(org, fields=FIELDS[:1]))
    written = await h.handle_memory_record_write(
        MemoryRecordWriteInput(
            org=org,
            namespace=NS,
            schema_name="ticket",
            memory_key="t-1",
            agent="a",
            fields={"title": RecordFieldInput(value="a title")},
        )
    )
    assert written.record_id
    with pytest.raises(HTTPException) as refused:
        await h.handle_memory_record_write(
            MemoryRecordWriteInput(
                org=org,
                namespace=NS,
                schema_name="ticket",
                agent="a",
                fields={"owner": RecordFieldInput(value="x")},
            )
        )
    assert refused.value.detail["code"] == "UNKNOWN_FIELD"
    assert await _ch_rows(ch, org) == 0


async def test_an_export_counts_the_live_schemas_in_postgres(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ClickHouse holds a frozen row of another name, which the count no longer reads."""
    org = unique_org("schemas-pg")
    await h.handle_memory_schema_register(_schema(org))
    await h.handle_memory_schema_propose(_schema(org, name="bug"))
    await ch.insert(
        "loom.memory_schemas",
        [_ch_row(org, "frozen", str(uuid.uuid4()), 1)],
        settings={"async_insert": 0},
    )
    # The export reads the code repositories' head, whose boot step counts as passed: a run
    # of it would rebuild the ClickHouse mirror the rest of the run shares.
    monkeypatch.setattr(mode_steps, "_passed", {pg_code_repos.STEP})

    left = await instance_export._left_behind(ch, [org], {org: [NS]})

    counted = [(r["kind"], r["namespace"], r["n"]) for r in left["rows"] if r["org"] == org]
    assert counted == [("memory_schemas", NS, 2)]


def _ch_row(org: str, name: str, schema_id: str, version: int, **changes: Any) -> dict[str, Any]:
    return {
        "schema_id": schema_id,
        "org": org,
        "namespace": NS,
        "name": name,
        "description": f"{name} at {version}",
        "status": "active",
        "version": version,
        "created_at": datetime(2026, 1, 2, 3, 4, version),
        "created_by": "human:ana",
        "tombstoned_at": None,
    } | changes


def _ch_field(org: str, schema_id: str, name: str, version: int = 1) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": NS,
        "schema_id": schema_id,
        "field_name": name,
        "field_type": "string",
        "required": False,
        "identity": False,
        "enum_values": [],
        "constraints": "{}",
        "description": f"{name} at {version}",
        "version": version,
        "created_at": datetime(2026, 1, 2, 3, 4, version),
        "tombstoned_at": None,
    }


async def test_the_first_boot_copies_each_name_s_newest_row_with_its_fields(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Five names in pages of two, the walk stopped after its first page and resumed: a
    re-registered name keeps its newest schema id's fields alone, a field written twice its
    newest row, a proposed and a tombstoned schema their status, and a name holding a NUL
    stays in ClickHouse alone. Every ClickHouse row stays."""
    org = unique_org("schemas-pg")
    old, new, other, gone, unstorable = (str(uuid.uuid4()) for _ in range(5))
    schemas = [
        _ch_row(org, "a\x00b", unstorable, 1),
        _ch_row(org, "bug", other, 1, status="proposed"),
        _ch_row(org, "old", gone, 1, tombstoned_at=datetime(2026, 1, 3), status="tombstoned"),
        _ch_row(org, "ticket", old, 1),
        _ch_row(org, "ticket", new, 2, description="re-registered"),
        _ch_row(org, "wiki", str(uuid.uuid4()), 1),
    ]
    fields = [
        _ch_field(org, old, "stale"),
        _ch_field(org, new, "title"),
        _ch_field(org, new, "title", 2),
        _ch_field(org, new, "owner"),
        _ch_field(org, other, "summary"),
    ]
    await ch.insert("loom.memory_schemas", schemas, settings={"async_insert": 0})
    await ch.insert("loom.memory_schema_fields", fields, settings={"async_insert": 0})
    newest = await _ch_newest(ch, org)

    monkeypatch.setattr(boot_copies, "PAGE", 2)
    pages = 0
    walk = record_schemas.copy_page

    async def stopped_after_one_page(*a: Any, **k: Any) -> Any:
        nonlocal pages
        pages += 1
        if pages == 2:
            raise ConnectionError("stopped")
        return await walk(*a, **k)

    monkeypatch.setattr(record_schemas, "copy_page", stopped_after_one_page)
    step = record_schemas_boot.mode_step
    with pytest.raises(ConnectionError):
        await mode_steps.run_once(STEP, step(ch, org_deletions.past_batches))
    assert await mode_steps.open_steps([STEP]) == [STEP]
    monkeypatch.setattr(record_schemas, "copy_page", walk)
    await mode_steps.run_once(STEP, step(ch, org_deletions.past_batches))
    assert await mode_steps.open_steps([STEP]) == []
    # A page copied again, as after a stop before the step passed, inserts nothing: a
    # page of one stored row holds the name after the cursor alone.
    monkeypatch.setattr(boot_copies, "PAGE", 1)
    again, _ = await record_schemas.copy_page(json.dumps([org, NS, "old"]), ch=ch)
    assert [r["name"] for r in again] == ["ticket"]
    async with pg.transaction() as conn:
        assert await pg_record_schemas.copy(conn, again) == 0

    copied = await pg.fetch(
        "SELECT name, schema_id::text AS schema_id, description, status, version, created_at, "
        "created_by, tombstoned_at, fields FROM loom.record_schemas WHERE org = $1 ORDER BY name",
        org,
    )
    assert [r["name"] for r in copied] == ["bug", "old", "ticket", "wiki"]
    bug, tombstoned, ticket, wiki = copied
    assert (bug["status"], bug["schema_id"]) == ("proposed", other)
    assert [f["field_name"] for f in json.loads(bug["fields"])] == ["summary"]
    assert tombstoned["tombstoned_at"] == datetime(2026, 1, 3, tzinfo=UTC)
    assert (ticket["schema_id"], ticket["version"]) == (new, 2)
    assert json.loads(ticket["description"]) == "re-registered"
    assert json.loads(ticket["created_by"]) == "human:ana"
    assert ticket["created_at"] == datetime(2026, 1, 2, 3, 4, 2, tzinfo=UTC)
    assert json.loads(ticket["fields"]) == [
        {k: _ch_field(org, new, "owner")[k] for k in pg_record_schemas.FIELD_COLUMNS},
        {k: _ch_field(org, new, "title", 2)[k] for k in pg_record_schemas.FIELD_COLUMNS},
    ]
    assert json.loads(wiki["fields"]) == []

    # The record write reads the copied schema; the one Postgres cannot hold is not there.
    found = await h._schema_by_name(org, NS, "ticket")
    assert found is not None
    assert (found["schema_id"], found["description"], found["status"]) == (
        new,
        "re-registered",
        "active",
    )
    assert [f["field_name"] for f in found["fields"]] == ["owner", "title"]
    assert await h._schema_by_name(org, NS, "a\x00b") is None
    assert await _ch_newest(ch, org) == newest
