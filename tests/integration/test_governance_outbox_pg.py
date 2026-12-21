"""Under the Postgres authority a removal's governance record commits in its head's
transaction, against Postgres, on a database of the test's own (LOOM_PG_DSN;
`commit_pending` in `pg_memory.commit_versions`, `pg_shared.commit` and
`pg_documents.commit`): a head commit
that fails after the record leaves neither, one that commits leaves both, and a removal
whose block fails after a failed commit writes its record on the way out, since replaying
a restrictive record only restricts. The idempotency sweep, a housekeeping delete, writes
none (server/core/governance_journal.py)."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import (
    election_fence,
    governance_journal,
    idempotency,
    mode_steps,
    pg,
    pg_code_repos,
)
from server.core.election_fence import UNFENCED
from server.core.logging_config import request_id_var
from server.knowledge.store import pg_documents
from server.memory.store import pg_memory, pg_shared, rows
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "governance_journal_store", "")
        monkeypatch.setattr(settings, "cell", "")
        # The repository registry's head was copied, as a boot leaves it.
        monkeypatch.setattr(mode_steps, "_passed", {pg_code_repos.STEP})
        try:
            yield target
        finally:
            await pg.close_pool()


@pytest.fixture
def request_id() -> Iterator[str]:
    """The request id the removals run under, which their records carry as change_id."""
    rid = uuid.uuid4().hex
    token = request_id_var.set(rid)
    yield rid
    request_id_var.reset(token)


class _Refused(Exception):
    """A write the commit makes after the record, refused."""


def _refuse(*_a: Any, **_k: Any) -> Any:
    raise _Refused()


async def _outbox() -> list[dict[str, Any]]:
    found = await pg.fetch(
        "SELECT record_id::text, kind, effect, change_id, org, namespace, agent, user_id, "
        "session_id FROM loom.governance_outbox ORDER BY committed_at"
    )
    return [dict(r) for r in found]


async def _memory() -> pg_memory.Committed:
    value = "the deploy window is friday"
    row = rows.build_first_version_row(
        {
            "org": "o",
            "namespace": "ns",
            "agent": "a",
            "user_id": "u1",
            "session_id": "s1",
            "memory_key": "k",
            "memory_type": "semantic",
            "value": value,
            "confidence": 0.9,
            "content_sha256": hashlib.sha256(value.encode()).hexdigest(),
            "actor": "user:a",
            "source_class": "user",
            "version": rows.next_version(),
        },
        now=datetime.now(UTC),
    )
    return await pg_memory.commit_versions([row], [{}], writer="human:test", rules={})


async def _tombstone(stored: dict[str, Any]) -> None:
    head = rows._hydrate(stored)
    tombstone = rows.build_memory_version_row(
        head, tombstoned_at=datetime.now(UTC), version=rows.version_over(head), expires_at=None
    )
    await pg_memory.commit_versions([tombstone], [{}], writer="human:test", rules={})


async def _live_memories() -> int:
    return int(
        await pg.fetchval(
            "SELECT count(*) FROM loom.memory_current WHERE org = 'o' "
            "AND row->>'tombstoned_at' IS NULL"
        )
    )


def _memory_removal() -> Any:
    return governance_journal.removal(
        "memory.delete",
        org="o",
        namespace="ns",
        body={"ids": ["m1"]},
        actor="user:a",
        agent="a",
        user_id="u1",
        session_id="s1",
        in_pg_commit=True,
    )


async def test_a_memory_removal_and_its_record_commit_together(
    dsn: str, request_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    (head,) = (await _memory()).rows

    # The head's commit fails after the record was written in its transaction.
    with monkeypatch.context() as m:
        m.setattr(pg_memory.jobs, "enqueue_all", _refuse)
        async with _memory_removal():
            with pytest.raises(_Refused):
                await _tombstone(head)
    assert await _live_memories() == 1 and await _outbox() == []

    async with _memory_removal() as (record_id,):
        await _tombstone(head)
    assert await _live_memories() == 0
    (row,) = await _outbox()
    assert row == {
        "record_id": record_id,
        "kind": "memory.delete",
        "effect": "restrictive",
        "change_id": request_id,
        "org": "o",
        "namespace": "ns",
        "agent": "a",
        "user_id": "u1",
        "session_id": "s1",
    }


async def test_a_removal_that_fails_after_a_failed_commit_records_on_the_way_out(
    dsn: str, request_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    (head,) = (await _memory()).rows
    monkeypatch.setattr(pg_memory.jobs, "enqueue_all", _refuse)
    with pytest.raises(_Refused):
        async with _memory_removal() as (record_id,):
            await _tombstone(head)
    assert await _live_memories() == 1
    assert [r["record_id"] for r in await _outbox()] == [record_id]


async def _shared_head() -> None:
    """A live shared head, as a promotion commits it."""
    row = dict.fromkeys(rows.SHARED_PERSISTED_COLS, "")
    row.update(
        org="o",
        namespace="ns",
        memory_key="k",
        value="the deploy window is friday",
        memory_type="fact",
        confidence=0.9,
        promoted_from=[],
        promoted_from_candidate_id=None,
        promoted_at=datetime(2026, 1, 1),
        reversible_until=None,
        superseded_by=None,
        tombstoned_at=None,
        version=1,
    )
    await pg.execute(
        "INSERT INTO loom.shared_current (org, namespace, memory_key, memory_id, version, "
        "content_sha256, row, actor, source_class, updated_at) "
        "VALUES ('o', 'ns', 'k', $1, 1, 'sha', $2, 'user:a', 'user', now())",
        uuid.uuid4(),
        pg_shared.encode_row(row),
    )


async def _retire_shared_head() -> None:
    """The demote's transaction: the key's head becomes its tombstone."""
    async with pg.transaction() as conn:
        head = await pg_shared.read_head("o", "ns", "k", conn=conn, lock="UPDATE")
        assert head is not None
        when = datetime.now(UTC).replace(tzinfo=None)
        tomb = pg_shared.version_only_row(head.row, version=head.version + 1, when=when)
        await pg_shared.commit(
            conn,
            head,
            tomb,
            content_sha256="",
            actor="user:a",
            source_class="user",
            sources={},
            lease_s=1.0,
        )


async def _live_shared() -> int:
    return int(
        await pg.fetchval(
            "SELECT count(*) FROM loom.shared_current WHERE org = 'o' "
            "AND row->>'tombstoned_at' IS NULL"
        )
    )


def _demotion() -> Any:
    return governance_journal.removal(
        "memory.demote",
        org="o",
        namespace="ns",
        body={"memory_keys": ["k"]},
        actor="user:a",
        in_pg_commit=True,
    )


async def test_a_demote_and_its_record_commit_together(
    dsn: str, request_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _shared_head()

    with monkeypatch.context() as m:
        m.setattr(pg_shared.jobs, "enqueue_held", _refuse)
        async with _demotion():
            with pytest.raises(_Refused):
                await _retire_shared_head()
    assert await _live_shared() == 1 and await _outbox() == []

    async with _demotion() as (record_id,):
        await _retire_shared_head()
    assert await _live_shared() == 0
    assert [(r["record_id"], r["kind"], r["change_id"]) for r in await _outbox()] == [
        (record_id, "memory.demote", request_id)
    ]


def _document(uri: str, version: int, *, deleted: bool = False) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "ns",
        "source_uri": uri,
        "version": version,
        "revision": version,
        "doc_id": f"{uri}-{version}",
        "user_id": "-",
        "superseded_at": "2026-01-01 00:00:00" if deleted else None,
    }


async def _deleted_heads() -> int:
    return int(
        await pg.fetchval("SELECT count(*) FROM loom.knowledge_heads WHERE org = 'o' AND deleted")
    )


def _document_removal() -> Any:
    return governance_journal.removal(
        "knowledge.delete", org="o", namespace="ns", body={"addresses": ["a"]}, in_pg_commit=True
    )


async def test_a_document_removal_and_its_record_commit_together(
    dsn: str, request_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await pg_documents.commit([_document("doc-a", 1)], over={"doc-a": 0}, targets={"doc-a": 1})
    tombstone = [_document("doc-a", 2, deleted=True)]

    with monkeypatch.context() as m:
        m.setattr(pg_documents.usage_counts, "apply", _refuse)
        async with _document_removal():
            with pytest.raises(_Refused):
                await pg_documents.commit(tombstone, over={"doc-a": 1}, targets={"doc-a": 1})
    assert await _deleted_heads() == 0 and await _outbox() == []

    async with _document_removal() as (record_id,):
        await pg_documents.commit(tombstone, over={"doc-a": 1}, targets={"doc-a": 1})
    assert await _deleted_heads() == 1
    assert [(r["record_id"], r["kind"]) for r in await _outbox()] == [
        (record_id, "knowledge.delete")
    ]


async def test_the_idempotency_sweep_writes_no_record(dsn: str) -> None:
    for _ in range(2):
        await pg.execute(
            "INSERT INTO loom.idempotency (org, key_hash, subject, operation, request_digest, "
            "state, expires_at) VALUES ('o', $1, 's', 'memory.set', 'd', 'done', "
            "now() - interval '1 hour')",
            uuid.uuid4().hex,
        )
    with governance_journal.not_journalled("pg.retention_sweep"), election_fence.bound(UNFENCED):
        assert (await idempotency.sweep_expired(10))[0] == 2
    assert await _outbox() == []
