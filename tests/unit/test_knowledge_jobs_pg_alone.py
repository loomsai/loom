"""Under the Postgres authority every ingestion job and upload is Postgres's: the originals
sweep and a user erasure take the open jobs' and the uploads' originals from Postgres alone,
so an ended job whose last state did not reach ClickHouse (its row there left `processing`)
holds no original. Under the ClickHouse authority the readers keep their statements. The
archive import jobs are ClickHouse's under both: the sweep spares their parts in each. The
statements run on clickhouse-local against the real tables."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core import pg
from server.erasure.store import steps_memory
from server.knowledge.store import blobs, ingestions, pg_blobs
from server.knowledge.store.archive_imports import ARCHIVE_HELD_SQL
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

OLD = "now64(3) - INTERVAL 2 DAY"
SHA = "b" * 64
JOB = "00000000-0000-0000-0000-000000000001"
# Bob's job read alice's original and ended in Postgres; its last state did not reach
# ClickHouse, whose row still reads `processing`.
SETUP = [
    ddl("document_blobs"),
    ddl("documents"),
    ddl("blob_uploads"),
    ddl("knowledge_uploads"),
    ddl("knowledge_ingestions"),
    ddl("knowledge_source_archive_imports"),
    "INSERT INTO loom.document_blobs (org, namespace, sha256, size, created_at) "
    f"VALUES ('o', 'ns', '{SHA}', 3, {OLD})",
    "INSERT INTO loom.blob_uploads (org, namespace, sha256, user_id, created_at) "
    f"VALUES ('o', 'ns', '{SHA}', 'alice', {OLD})",
    "INSERT INTO loom.knowledge_ingestions (org, namespace, ingestion_id, source_uri, "
    "upload_id, sha256, state, user_id, created_at, updated_at, next_attempt_at, version) "
    f"VALUES ('o', 'ns', '{JOB}', 'files/a.md', '{JOB}', '{SHA}', 'processing', 'bob', "
    "now64(3) - 600, now64(3) - 500, now64(3) - 500, 1)",
]


class _Local:
    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        return run(SETUP, sql, params)


def _go(coro: Any) -> Any:
    return asyncio.run(coro)


def test_the_clickhouse_authority_keeps_its_job_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = RecordingCH(strict=False)
    _go(blobs.needed("o", "ns", [SHA], ch=ch))
    _go(blobs.unreferenced("o", "ns", 60, 10, ch=ch))
    assert len(ch.calls) == 2
    for call in ch.calls:
        assert ingestions.HELD_SQL in call.sql
    assert "FROM loom.knowledge_ingestions FINAL" in ingestions.HELD_SQL
    sql, _ = steps_memory._users_own_originals()
    assert steps_memory._OTHERS_UPLOADS_HOLD in sql
    assert steps_memory._OTHERS_INGESTIONS_HOLD in sql


async def _none(*_: Any) -> set[str]:
    return set()


async def _catalog(*_: Any) -> list[str]:
    """Under the Postgres authority the sweep's candidates are catalog rows there."""
    return [SHA]


def test_under_postgres_no_originals_reader_reads_clickhouse_s_jobs_or_uploads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(blobs, "owed_originals", _none)
    monkeypatch.setattr(blobs, "uploads_holding", _none)
    monkeypatch.setattr(pg_blobs, "candidates", _catalog)
    ch = RecordingCH(strict=False)
    _go(blobs.needed("o", "ns", [SHA], ch=ch))
    _go(blobs.unreferenced("o", "ns", 60, 10, ch=ch))
    assert len(ch.calls) == 2
    for call in ch.calls:
        assert "knowledge_ingestions" not in call.sql
        assert "knowledge_uploads" not in call.sql
    sql, _ = steps_memory._users_own_originals()
    assert "knowledge_ingestions" not in sql and "knowledge_uploads" not in sql


@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
def test_under_either_authority_the_sweep_spares_an_open_archive_import_s_parts(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(blobs, "owed_originals", _none)
    monkeypatch.setattr(blobs, "uploads_holding", _none)
    monkeypatch.setattr(pg_blobs, "candidates", _catalog)
    ch = RecordingCH(strict=False)
    _go(blobs.needed("o", "ns", [SHA], ch=ch))
    _go(blobs.unreferenced("o", "ns", 60, 10, ch=ch))
    assert len(ch.calls) == 2
    for call in ch.calls:
        assert ARCHIVE_HELD_SQL in call.sql


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_under_postgres_the_sweep_takes_an_original_only_an_ended_job_s_stale_row_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Postgres holds no open job of it and no live document names it: the sweep takes
    it. Under the ClickHouse authority the open row holds it."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert _go(blobs.unreferenced("o", "ns", 60, 10, ch=_Local())).shas == []
    assert _go(blobs.needed("o", "ns", [SHA], ch=_Local())) == {SHA}
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(blobs, "owed_originals", _none)  # the job ended in Postgres
    monkeypatch.setattr(blobs, "uploads_holding", _none)
    monkeypatch.setattr(pg_blobs, "candidates", _catalog)
    assert _go(blobs.unreferenced("o", "ns", 60, 10, ch=_Local())).shas == [SHA]
    assert _go(blobs.needed("o", "ns", [SHA], ch=_Local())) == set()


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_under_postgres_a_user_erasure_takes_an_original_another_s_ended_job_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Alice's original, which bob's ended job read: under the ClickHouse authority his
    row's `processing` keeps it from her erasure; under Postgres, where his job ended, it is
    hers alone to erase."""
    params = {"org": "o", "uid": "alice"}
    monkeypatch.setattr(pg, "enabled", lambda: False)
    sql, held = steps_memory._users_own_originals()
    assert run(SETUP, sql, {**params, **held}) == []
    monkeypatch.setattr(pg, "enabled", lambda: True)
    sql, held = steps_memory._users_own_originals()
    assert run(SETUP, sql, {**params, **held}) == [{"namespace": "ns", "sha": SHA}]

    async def fetch(sql: str, *args: Any) -> list[dict[str, str]]:
        return []  # no open job, delivery or upload of another writer names it

    monkeypatch.setattr(pg, "fetch", fetch)
    ch = _Local()
    assert _go(steps_memory._still_own("o", "alice", [("ns", SHA)], ch)) == [("ns", SHA)]  # type: ignore[arg-type]
