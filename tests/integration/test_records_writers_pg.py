"""Record writes under the Postgres authority, on a Postgres database of their own beside
the test ClickHouse: concurrent writes of a key leave one head and one active record in
ClickHouse; a send that fails answers PUBLICATION_PENDING (a decision or kind op's write
and a supersede answer as written) and the publish loop lands it; a job ClickHouse refuses
holds back no other; a NUL in a value is written and one in a key refused; the retirement
keeps the record of a live writer; records with no key are queried from ClickHouse; the
first boot's copy makes each key's newest active record its head, page by page, and closes
the others; and the reconcile after a restore sends a lost head again and closes a record
no head holds, keeping one written beside its reads. A
requirement, hypothesis or experiment key holds a head for each writer, and every write,
closing, copy and repair of one goes by its writer."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from server.core import ch, jobs, mode_steps, pg, pg_lease
from server.core.errors import ValidationError
from server.erasure.domain.scopes import Unfinished
from server.memory.api.models_records import (
    MemoryRecordQueryInput,
    MemoryRecordWriteInput,
    MemorySchemaRegisterInput,
    SchemaFieldInput,
)
from server.memory.app import record_publish, records_boot
from server.memory.app import records as h
from server.memory.store import pg_records, records, records_copy
from server.memory.workers import pg_delivery
from server.settings import settings
from server.workers import pg_publish_jobs as loop
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "team"
NOW = datetime.now(UTC).replace(tzinfo=None, microsecond=0)


@pytest.fixture(autouse=True)
def _needs_clickhouse() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")


@pytest.fixture
async def stores(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(loop, "_partitions", {})
        monkeypatch.setattr(loop, "_after", {})
        client = ch.get_client()
        await client.connect()
        try:
            yield dsn
        finally:
            await client.disconnect()
            await pg.close_pool()


async def _schema(org: str, name: str = "vendor", *, keyed: bool = True) -> None:
    fields = [SchemaFieldInput(name="rating"), SchemaFieldInput(name="note")]
    if keyed:
        fields.insert(0, SchemaFieldInput(name="name", identity=True))
    await h.handle_memory_schema_register(
        MemorySchemaRegisterInput(org=org, namespace=NS, name=name, fields=fields)
    )


def _write(org: str, **fields: Any) -> MemoryRecordWriteInput:
    return MemoryRecordWriteInput(
        org=org,
        namespace=NS,
        schema_name="vendor",
        agent="agent-1",
        fields={k: {"value": v} for k, v in fields.items()},
    )


def _query(ch_client: Any, sql: str, **params: Any) -> list[tuple[Any, ...]]:
    return list(ch_client.query(sql, parameters=params).result_rows)


async def _publish() -> loop.PublishRun:
    return await loop.run(pg_delivery.PUBLISHERS, until=loop.budget_end())


@pytest.mark.parametrize("writers", [2, 3, 8])
async def test_concurrent_writes_of_a_key_leave_one_head_and_one_active_record(
    stores: str, ch_client: Any, writers: int
) -> None:
    org = unique_org("recwrite")
    await _schema(org)
    outs = await asyncio.gather(
        *(
            h.handle_memory_record_write(_write(org, name="Acme", rating=str(n)))
            for n in range(writers)
        )
    )
    (key,) = {o.memory_key for o in outs}
    heads = await pg.fetch(
        "SELECT record_id::text AS rid FROM loom.records WHERE org = $1 AND memory_key = $2",
        org,
        key,
    )
    assert len(heads) == 1
    states = _query(
        ch_client,
        "SELECT toString(record_id), status FROM loom.memory_records FINAL "
        "WHERE org = {org:String} AND memory_key = {key:String}",
        org=org,
        key=key,
    )
    active = [rid for rid, status in states if status == "active"]
    assert active == [heads[0]["rid"]]
    assert sorted(rid for rid, _ in states) == sorted(o.record_id for o in outs)
    # Each write superseded the head it read: the chain names every other record once.
    assert sorted(o.superseded_record_id for o in outs if o.superseded_record_id) == sorted(
        rid for rid, status in states if status == "superseded"
    )
    fields = await pg.fetch(
        "SELECT DISTINCT record_id::text AS rid FROM loom.record_fields WHERE org = $1", org
    )
    assert [f["rid"] for f in fields] == [heads[0]["rid"]]


async def test_a_failed_send_answers_pending_and_the_loop_lands_it(
    stores: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("recwrite")
    await _schema(org)

    async def down(table: str, rows: list[dict[str, Any]]) -> None:
        raise ConnectionError("clickhouse down")

    real = loop.insert
    monkeypatch.setattr(loop, "insert", down)
    monkeypatch.setattr(settings, "pg_delivery_interval_seconds", 0)
    with pytest.raises(pg_lease.PublicationPending) as raised:
        await h.handle_memory_record_write(_write(org, name="Acme", rating="5"))
    rid = raised.value.to_detail()["record_id"]
    head = await pg.fetchval("SELECT record_id::text FROM loom.records WHERE org = $1", org)
    assert head == rid
    monkeypatch.setattr(loop, "insert", real)
    assert (await _publish()).completed == 1
    sent = _query(
        ch_client,
        "SELECT toString(record_id), status FROM loom.memory_records FINAL WHERE org = {org:String}",
        org=org,
    )
    assert sent == [(rid, "active")]


async def test_a_job_clickhouse_refuses_holds_back_no_other_orgs_record(
    stores: str, ch_client: Any
) -> None:
    """A `record.publish` job whose row ClickHouse cannot store, a time before 1970 (which
    the wire refuses, so it is enqueued here directly): the other job of its round lands,
    and the refused one alone waits for its retry."""
    good_org, bad_org = unique_org("recwrite"), unique_org("recwrite")
    good, bad = str(uuid4()), str(uuid4())
    refused = _ch_record(bad_org, bad, "vendor:a", version=1, valid_at=datetime(1900, 1, 1))
    for org, row in (
        (bad_org, refused),
        (good_org, _ch_record(good_org, good, "vendor:a", version=1)),
    ):
        await jobs.enqueue(org, pg_records.KIND, pg_records.encode_payload([row]), namespace=NS)
    run = await _publish()
    assert (run.claimed, run.completed, run.retried) == (2, 1, 1)
    landed = _query(
        ch_client,
        "SELECT toString(record_id) FROM loom.memory_records WHERE org IN {orgs:Array(String)}",
        orgs=[good_org, bad_org],
    )
    assert landed == [(good,)]
    states = await pg.fetch("SELECT org, state FROM loom.jobs WHERE kind = $1", pg_records.KIND)
    assert {r["org"]: r["state"] for r in states} == {good_org: "done", bad_org: "ready"}


async def test_a_nul_in_a_value_is_written_and_one_in_a_key_is_refused(
    stores: str, ch_client: Any
) -> None:
    org = unique_org("recwrite")
    await _schema(org)
    out = await h.handle_memory_record_write(_write(org, name="Acme", note="a\x00b"))
    (stored,) = _query(
        ch_client,
        "SELECT record_json FROM loom.memory_records FINAL WHERE org = {org:String}",
        org=org,
    )
    assert json.loads(stored[0])["note"] == "a\x00b"
    note = await pg.fetchval(
        "SELECT value_string FROM loom.record_fields WHERE org = $1 AND field_name = 'note'", org
    )
    assert json.loads(note) == "a\x00b" and out.record_id
    with pytest.raises(ValidationError):
        await h.handle_memory_record_write(
            _write(org, name="Acme").model_copy(update={"memory_key": "vendor:\x00"})
        )
    assert await pg.fetchval("SELECT count(*) FROM loom.records WHERE org = $1", org) == 1


async def _live_row(
    org: str, key: str, agent: str, memory_type: str, *, status: str = "active"
) -> None:
    mid = uuid4()
    await pg.execute(
        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, version, seq, content_sha256, row) "
        "VALUES ($1, $2, $3, '-', '-', $4, $5, 1, 1, '', $6)",
        org,
        NS,
        agent,
        key,
        mid,
        {"memory_id": str(mid), "version": 1, "memory_type": memory_type, "status": status},
    )


def _build(org: str, key: str, agent: str, schema: str = "decision") -> Any:
    rid = str(uuid4())

    def build(prior: pg_records.Prior | None, version: int) -> pg_records.Written:
        record = {
            "record_id": rid,
            "org": org,
            "namespace": NS,
            "schema_id": str(UUID(int=7)),
            "schema_name": schema,
            "memory_key": key,
            "memory_id": None,
            "identity_agent": agent,
            "user_id": "-",
            "session_id": "-",
            "record_json": "{}",
            "status": "active",
            "valid_at": None,
            "valid_to": None,
            "version": version,
            "created_at": NOW,
            "updated_at": NOW,
            "tombstoned_at": None,
        }
        return pg_records.Written(record, [], [])

    return build


async def _decision(
    org: str, key: str, agent: str, *, live_writer: bool = False, schema: str = "decision"
) -> None:
    job, _, _ = await pg_records.write(
        _build(org, key, agent, schema),
        org=org,
        namespace=NS,
        schema_name=schema,
        memory_key=key,
        writer=(agent, "-", "-"),
        close_at=NOW,
        now=NOW,
        retire_unless_live=live_writer,
    )
    await record_publish.send_held(job)


def _statuses(ch_client: Any, org: str) -> dict[str, list[str]]:
    rows = _query(
        ch_client,
        "SELECT memory_key, status FROM loom.memory_records FINAL WHERE org = {org:String} "
        "ORDER BY memory_key, version",
        org=org,
    )
    out: dict[str, list[str]] = {}
    for key, status in rows:
        out.setdefault(key, []).append(status)
    return out


async def test_a_retirement_keeps_the_record_of_a_live_writer_and_retires_the_rest(
    stores: str, ch_client: Any
) -> None:
    org = unique_org("recwrite")
    await _live_row(org, "decision:kept", "w1", "decision")
    await _live_row(org, "decision:typed", "w3", "hypothesis")  # live, of another kind
    for key, agent in (("decision:kept", "w1"), ("decision:gone", "w2"), ("decision:typed", "w3")):
        await _decision(org, key, agent)
    cleared: list[bool] = []

    async def then(conn: Any) -> None:
        cleared.append(True)

    keys = ["decision:kept", "decision:gone", "decision:typed", "decision:\x00"]
    job = await pg_records.retire(
        org, NS, kind="decision", schema_name="decision", keys=keys, then=then
    )
    assert cleared == [True] and job is not None
    await record_publish.send_held(job)
    left = await pg.fetch("SELECT memory_key FROM loom.records WHERE org = $1", org)
    assert [r["memory_key"] for r in left] == ["decision:kept"]
    assert _statuses(ch_client, org) == {
        "decision:gone": ["tombstoned"],
        "decision:kept": ["active"],
        "decision:typed": ["tombstoned"],
    }


async def test_a_decision_written_after_its_rows_delete_keeps_no_head(
    stores: str, ch_client: Any
) -> None:
    org = unique_org("recwrite")
    await _live_row(org, "decision:live", "w1", "decision")
    await _decision(org, "decision:live", "w1", live_writer=True)
    await _decision(org, "decision:deleted", "w2", live_writer=True)
    left = await pg.fetch("SELECT memory_key FROM loom.records WHERE org = $1", org)
    assert [r["memory_key"] for r in left] == ["decision:live"]
    assert _statuses(ch_client, org) == {
        "decision:deleted": ["tombstoned"],
        "decision:live": ["active"],
    }


# ---------------------------------------------------------------- one head a writer

HYP = "hyp:warm-cache"


async def _kind_schema(org: str, kind: str) -> None:
    from server.memory.app.kind_records import ensure_kind_schema
    from server.memory.domain.record_kinds import KINDS

    await ensure_kind_schema(org, NS, KINDS[kind])


def _hypothesis(org: str, agent: str, claim: str) -> MemoryRecordWriteInput:
    return MemoryRecordWriteInput(
        org=org,
        namespace=NS,
        schema_name="hypothesis",
        memory_key=HYP,
        agent=agent,
        fields={"name": {"value": "warm cache"}, "claim": {"value": claim}},
    )


async def _heads(org: str) -> list[tuple[str, str, str]]:
    rows = await pg.fetch(
        "SELECT memory_key, identity_agent, record_id::text AS rid FROM loom.records "
        "WHERE org = $1 ORDER BY memory_key, identity_agent",
        org,
    )
    return [(r["memory_key"], r["identity_agent"], r["rid"]) for r in rows]


def _states(ch_client: Any, org: str) -> dict[str, str]:
    return dict(
        _query(
            ch_client,
            "SELECT toString(record_id), status FROM loom.memory_records FINAL "
            "WHERE org = {org:String}",
            org=org,
        )
    )


async def test_two_writers_hypotheses_on_one_key_keep_a_head_and_an_active_record_each(
    stores: str, ch_client: Any
) -> None:
    """A hypothesis is its writer's own, as under ClickHouse alone
    (tests/integration/test_kind_records.py): a second writer's record of the key
    supersedes nothing, and a writer's next record supersedes its own alone."""
    org = unique_org("recwriters")
    await _kind_schema(org, "hypothesis")
    first = await h.handle_memory_record_write(_hypothesis(org, "w1", "one"))
    second = await h.handle_memory_record_write(_hypothesis(org, "w2", "two"))
    assert second.superseded_record_id == ""
    again = await h.handle_memory_record_write(_hypothesis(org, "w1", "three"))
    assert again.superseded_record_id == first.record_id
    assert await _heads(org) == [(HYP, "w1", again.record_id), (HYP, "w2", second.record_id)]
    assert _states(ch_client, org) == {
        first.record_id: "superseded",
        second.record_id: "active",
        again.record_id: "active",
    }
    for agent, rid in (("w1", again.record_id), ("w2", second.record_id)):
        held = await records.active_record(org, NS, "hypothesis", HYP, identity=(agent, "-", "-"))
        assert held is not None and held.record_id == rid


async def test_a_writers_stated_status_is_kept_from_its_own_head_in_the_write(
    stores: str, ch_client: Any
) -> None:
    """The status a writer stated rides its next record, read from its own head in the
    write's transaction; another writer's record of the key keeps none of it."""
    org = unique_org("recwriters")
    await _kind_schema(org, "hypothesis")
    first = await h.handle_memory_record_write(_hypothesis(org, "w1", "one"))
    stated = {"stated_status": "refuted", "stated_at": "2026-01-01T00:00:00+00:00"}
    await pg.execute(
        "UPDATE loom.records SET record_json = $2 WHERE org = $1",
        org,
        json.dumps({"name": "warm cache", "claim": "one", **stated}, sort_keys=True),
    )
    mine = await h.handle_memory_record_write(_hypothesis(org, "w1", "two"))
    theirs = await h.handle_memory_record_write(_hypothesis(org, "w2", "three"))
    assert mine.superseded_record_id == first.record_id
    kept = json.loads(
        await pg.fetchval(
            "SELECT record_json FROM loom.records WHERE org = $1 AND identity_agent = 'w1'", org
        )
    )
    assert kept["stated_status"] == "refuted" and kept["claim"] == "two"
    other = json.loads(
        await pg.fetchval(
            "SELECT record_json FROM loom.records WHERE record_id = $1::uuid", theirs.record_id
        )
    )
    assert "stated_status" not in other


async def test_a_kind_record_written_after_its_writers_row_went_keeps_no_head(
    stores: str, ch_client: Any
) -> None:
    """The kind ops' record write checks its writer's row in its own transaction
    (`retire_unless_live`): a writer whose row is gone gets no head and a retired record,
    which the write says, and the other writer's head of the key stays."""
    org = unique_org("recwriters")
    await _kind_schema(org, "hypothesis")
    await _live_row(org, HYP, "w1", "hypothesis")
    kept = await h.write_record(_hypothesis(org, "w1", "one"), retire_unless_live=True)
    gone = await h.write_record(_hypothesis(org, "w2", "two"), retire_unless_live=True)
    assert await _heads(org) == [(HYP, "w1", kept.record_id)]
    assert _states(ch_client, org) == {kept.record_id: "active", gone.record_id: "tombstoned"}
    assert (kept._retired, gone._retired) == (False, True)


async def test_a_kind_rows_failed_send_answers_its_record_and_the_loop_lands_it(
    stores: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision's or kind op's record write (`raise_pending` False) answers the record it
    committed when its send fails, so the op's steps after it still run; the publish loop
    lands it."""
    org = unique_org("recwriters")
    await _kind_schema(org, "hypothesis")
    await _live_row(org, HYP, "w1", "hypothesis")

    async def down(table: str, rows: list[dict[str, Any]]) -> None:
        raise ConnectionError("clickhouse down")

    real = loop.insert
    monkeypatch.setattr(loop, "insert", down)
    monkeypatch.setattr(settings, "pg_delivery_interval_seconds", 0)
    out = await h.write_record(
        _hypothesis(org, "w1", "one"), retire_unless_live=True, raise_pending=False
    )
    assert await _heads(org) == [(HYP, "w1", out.record_id)]
    monkeypatch.setattr(loop, "insert", real)
    assert (await _publish()).completed == 1
    assert _states(ch_client, org) == {out.record_id: "active"}


async def test_a_supersede_closes_the_heads_of_rows_that_no_longer_stand(
    stores: str, ch_client: Any
) -> None:
    """decision.record's supersede under Postgres (`record_publish.retire`): the head of a
    decision whose row was superseded goes, closed as superseded in ClickHouse, and the
    head of one whose row still stands stays."""
    org = unique_org("recwriters")
    await _live_row(org, "decision:old", "w1", "decision", status="superseded")
    await _live_row(org, "decision:kept", "w2", "decision")
    await _decision(org, "decision:old", "w1")
    await _decision(org, "decision:kept", "w2")
    await record_publish.retire(
        org, NS, ["decision:old", "decision:kept"], kind="decision", status="superseded"
    )
    assert [k for k, _, _ in await _heads(org)] == ["decision:kept"]
    assert _statuses(ch_client, org) == {
        "decision:kept": ["active"],
        "decision:old": ["superseded"],
    }
    tombstoned = _query(
        ch_client,
        "SELECT count() FROM loom.memory_records FINAL WHERE org = {org:String} "
        "AND tombstoned_at IS NOT NULL",
        org=org,
    )
    assert tombstoned == [(0,)]


async def test_a_supersede_whose_send_fails_is_left_to_the_loop(
    stores: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The supersede is committed when its send fails: decision.record goes on to answer,
    and the publish loop closes the record in ClickHouse."""
    org = unique_org("recwriters")
    await _live_row(org, "decision:old", "w1", "decision", status="superseded")
    await _decision(org, "decision:old", "w1")

    async def down(table: str, rows: list[dict[str, Any]]) -> None:
        raise ConnectionError("clickhouse down")

    real = loop.insert
    monkeypatch.setattr(loop, "insert", down)
    monkeypatch.setattr(settings, "pg_delivery_interval_seconds", 0)
    await record_publish.retire(org, NS, ["decision:old"], kind="decision", status="superseded")
    assert await _heads(org) == []
    monkeypatch.setattr(loop, "insert", real)
    assert (await _publish()).completed == 1
    assert _statuses(ch_client, org) == {"decision:old": ["superseded"]}


async def test_a_restored_projection_closes_the_records_of_writers_with_no_head(
    stores: str, ch_client: Any
) -> None:
    """The restore backlog's retirement under Postgres (`records.tombstone_kind_records`):
    a writer that holds the key's head keeps its active record, and a record the restore
    brought back whose writer holds none is retired."""
    from server.memory.store import next_version

    org = unique_org("recwriters")
    await _decision(org, HYP, "w1", schema="hypothesis")
    restored = str(uuid4())
    row = _ch_record(org, restored, HYP, version=1, schema_name="hypothesis", identity_agent="w2")
    await _insert(ch_client, "loom.memory_records", [row])
    client = ch.get_client()
    await records.tombstone_kind_records(
        org, NS, [HYP], schema="hypothesis", version=next_version(), ch=client
    )
    (head,) = await _heads(org)
    assert _states(ch_client, org) == {head[2]: "active", restored: "tombstoned"}


async def test_records_with_no_key_are_queried_from_clickhouse(stores: str, ch_client: Any) -> None:
    org = unique_org("recwrite")
    await _schema(org, keyed=False)
    written = [
        (await h.handle_memory_record_write(_write(org, rating=str(n)))).record_id
        for n in range(10)
    ]
    await _schema(org, "keyed")
    keyed = await h.handle_memory_record_write(
        _write(org, name="Acme").model_copy(update={"schema_name": "keyed"})
    )
    assert await pg.fetchval("SELECT count(*) FROM loom.records WHERE org = $1", org) == 1
    out = await h.handle_memory_record_query(
        MemoryRecordQueryInput(org=org, namespace=NS, schema_name="vendor", limit=50)
    )
    assert sorted(r.record_id for r in out.rows) == sorted(written)
    assert all(r.field_states.get("rating") == "value" for r in out.rows)
    out = await h.handle_memory_record_query(
        MemoryRecordQueryInput(org=org, namespace=NS, schema_name="keyed")
    )
    assert [r.record_id for r in out.rows] == [keyed.record_id]


# ---------------------------------------------------------------- the first boot's copy


def _ch_record(org: str, rid: str, key: str, *, version: int, **over: Any) -> dict[str, Any]:
    row = {
        "record_id": rid,
        "org": org,
        "namespace": NS,
        "schema_id": str(UUID(int=7)),
        "schema_name": "vendor",
        "memory_key": key,
        "memory_id": None,
        "identity_agent": "agent-1",
        "user_id": "u1",
        "session_id": "-",
        "record_json": json.dumps({"v": version}),
        "status": "active",
        "valid_at": NOW,
        "valid_to": None,
        "version": version,
        "created_at": NOW,
        "updated_at": NOW,
        "tombstoned_at": None,
    }
    return row | over


def _ch_field(org: str, rid: str, name: str) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": NS,
        "schema_name": "vendor",
        "record_id": rid,
        "field_name": name,
        "field_type": "string",
        "value_string": "x",
        "value_number": 0.0,
        "value_bool": False,
        "value_state": "value",
        "evidence_id": None,
        "version": 1,
        "created_at": NOW,
        "tombstoned_at": None,
    }


def _only(org: str, page: Any) -> Any:
    """The copy's page read limited to the test's org: the shared ClickHouse holds other
    tests' records, which this database must not close."""

    async def read(after: Any, *, ch: Any) -> Any:
        rows, last = await page(after, limit=3, ch=ch)
        return [r for r in rows if r["org"] == org], last

    return read


async def _insert(ch_client: Any, table: str, rows: list[dict[str, Any]]) -> None:
    columns = list(rows[0])
    ids = ("record_id", "schema_id")
    data = [[UUID(r[c]) if c in ids else r[c] for c in columns] for r in rows]
    ch_client.insert(table, data, column_names=columns)


async def test_the_first_boot_copies_each_keys_newest_active_record_page_by_page(
    stores: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("reccopy")
    older, newest, single = str(uuid4()), str(uuid4()), str(uuid4())
    rows = [
        _ch_record(org, older, "vendor:a", version=1),
        _ch_record(org, newest, "vendor:a", version=2),
        _ch_record(org, single, "vendor:b", version=1),
        _ch_record(org, single, "vendor:b", version=2, status="superseded"),
    ]
    rows[3]["record_id"] = str(uuid4())  # a closed record of the key, never a head
    # Records with no key and superseded versions the pages skip.
    rows += [_ch_record(org, str(uuid4()), "", version=1) for _ in range(20)]
    rows += [
        _ch_record(org, str(uuid4()), f"vendor:c{n}", version=1, status="superseded")
        for n in range(10)
    ]
    rows.append(_ch_record(org, str(uuid4()), "vendor:\x00", version=1))
    await _insert(ch_client, "loom.memory_records", rows)
    await _insert(
        ch_client,
        "loom.memory_record_fields",
        [_ch_field(org, rid, n) for rid in (older, newest, single) for n in ("a", "b")],
    )
    monkeypatch.setattr(records_copy, "copy_heads_page", _only(org, records_copy.copy_heads_page))
    monkeypatch.setattr(records_copy, "copy_fields_page", _only(org, records_copy.copy_fields_page))
    client = ch.get_client()
    for name, make in records_boot.STEPS.items():
        await mode_steps.run_once(name, make(client, Unfinished()))
    heads = await pg.fetch(
        "SELECT memory_key, record_id::text AS rid FROM loom.records WHERE org = $1 "
        "ORDER BY memory_key",
        org,
    )
    assert [(r["memory_key"], r["rid"]) for r in heads] == [
        ("vendor:a", newest),
        ("vendor:b", single),
    ]
    fields = await pg.fetch(
        "SELECT record_id::text AS rid, count(*) AS n FROM loom.record_fields WHERE org = $1 "
        "GROUP BY 1 ORDER BY 1",
        org,
    )
    assert {r["rid"]: r["n"] for r in fields} == {newest: 2, single: 2}
    assert (await _publish()).completed == 1
    closed = _query(
        ch_client,
        "SELECT status FROM loom.memory_records FINAL WHERE org = {org:String} "
        "AND record_id = {rid:UUID}",
        org=org,
        rid=older,
    )
    assert closed == [("superseded",)]


async def test_the_first_boot_copies_a_head_for_each_writer_of_a_hypothesis_key(
    stores: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two writers' active hypotheses of one key are two heads, each writer's newest; a
    decision key's two writers' active records are one head, the newest, and the other
    record is closed."""
    org = unique_org("reccopy")
    old, mine, theirs = str(uuid4()), str(uuid4()), str(uuid4())
    first, last = str(uuid4()), str(uuid4())
    hyp = {"schema_name": "hypothesis"}
    rows = [
        _ch_record(org, old, HYP, version=1, identity_agent="w1", **hyp),
        _ch_record(org, mine, HYP, version=3, identity_agent="w1", **hyp),
        _ch_record(org, theirs, HYP, version=2, identity_agent="w2", **hyp),
        _ch_record(
            org, first, "decision:a", version=1, identity_agent="w1", schema_name="decision"
        ),
        _ch_record(org, last, "decision:a", version=2, identity_agent="w2", schema_name="decision"),
    ]
    await _insert(ch_client, "loom.memory_records", rows)
    monkeypatch.setattr(records_copy, "copy_heads_page", _only(org, records_copy.copy_heads_page))
    monkeypatch.setattr(records_copy, "copy_fields_page", _only(org, records_copy.copy_fields_page))
    client = ch.get_client()
    for name, make in records_boot.STEPS.items():
        await mode_steps.run_once(name, make(client, Unfinished()))
    assert await _heads(org) == [
        ("decision:a", "w2", last),
        (HYP, "w1", mine),
        (HYP, "w2", theirs),
    ]
    run = await _publish()  # a ready job for each page that closed a record
    assert run.completed == run.claimed > 0 and run.retried == 0
    assert _states(ch_client, org) == {
        old: "superseded",
        mine: "active",
        theirs: "active",
        first: "superseded",
        last: "active",
    }


async def _reconciles_only(org: str, monkeypatch: pytest.MonkeyPatch) -> datetime:
    """The copy steps passed and the reconcile's key reads kept to `org`; returns the time
    it reconciles from."""
    for name in records_boot.STEPS:
        await pg.execute(
            "INSERT INTO loom.mode_step_passes (step, passed_at) VALUES ($1, now())", name
        )
    real_pg, real_ch = records_copy.head_keys_since, records_copy.projection_keys_since

    async def pg_keys(after: datetime) -> Any:
        return [k for k in await real_pg(after) if k[0] == org]

    async def ch_keys(after: datetime, *, ch: Any) -> Any:
        return [k for k in await real_ch(after, ch=ch) if k[0] == org]

    monkeypatch.setattr(records_copy, "head_keys_since", pg_keys)
    monkeypatch.setattr(records_copy, "projection_keys_since", ch_keys)
    return datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)


async def test_the_reconcile_sends_a_lost_head_again_and_closes_a_record_no_head_holds(
    stores: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("recrestore")
    await _schema(org)
    kept = await h.handle_memory_record_write(_write(org, name="Acme", rating="5"))
    # A restore of ClickHouse to before the write: its record is gone from the projection.
    ch_client.command(
        "DELETE FROM loom.memory_records WHERE org = {org:String}", parameters={"org": org}
    )
    orphan = str(uuid4())
    await _insert(
        ch_client, "loom.memory_records", [_ch_record(org, orphan, "vendor:old", version=1)]
    )
    after = await _reconciles_only(org, monkeypatch)
    client = ch.get_client()
    assert await records_boot.reconcile_after_restore(after, apply=False, ch=client) == (1, 1)
    assert await records_boot.reconcile_after_restore(after, apply=True, ch=client) == (1, 1)
    assert (await _publish()).completed == 1
    states = _query(
        ch_client,
        "SELECT toString(record_id), status FROM loom.memory_records FINAL "
        "WHERE org = {org:String} ORDER BY 1",
        org=org,
    )
    assert sorted(states) == sorted([(kept.record_id, "active"), (orphan, "tombstoned")])
    # Done once: the projection holds the heads.
    assert await records_boot.reconcile_after_restore(after, apply=False, ch=client) == (0, 0)


async def test_the_reconcile_keeps_a_record_written_between_its_reads(
    stores: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that commits and sends between the reconcile's read of the heads and its
    read of the projection: the closing decided from the two reads finds the key's head
    moved under the key's lock and is dropped, so the key keeps its active record."""
    org = unique_org("recrestore")
    await _schema(org)
    await h.handle_memory_record_write(_write(org, name="Acme", rating="4"))
    after = await _reconciles_only(org, monkeypatch)
    real = records_copy.projection_of_keys
    written: list[Any] = []

    async def after_a_write(*a: Any, **k: Any) -> Any:
        if not written:
            written.append(await h.handle_memory_record_write(_write(org, name="Acme", rating="5")))
        return await real(*a, **k)

    monkeypatch.setattr(records_copy, "projection_of_keys", after_a_write)
    client = ch.get_client()
    assert await records_boot.reconcile_after_restore(after, apply=True, ch=client) == (0, 0)
    await _publish()
    active = _query(
        ch_client,
        "SELECT toString(record_id) FROM loom.memory_records FINAL "
        "WHERE org = {org:String} AND status = 'active'",
        org=org,
    )
    assert active == [(written[0].record_id,)]


async def test_the_reconcile_makes_each_writers_head_the_active_record_of_its_key(
    stores: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a restore of ClickHouse two writers' hypothesis heads of one key are sent
    again, a third writer's record with no head is retired, and a writer's record its head
    replaced is superseded."""
    org = unique_org("recrestore")
    await _kind_schema(org, "hypothesis")
    w1 = await h.handle_memory_record_write(_hypothesis(org, "w1", "one"))
    w2 = await h.handle_memory_record_write(_hypothesis(org, "w2", "two"))
    ch_client.command(
        "DELETE FROM loom.memory_records WHERE org = {org:String}", parameters={"org": org}
    )
    orphan, replaced = str(uuid4()), str(uuid4())
    hyp = {"schema_name": "hypothesis", "user_id": "-"}
    await _insert(
        ch_client,
        "loom.memory_records",
        [
            _ch_record(org, orphan, HYP, version=1, identity_agent="w3", **hyp),
            _ch_record(org, replaced, HYP, version=1, identity_agent="w1", **hyp),
        ],
    )
    after = await _reconciles_only(org, monkeypatch)
    client = ch.get_client()
    assert await records_boot.reconcile_after_restore(after, apply=False, ch=client) == (2, 2)
    assert await records_boot.reconcile_after_restore(after, apply=True, ch=client) == (2, 2)
    assert (await _publish()).completed == 1
    assert _states(ch_client, org) == {
        w1.record_id: "active",
        w2.record_id: "active",
        orphan: "tombstoned",
        replaced: "superseded",
    }
    assert await records_boot.reconcile_after_restore(after, apply=False, ch=client) == (0, 0)
