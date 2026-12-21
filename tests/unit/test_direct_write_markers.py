"""Unconfirmed markers under the Postgres authority (`server.core.unconfirmed`): a direct
ClickHouse write on a replicated ClickHouse leaves its markers in the `pg.transaction()`
block that holds it, before that block commits on its one pooled connection, or in a
transaction of its own; on one server it sends Postgres nothing. A delivery's clear marks
each searched target no confirm covered."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import ch as ch_mod
from server.core import content_deliveries, lease_writes, pg, rmt_carry, unconfirmed
from server.core.ch_writes import partition_of
from server.memory.store import MemoryRow, pg_memory, refusals, shared
from server.settings import settings


class _Conn:
    """One Postgres connection that logs every statement in `log`, in order."""

    def __init__(self, log: list[tuple[str, Any]]) -> None:
        self.log = log
        self.mark_fails: Exception | None = None
        self.locked: list[dict[str, Any]] = []  # what `_complete_in`'s locking read returns

    def transaction(self) -> Any:
        log = self.log

        class _Tx:
            async def start(self) -> None:
                log.append(("BEGIN", None))

            async def commit(self) -> None:
                log.append(("COMMIT", None))

            async def rollback(self) -> None:
                log.append(("ROLLBACK", None))

        return _Tx()

    def is_closed(self) -> bool:
        return False

    async def execute(self, sql: str, *args: Any) -> str:
        if sql == unconfirmed._INSERT:  # the witnesses go as JSON text
            if self.mark_fails:
                raise self.mark_fails
            org, namespace, tbl, witness, version, user_id = args
            witness = [json.loads(w) for w in witness]
            marks = zip(org, namespace, tbl, witness, version, user_id, strict=True)
            self.log.append(("mark", list(marks)))
        elif sql == pg_memory._mark_sql():
            self.log.append(("mark", list(zip(*args, strict=True))))
        elif sql == content_deliveries._OPEN:
            self.log.append(("open", None))
        elif sql == content_deliveries._DELETE:
            self.log.append(("close", None))
        else:
            self.log.append(("sql", sql))
        return "OK"

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.log.append(("sql", sql))
        return self.locked if "FOR UPDATE OF d" in sql else []


@pytest.fixture
def log() -> list[tuple[str, Any]]:
    return []


@pytest.fixture
def conn(monkeypatch: pytest.MonkeyPatch, log: list[tuple[str, Any]]) -> _Conn:
    """The Postgres authority with a pool of one connection: a second checkout while it
    is held fails the test."""
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    one = _Conn(log)
    held = []

    @asynccontextmanager
    async def connection() -> AsyncIterator[_Conn]:
        assert not held, "a second pooled connection"
        held.append(one)
        try:
            yield one
        finally:
            held.pop()

    monkeypatch.setattr(pg, "connection", connection)
    return one


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch, log: list[tuple[str, Any]]) -> ch_mod.CHClient:
    """The ClickHouse client with each batch logged instead of sent."""

    async def no_guard(*_a: Any, **_k: Any) -> None:
        return None

    async def batch(self: Any, table: str, rows: Any, *_a: Any) -> None:
        log.append(("insert", table))

    async def one_batch(_ch: Any, _table: str, rows: Any) -> Any:
        return [rows]

    monkeypatch.setattr(ch_mod, "guard_pending_schema", no_guard)
    monkeypatch.setattr(ch_mod.CHClient, "_insert_batch", batch)
    monkeypatch.setattr(rmt_carry, "carry_unknown_columns", one_batch)
    return ch_mod.CHClient()


def _kinds(log: list[tuple[str, Any]]) -> list[str]:
    return [kind for kind, _ in log if kind != "sql"]


ROW = {"org": "o", "namespace": "n"}
EVIDENCE = "3f2504e0-4f89-11d3-9a0c-0305e82c3301"
TURN = {**ROW, "agent": "a", "user_id": "-", "session_id": "-"}
# A row of each direct table that carries its table's whole key: a row that leaves a column
# of it to ClickHouse witnesses no marker (`unconfirmed.marker`).
KEYED = {
    "loom.memory_records": {
        **ROW,
        "schema_name": "s",
        "memory_key": "k",
        "record_id": EVIDENCE,
        "version": 1,
    },
    "loom.shared": {**ROW, "memory_key": "k", "version": 1},
    "loom.memory_chunks": {**ROW, "session_id": "s", "chunk_index": 0, "content_sha256": "h"},
    "loom.memory_evidence": {**TURN, "evidence_id": EVIDENCE},
    "loom.session_summaries": {**TURN, "embedding_model": "m", "version": 1},
    "loom.memory_embeddings": {
        **TURN,
        "scope": "shared",
        "embedding_model": "m",
        "memory_key": "k",
        "version": 1,
    },
}


# direct_rows


@pytest.mark.parametrize("table", sorted(unconfirmed.DIRECT_TABLES))
def test_every_row_of_a_direct_table_with_a_namespace_is_direct(table: str) -> None:
    other = {"org": "o", "namespace": "m"}
    rows = [ROW, other, {"org": "o", "namespace": ""}, {"namespace": "x"}]
    assert unconfirmed.direct_rows(table, rows) == [ROW, other]


def test_only_the_shared_mirror_of_the_embeddings_is_direct() -> None:
    shared_row = {**ROW, "scope": "shared"}
    rows = [shared_row, {"org": "o", "namespace": "m", "scope": ""}]
    assert unconfirmed.direct_rows("loom.memory_embeddings", rows) == [shared_row]
    assert unconfirmed.direct_rows("loom.memory", [ROW]) == []
    assert unconfirmed.direct_rows("loom.entity_edges", [ROW]) == []


# pg.transaction()

ONE = unconfirmed.Marker("o", "b", "shared", ("k",), 1)
TWO = unconfirmed.Marker("o", "a", "shared", ("k",), 2)


async def test_a_blocks_markers_are_inserted_on_its_connection_before_its_commit(
    conn: _Conn, log: list[tuple[str, Any]]
) -> None:
    async with pg.transaction() as c:
        assert unconfirmed.note([ONE]) and unconfirmed.note([TWO])
        await c.execute("UPDATE x")
    assert _kinds(log) == ["BEGIN", "mark", "COMMIT"]
    assert _marks(log) == [
        [("o", "b", "shared", ["k"], 1, "-"), ("o", "a", "shared", ["k"], 2, "-")]
    ]
    assert log[1] == ("sql", "UPDATE x")
    assert not unconfirmed.note([ONE])  # no open block


async def test_a_block_that_notes_nothing_inserts_no_marker(
    conn: _Conn, log: list[tuple[str, Any]]
) -> None:
    async with pg.transaction():
        pass
    assert _kinds(log) == ["BEGIN", "COMMIT"]


async def test_a_durable_blocks_markers_follow_its_durable_message(
    conn: _Conn, log: list[tuple[str, Any]]
) -> None:
    async with pg.durable_transaction():
        unconfirmed.note([ONE])
    assert _kinds(log) == ["BEGIN", "mark", "COMMIT"]
    assert log[1] == ("sql", pg.DURABLE_MESSAGE)


async def test_a_block_that_raises_after_a_note_inserts_none_and_rolls_back(
    conn: _Conn, log: list[tuple[str, Any]]
) -> None:
    with pytest.raises(ValueError):
        async with pg.transaction():
            unconfirmed.note([ONE])
            raise ValueError("refused")
    assert _kinds(log) == ["BEGIN", "ROLLBACK"]


async def test_a_marker_insert_that_fails_rolls_back_and_answers_503(
    conn: _Conn, log: list[tuple[str, Any]]
) -> None:
    conn.mark_fails = ConnectionResetError("Postgres went away")
    with pytest.raises(pg.PostgresUnavailableError) as raised:
        async with pg.transaction():
            unconfirmed.note([ONE])
    assert raised.value.status_code == 503
    assert _kinds(log) == ["BEGIN", "ROLLBACK"]


async def test_a_marker_error_that_is_no_outage_is_not_retryable(
    conn: _Conn, log: list[tuple[str, Any]]
) -> None:
    conn.mark_fails = RuntimeError("a bug, not an outage")
    with pytest.raises(RuntimeError, match="not an outage"):
        async with pg.transaction():
            unconfirmed.note([ONE])
    assert _kinds(log) == ["BEGIN", "ROLLBACK"]


async def test_a_nested_blocks_markers_go_to_the_inner_block(
    monkeypatch: pytest.MonkeyPatch, log: list[tuple[str, Any]]
) -> None:
    @asynccontextmanager
    async def connection() -> AsyncIterator[_Conn]:
        yield _Conn(log)

    monkeypatch.setattr(pg, "connection", connection)
    async with pg.transaction():
        unconfirmed.note([ONE])
        async with pg.transaction():
            unconfirmed.note([TWO])
        log.append(("inner done", None))
    assert _kinds(log) == ["BEGIN", "BEGIN", "mark", "COMMIT", "inner done", "mark", "COMMIT"]
    assert [[m[1] for m in marks] for marks in _marks(log)] == [["a"], ["b"]]


async def test_a_note_after_the_blocks_markers_were_inserted_is_refused(conn: _Conn) -> None:
    async with pg.transaction() as c:
        noted = unconfirmed._noted.get()
        assert noted is not None
        await unconfirmed.insert_noted(c, noted)
        # A task that outlived its block inserts its own.
        assert not unconfirmed.note([ONE])


# Direct writes (`_CHClient.insert`)

DIRECT_ROWS = sorted(KEYED.items())


@pytest.mark.parametrize(("table", "row"), DIRECT_ROWS)
async def test_a_direct_write_on_one_server_sends_postgres_nothing(
    conn: _Conn, ch: ch_mod.CHClient, log: list[tuple[str, Any]], table: str, row: Any
) -> None:
    """No marker: one server shows an insert at its acknowledgement."""
    await ch.insert(table, [row])
    assert _kinds(log) == ["insert"]
    async with pg.transaction():
        await ch.insert(table, [row])
    assert _kinds(log) == ["insert", "BEGIN", "insert", "COMMIT"]


@pytest.mark.usefixtures("replicated")
async def test_a_carried_insert_in_two_batches_marks_once_after_the_second(
    monkeypatch: pytest.MonkeyPatch, conn: _Conn, ch: ch_mod.CHClient, log: list[tuple[str, Any]]
) -> None:
    async def two_batches(_ch: Any, _table: str, rows: Any) -> Any:
        return [rows, rows]

    monkeypatch.setattr(rmt_carry, "carry_unknown_columns", two_batches)
    assert rmt_carry.carries("loom.shared")
    await ch.insert("loom.shared", [KEYED["loom.shared"]])
    assert _kinds(log) == ["insert", "insert", "BEGIN", "mark", "COMMIT"]


@pytest.mark.parametrize("failing", [1, 2])
@pytest.mark.usefixtures("replicated")
async def test_a_failed_batch_marks_nothing(
    monkeypatch: pytest.MonkeyPatch,
    conn: _Conn,
    ch: ch_mod.CHClient,
    log: list[tuple[str, Any]],
    failing: int,
) -> None:
    async def two_batches(_ch: Any, _table: str, rows: Any) -> Any:
        return [rows, rows]

    async def batch(self: Any, table: str, rows: Any, *_a: Any) -> None:
        log.append(("insert", table))
        if len(log) == failing:
            raise RuntimeError("insert failed")

    monkeypatch.setattr(rmt_carry, "carry_unknown_columns", two_batches)
    monkeypatch.setattr(ch_mod.CHClient, "_insert_batch", batch)
    with pytest.raises(RuntimeError):
        await ch.insert("loom.shared", [KEYED["loom.shared"]])
    assert "mark" not in _kinds(log) and "BEGIN" not in _kinds(log)


@pytest.mark.usefixtures("replicated")
async def test_a_marker_that_fails_fails_the_direct_write_with_503(
    conn: _Conn, ch: ch_mod.CHClient, log: list[tuple[str, Any]]
) -> None:
    conn.mark_fails = ConnectionResetError("Postgres went away")
    with pytest.raises(pg.PostgresUnavailableError):
        await ch.insert("loom.memory_records", [KEYED["loom.memory_records"]])
    assert _kinds(log) == ["insert", "BEGIN", "ROLLBACK"]


@pytest.mark.parametrize(
    ("table", "row"),
    [
        pytest.param("loom.memory", {**TURN, "memory_key": "k", "version": 1}, id="publication"),
        pytest.param(
            "loom.memory_embeddings",
            {**KEYED["loom.memory_embeddings"], "scope": ""},
            id="unshared-embedding",
        ),
        pytest.param("loom.entity_edges", ROW, id="table-not-marked"),
        pytest.param(
            "loom.memory_records",
            {**KEYED["loom.memory_records"], "namespace": ""},
            id="no-namespace",
        ),
        pytest.param("loom.shared", ROW, id="key-left-to-clickhouse"),
    ],
)
@pytest.mark.usefixtures("replicated")
async def test_a_write_with_nothing_to_mark_marks_nothing(
    conn: _Conn, ch: ch_mod.CHClient, log: list[tuple[str, Any]], table: str, row: Any
) -> None:
    await ch.insert(table, [row])
    assert _kinds(log) == ["insert"]


@pytest.mark.usefixtures("replicated")
async def test_the_clickhouse_authority_marks_nothing(
    monkeypatch: pytest.MonkeyPatch, conn: _Conn, ch: ch_mod.CHClient, log: list[tuple[str, Any]]
) -> None:
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    await ch.insert("loom.memory_records", [KEYED["loom.memory_records"]])
    assert _kinds(log) == ["insert"]


# The writers that hold a transaction: one connection, their markers before its commit


@pytest.fixture
def admitted(monkeypatch: pytest.MonkeyPatch, log: list[tuple[str, Any]]) -> None:
    """Refusal fences and checks that admit everything, the lock logged."""

    @asynccontextmanager
    async def fenced(*_a: Any, **_k: Any) -> AsyncIterator[Any]:
        yield lambda _on: None

    async def lock(_conn: Any, _rows: Any) -> None:
        log.append(("lock", None))

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(lease_writes, "fenced_many", fenced)
    monkeypatch.setattr(refusals, "lock_postgres", lock)
    monkeypatch.setattr(refusals, "check_postgres", nothing)


@pytest.mark.parametrize("table", ["loom.memory_chunks", "loom.memory_evidence"])
@pytest.mark.usefixtures("admitted", "replicated")
async def test_a_content_insert_marks_on_its_publications_connection(
    conn: _Conn, ch: ch_mod.CHClient, log: list[tuple[str, Any]], table: str
) -> None:
    """The send's delivery row opens in a statement of its own before the transaction, and
    closes as the block's last statement, before the markers."""
    await refusals.insert_content_rows(ch, table, [{"agent": "a", **KEYED[table], "content": "c"}])
    assert _kinds(log) == ["open", "BEGIN", "lock", "insert", "close", "mark", "COMMIT"]


def _shared_row(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {c: None for c in shared.SHARED_PERSISTED_COLS}
    return {
        **row,
        **ROW,
        "memory_key": "k",
        "value": "v",
        "promoted_from": ["o/n/a/u/s/k"],
        "version": 2,
        **over,
    }


@pytest.mark.usefixtures("admitted", "replicated")
async def test_a_shared_vector_tombstone_marks_on_its_publications_connection(
    monkeypatch: pytest.MonkeyPatch, conn: _Conn, ch: ch_mod.CHClient, log: list[tuple[str, Any]]
) -> None:
    """Demote's mirror tombstone, published with embeddings=True and no delivery: a content
    send, whose row opens before the transaction and closes before the markers."""
    from server.memory.store import inserts

    async def sources(_ch: Any, rows: Any) -> Any:
        return rows, []

    async def no_heads(*_a: Any, **_k: Any) -> dict[Any, Any]:
        return {}

    async def retirements(_ch: Any, rows: Any, *_a: Any, **_k: Any) -> Any:
        return rows

    monkeypatch.setattr(refusals, "_embedding_sources", sources)
    monkeypatch.setattr(pg_memory, "heads_on_connection", no_heads)
    monkeypatch.setattr(refusals, "_embedding_retirements", retirements)
    vector = {**KEYED["loom.memory_embeddings"], "agent": "_shared"}
    tomb = {**vector, "tombstoned_at": datetime(2026, 1, 1)}
    await inserts.insert_embedding_rows([tomb], ch=ch)
    assert _kinds(log) == ["open", "BEGIN", "lock", "insert", "close", "mark", "COMMIT"]


@pytest.mark.usefixtures("admitted", "replicated")
async def test_a_promotion_marks_its_inserts_after_its_commit(
    monkeypatch: pytest.MonkeyPatch, conn: _Conn, ch: ch_mod.CHClient, log: list[tuple[str, Any]]
) -> None:
    """Under Postgres a promotion commits its head and job, then sends its row and vector:
    their markers go in a transaction of their own, none held across a ClickHouse insert."""
    from uuid import uuid4

    from server.core import jobs
    from server.memory.app import promote
    from server.memory.store import pg_shared, vector_index

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def heads(*_a: Any, **_k: Any) -> dict[Any, Any]:
        return {}

    async def lock_head(*_a: Any, **_k: Any) -> pg_shared.WriterHead:
        log.append(("head", None))
        return pg_shared.WriterHead(uuid4(), 0, {})

    async def commit(_conn: Any, head: Any, row: Any, **kw: Any) -> jobs.Job:
        log.append(("head", None))
        payload = pg_shared.job_payload("n", head.memory_id, row, vector=kw["vector"])
        return jobs.Job("o", uuid4(), pg_shared.KIND, "n", payload, 1, 1, datetime.now(), 10**9)

    async def versions(keys: Any) -> dict[Any, int]:
        return {k: int(v) for k, v in zip(keys, [7] * len(keys), strict=True)}

    async def no_targets(_rows: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(refusals, "_refuse_unchecked_publication", nothing)
    monkeypatch.setattr(pg_memory, "heads_by_keys", heads)
    monkeypatch.setattr(pg_memory, "heads_on_connection", heads)
    monkeypatch.setattr(pg_memory, "unchanged", lambda *_a: True)
    monkeypatch.setattr(promote, "get_client", lambda: ch)
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    monkeypatch.setattr(pg_shared, "lock_head", lock_head)
    monkeypatch.setattr(pg_shared, "commit", commit)
    monkeypatch.setattr(pg_shared, "head_versions", versions)
    monkeypatch.setattr(pg_shared, "build_embedding_row", lambda **r: r)
    monkeypatch.setattr(vector_index, "read_targets", no_targets)
    monkeypatch.setattr(vector_index, "write_index_rows", nothing)
    monkeypatch.setattr(promote, "version_over", lambda *_a: 7)
    monkeypatch.setattr(jobs, "complete", nothing)
    source = MemoryRow(
        memory_id="11111111-1111-1111-1111-111111111111",
        org="o",
        namespace="ns",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k",
        memory_type="semantic",
        value="v",
        confidence=1.0,
        version=1,
        pinned=False,
        created_at=datetime(2026, 1, 1),
        expires_at=None,
    )
    vector = {**KEYED["loom.memory_embeddings"], "agent": "_shared", "scope": "shared"}
    vector.update(memory_key="k", embedding=[0.5], embedding_model="m")
    async with promote._promotion_admission(source, "k", definition=False) as held:
        job = await promote._write_shared(_shared_row(), vector, held)
    assert job is not None
    await promote.shared_publish.send_held(job)
    assert _kinds(log) == [
        "BEGIN",
        "lock",
        "head",
        "head",
        "COMMIT",
        "insert",
        "BEGIN",
        "mark",
        "COMMIT",
        "insert",
        "BEGIN",
        "mark",
        "COMMIT",
    ]


@pytest.mark.usefixtures("admitted", "replicated")
async def test_a_session_summary_marks_in_a_transaction_of_its_own(
    monkeypatch: pytest.MonkeyPatch, conn: _Conn, ch: ch_mod.CHClient, log: list[tuple[str, Any]]
) -> None:
    """The digest's checks commit its delivery row; its insert then commits the digest's
    markers in a transaction of their own, and that row is deleted after."""
    from server.memory.store import summary_sources

    class _Policy:
        async def enforce(self, _values: Any) -> Any:
            return None

    async def no_heads(*_a: Any, **_k: Any) -> dict[Any, Any]:
        return {}

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(summary_sources.blacklist_policy, "current_policy", _Policy)
    monkeypatch.setattr(summary_sources, "_source_heads", no_heads)
    monkeypatch.setattr(summary_sources, "_verified", lambda batch, *_a, **_k: batch)
    monkeypatch.setattr(pg_memory, "check_policy", nothing)
    monkeypatch.setattr(pg_memory, "policy_part", lambda *_a: None)
    row = {**KEYED["loom.session_summaries"], "summary_text": "s", "key_facts": []}
    assert await summary_sources.insert_verified_summaries(ch, [row]) == 1
    assert _kinds(log) == ["BEGIN", "lock", "COMMIT", "insert", "BEGIN", "mark", "COMMIT"]
    sends = [sql for kind, sql in log if kind == "sql" and "summary_deliveries" in sql]
    assert sends == [summary_sources._OPEN_DELIVERY, summary_sources._CLOSE_DELIVERY]
    assert log[-1] == ("sql", summary_sources._CLOSE_DELIVERY)


# Delivery clears (`pg_memory._complete_in`)


# When the journal row each locked delivery points at was committed.
COMMITTED_AT = datetime(2026, 1, 1, tzinfo=UTC)


def _locked(namespace: str, targets: int) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": namespace,
        "seq": 1,
        "committed_at": COMMITTED_AT,
        "targets": targets,
        "lease_token": pg_memory.FIRST_TOKEN,
        "lag_ms": 1.0,
    }


# Unconfirmed markers on a replicated ClickHouse (`server.core.unconfirmed`)


@pytest.fixture
def replicated(monkeypatch: pytest.MonkeyPatch) -> None:
    """A listing of self-managed replicas; loom.memory_chunks partitioned by month."""
    by_month = partition_of("toYYYYMM(created_at)")
    listing = unconfirmed.Listing("c", False, {"memory_chunks": by_month, "memory_evidence": None})
    monkeypatch.setattr(unconfirmed, "_listing", listing)


def _marks(log: list[tuple[str, Any]]) -> list[Any]:
    return [rows for kind, rows in log if kind == "mark"]


def _chunk(namespace: str, month: str, index: int) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": namespace,
        "session_id": "s",
        "chunk_index": index,
        "content_sha256": f"h{index}",
        "created_at": f"2026-{month}-01 00:00:00",
    }


@pytest.mark.usefixtures("replicated")
async def test_a_direct_write_marks_each_table_namespace_and_partition_in_its_block(
    conn: _Conn, ch: ch_mod.CHClient, log: list[tuple[str, Any]]
) -> None:
    async with pg.transaction():
        await ch.insert(
            "loom.memory_chunks",
            [
                _chunk("n", "01", 1),
                _chunk("n", "01", 2),
                _chunk("n", "02", 3),
                _chunk("m", "01", 4),
            ],
        )
        # A row that leaves a column of the key to ClickHouse witnesses nothing.
        turn = {**ROW, "agent": "a", "user_id": "-", "session_id": "-"}
        await ch.insert("loom.memory_evidence", [{**turn, "evidence_id": EVIDENCE}, turn])
    assert _kinds(log) == ["BEGIN", "insert", "insert", "mark", "COMMIT"]
    (marks,) = _marks(log)
    # One per table, namespace and partition, witnessed by one row of it, at no version.
    assert sorted((m[0], m[1], m[2], tuple(m[3])) for m in marks) == [
        ("o", "m", "memory_chunks", ("s", "4", "h4")),
        ("o", "n", "memory_chunks", ("s", "1", "h1")),
        ("o", "n", "memory_chunks", ("s", "3", "h3")),
        ("o", "n", "memory_evidence", ("a", "-", "-", EVIDENCE)),
    ]
    assert {m[4] for m in marks} == {0}


@pytest.mark.usefixtures("replicated")
async def test_a_direct_write_outside_a_transaction_marks_in_a_transaction_of_its_own(
    conn: _Conn, ch: ch_mod.CHClient, log: list[tuple[str, Any]]
) -> None:
    await ch.insert("loom.shared", [{**ROW, "memory_key": "k", "version": 3}])
    assert _kinds(log) == ["insert", "BEGIN", "mark", "COMMIT"]
    assert _marks(log) == [[("o", "n", "shared", ["k"], 3, "-")]]


async def test_one_server_marks_nothing(
    conn: _Conn, ch: ch_mod.CHClient, log: list[tuple[str, Any]]
) -> None:
    await ch.insert("loom.memory_chunks", [_chunk("n", "01", 1)])
    conn.locked = [_locked("n", pg_memory.MEMORY_ROW | pg_memory.SEARCH_DOC)]
    await pg_memory.complete(
        [("o", "n", 1)], pg_memory.MEMORY_ROW | pg_memory.SEARCH_DOC, tokens=pg_memory.FIRST_TOKEN
    )
    assert "mark" not in _kinds(log)


@pytest.mark.usefixtures("replicated")
async def test_a_clear_marks_each_searched_target_it_clears_unless_confirmed(
    conn: _Conn, log: list[tuple[str, Any]]
) -> None:
    owed = pg_memory.MEMORY_ROW | pg_memory.SEARCH_DOC | pg_memory.AUDIT_ROW
    conn.locked = [_locked("n", owed)]
    await pg_memory.complete_each([pg_memory.Clear(("o", "n", 1), owed, model="m")])
    # The revision's key and version are read by the insert itself from the journal row
    # the delivery points at; its search document's marker names the model it was built
    # with.
    assert _marks(log) == [[("o", "n", 1, COMMITTED_AT, pg_memory.SEARCHED, "m")]]
    assert _kinds(log) == ["BEGIN", "mark", "COMMIT"]
    log.clear()
    await pg_memory.complete_each([pg_memory.Clear(("o", "n", 1), owed, confirmed=owed)])
    # A confirmed clear sends its two locking reads, its delete and its update, and nothing
    # else.
    assert _kinds(log) == ["BEGIN", "COMMIT"]
    assert len([sql for kind, sql in log if kind == "sql"]) == 4
    log.clear()
    await pg_memory.complete_each(
        [pg_memory.Clear(("o", "n", 1), pg_memory.SEARCHED, confirmed=pg_memory.SEARCH_DOC)]
    )
    assert _marks(log) == [[("o", "n", 1, COMMITTED_AT, pg_memory.MEMORY_ROW, "")]]
    # A search document's marker needs its model.
    with pytest.raises(ValueError, match="model"):
        await pg_memory.complete(
            [("o", "n", 1)], pg_memory.SEARCH_DOC, tokens=pg_memory.FIRST_TOKEN
        )


@pytest.mark.usefixtures("replicated")
async def test_a_clear_marks_its_targets_before_it_deletes_their_staged_vectors(
    conn: _Conn, log: list[tuple[str, Any]]
) -> None:
    """A completion inserts its markers before it clears the deliveries, so the clear's
    delete of the revisions' staged vectors skips one whose search document's marker
    stands, this clear's or an earlier one's: a search scores it from them until the
    marker goes (`pg_memory._STAMP_LATE`, its delete and its update each)."""
    conn.locked = [_locked("n", pg_memory.SEARCHED)]
    await pg_memory.complete_each([pg_memory.Clear(("o", "n", 1), pg_memory.SEARCHED, model="m")])
    steps = [
        "mark" if kind == "mark" else "clear"
        for kind, sql in log
        if kind == "mark" or (kind == "sql" and "unstaged AS" in sql)
    ]
    assert steps == ["mark", "clear", "clear"]
    assert (
        "AND NOT EXISTS (SELECT FROM loom.memory_unconfirmed u WHERE (u.org, u.namespace, "
        "u.seq) = (d.org, d.namespace, d.seq) AND u.tbl = 'memory_embeddings')"
    ) in pg_memory._STAMP_LATE


def test_a_markers_witness_is_its_tables_key_as_rmt_carry_holds_it() -> None:
    """The witness of a delivery's search document is the table's ORDER BY after org and
    namespace (scope and model included), as the confirm looks it up."""
    key = rmt_carry.key("loom.memory_embeddings")
    assert [c for c, _ in unconfirmed.spec("memory_embeddings").columns] == list(key[2:])
    assert "scope" in key and "embedding_model" in key
    sql = pg_memory._mark_sql()
    assert "'private'::text, d.model" in sql
    assert "JOIN loom.memory_journal j ON (j.org, j.namespace, j.seq, j.committed_at) = " in sql
