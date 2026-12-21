"""Under Postgres a delivery's ClickHouse sends (the publication lanes' memory rows,
search documents and old vectors' retirement) take no fence: each runs under its delivery
lease, takes the refusal locks and checks the refusals in its Postgres transaction, and
sends its insert inside it. A content send, a search document no delivery owes among them,
commits a content delivery row instead (`content_deliveries`). Any other send raises there;
under ClickHouse alone every sender keeps its fence.
docs/architecture/rolling-upgrades.md, rules 317 and 468."""

from __future__ import annotations

import contextvars
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import pytest

from server.core import content_deliveries, lease_writes, pg, pg_lease, retention_stamps
from server.core.errors import BackendUnavailableError, ValidationError
from server.core.hashing import served_row_value, sha256_value
from server.memory.store import (
    embeddings,
    inserts,
    pg_memory,
    pg_publish,
    refusals,
    vector_index,
)
from server.memory.store.pg_memory import AUDIT_ROW, MEMORY_ROW, SEARCH_DOC
from server.memory.store.rows import (
    IdentityKey,
    build_memory_version_row,
    identity_key,
    search_document_row,
)
from tests.unit.claims_fake import FakeLeaseRows
from tests.unit.test_memory_verify import _row

_VALUE = "the side door code is 4417"
_SEQ = ("o", "ns", 1)

# The number of the Postgres transaction the running code is in.
_open: contextvars.ContextVar[int | None] = contextvars.ContextVar("open", default=None)
# `_PG_PROBE`'s $3 to $14: the candidate fingerprints of its three legs.
_CANDIDATES = slice(2, 14)


class _Stores:
    """Postgres and ClickHouse as a send meets them. Each Postgres transaction is a
    numbered `_Connection`; `events` holds each refusal lock and check by that number, and
    each ClickHouse insert with the transaction it ran in. ClickHouse holds `live` search
    documents and nothing else."""

    def __init__(self, keeper: Any, leases: FakeLeaseRows) -> None:
        self.keeper, self.leases = keeper, leases
        self.events: list[tuple[Any, ...]] = []
        self.fences: list[list[str]] = []
        self.inserted: dict[str, list[dict[str, Any]]] = {}
        self.heads: dict[IdentityKey, dict[str, Any]] = {}
        self.live: list[dict[str, Any]] = []
        # The policy read's rows, and whether an erasure holds the namespace's lock.
        self.policy: list[dict[str, Any]] = []
        self.locked = False
        self.transactions = 0

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[_Connection]:
        self.transactions += 1
        token = _open.set(self.transactions)
        try:
            yield _Connection(self, self.transactions)
        finally:
            _open.reset(token)

    async def insert(self, table: str, rows: Any, **_: Any) -> None:
        self.events.append(("insert", table, _open.get()))
        self.inserted.setdefault(table, []).extend(dict(r) for r in rows)

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        if "FROM loom.memory_embeddings" in sql:
            return [dict(r) for r in self.live]
        return []

    async def execute(self, sql: str, params: Any = None, **_: Any) -> None:
        return None

    def unfenced(self) -> bool:
        return self.fences == [] and self.keeper.sql == [] and self.leases.sent == []

    def checked_before(self, table: str) -> None:
        """Each insert into `table` ran in a transaction that took the refusal locks and
        then checked the refusals before it."""
        sent = [(at, e[2]) for at, e in enumerate(self.events) if e[:2] == ("insert", table)]
        assert sent, table
        for at, n in sent:
            before = self.events[:at]
            assert n is not None and ("lock", n) in before and ("check", n) in before
            assert before.index(("lock", n)) < before.index(("check", n))


class _Connection:
    """One Postgres transaction as the refusal check reads it: the policy read answers
    the stores' `policy`, a fingerprint probe matches where a scope holds a row, and the
    shared try-lock fails while an erasure holds the namespace."""

    def __init__(self, stores: _Stores, n: int) -> None:
        self.stores, self.n = stores, n

    async def execute(self, sql: str, *args: Any) -> None:
        if sql == content_deliveries._DELETE:
            self.stores.events.append(("close", self.n))

    async def fetchval(self, sql: str, *args: Any) -> Any:
        return not self.stores.locked if "pg_try_advisory" in sql else None

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if "AS found" in sql:
            return [{"found": True}] if self.stores.policy and any(args[_CANDIDATES]) else []
        return list(self.stores.policy)


@pytest.fixture
def stores(
    monkeypatch: pytest.MonkeyPatch, memory_insert_keeper: Any, lease_row_table: FakeLeaseRows
) -> _Stores:
    """Postgres authority, fakes of `loom.leases` and of the Keeper that record every
    lease statement, and every fence asked for."""
    s = _Stores(memory_insert_keeper, lease_row_table)
    real_fenced, real_lock, real_check = (
        lease_writes.fenced_many,
        refusals.lock_postgres,
        refusals.check_postgres,
    )

    def fenced_many(names: list[str], **kwargs: Any) -> Any:
        s.fences.append(names)
        return real_fenced(names, **kwargs)

    async def lock(conn: _Connection, rows: Any, **kwargs: Any) -> None:
        s.events.append(("lock", conn.n))
        await real_lock(conn, rows, **kwargs)

    async def check(conn: _Connection, rows: Any, **kwargs: Any) -> None:
        s.events.append(("check", conn.n))
        await real_check(conn, rows, **kwargs)

    async def heads(keys: Any, **_: Any) -> dict[IdentityKey, dict[str, Any]]:
        return {k: s.heads[k] for k in keys if k in s.heads}

    async def on_connection(conn: Any, keys: Any, **_: Any) -> dict[IdentityKey, dict[str, Any]]:
        return await heads(keys)

    async def no_targets(rows: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "transaction", s.transaction)
    monkeypatch.setattr(lease_writes, "fenced_many", fenced_many)
    monkeypatch.setattr(refusals, "lock_postgres", lock)
    monkeypatch.setattr(refusals, "check_postgres", check)
    monkeypatch.setattr(pg_memory, "heads_by_keys", heads)
    monkeypatch.setattr(pg_memory, "heads_on_connection", on_connection)
    monkeypatch.setattr(vector_index, "read_targets", no_targets)
    return s


def _head(stores: _Stores, version: int = 100) -> dict[str, Any]:
    """A live memory row the authority holds as its key's head."""
    row = build_memory_version_row(_row(value=_VALUE, version=version))
    row["content_sha256"] = sha256_value(served_row_value(row))
    stores.heads[identity_key(row)] = row
    return row


def _document(row: dict[str, Any]) -> dict[str, Any]:
    return search_document_row(
        row, embedding_model="m", embedding=[0.5], key_embedding=[], key_text="", excerpt=_VALUE
    )


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The content delivery statements a send runs on their own (`content_deliveries`)."""
    sent: list[str] = []

    async def execute(sql: str, *args: Any) -> str:
        sent.append(sql)
        return "OK"

    monkeypatch.setattr(pg, "execute", execute)
    return sent


def _commits_a_content_row(stores: _Stores, opened: list[str], table: str) -> None:
    """The row opened before the checked transaction and closed in it after the insert,
    and no fence."""
    assert opened == [content_deliveries._OPEN]
    stores.checked_before(table)
    (insert,) = [e for e in stores.events if e[0] == "insert"]
    assert stores.events[stores.events.index(insert) + 1] == ("close", insert[2])
    assert stores.unfenced()


def _keeps_its_fence(stores: _Stores) -> None:
    """One fence, which took its stripes as Keeper keys."""
    assert len(stores.fences) == 1
    assert any("_migration_lock" in sql for sql in stores.keeper.sql)


async def test_the_publication_lanes_memory_rows_go_without_a_fence(
    stores: _Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    cleared: list[Any] = []

    async def complete(seqs: Any, done: int, **_: Any) -> None:
        cleared.append((list(seqs), done))

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(pg_memory, "complete", complete)
    monkeypatch.setattr(pg_publish, "insert_audit_rows", nothing)
    await pg_publish.publish_rows(
        [_head(stores)],
        [],
        [_SEQ],
        tokens=2,
        deadline=time.monotonic() + 30,
        retried=True,
        ch=stores,
    )
    assert cleared == [([_SEQ], MEMORY_ROW | AUDIT_ROW)]
    stores.checked_before("loom.memory")
    assert stores.unfenced()


async def test_a_retirement_of_old_vectors_goes_without_a_fence(
    stores: _Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bare tombstones a delivery owes its key's older search documents."""
    cleared: list[Any] = []

    async def complete(seqs: Any, done: int, **_: Any) -> None:
        cleared.append((list(seqs), done))

    monkeypatch.setattr(pg_memory, "complete", complete)
    old = _head(stores, version=100)
    stores.live = [_document(old)]
    row = _head(stores, version=200)
    await pg_publish.retire_old_vectors(
        [row], [_SEQ], tokens=2, deadline=time.monotonic() + 30, ch=stores
    )
    [tombstone] = stores.inserted["loom.memory_embeddings"]
    assert tombstone["version"] == 200 and tombstone["tombstoned_at"] is not None
    assert tombstone["content_excerpt"] == ""
    assert cleared == [([_SEQ], pg_memory.OLD_VECTORS)]
    stores.checked_before("loom.memory_embeddings")
    assert stores.unfenced()


async def test_the_publication_lanes_search_documents_go_without_a_fence(
    stores: _Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import after_write, pg_delivery

    row = _head(stores)
    claim = pg_memory.Claimed(
        org="o",
        namespace="ns",
        seq=1,
        targets=SEARCH_DOC,
        lease_token=2,
        attempts=1,
        row=row,
        audit={},
        deadline=time.monotonic() + 60,
        staged=pg_memory.Staged("m", [1.0, 0.0], []),
    )
    cleared: list[Any] = []

    async def none(*_: Any, **__: Any) -> None:
        return None

    async def held(*_: Any, **__: Any) -> dict[Any, str]:
        return {}

    async def heads(owed: Any, deadline: float) -> Any:
        return owed

    def documents(built: Any, **_: Any) -> list[dict[str, Any]]:
        return [_document(c.row) for c in built]

    async def complete_each(clears: list[pg_memory.Clear]) -> None:
        cleared.extend((c.seq, c.done) for c in clears)

    monkeypatch.setattr("server.core.ch.get_client", lambda: stores)
    monkeypatch.setattr(pg_publish, "publish_rows", none)
    monkeypatch.setattr(pg_publish, "held_document_keys", held)
    monkeypatch.setattr(pg_publish, "retire_kind_records", none)
    monkeypatch.setattr(pg_delivery, "_still_heads", heads)
    monkeypatch.setattr(pg_delivery, "_search_documents", documents)
    monkeypatch.setattr(pg_delivery, "_retire_old_vectors", none)
    monkeypatch.setattr(after_write, "index_late_rows", lambda rows, **kw: None)
    monkeypatch.setattr(pg_memory, "complete_each", complete_each)
    assert await pg_delivery._publish([replace(claim)]) == 1
    assert cleared == [(_SEQ, SEARCH_DOC)]
    stores.checked_before("loom.memory_embeddings")
    assert stores.unfenced()


async def _deliver(stores: _Stores, send: str, *, leased: bool = True) -> None:
    """A delivery's send of `send`, under its delivery lease unless not `leased`."""
    row = _head(stores)
    with pg_lease.leased(time.monotonic() + 30 if leased else None):
        if send == "memory_row":
            await inserts.insert_memory_versions([row], ch=stores, published=True)
        else:
            await inserts.insert_embedding_rows([_document(row)], ch=stores, delivered=True)


@pytest.mark.parametrize("send", ["memory_row", "document"])
async def test_a_delivery_send_of_an_erased_value_is_refused_without_a_fence(
    stores: _Stores, send: str
) -> None:
    stores.policy = [{"held_kind": "namespace", "holder": "", "kind": "value", "units": 0}]
    with pytest.raises(ValidationError, match="refused"):
        await _deliver(stores, send)
    assert stores.inserted == {} and stores.unfenced()


@pytest.mark.parametrize("send", ["memory_row", "document"])
async def test_a_delivery_send_waits_for_an_unfinished_erasure_of_its_scope(
    stores: _Stores, send: str
) -> None:
    """The erasure ledger, read in the send's transaction, still holds intake back."""
    stores.policy = [
        {
            "held_kind": "",
            "holder": "",
            "kind": "",
            "units": -1,
            "erasure_type": "namespace",
            "erasure_value": "ns",
        }
    ]
    with pytest.raises(BackendUnavailableError) as refused:
        await _deliver(stores, send)
    assert isinstance(refused.value, refusals.ErasureUnfinished)
    assert stores.inserted == {} and stores.unfenced()


@pytest.mark.parametrize("send", ["memory_row", "document"])
async def test_a_delivery_send_answers_refusal_locked_while_an_erasure_holds_the_scope(
    stores: _Stores, send: str
) -> None:
    stores.locked = True
    with pytest.raises(refusals.RefusalLocked):
        await _deliver(stores, send)
    assert stores.inserted == {} and stores.unfenced()


@pytest.mark.parametrize("send", ["memory_row", "document"])
async def test_a_delivery_send_reads_its_retention_stamps_before_its_transaction(
    stores: _Stores, send: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The send holds its transaction's pooled connection through the insert, and the
    stamper reads Postgres: it reads once, before the transaction, so no send waits for a
    second connection while it holds one. Every stamped row takes that read."""
    reads: list[int | None] = []

    async def stamper(_ch: Any, _table: str, rows: list[dict[str, Any]]) -> float:
        reads.append(_open.get())
        for r in rows:
            r.update(retention_days=7, org_retention_days=30, warm_days=3)
        return time.monotonic()

    async def insert(table: str, rows: Any, **kw: Any) -> None:
        await retention_stamps.stamp_rows(stores, table, rows)  # as `ch.insert` does
        await _Stores.insert(stores, table, rows, **kw)

    monkeypatch.setattr(retention_stamps, "_stamper", stamper)
    monkeypatch.setattr(stores, "insert", insert)
    await _deliver(stores, send)
    assert reads == [None]
    sent = {t: r for t, r in stores.inserted.items() if retention_stamps.stamped(t)}
    assert sent
    for table, rows in sent.items():
        stores.checked_before(table)
        assert {(r["retention_days"], r["org_retention_days"], r["warm_days"]) for r in rows} == {
            (7, 30, 3)
        }


@pytest.mark.parametrize("send", ["memory_row", "document"])
async def test_a_delivery_send_outside_a_delivery_lease_raises_before_any_lock_or_insert(
    stores: _Stores, send: str
) -> None:
    """Without a fence, the lease is what bounds the send for the erasure's capture."""
    with pytest.raises(RuntimeError, match="delivery lease"):
        await _deliver(stores, send, leased=False)
    assert stores.events == [] and stores.inserted == {} and stores.unfenced()


async def test_a_document_sent_by_any_other_writer_commits_a_content_row(
    stores: _Stores, opened: list[str]
) -> None:
    row = _head(stores)
    await inserts.insert_embedding_rows([_document(row)], ch=stores)
    assert stores.inserted["loom.memory_embeddings"]
    _commits_a_content_row(stores, opened, "loom.memory_embeddings")


async def test_a_high_rows_vector_fence_commits_a_content_row(
    stores: _Stores, opened: list[str]
) -> None:
    row = _head(stores)
    assert await embeddings.fence_vectors([(identity_key(row), 200)], model="m", ch=stores) == 1
    _commits_a_content_row(stores, opened, "loom.memory_embeddings")


async def test_a_bare_retirement_that_is_not_a_delivery_commits_a_content_row(
    stores: _Stores, opened: list[str]
) -> None:
    old = _head(stores, version=100)
    stores.live = [_document(old)]
    row = _head(stores, version=200)
    assert await embeddings.retire_vectors_for_keys(
        [(identity_key(row), 200)], ch=stores, bare=True
    )
    _commits_a_content_row(stores, opened, "loom.memory_embeddings")


async def test_a_reject_with_no_hash_commits_a_content_row(
    stores: _Stores, opened: list[str]
) -> None:
    old = _head(stores, version=100)
    stores.live = [_document(old)]
    row = _head(stores, version=200)
    assert await embeddings.reject_embedding_rows([(identity_key(row), 200, None)], ch=stores)
    _commits_a_content_row(stores, opened, "loom.memory_embeddings")


async def test_raw_content_commits_a_content_row_and_takes_no_fence(
    stores: _Stores, opened: list[str]
) -> None:
    """A content send opens its delivery row before the checked transaction and closes it
    in that transaction after the insert (`content_deliveries`)."""
    chunk = {**_head(stores), "content": _VALUE, "caption": "", "chunk_index": 0}
    await refusals.insert_content_rows(stores, "loom.memory_chunks", [chunk])
    assert stores.inserted["loom.memory_chunks"]
    _commits_a_content_row(stores, opened, "loom.memory_chunks")


async def test_under_postgres_a_send_that_would_take_a_stripe_raises_before_any_lock(
    stores: _Stores,
) -> None:
    """The erasure's refusal step drains no fence under Postgres, so no send may take a
    stripe there: `fence_slots`, which every sender's stripes go through, raises, and so
    does a publication that is neither a delivery's nor a content send."""
    with pytest.raises(RuntimeError, match="no send takes a refusal fence"):
        refusals.fence_slots([_head(stores)])
    with pytest.raises(RuntimeError, match="no send takes a refusal fence"):
        async with refusals.publication(stores, [_head(stores)]):
            pytest.fail("a fenced send ran under Postgres")
    assert stores.events == [] and stores.unfenced()


async def test_under_clickhouse_alone_an_extraction_payload_keeps_its_fence(
    stores: _Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import extraction_queue

    raw = {
        **{c: "-" for c in ("agent", "user_id", "session_id")},
        "org": "o",
        "namespace": "ns",
        "queue_id": "q",
        "payload": json.dumps({"messages": [{"role": "user", "content": _VALUE}]}),
        "last_error": "",
    }
    monkeypatch.setattr(pg, "enabled", lambda: False)
    await extraction_queue._insert_rows(stores, [raw], skip_refused=False, create=True)
    assert stores.inserted[extraction_queue.TABLE]
    _keeps_its_fence(stores)


async def test_under_clickhouse_alone_a_delivered_send_keeps_its_fence(
    stores: _Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    async with refusals.publication(stores, [_head(stores)], committed=True, delivered=True):
        pass
    _keeps_its_fence(stores)


async def test_only_a_bare_retirement_is_a_delivery() -> None:
    with pytest.raises(ValueError, match="bare"):
        await embeddings.retire_vectors_for_keys([], delivered=True)
