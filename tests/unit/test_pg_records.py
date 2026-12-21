"""The records head's job payload and its Postgres steps (server/memory/store/pg_records.py):
the rows a `record.publish` job carries survive jsonb exactly, each under its record's entry
so a scrub by record or by user takes it, a conflict row is sent only while both its
halves are held, and the publish pages go records, fields, then conflicts. The statements
run against Postgres in tests/integration/test_pg_records.py."""

from __future__ import annotations

import contextlib
import json
import math
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest

from server.core import jobs, pg
from server.memory.app import record_publish
from server.memory.store import pg_records, records_copy
from server.memory.workers import pg_delivery
from server.settings import settings
from server.workers import pg_publish_jobs

NOW = datetime(2026, 3, 1, 12, 30, 5)
PRIOR = "00000000-0000-0000-0000-0000000000a1"
NEW = "00000000-0000-0000-0000-0000000000a2"


def _record(rid: str, *, user_id: str = "u1", version: int = 2, **over: Any) -> dict[str, Any]:
    row = {
        "record_id": UUID(rid),
        "org": "acme",
        "namespace": "team",
        "schema_id": UUID(int=7),
        "schema_name": "vendor",
        "memory_key": "vendor:acme",
        "memory_id": None,
        "identity_agent": "agent-1",
        "user_id": user_id,
        "session_id": "-",
        "record_json": json.dumps({"name": "Acme"}),
        "status": "active",
        "valid_at": NOW,
        "valid_to": None,
        "version": version,
        "created_at": NOW,
        "updated_at": NOW,
        "tombstoned_at": None,
    }
    return row | over


def _field(rid: str, name: str = "rating", **over: Any) -> dict[str, Any]:
    row = {
        "org": "acme",
        "namespace": "team",
        "schema_name": "vendor",
        "record_id": UUID(rid),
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


def _conflict(**over: Any) -> dict[str, Any]:
    row = {
        "org": "acme",
        "namespace": "team",
        "schema_name": "vendor",
        "memory_key": "vendor:acme",
        "field_name": "rating",
        "prior_value": '"the prior user\'s rating"',
        "incoming_value": "4.5",
        "prior_record_id": PRIOR,
        "incoming_record_id": NEW,
        "prior_memory_id": None,
        "incoming_memory_id": None,
        "detected_at": NOW,
        "resolved_at": None,
        "version": 2,
        "tombstoned_at": None,
    }
    return row | over


def _jsonb(payload: dict[str, Any]) -> dict[str, Any]:
    """The payload as jsonb gives it back: strict JSON, no text Postgres refuses."""
    assert not pg.unstorable(payload)
    return json.loads(json.dumps(payload, allow_nan=False))


def _same(got: list[dict[str, Any]], want: list[dict[str, Any]]) -> None:
    assert len(got) == len(want)
    for g, w in zip(got, want, strict=True):
        assert set(g) == set(w)
        for col, val in w.items():
            if isinstance(val, float) and math.isnan(val):
                assert math.isnan(g[col]), col
            elif isinstance(val, UUID):
                assert g[col] == str(val), col
            else:
                assert g[col] == val, col


def test_a_payload_round_trips_what_jsonb_cannot_hold_as_it_is() -> None:
    """Text with a NUL or a lone surrogate, a float that is not finite and a time each come
    back as the insert needs them, and the payload holds none of them as such."""
    records = [
        _record(PRIOR, record_json='{"name": "Ac\x00me"}', version=1),
        _record(NEW, record_json='{"name": "\ud800"}', valid_to=NOW),
    ]
    fields = [
        _field(NEW, "nan", value_number=math.nan),
        _field(NEW, "inf", value_number=math.inf),
        _field(NEW, "-inf", value_number=-math.inf),
        _field(NEW, "text", value_string="a\x00b", evidence_id=UUID(int=9)),
    ]
    stored = _jsonb(pg_records.encode_payload(records, fields))
    got_records, got_fields, conflicts = pg_records.decode_payload(stored)
    _same(got_records, records)
    _same(got_fields, fields)
    assert conflicts == []
    assert got_records[1]["valid_to"] == NOW and got_records[1]["memory_id"] is None


def test_a_time_in_any_column_comes_back_as_a_time() -> None:
    """A time is tagged in the payload, so a column no list names decodes as one."""
    record = _record(NEW, reviewed_at=NOW.replace(tzinfo=UTC))
    ((got,), _, _) = pg_records.decode_payload(_jsonb(pg_records.encode_payload([record])))
    assert got["reviewed_at"] == NOW


@pytest.mark.parametrize(
    ("fields", "conflicts", "named"),
    [
        pytest.param([_field(PRIOR)], [], f"a field row names record {PRIOR}", id="a field"),
        pytest.param([], [_conflict()], f"a conflict row names record {PRIOR}", id="a prior"),
    ],
)
def test_a_row_of_a_record_the_payload_lacks_is_refused_by_name(
    fields: list[dict[str, Any]], conflicts: list[dict[str, Any]], named: str
) -> None:
    with pytest.raises(ValueError, match=named):
        pg_records.encode_payload([_record(NEW)], fields, conflicts)


def test_a_payload_indexes_each_record_under_its_namespace_and_user() -> None:
    """The jobs' memory index reads each record id once, under the user who wrote it: an
    erasure of that user, or a redaction of that record, finds the job."""
    records = [_record(PRIOR, user_id="u1", version=1), _record(NEW, user_id="u2")]
    payload = pg_records.encode_payload(records, [_field(NEW)], [_conflict()])
    named = jobs._indexed(payload, "-")
    index = zip(named.memory_namespaces, named.memory_users, named.memory_ids, strict=True)
    assert sorted((ns, user, str(mid)) for ns, user, mid in index) == [
        ("team", "u1", PRIOR),
        ("team", "u2", NEW),
    ]


def test_a_conflict_row_is_sent_only_while_both_halves_are_held() -> None:
    """The prior record's value sits under the prior record's entry: a scrub of the prior
    writer's rows leaves no text of it and no conflict row, and a scrub of the new record's
    leaves no conflict row either."""
    records = [_record(PRIOR, user_id="u1", version=1), _record(NEW, user_id="u2")]
    conflict = _conflict()
    payload = _jsonb(pg_records.encode_payload(records, [_field(NEW)], [conflict]))
    assert set(payload["memories"]["team"]) == {"u1", "u2"}
    assert pg_records.decode_payload(payload)[2] == [conflict]

    without_prior = json.loads(json.dumps(payload))
    del without_prior["memories"]["team"]["u1"]
    assert "the prior user" not in json.dumps(without_prior)
    assert pg_records.decode_payload(without_prior)[2] == []

    without_new = json.loads(json.dumps(payload))
    del without_new["memories"]["team"]["u2"]
    records_left, fields_left, conflicts_left = pg_records.decode_payload(without_new)
    assert [r["record_id"] for r in records_left] == [PRIOR]
    assert (fields_left, conflicts_left) == ([], [])


def _job(payload: dict[str, Any]) -> jobs.Job:
    return jobs.Job(
        org="acme",
        id=uuid4(),
        kind=pg_records.KIND,
        namespace="team",
        payload=_jsonb(payload),
        attempts=1,
        token=1,
        created_at=NOW.replace(tzinfo=UTC),
        deadline=0.0,
    )


def _batch() -> list[jobs.Job]:
    """Two jobs: three records between them, three fields and a conflict."""
    records = [_record(PRIOR, user_id="u1", version=1), _record(NEW, user_id="u2")]
    fields = [_field(NEW, f"f{n}") for n in range(3)]
    return [
        _job(pg_records.encode_payload(records, fields, [_conflict()])),
        _job(pg_records.encode_payload([_record(str(UUID(int=5)))])),
    ]


# A page of at most two rows: the records, the fields, then the conflict.
_PAGES = [
    (pg_records.RECORDS, 2),
    (pg_records.RECORDS, 1),
    (pg_records.FIELDS, 2),
    (pg_records.FIELDS, 1),
    (pg_records.CONFLICTS, 1),
]


async def test_the_pages_go_records_then_fields_then_conflicts() -> None:
    """A record write's inserts land in this order on the ClickHouse-only path too; a page
    holds at most `page` rows of one projection."""
    pages = [(table, len(rows)) async for table, rows in pg_records.publish_rows(_batch(), 2)]
    assert pages == _PAGES


async def test_the_delivery_worker_sends_each_record_page_to_its_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, int]] = []

    async def insert(table: str, rows: list[dict[str, Any]]) -> None:
        sent.append((table, len(rows)))

    monkeypatch.setattr(pg_publish_jobs, "insert", insert)
    monkeypatch.setattr(settings, "pg_publish_insert_rows", 2)
    (publisher,) = [p for p in pg_delivery.PUBLISHERS if p.kind == pg_records.KIND]
    assert publisher.source == "record"
    assert publisher.send is not None
    await publisher.send(_batch())
    assert sent == _PAGES


class _Conn:
    def __init__(self, log: list[Any]) -> None:
        self.log = log

    async def execute(self, sql: str, *args: Any) -> str:
        self.log.append(("execute", sql, args))
        return "DELETE 1"

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.log.append(("fetch", sql, args))
        return [{"memory_key": "decision:a", "rid": NEW}]

    def transaction(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()


async def test_a_value_postgres_cannot_store_reads_no_row(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(*_a: Any) -> Any:
        raise AssertionError("no row can hold the value: nothing is read")

    monkeypatch.setattr(pg, "fetch", refused)
    writer = ("agent-1", "u1", "-")
    assert await pg_records.writer_heads("acme", "team", ["k\x00"], ["vendor"], writer) == []
    assert await pg_records.pending_records("acme", "te\ud800", ["k"], ["vendor"], writer) == []
    assert await pg_records.writer_heads("acme", "team", [], ["vendor"], writer) == []


async def test_a_key_postgres_cannot_store_leaves_the_other_keys_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[tuple[Any, ...]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        reads.append(args)
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    writer = ("agent-1", "u1", "-")
    keys = ["k\x00", "vendor:acme"]
    await pg_records.writer_heads("acme", "team", keys, ["vendor"], writer)
    await pg_records.pending_records("acme", "team", keys, ["vendor"], writer)
    assert ["vendor:acme"] in reads[0] and ["vendor:acme"] in reads[1]


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """A transaction and a dedicated session on one recording connection; the scrub and
    the wait out recorded in their order."""
    log: list[Any] = []

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[_Conn]:
        yield _Conn(log)
        log.append("commit")

    @contextlib.asynccontextmanager
    async def dedicated(**kw: Any) -> AsyncIterator[_Conn]:
        assert kw == {"session_class": "long"}
        yield _Conn(log)
        log.append("commit")

    async def scrub(conn: Any, org: str, pairs: list[tuple[str, UUID]]) -> list[float]:
        log.append(("scrub", org, pairs))
        return [3.0]

    async def wait_out(leases: list[float]) -> None:
        log.append(("wait_out", leases))

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(jobs, "scrub_memories", scrub)
    monkeypatch.setattr(pg, "wait_out", wait_out)
    return log


async def test_a_redaction_deletes_the_heads_and_scrubs_the_jobs_then_waits_out(
    postgres: list[Any],
) -> None:
    await pg_records.purge_records("acme", "team", "vendor:acme", [NEW, PRIOR, NEW], ["vendor"])
    lock, delete, scrub, commit, wait = postgres
    assert lock[1] == pg.LOCK_RECORD_KEYS and lock[2][2:] == (["vendor"], ["vendor:acme"])
    assert delete[1].startswith("DELETE FROM loom.records")
    assert delete[2][-1] == [UUID(PRIOR), UUID(NEW)]
    assert scrub == ("scrub", "acme", [("team", UUID(PRIOR)), ("team", UUID(NEW))])
    assert (commit, wait) == ("commit", ("wait_out", [3.0]))


async def test_a_redaction_of_no_record_or_an_unstorable_key_touches_nothing(
    postgres: list[Any],
) -> None:
    await pg_records.purge_records("acme", "team", "vendor:acme", [], ["vendor"])
    await pg_records.purge_records("acme", "team", "k\x00", [NEW], ["vendor"])
    assert postgres == []


async def test_the_decision_purge_scrubs_what_it_read_and_every_head_it_deleted(
    postgres: list[Any],
) -> None:
    """A head a write committed after the purge's reads is deleted with the rest, and
    its id scrubbed and answered so the ClickHouse deletes name it. A key Postgres cannot
    store is in no row and costs the others nothing."""
    keys = ["decision:a", "decision:\x00"]
    gone = await pg_records.purge_decision_heads("acme", "team", keys, [PRIOR])
    assert gone == {"decision:a": {NEW}}
    lock, delete, scrub, commit, wait = postgres
    assert lock[2][2:] == (["decision"], ["decision:a"])
    assert "identity_agent = $5 AND user_id = $6" in delete[1]
    assert scrub[2] == [("team", UUID(PRIOR)), ("team", UUID(NEW))]
    assert (commit, wait) == ("commit", ("wait_out", [3.0]))


@pytest.mark.parametrize("scope", ["USER_STEPS", "NAMESPACE_STEPS"])
def test_the_erasure_step_runs_before_the_jobs_fence_and_the_clickhouse_records(
    scope: str,
) -> None:
    """The jobs step cancels the scope's record jobs and waits out their sends, and the
    ClickHouse step then finds every row a send could land: the heads go first."""
    from server.erasure.app import saga_steps

    names = [name for name, _ in getattr(saga_steps, scope)]
    assert "pg_records.delete" in saga_steps.PG_ONLY_STEPS
    at = names.index("pg_records.delete")
    assert at < names.index("pg_cell_jobs.delete") < names.index("records.tombstone")


# ---------------------------------------------------------------- the record write

HELD_AT = datetime(2026, 3, 1, 12, 30, 6, tzinfo=UTC)
WRITER = ("agent-1", "u1", "-")


class _WriteConn:
    """A write transaction's connection: the key's head and its field rows as Postgres
    gives them back, whether the writer still has a live row, and each statement."""

    def __init__(
        self,
        log: list[Any],
        *,
        head: dict[str, Any] | None = None,
        fields: list[dict[str, Any]] | None = None,
        live: bool = True,
        gone: list[dict[str, Any]] | None = None,
    ) -> None:
        self.log, self.head, self.fields, self.live = log, head, fields or [], live
        self.gone = gone or []

    async def execute(self, sql: str, *args: Any) -> str:
        self.log.append(("execute", sql, args))
        return "DELETE 1"

    async def executemany(self, sql: str, rows: Any) -> None:
        self.log.append(("executemany", sql, list(rows)))

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.log.append(("fetch", sql, args))
        return self.gone if sql.startswith("DELETE") else self.fields

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        self.log.append(("fetchrow", sql, args))
        if "INSERT INTO loom.jobs" in sql:
            return {"id": UUID(int=1), "created_at": HELD_AT}
        return self.head

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.log.append(("fetchval", sql, args))
        return UUID(int=2) if "INSERT INTO loom.jobs" in sql else self.live


def _statements(log: list[Any]) -> list[tuple[str, str, Any]]:
    return [s for s in log if isinstance(s, tuple) and isinstance(s[1], str)]


def _payload_of(insert: tuple[str, str, Any]) -> dict[str, Any]:
    """The payload a job insert binds: the mapping that holds the rows."""
    (payload,) = [a for a in insert[2] if isinstance(a, dict) and "memories" in a]
    return payload


def _stored_head(rid: str = PRIOR, **over: Any) -> dict[str, Any]:
    """A head as `_SELECT_HEAD` reads it: ids as text, times aware."""
    row = {c: v for c, v in _record(rid).items() if c in pg_records._HEAD}
    aware = {c: row[c].replace(tzinfo=UTC) for c in ("valid_at", "created_at", "updated_at")}
    return {**row, **aware, "record_id": rid, "schema_id": str(UUID(int=7))} | over


def _stored_field(rid: str = PRIOR) -> dict[str, Any]:
    stored = {c: v for c, v in _field(rid).items() if c in pg_records._FIELD[2:]}
    return {**stored, "record_id": rid, "value_string": json.dumps("")}


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """`pg.transaction` on the connection the test sets, versions drawn as 10, 11, ..."""
    log: list[Any] = []
    versions = iter(range(10, 100))

    def version() -> int:
        log.append("version")
        return next(versions)

    monkeypatch.setattr(pg_records, "next_version", version)
    monkeypatch.setattr(records_copy, "next_version", version)
    return log


def _transaction(monkeypatch: pytest.MonkeyPatch, conn: _WriteConn) -> None:
    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[_WriteConn]:
        yield conn
        conn.log.append("commit")

    monkeypatch.setattr(pg, "transaction", transaction)


def _build(seen: list[Any]) -> Any:
    def build(prior: pg_records.Prior | None, version: int) -> pg_records.Written:
        seen.append((prior, version))
        record = _record(NEW, version=version)
        return pg_records.Written(record, [_field(NEW, version=version)], [], "made")

    return build


async def test_a_write_replaces_the_head_under_its_lock_and_holds_its_job(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """The lock first, then the version, so a key's versions follow its commits; the head
    and its fields read; the prior head deleted and its superseded version carried in the
    job beside the new record, which is the new head; the job held by the writer."""
    conn = _WriteConn(written, head=_stored_head(), fields=[_stored_field()])
    _transaction(monkeypatch, conn)
    seen: list[Any] = []
    job, made, retired = await pg_records.write(
        _build(seen),
        org="acme",
        namespace="team",
        schema_name="vendor",
        memory_key="vendor:acme",
        writer=WRITER,
        close_at=NOW,
        now=NOW,
    )
    steps = [s if isinstance(s, str) else (s[0], s[1].split()[0]) for s in written]
    assert steps == [
        ("execute", "SET"),  # the lock waits bounded
        ("execute", "SELECT"),  # the record lock
        "version",
        ("fetchrow", "SELECT"),  # the head
        ("fetch", "SELECT"),  # its fields
        ("execute", "DELETE"),
        ("execute", "INSERT"),  # the new head
        ("executemany", "INSERT"),  # its fields
        ("fetchrow", "WITH"),  # the held job
        "commit",
    ]
    ((prior, version),) = seen
    assert version == 10 and prior.record["record_id"] == PRIOR
    assert prior.record["valid_at"] == NOW and prior.fields[0]["value_string"] == ""
    records, fields, conflicts = pg_records.decode_payload(_jsonb(job.payload))
    closed, new = records
    assert (closed["record_id"], closed["status"], closed["version"]) == (PRIOR, "superseded", 10)
    assert closed["valid_to"] == NOW
    assert (new["record_id"], new["status"], new["version"]) == (NEW, "active", 10)
    assert [f["record_id"] for f in fields] == [NEW] and conflicts == []
    head = written[6][2]
    assert head[pg_records._HEAD.index("record_id")] == UUID(NEW)
    assert (job.token, job.attempts, job.kind) == (1, 1, pg_records.KIND)
    held = written[8]
    assert "'running', 1, 1" in held[1]
    assert written[0][1].startswith("SET LOCAL lock_timeout")
    assert made.record["record_id"] == UUID(NEW) and made.made == "made" and not retired
    # A vendor key holds one head, whoever wrote it.
    assert written[3][2] == ("acme", "team", "vendor", "vendor:acme")


async def test_a_writer_with_no_live_row_leaves_no_head(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """decision.record's write after its row's delete: the prior head goes, no new head is
    inserted, and the job carries the new record active and retired, as ClickHouse would
    hold it after a write and the retirement. The write says it retired the record."""
    conn = _WriteConn(written, head=_stored_head(), live=False)
    _transaction(monkeypatch, conn)
    job, _, retired = await pg_records.write(
        _build([]),
        org="acme",
        namespace="team",
        schema_name="decision",
        memory_key="decision:acme",
        writer=WRITER,
        close_at=NOW,
        now=NOW,
        retire_unless_live=True,
    )
    (live,) = [s for s in _statements(written) if s[0] == "fetchval"]
    assert live[2] == ("acme", "team", "decision:acme", "agent-1", "u1", "-", "decision")
    assert not any("INSERT INTO loom.records" in s[1] for s in _statements(written))
    records, _, _ = pg_records.decode_payload(_jsonb(job.payload))
    assert [(r["record_id"], r["status"]) for r in records] == [
        (PRIOR, "superseded"),
        (NEW, "active"),
        (NEW, "tombstoned"),
    ]
    assert records[2]["version"] > records[1]["version"] and retired


async def test_a_first_write_of_a_key_has_nothing_to_supersede(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    conn = _WriteConn(written)
    _transaction(monkeypatch, conn)
    seen: list[Any] = []
    job, _, retired = await pg_records.write(
        _build(seen),
        org="acme",
        namespace="team",
        schema_name="vendor",
        memory_key="vendor:acme",
        writer=WRITER,
        close_at=NOW,
        now=NOW,
    )
    assert seen == [(None, 10)]
    # No live-row check unless the caller asks for one.
    assert not any(s[0] == "fetchval" for s in _statements(written)) and not retired
    assert not any(s[1].startswith("DELETE") for s in _statements(written))
    records, _, _ = pg_records.decode_payload(_jsonb(job.payload))
    assert [r["record_id"] for r in records] == [NEW]


def test_the_schemas_keyed_by_writer_are_those_the_migration_leaves_out_of_one_a_key() -> None:
    """`PER_WRITER` and the partial unique index of migration 129 name the same schemas:
    a schema in one and not the other would refuse a second writer's head, or let a key
    of another schema hold two."""
    from pathlib import Path

    sql = (
        Path(__file__).resolve().parents[2] / "schemas/pg_migrations/130_record_writer_heads.sql"
    ).read_text()
    listed = sql.split("schema_name NOT IN (", 1)[1].split(")", 1)[0]
    assert {n.strip().strip("'") for n in listed.split(",")} == pg_records.PER_WRITER
    assert pg_records.PER_WRITER == {"requirement", "hypothesis", "experiment"}


def test_a_head_of_a_schema_keyed_by_writer_stands_for_its_writer() -> None:
    hypothesis = _record(PRIOR, schema_name="hypothesis", memory_key="hyp:a")
    assert pg_records.head_key(hypothesis) == ("hypothesis", "hyp:a", "agent-1", "u1", "-")
    decision = _record(PRIOR, schema_name="decision", memory_key="d")
    assert pg_records.head_key(decision) == ("decision", "d")


async def test_a_hypothesis_write_reads_and_replaces_only_its_writers_head(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """Two writers' hypotheses on one key are two heads: the write reads its own writer's,
    under the key's one lock, and deletes that head by its record id alone."""
    head = _stored_head(schema_name="hypothesis", memory_key="hyp:a")
    conn = _WriteConn(written, head=head, fields=[_stored_field()])
    _transaction(monkeypatch, conn)
    await pg_records.write(
        _build([]),
        org="acme",
        namespace="team",
        schema_name="hypothesis",
        memory_key="hyp:a",
        writer=("agent-2", "u2", "s2"),
        close_at=NOW,
        now=NOW,
    )
    lock = written[1]
    assert lock[2][2:] == (["hypothesis"], ["hyp:a"])  # one lock a key, whoever writes
    read = written[3]
    assert read[1].endswith(pg_records._KEY_HEADS + pg_records._OF_WRITER)
    assert read[2] == ("acme", "team", "hypothesis", "hyp:a", "agent-2", "u2", "s2")
    (delete,) = [s for s in _statements(written) if s[1].startswith("DELETE")]
    assert delete[1] == pg_records._DELETE_HEAD and delete[2] == ("acme", "team", PRIOR)


def test_a_rewrite_judges_each_writers_head_apart() -> None:
    """A rewrite of one writer's hypothesis is not left because the key holds another
    writer's head too; a row made active while its own writer's head is another record
    is."""
    mine = _record(NEW, schema_name="hypothesis", memory_key="hyp:a", record_id=NEW)
    theirs = _record(
        PRIOR, schema_name="hypothesis", memory_key="hyp:a", record_id=PRIOR, user_id="u2"
    )
    heads = {pg_records.head_key(mine): NEW, pg_records.head_key(theirs): PRIOR}
    rows = {NEW: mine}
    assert pg_records._left(rows, [(NEW, 2)], heads, {NEW: 2}, whole=False) == set()
    heads[pg_records.head_key(mine)] = str(UUID(int=9))
    assert pg_records._left(rows, [(NEW, 2)], heads, {NEW: 2}, whole=False) == {NEW}


class _Sent:
    """The committed inserts of a send, refused while `down`."""

    def __init__(self, down: bool = False) -> None:
        self.tables: list[str] = []
        self.down = down

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        if self.down:
            raise ConnectionError("clickhouse down")
        self.tables.append(table)


def _held_job() -> jobs.Job:
    payload = pg_records.encode_payload([_record(NEW)], [_field(NEW)])
    return jobs.Job(
        org="acme",
        id=UUID(int=1),
        kind=pg_records.KIND,
        namespace="team",
        payload=_jsonb(payload),
        attempts=1,
        token=1,
        created_at=HELD_AT,
        deadline=1e18,
    )


async def test_the_writer_sends_its_job_then_finishes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The job's pages go through the publish loop's insert, then the job is deleted as
    one no other run held (`jobs.finish_held`)."""
    sent, done = _Sent(), []

    async def finish_held(job: jobs.Job) -> None:
        assert sent.tables, "finished before its rows were sent"
        done.append(job.id)

    monkeypatch.setattr(pg_publish_jobs, "insert", sent.insert)
    monkeypatch.setattr(jobs, "finish_held", finish_held)
    await record_publish.send_held(_held_job(), record_id=NEW)
    assert sent.tables == [pg_records.RECORDS, pg_records.FIELDS] and done == [UUID(int=1)]


async def test_a_job_fenced_during_its_send_leaves_the_write_standing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An erasure's fence raised the token while the rows were sent: the fence waited the
    send out and cleans after it, so the write answers as written."""
    sent = _Sent()

    async def finish_held(job: jobs.Job) -> None:
        raise jobs.JobLost()

    async def fail(job: jobs.Job, error: str, **kw: Any) -> None:
        raise AssertionError("a sent job is not released")

    monkeypatch.setattr(pg_publish_jobs, "insert", sent.insert)
    monkeypatch.setattr(jobs, "finish_held", finish_held)
    monkeypatch.setattr(jobs, "fail", fail)
    await record_publish.send_held(_held_job(), record_id=NEW)
    assert sent.tables == [pg_records.RECORDS, pg_records.FIELDS]


async def test_a_send_that_fails_leaves_the_job_to_the_loop_and_says_the_write_stands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg_lease
    from server.settings import settings

    failed: list[Any] = []

    async def fail(job: jobs.Job, error: str, *, retry_after_s: float | None = None) -> None:
        failed.append((job.id, retry_after_s))

    async def finish_held(job: jobs.Job) -> None:
        raise AssertionError("a job whose send failed is not finished")

    monkeypatch.setattr(pg_publish_jobs, "insert", _Sent(down=True).insert)
    monkeypatch.setattr(jobs, "fail", fail)
    monkeypatch.setattr(jobs, "finish_held", finish_held)
    with pytest.raises(pg_lease.PublicationPending) as raised:
        await record_publish.send_held(_held_job(), record_id=NEW)
    detail = raised.value.to_detail()
    assert detail["committed"] is True and detail["record_id"] == NEW
    assert failed == [(UUID(int=1), settings.pg_delivery_interval_seconds)]


async def test_a_retirement_deletes_only_heads_with_no_live_writer_in_one_transaction(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """The keys' locks in order, one statement that deletes the heads whose writer has no
    live row of the kind, their retired versions in a held job, and the caller's clear,
    all before the commit; a key Postgres cannot hold is not sent."""
    conn = _WriteConn(written, gone=[_stored_head()])
    _transaction(monkeypatch, conn)

    async def then(c: Any) -> None:
        written.append(("then", c is conn))

    job = await pg_records.retire(
        "acme",
        "team",
        kind="decision",
        schema_name="decision",
        keys=["k2", "k1\x00", "k1"],
        then=then,
    )
    lock, delete = written[0], written[1]
    assert lock[2][2:] == (["decision", "decision"], ["k1", "k2"])
    assert delete[1].startswith("DELETE FROM loom.records r") and "NOT EXISTS" in delete[1]
    assert delete[2] == ("acme", "team", "decision", ["k1", "k2"], "decision")
    assert written[-2:] == [("then", True), "commit"]
    assert job is not None
    (retired,) = pg_records.decode_payload(_jsonb(job.payload))[0]
    assert (retired["record_id"], retired["status"]) == (PRIOR, "tombstoned")
    assert retired["tombstoned_at"] is not None

    written.clear()
    conn.gone = []
    assert (
        await pg_records.retire(
            "acme", "team", kind="decision", schema_name="decision", keys=["k1"], then=then
        )
        is None
    )
    assert not any("INSERT INTO loom.jobs" in s[1] for s in _statements(written))
    assert written[-2:] == [("then", True), "commit"]


async def test_a_supersede_closes_the_heads_whose_writers_row_no_longer_stands(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """decision.record's supersede: a writer keeps its head only while its row stands
    (active, duplicate or conflicted), and the closed versions are superseded, with no
    tombstone, as a newer record closes one."""
    from server.memory.domain.temporal_sql import LIVE_STATUSES

    conn = _WriteConn(written, gone=[_stored_head(schema_name="decision")])
    _transaction(monkeypatch, conn)
    job = await pg_records.retire(
        "acme", "team", kind="decision", schema_name="decision", keys=["k1"], status="superseded"
    )
    delete = written[1]
    assert "= ANY($6::text[])" in delete[1]
    assert delete[2] == ("acme", "team", "decision", ["k1"], "decision", list(LIVE_STATUSES))
    assert job is not None
    (closed,) = pg_records.decode_payload(_jsonb(job.payload))[0]
    assert (closed["record_id"], closed["status"]) == (PRIOR, "superseded")
    assert closed["tombstoned_at"] is None and closed["valid_to"] is not None


async def test_the_copy_keeps_a_head_postgres_holds_and_closes_the_rest_by_namespace(
    written: list[Any],
) -> None:
    conn = _WriteConn(written)
    closed = [
        _record(PRIOR, status="superseded"),
        _record(PRIOR, status="superseded", namespace="other"),
        _record(NEW, status="superseded"),
    ]
    copied = await records_copy.copy_heads(conn, [_record(NEW)], closed)
    assert copied == 1
    heads, *queued = _statements(written)
    assert heads[0] == "executemany" and heads[1].endswith("ON CONFLICT DO NOTHING")
    assert [q[2][3] for q in queued] == ["other", "team"]  # one ready job a namespace
    assert all("'running'" not in q[1] for q in queued)


async def test_the_reconcile_raises_a_head_above_the_projection_unless_it_was_replaced(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    raised: list[Any] = []

    class _Conn(_WriteConn):
        async def fetchval(self, sql: str, *args: Any) -> Any:
            if not sql.startswith("UPDATE loom.records"):
                return await super().fetchval(sql, *args)
            raised.append(args)
            return None if args[2] == NEW else 1

    conn = _Conn(written)
    _transaction(monkeypatch, conn)
    # Read back from Postgres: the ids as text.
    kept = pg_records.Prior(_record(PRIOR, version=3, record_id=PRIOR), [_field(PRIOR)])
    replaced = pg_records.Prior(_record(NEW, version=3, record_id=NEW), [])
    sent = await records_copy.republish("acme", "team", [(kept, 50), (replaced, 2)], [])
    assert sent == (1, 0)
    assert [a[3] for a in raised] == [51, 11]  # above the projection's version, or a new one
    (job,) = [s for s in _statements(written) if "INSERT INTO loom.jobs" in s[1]]
    records, fields, _ = pg_records.decode_payload(_jsonb(_payload_of(job)))
    assert [(r["record_id"], r["version"]) for r in records] == [(PRIOR, 51)]
    assert [(f["record_id"], f["version"]) for f in fields] == [(PRIOR, 51)]


async def test_the_reconcile_closes_a_record_only_while_its_key_keeps_the_head_it_read(
    monkeypatch: pytest.MonkeyPatch, written: list[Any]
) -> None:
    """A write that committed between the reconcile's reads of the heads and of the
    projection changed its key's head: the closings decided for that key are dropped, so
    the write's record stays active. The heads are read again under the keys' locks."""
    other = str(UUID(int=9))

    class _Conn(_WriteConn):
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            self.log.append(("fetch", sql, args))
            if "FROM loom.record_fields" in sql:
                return []
            # Now: `a` still has the head the repair saw, `b` a head written since, `c` one
            # where the repair saw none, and `d` still none.
            heads = {"a": PRIOR, "b": NEW, "c": NEW}
            return [_stored_head(r, memory_key=k) for k, r in heads.items()]

    conn = _Conn(written)
    _transaction(monkeypatch, conn)
    closed = [
        (_record(other, memory_key="a", status="superseded"), PRIOR),
        (_record(NEW, memory_key="b", status="superseded"), PRIOR),
        (_record(NEW, memory_key="c", status="tombstoned"), None),
        (_record(other, memory_key="d", status="tombstoned"), None),
    ]
    assert await records_copy.republish("acme", "team", [], closed) == (0, 2)
    lock, heads = _statements(written)[:2]
    assert lock[1] == pg.LOCK_RECORD_KEYS and "FROM loom.records WHERE" in heads[1]
    assert lock[2][3] == heads[2][3] == ["a", "b", "c", "d"]
    (job,) = [s for s in _statements(written) if "INSERT INTO loom.jobs" in s[1]]
    records, _, _ = pg_records.decode_payload(_jsonb(_payload_of(job)))
    assert sorted(r["memory_key"] for r in records) == ["a", "d"]


# ---------------------------------------------------------------- memory.record.write


@pytest.fixture
def record_write(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """memory.record.write under Postgres on a `vendor` schema keyed by `name`: the store's
    write, its anonymous write and the send recorded, and ClickHouse refused."""
    from server.memory.app import records as h

    seen: dict[str, Any] = {"sent": []}

    async def schema_by_name(org: str, ns: str, name: str) -> dict[str, Any]:
        return {"schema_id": str(UUID(int=7)), "status": "active"}

    async def schema_fields(org: str, ns: str, sid: str) -> list[dict[str, Any]]:
        field = {"field_type": "string", "required": False, "enum_values": []}
        return [
            {**field, "field_name": "name", "identity": True},
            {**field, "field_name": "rating", "identity": False},
        ]

    async def write(build: Any, **kw: Any) -> str:
        seen["write"] = kw
        prior = pg_records.Prior(
            {**_record(PRIOR, record_id=PRIOR), "record_json": json.dumps({"rating": "4"})},
            [{**_field(PRIOR, field_type="string"), "value_string": "4"}],
        )
        seen["written"] = build(prior, 10)
        return "job", seen["written"], seen.get("retired", False)

    async def write_anonymous(written: pg_records.Written) -> str:
        seen["written"] = written
        return "anonymous job"

    async def send_held(job: Any, **made: Any) -> None:
        seen["sent"].append((job, made))

    def no_clickhouse() -> Any:
        raise AssertionError("a record write under Postgres sends ClickHouse nothing itself")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(h, "_schema_by_name", schema_by_name)
    monkeypatch.setattr(h, "_schema_fields", schema_fields)
    monkeypatch.setattr(h, "get_client", no_clickhouse)
    monkeypatch.setattr(pg_records, "write", write)
    monkeypatch.setattr(pg_records, "write_anonymous", write_anonymous)
    monkeypatch.setattr(record_publish, "send_held", send_held)
    return seen


def _write_input(**over: Any) -> Any:
    from server.memory.api.models_records import MemoryRecordWriteInput

    values: dict[str, Any] = {
        "org": "acme",
        "namespace": "team",
        "schema_name": "vendor",
        "agent": "agent-1",
        "fields": {"name": "Acme"},
    }
    values |= over
    values["fields"] = {k: {"value": v} for k, v in values["fields"].items()}
    return MemoryRecordWriteInput(**values)


async def test_a_keyed_write_folds_onto_the_head_and_the_writer_sends_its_job(
    record_write: dict[str, Any],
) -> None:
    """The fold runs on the head the store read under the key's lock: an empty incoming
    field keeps the head's value, and its field row is carried. The answer names the new
    record once its own send is in."""
    from server.memory.app import records as h

    out = await h.handle_memory_record_write(_write_input(fields={"name": "Acme", "rating": ""}))
    kw = record_write["write"]
    assert (kw["org"], kw["namespace"], kw["schema_name"]) == ("acme", "team", "vendor")
    assert kw["memory_key"] == out.memory_key and kw["retire_unless_live"] is False
    assert kw["writer"] == ("agent-1", "-", "-")
    written = record_write["written"]
    assert json.loads(written.record["record_json"]) == {"name": "Acme", "rating": "4"}
    assert {f["field_name"]: f["value_string"] for f in written.fields}["rating"] == "4"
    assert written.record["version"] == 10 and written.record["record_id"] == out.record_id
    assert out.superseded_record_id == PRIOR and not out._retired
    assert record_write["sent"] == [("job", {"record_id": out.record_id})]


async def test_a_kind_rows_write_retires_a_record_its_writer_no_longer_holds(
    record_write: dict[str, Any],
) -> None:
    from server.memory.app import records as h

    record_write["retired"] = True
    out = await h.write_record(_write_input(user_id="u1", session_id="s1"), retire_unless_live=True)
    kw = record_write["write"]
    assert kw["writer"] == ("agent-1", "u1", "s1") and kw["retire_unless_live"] is True
    assert out._retired


async def test_a_failed_send_answers_the_op_pending_and_a_kind_op_its_record(
    monkeypatch: pytest.MonkeyPatch, record_write: dict[str, Any]
) -> None:
    """memory.record.write answers PUBLICATION_PENDING; a decision or kind op gets the
    written record back, so its edges, supersedes and status still follow the write."""
    from server.core import pg_lease
    from server.memory.app import records as h

    async def pending(job: Any, **made: Any) -> None:
        raise pg_lease.PublicationPending(**made)

    monkeypatch.setattr(record_publish, "send_held", pending)
    with pytest.raises(pg_lease.PublicationPending):
        await h.handle_memory_record_write(_write_input())
    out = await h.write_record(_write_input(), raise_pending=False)
    assert out.record_id == record_write["written"].record["record_id"]
    assert out.superseded_record_id == PRIOR


async def test_a_write_with_no_key_commits_its_rows_alone(
    monkeypatch: pytest.MonkeyPatch, record_write: dict[str, Any]
) -> None:
    from server.memory.app import records as h

    async def unkeyed(*a: Any, **k: Any) -> list[dict[str, Any]]:
        field = {"field_type": "string", "required": False, "enum_values": []}
        return [{**field, "field_name": "rating", "identity": False}]

    monkeypatch.setattr(h, "_schema_fields", unkeyed)
    out = await h.handle_memory_record_write(_write_input(fields={"rating": "5"}))
    assert out.key_source == "anonymous" and "write" not in record_write
    assert record_write["written"].record["memory_key"] == ""
    assert record_write["sent"] == [("anonymous job", {"record_id": out.record_id})]


@pytest.mark.parametrize("over", [{"memory_key": "k\x00"}, {"agent": "a\ud800"}])
async def test_a_key_or_identity_postgres_cannot_store_is_refused_before_any_statement(
    record_write: dict[str, Any], over: dict[str, Any]
) -> None:
    from server.core.errors import ValidationError
    from server.memory.app import records as h

    with pytest.raises(ValidationError):
        await h.handle_memory_record_write(_write_input(**over))
    assert "write" not in record_write and record_write["sent"] == []
