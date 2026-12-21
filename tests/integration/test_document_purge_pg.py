"""The document purge under the Postgres authority, against a server run with
LOOM_STORAGE_AUTHORITY=postgres: a purged document has no head or delivery left in
Postgres, the removed `doc_id` and every older one ClickHouse still holds are kept as
evidence, and a write built from a version read before the purge is refused
(`DocumentErased`), so nothing republishes it. On a database of the test's own, a head
the purge's floors did not account for keeps its rows (`pg_documents.locked_floors`), and
an ingestion job created since the removal stays.

The first case is skipped against a server of the ClickHouse authority; the second
needs LOOM_PG_DSN only.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.unit.document_admission import admitting

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def pg_conn(control_plane_url: str) -> AsyncIterator[Any]:
    """A connection to the Postgres authority the server under test runs on; skips
    otherwise."""
    import asyncpg

    from server.core import pg
    from server.core.ch import get_client

    dsn = os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10) as c:
        health = (await c.get("/v1/health")).json()
    if health.get("storage_authority") != "postgres":
        pytest.skip("the server under test is not of the Postgres authority")
    assert pg.enabled(), "the pytest process needs LOOM_STORAGE_AUTHORITY=postgres too"
    conn = await asyncpg.connect(dsn)
    await pg.init_connection(conn)
    ch = get_client()
    await ch.connect()
    try:
        yield conn
    finally:
        await ch.disconnect()
        await pg.close_pool()
        await conn.close()


async def _add(org: str, ns: str, uri: str, content: str) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    out = await handle_knowledge_upsert(
        KnowledgeUpsertInput(org=org, namespace=ns, source_uri=uri, content=content)
    )
    assert out.written, out


async def _doc_ids(org: str, ns: str, uri: str) -> set[str]:
    """The doc_ids of every version of the address ClickHouse holds, no FINAL."""
    from server.core.ch import get_client

    rows = await get_client().query_all(
        "SELECT toString(doc_id) AS doc_id FROM loom.documents WHERE org = {o:String}"
        " AND namespace = {n:String} AND source_uri = {u:String}",
        {"o": org, "n": ns, "u": uri},
    )
    return {str(r["doc_id"]) for r in rows}


async def test_a_purge_leaves_no_head_and_fences_the_ids_it_finds(pg_conn: Any) -> None:
    from server.knowledge.app import document_removals
    from server.knowledge.domain.removals import Decided, NoHolds
    from server.knowledge.store import documents as documents_repo
    from server.knowledge.store import pg_documents
    from server.knowledge.workers import document_purge as worker

    org, ns, uri = unique_org("pgpurge"), f"kb-{uuid.uuid4().hex[:8]}", "notes/plan.md"
    await _add(org, ns, uri, "The first plan names a customer.")
    first = await documents_repo.get_one(org, ns, uri)
    await _add(org, ns, uri, "The second plan names a price.")
    read = await documents_repo.get_one(org, ns, uri)
    assert first is not None and read is not None and first.doc_id != read.doc_id

    removed = await document_removals.privacy_remove(
        org,
        ns,
        [uri],
        cause="optout",
        source=None,
        pass_id="p1",
        actor="worker:t",
        held=NoHolds(),
        decided=Decided("opt_out"),
    )
    assert removed.removed == [uri]
    records = await document_removals.removals_where(org, ns, state="removed", limit=10)
    # A merge may already have collapsed the first revision: the purge fences the ids
    # ClickHouse holds, every version read, and the one the removal recorded.
    held = await _doc_ids(org, ns, uri)
    assert await worker._purge_batch(org, ns, records, "p2") == (1, 0, 0)

    for table in ("knowledge_heads", "knowledge_deliveries"):
        left = await pg_conn.fetchval(
            f"SELECT count(*) FROM loom.{table} WHERE org = $1 AND namespace = $2"
            " AND source_uri = $3",
            org,
            ns,
            uri,
        )
        assert left == 0, table
    kept = {
        str(r["doc_id"])
        for r in await pg_conn.fetch(
            "SELECT doc_id FROM loom.erased_documents WHERE org = $1 AND namespace = $2",
            org,
            ns,
        )
    }
    assert {read.doc_id, *held} <= kept

    late = documents_repo.build_document_row(read, version=time.time_ns(), title="edited")
    with pytest.raises(pg_documents.DocumentErased):
        await documents_repo.insert_one(late, admission=admitting(late), over=read.version)
    assert await documents_repo.get_one(org, ns, uri) is None
    (record,) = await document_removals.removals_where(org, ns, state="purged", limit=10)
    assert record.cause == "optout"


@pytest.fixture
async def own_pg(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """A connection to a migrated database of the test's own, the process's pool on it."""
    import asyncpg

    from server.core import pg
    from server.settings import settings

    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        conn = await asyncpg.connect(target)
        try:
            yield conn
        finally:
            await conn.close()
            await pg.close_pool()


async def _seed(conn: Any, uri: str, revision: int, *, deleted: bool, owed: list[int]) -> None:
    """A head at `revision` and a delivery of each revision of `owed`, its lease ended."""
    row = json.dumps({"source_uri": uri, "revision": revision, "doc_id": f"d-{uri}-{revision}"})
    await conn.execute(
        "INSERT INTO loom.knowledge_heads (org, namespace, source_uri, version, revision,"
        " deleted, user_id, row) VALUES ('o', 'ns', $1, $2, $3, $4, '-', $5::text::jsonb)",
        uri,
        100 + revision,
        revision,
        deleted,
        row,
    )
    for rev in owed:
        await conn.execute(
            "INSERT INTO loom.knowledge_deliveries (org, namespace, source_uri, version,"
            " user_id, row, targets, lease_until) VALUES ('o', 'ns', $1, $2, '-',"
            " $3::text::jsonb, 1, now() - interval '1 hour')",
            uri,
            100 + rev,
            json.dumps({"revision": rev, "doc_id": f"d-{uri}-{rev}"}),
        )


async def _job(conn: Any, uri: str, name: str, state: str, created_at: datetime) -> None:
    await conn.execute(
        "INSERT INTO loom.knowledge_jobs (org, namespace, ingestion_id, source_uri, state,"
        " next_attempt_at, created_at, updated_at, user_id, version, row) VALUES ('o', 'ns',"
        " $1, $2, $3, now(), $4, now(), '-', 1, '{}')",
        name,
        uri,
        state,
        created_at,
    )


async def test_a_head_written_since_step_zero_keeps_its_rows(own_pg: Any) -> None:
    """Step 0 read `gone.md` deleted at revision 3, `back.md` deleted at revision 4 and
    found nothing of `new.md`. By the purge's lock `back.md` was written again at 5 and
    `new.md` written at 1: their heads and deliveries stay, `gone.md`'s go, and the purge
    answers the two written since. Of `gone.md`'s jobs, the finished one created before
    the removal goes; an open one stays until a later pass, and a re-upload created
    since the removal is a new write's."""
    from server.knowledge.store import pg_documents

    await _seed(own_pg, "gone.md", 3, deleted=True, owed=[2, 3])
    await _seed(own_pg, "back.md", 5, deleted=False, owed=[4, 5])
    await _seed(own_pg, "new.md", 1, deleted=False, owed=[1])
    removed = datetime.now(UTC) - timedelta(hours=1)
    await _job(own_pg, "gone.md", "of-the-removed", "failed", removed - timedelta(hours=1))
    await _job(own_pg, "gone.md", "still-open", "pending", removed - timedelta(minutes=5))
    await _job(own_pg, "gone.md", "re-upload", "failed", removed + timedelta(minutes=5))
    whole = pg_documents.WHOLE
    since = await pg_documents.delete_pg_knowledge_by_uris(
        "o",
        "ns",
        ["gone.md", "back.md", "new.md"],
        doc_ids=["d-gone.md-3"],
        floors=[4, 5, whole],
        floor_versions=[104, 105, whole],
        whole=[True, True, True],
        removed_at=[removed.replace(tzinfo=None)] * 3,
    )
    assert since == {"back.md", "new.md"}
    jobs = {
        r["ingestion_id"]
        for r in await own_pg.fetch("SELECT ingestion_id FROM loom.knowledge_jobs")
    }
    assert jobs == {"still-open", "re-upload"}
    heads = {
        r["source_uri"] for r in await own_pg.fetch("SELECT source_uri FROM loom.knowledge_heads")
    }
    owed = {
        (r["source_uri"], r["version"])
        for r in await own_pg.fetch("SELECT source_uri, version FROM loom.knowledge_deliveries")
    }
    assert heads == {"back.md", "new.md"}
    assert owed == {("back.md", 105), ("new.md", 101)}
    left = await pg_documents.purge_residue(
        "o", "ns", ["gone.md", "back.md"], [4, 5], [True, False], [removed, removed]
    )
    assert left == [("gone.md", "pg:loom.knowledge_jobs", 1)]
