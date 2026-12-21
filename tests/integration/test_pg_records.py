"""The records head on a Postgres database of its own beside the test ClickHouse: a
`record.publish` job lands its rows in the three record projections field for field and
a resend collapses; the erasure step deletes a scope's heads a page at a time with their
field rows under their keys' record locks and marks itself once; a user erasure of a
shared job takes the user's record and its half of a conflict; a redaction and the
decision purge delete heads and scrub the jobs' copies under the record lock, waiting out
a send in flight but not a job its writer ended; the record locks go in one order
whatever the order given; and the residue census counts heads and field rows."""

from __future__ import annotations

import asyncio
import json
import math
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import pytest

from server.core import ch, jobs, pg
from server.erasure.store import steps_pg
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store import pg_records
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
        # A pool an earlier test left open still points at its database.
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


def _record(org: str, rid: str, user_id: str, **over: Any) -> dict[str, Any]:
    row = {
        "record_id": rid,
        "org": org,
        "namespace": NS,
        "schema_id": str(UUID(int=7)),
        "schema_name": "vendor",
        "memory_key": "vendor:acme",
        "memory_id": None,
        "identity_agent": "agent-1",
        "user_id": user_id,
        "session_id": "-",
        "record_json": json.dumps({"name": "Acme", "note": "a\x00b"}),
        "status": "active",
        "valid_at": NOW,
        "valid_to": None,
        "version": 2,
        "created_at": NOW,
        "updated_at": NOW,
        "tombstoned_at": None,
    }
    return row | over


def _field(org: str, rid: str, name: str, **over: Any) -> dict[str, Any]:
    row = {
        "org": org,
        "namespace": NS,
        "schema_name": "vendor",
        "record_id": rid,
        "field_name": name,
        "field_type": "number",
        "value_string": "",
        "value_number": 4.5,
        "value_bool": False,
        "value_state": "value",
        "evidence_id": None,
        "version": 2,
        "created_at": NOW,
        "tombstoned_at": None,
    }
    return row | over


def _conflict(org: str, prior: str, new: str) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": NS,
        "schema_name": "vendor",
        "memory_key": "vendor:acme",
        "field_name": "rating",
        "prior_value": '"the prior writer\'s rating"',
        "incoming_value": "4.5",
        "prior_record_id": prior,
        "incoming_record_id": new,
        "prior_memory_id": None,
        "incoming_memory_id": None,
        "detected_at": NOW,
        "resolved_at": None,
        "version": 2,
        "tombstoned_at": None,
    }


def _commit(org: str) -> tuple[str, str, dict[str, Any], list[dict[str, Any]]]:
    """A commit of u2's record over u1's: the closed prior version, the new record, its
    fields and one conflict, as their payload; returns the ids, the payload and the rows."""
    prior, new = str(uuid4()), str(uuid4())
    records = [
        _record(org, prior, "u1", status="superseded", valid_to=NOW),
        _record(org, new, "u2"),
    ]
    fields = [
        _field(org, new, "rating"),
        _field(org, new, "score", value_number=math.inf),
        _field(org, new, "label", field_type="string", value_string='"x\x00y"', value_number=0.0),
    ]
    conflicts = [_conflict(org, prior, new)]
    payload = pg_records.encode_payload(records, fields, conflicts)
    return prior, new, payload, [*records, *fields, *conflicts]


async def _publish() -> loop.PublishRun:
    return await loop.run(pg_delivery.PUBLISHERS, until=loop.budget_end())


def _rows(ch_client: Any, table: str, org: str, columns: list[str]) -> list[dict[str, Any]]:
    result = ch_client.query(
        f"SELECT {', '.join(columns)} FROM {table} FINAL WHERE org = {{org:String}} "
        "ORDER BY tuple(*)",
        parameters={"org": org},
    )
    return [dict(zip(result.column_names, row, strict=True)) for row in result.result_rows]


def _same(stored: dict[str, Any], written: dict[str, Any]) -> None:
    for col, want in written.items():
        got = stored[col]
        if isinstance(got, UUID):
            got = str(got)
        if isinstance(got, datetime):
            got = got.replace(tzinfo=None)
        if isinstance(want, float) and math.isinf(want):
            assert math.isinf(got) and (got > 0) == (want > 0), col
        else:
            assert got == want, col


async def test_a_record_job_lands_its_rows_field_for_field_and_a_resend_collapses(
    stores: str, ch_client: Any
) -> None:
    org = unique_org("records")
    prior, new, payload, written = _commit(org)
    await jobs.enqueue(org, pg_records.KIND, payload, namespace=NS)
    run = await _publish()
    assert (run.claimed, run.completed, run.retried) == (1, 1, 0)

    records = written[:2]
    stored = _rows(ch_client, pg_records.RECORDS, org, list(records[0]))
    assert sorted(r["record_id"] for r in records) == sorted(str(r["record_id"]) for r in stored)
    by_id = {str(r["record_id"]): r for r in stored}
    for row in records:
        _same(by_id[row["record_id"]], row)
    fields = written[2:5]
    stored = _rows(ch_client, pg_records.FIELDS, org, list(fields[0]))
    by_name = {r["field_name"]: r for r in stored}
    assert set(by_name) == {"rating", "score", "label"}
    for row in fields:
        _same(by_name[row["field_name"]], row)
    (conflict,) = _rows(ch_client, pg_records.CONFLICTS, org, list(written[5]))
    _same(conflict, written[5])
    # The version mirror takes each record's version from the projection.
    versions = ch_client.query(
        "SELECT toString(record_id), version FROM loom.memory_record_versions FINAL "
        "WHERE org = {org:String} ORDER BY 1",
        parameters={"org": org},
    ).result_rows
    assert sorted(versions) == sorted([(prior, 2), (new, 2)])

    # A resend of the same rows leaves one row a version in every table.
    await jobs.enqueue(org, pg_records.KIND, payload, namespace=NS)
    assert (await _publish()).completed == 1
    for table in (pg_records.RECORDS, pg_records.FIELDS, pg_records.CONFLICTS):
        n = ch_client.query(
            f"SELECT count() FROM {table} FINAL WHERE org = {{org:String}}",
            parameters={"org": org},
        ).result_rows[0][0]
        assert n == {pg_records.RECORDS: 2, pg_records.FIELDS: 3, pg_records.CONFLICTS: 1}[table]


async def test_a_user_erasure_takes_the_users_record_and_its_half_of_a_conflict(
    stores: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """u1 wrote the prior record, u2 the new one: the job names both, so u1's erasure
    keeps it and scrubs u1's entry, with the prior value. The loop then sends u2's
    record and fields, and no conflict row, which would quote u1's value."""
    waited: list[list[float]] = []

    async def wait_out(leases: list[float]) -> None:
        waited.append(leases)

    monkeypatch.setattr(pg, "wait_out", wait_out)
    org = unique_org("records")
    prior, new, payload, _ = _commit(org)
    job = await jobs.enqueue(org, pg_records.KIND, payload, namespace=NS)
    await steps_pg.delete_pg_cell_jobs_by_user(org, "u1")
    stored = await pg.fetchval("SELECT payload::text FROM loom.jobs WHERE org = $1", org)
    # The new record's half of the conflict names the prior record by id alone.
    assert "the prior writer" not in stored
    assert list(json.loads(stored)["memories"][NS]) == ["u2"]
    assert await pg.fetchval("SELECT count(*) FROM loom.jobs WHERE id = $1", job) == 1
    assert (await _publish()).completed == 1
    sent = ch_client.query(
        "SELECT toString(record_id) FROM loom.memory_records WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    assert sent == [(new,)]
    conflicts = ch_client.query(
        "SELECT count() FROM loom.memory_record_conflicts WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows[0][0]
    assert conflicts == 0


async def _head(
    org: str,
    key: str,
    *,
    user_id: str = "u1",
    namespace: str = NS,
    schema_name: str = "vendor",
    agent: str = "agent-1",
    session_id: str = "-",
) -> str:
    """A head with two field rows; returns its record id."""
    rid = uuid4()
    await pg.execute(
        "INSERT INTO loom.records (org, namespace, schema_name, memory_key, record_id, "
        "schema_id, identity_agent, user_id, session_id, record_json, created_at, updated_at, "
        "version) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, '{}', now(), now(), 1)",
        org,
        namespace,
        schema_name,
        key,
        rid,
        UUID(int=7),
        agent,
        user_id,
        session_id,
    )
    for name in ("a", "b"):
        await pg.execute(
            "INSERT INTO loom.record_fields (org, namespace, record_id, field_name, field_type) "
            "VALUES ($1, $2, $3, $4, 'string')",
            org,
            namespace,
            rid,
            name,
        )
    return str(rid)


async def _count(table: str, org: str) -> int:
    return int(await pg.fetchval(f"SELECT count(*) FROM {table} WHERE org = $1", org))


async def test_the_erasure_step_deletes_a_scopes_heads_page_by_page_and_marks_once(
    stores: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    marks: list[str] = []

    async def mark(conn: Any, org: str) -> None:
        marks.append(org)

    monkeypatch.setattr(steps_pg, "_mark_step", mark)
    monkeypatch.setattr(settings, "pg_erasure_page_rows", 2)
    org = unique_org("records")
    for n in range(5):
        await _head(org, f"k{n}")
    await _head(org, "kept", namespace="other")
    residue = await steps_pg.pg_residue(org, "namespace", [NS])
    assert (residue["pg:loom.records"], residue["pg:loom.record_fields"]) == (5, 10)

    assert await steps_pg.delete_pg_records_by_namespace(org, [NS]) == 5
    assert marks == [org]
    assert (await _count("loom.records", org), await _count("loom.record_fields", org)) == (1, 2)
    residue = await steps_pg.pg_residue(org, "namespace", [NS])
    assert (residue["pg:loom.records"], residue["pg:loom.record_fields"]) == (0, 0)


async def test_a_user_scope_deletes_the_users_heads_in_every_namespace(
    stores: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "pg_erasure_page_rows", 2)
    org = unique_org("records")
    for namespace in ("a", "b", "c"):
        await _head(org, "k", namespace=namespace, user_id="gone")
    kept = await _head(org, "k", namespace="d", user_id="stays")
    residue = await steps_pg.pg_residue(org, "user_id", "gone")
    assert (residue["pg:loom.records"], residue["pg:loom.record_fields"]) == (3, 6)
    assert await steps_pg.delete_pg_records_by_user(org, "gone") == 3
    left = await pg.fetch("SELECT record_id::text AS rid FROM loom.records WHERE org = $1", org)
    assert [r["rid"] for r in left] == [kept]
    residue = await steps_pg.pg_residue(org, "user_id", "gone")
    assert (residue["pg:loom.records"], residue["pg:loom.record_fields"]) == (0, 0)


async def test_the_erasure_page_waits_for_a_writer_holding_a_keys_record_lock(
    stores: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer that read the user's head under the key's record lock commits before the
    page deletes: the head it wrote, another user's, stays, and the page deletes only the
    heads still in its scope. Its job, carrying the user's closed version, is then the jobs
    step's to fence."""
    monkeypatch.setattr(settings, "pg_erasure_page_rows", 10)
    org = unique_org("records")
    await _head(org, "k", user_id="gone")
    await _head(org, "j", user_id="gone")
    # A session outside the pool's places, which a CI run caps at one.
    writer = await asyncpg.connect(stores)
    try:
        async with writer.transaction():
            await pg_records.lock_keys(writer, org, NS, [("vendor", "k")])
            erasing = asyncio.create_task(steps_pg.delete_pg_records_by_user(org, "gone"))
            await asyncio.sleep(1)
            assert not erasing.done(), "the page deleted a head whose writer held the lock"
            await writer.execute(
                "DELETE FROM loom.records WHERE org = $1 AND memory_key = 'k'", org
            )
            await writer.execute(
                "INSERT INTO loom.records (org, namespace, schema_name, memory_key, record_id, "
                "schema_id, identity_agent, user_id, session_id, record_json, created_at, "
                "updated_at, version) VALUES ($1, $2, 'vendor', 'k', $3, $4, 'agent-1', "
                "'stays', '-', '{}', now(), now(), 2)",
                org,
                NS,
                uuid4(),
                UUID(int=7),
            )
        assert await asyncio.wait_for(erasing, 10) == 1
    finally:
        await writer.close()
    left = await pg.fetch("SELECT memory_key, user_id FROM loom.records WHERE org = $1", org)
    assert [(r["memory_key"], r["user_id"]) for r in left] == [("k", "stays")]


async def test_a_redaction_deletes_a_pending_record_and_waits_out_its_send(
    stores: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record written with the redacted version is a head, and its rows sit in a job a
    run holds: the purge deletes the head and its field rows, scrubs the job, and waits
    out the run's lease before any ClickHouse delete."""
    waited: list[list[float]] = []

    async def wait_out(leases: list[float]) -> None:
        waited.append(leases)

    monkeypatch.setattr(pg, "wait_out", wait_out)
    org = unique_org("records")
    rid = await _head(org, "vendor:acme", user_id="u2")
    row = _record(org, rid, "u2")
    await jobs.enqueue(org, pg_records.KIND, pg_records.encode_payload([row]), namespace=NS)
    writer = ("agent-1", "u2", "-")
    heads = await pg_records.writer_heads(org, NS, ["vendor:acme"], ["vendor"], writer)
    assert [h.record_id for h in heads] == [rid]
    pending = await pg_records.pending_records(org, NS, ["vendor:acme"], ["vendor"], writer)
    assert [str(r["record_id"]) for r in pending] == [rid]
    # Another writer's view of the key reads neither.
    other = ("agent-2", "u2", "-")
    assert await pg_records.writer_heads(org, NS, ["vendor:acme"], ["vendor"], other) == []
    assert await pg_records.pending_records(org, NS, ["vendor:acme"], ["vendor"], other) == []
    _, (claimed,) = await jobs.claim_spread(pg_records.KIND, limit=1, lease_s=60)

    await pg_records.purge_records(org, NS, "vendor:acme", [rid], ["vendor"])
    assert (await _count("loom.records", org), await _count("loom.record_fields", org)) == (0, 0)
    assert len(waited) == 1 and len(waited[0]) == 1 and waited[0][0] > 0
    assert await pg_records.pending_records(org, NS, ["vendor:acme"], ["vendor"], writer) == []
    payload = await pg.fetchval("SELECT payload::text FROM loom.jobs WHERE id = $1", claimed.id)
    assert rid not in payload
    # The run whose token the scrub raised sends nothing and completes nothing.
    assert await jobs.complete_many([claimed]) == []


async def test_a_job_its_writer_finished_leaves_a_redaction_no_run_to_wait_out(
    stores: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held job its writer sent and ended is deleted with its memory index, so a
    redaction after it scrubs no copy and waits out no run; a held job whose lease ran out
    and a claim took is the claim's to end, and its finished row is waited out."""
    waited: list[list[float]] = []

    async def wait_out(leases: list[float]) -> None:
        waited.append(leases)

    monkeypatch.setattr(pg, "wait_out", wait_out)
    org = unique_org("records")
    rid = await _head(org, "vendor:acme", user_id="u2")
    payload = pg_records.encode_payload([_record(org, rid, "u2")])
    async with pg.transaction() as conn:
        mine = await jobs.enqueue_held(
            org, pg_records.KIND, payload, namespace=NS, lease_s=60, conn=conn
        )
        lapsed = await jobs.enqueue_held(
            org, pg_records.KIND, payload, namespace=NS, lease_s=0, conn=conn
        )
    _, (claimed,) = await jobs.claim_spread(pg_records.KIND, limit=1, lease_s=60)
    assert claimed.id == lapsed.id

    await jobs.finish_held(mine)
    with pytest.raises(jobs.JobLost):
        await jobs.finish_held(lapsed)
    rows = await pg.fetch("SELECT id, state FROM loom.jobs WHERE org = $1", org)
    assert [(r["id"], r["state"]) for r in rows] == [(lapsed.id, "running")]
    indexed = await pg.fetch("SELECT job_id FROM loom.job_memories WHERE org = $1", org)
    assert [r["job_id"] for r in indexed] == [lapsed.id]

    await jobs.complete(claimed)
    await pg_records.purge_records(org, NS, "vendor:acme", [rid], ["vendor"])
    # The claimed run's finished row alone, its lease left read before the wait.
    assert len(waited) == 1 and len(waited[0]) == 1 and waited[0][0] <= 0


async def test_the_decision_purge_deletes_the_extractors_heads_and_their_pending_rows(
    stores: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    waited: list[list[float]] = []

    async def wait_out(leases: list[float]) -> None:
        waited.append(leases)

    monkeypatch.setattr(pg, "wait_out", wait_out)
    org = unique_org("records")
    extractor = {"schema_name": "decision", "agent": EXTRACTOR_AGENT, "user_id": "-"}
    first = await _head(org, "decision:a", **extractor)
    second = await _head(org, "decision:b", **extractor)
    # Another writer's decision, and a pending extractor row of a third key.
    theirs = await _head(org, "decision:c", schema_name="decision", agent="agent-1")
    pending = str(uuid4())
    row = _record(
        org,
        pending,
        "-",
        schema_name="decision",
        memory_key="decision:d",
        identity_agent=EXTRACTOR_AGENT,
    )
    await jobs.enqueue(org, pg_records.KIND, pg_records.encode_payload([row]), namespace=NS)
    keys = ["decision:a", "decision:b", "decision:c", "decision:d"]
    assert await pg_records.decision_record_ids(org, NS, keys) == {
        "decision:a": {first},
        "decision:b": {second},
        "decision:d": {pending},
    }
    assert await pg_records.decision_heads(org, NS, keys) == {"decision:a", "decision:b"}

    gone = await pg_records.purge_decision_heads(org, NS, keys, [pending])
    assert gone == {"decision:a": {first}, "decision:b": {second}}
    assert await pg_records.decision_heads(org, NS, keys) == set()
    left = await pg.fetch("SELECT record_id::text AS rid FROM loom.records WHERE org = $1", org)
    assert [r["rid"] for r in left] == [theirs]
    assert await _count("loom.record_fields", org) == 2
    assert await pg_records.decision_record_ids(org, NS, keys) == {}
    # A ready job has no run to wait out.
    assert waited == [[]]


async def _granted_while_waiting(pid: int, taking: asyncio.Task[None]) -> int:
    """How many advisory locks the session `pid` holds once it waits for another."""
    for _ in range(200):
        if taking.done():
            await taking
            raise AssertionError("the locks were taken with no wait")
        rows = await pg.fetch(
            "SELECT granted FROM pg_locks WHERE locktype = 'advisory' AND pid = $1", pid
        )
        if not all(r["granted"] for r in rows):
            return sum(r["granted"] for r in rows)
        await asyncio.sleep(0.05)
    raise AssertionError("the session never waited for a record lock")


async def test_the_record_locks_go_in_lock_key_order_whatever_the_order_given(
    stores: str,
) -> None:
    """A holder of one key's lock stops a taker of two keys at that key. The taker then
    holds the other key's lock only if that lock comes first, so both orders given take
    the locks in one order, and two such transactions never wait in a cycle."""
    org = unique_org("records")
    pairs = [("vendor", "a"), ("vendor", "b")]
    rows = await pg.fetch(
        f"SELECT s, k, {pg.RECORD_LOCK_KEY} AS h "
        "FROM unnest($2::text[], $3::text[], $4::text[]) AS t(n, s, k)",
        org,
        [NS] * len(pairs),
        [s for s, _ in pairs],
        [k for _, k in pairs],
    )
    first, last = [(r["s"], r["k"]) for r in sorted(rows, key=lambda r: r["h"])]
    for given in ([first, last], [last, first]):
        # Sessions outside the pool's places, which a CI run caps at one.
        holder, taker = await asyncpg.connect(stores), await asyncpg.connect(stores)
        try:
            pid = await taker.fetchval("SELECT pg_backend_pid()")
            async with taker.transaction():
                async with holder.transaction():
                    await pg_records.lock_keys(holder, org, NS, [last])
                    taking = asyncio.create_task(pg_records.lock_keys(taker, org, NS, given))
                    granted = await _granted_while_waiting(pid, taking)
                await asyncio.wait_for(taking, 10)
        finally:
            await holder.close()
            await taker.close()
        assert granted == 1, given
