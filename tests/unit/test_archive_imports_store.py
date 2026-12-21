"""The statements and row builders of `loom.knowledge_source_archive_imports`
(`server.knowledge.store.archive_imports`): every row whole, the deciding principal folded,
each insert versioned past its own key, the reads that build a job read sequentially
consistent with the condition cache off and never return an 'index' row, and the part hold
the blob sweep reads binds nothing a caller sends."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from server.core import ch
from server.knowledge.domain.archive_jobs import DecisionRow, JobRow
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import archive_imports as store
from tests.unit.schema_ddl import column_names

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
SID = "11111111-2222-4333-8444-555555555555"
JOB = "ai_" + "a" * 24
KEY = ("org", "namespace", "source_name", "job_id", "row_kind")


class _Client:
    """Answers each read from `rows` and records its SQL, its parameters and the settings
    `CHClient` would send with it; records each insert with its settings."""

    def __init__(self, rows: list[dict[str, Any]] | None = None, version: int = 7) -> None:
        self.rows = rows or []
        self.version = version
        self.reads: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any] | None]] = []

    async def query_all(
        self, sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        self.reads.append((sql, dict(params or {}), ch.statement_settings(sql, settings)))
        return [dict(r) for r in self.rows]

    async def query_one(
        self, sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> dict[str, Any]:
        self.reads.append((sql, dict(params or {}), ch.statement_settings(sql, settings)))
        return {"v": self.version}

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
    ) -> None:
        self.inserts.append((table, [dict(r) for r in rows], settings))


def _job(**over: Any) -> JobRow:
    fields: dict[str, Any] = {
        "org": "acme",
        "namespace": "eng",
        "source_name": "eng-chat",
        "source_id": SID,
        "job_id": JOB,
        "state": "previewing",
        "created_at": NOW,
        "changed_at": NOW,
        "part_sha256": ("ab" * 32,),
        "channels": ("C0000001",),
    }
    return JobRow(**{**fields, **over})


def _decision(kind: str = "confirm", **over: Any) -> DecisionRow:
    fields: dict[str, Any] = {
        "org": "acme",
        "namespace": "eng",
        "source_name": "eng-chat",
        "source_id": SID,
        "job_id": JOB,
        "row_kind": kind,
        "decided_by": "Human:Alice@Example.test",
        "created_at": NOW,
    }
    return DecisionRow(**{**fields, **over})


def _read_back(stored: dict[str, Any]) -> dict[str, Any]:
    """A stored row as the reads select it: times naive, as the driver answers them."""
    return {k: v.replace(tzinfo=None) if isinstance(v, datetime) else v for k, v in stored.items()}


def test_each_row_is_every_column_of_the_table() -> None:
    """FINAL serves a key's newest row whole: a column a builder leaves out lands its
    DEFAULT over the stored value."""
    schema = set(column_names("knowledge_source_archive_imports", materialized=False))
    for row in (store.job_row(_job(), version=1), store.decision_row(_decision(), version=1)):
        assert set(row) == schema, set(row) ^ schema


def test_a_row_names_no_person_in_its_identity_and_a_decision_folds_its_principal() -> None:
    job = store.job_row(_job(), version=1)
    decision = store.decision_row(_decision(), version=1)
    for row in (job, decision):
        assert (row["agent"], row["user_id"], row["session_id"]) == ("-", "-", "-")
    assert job["decided_by"] == "" and job["row_kind"] == "job"
    assert decision["decided_by"] == "human:alice@example.test"
    assert decision["changed_at"] == decision["created_at"] == NOW
    assert decision["state"] == "" and decision["part_sha256"] == []


def test_an_insert_takes_a_version_past_its_own_key_and_writes_synchronously() -> None:
    client = _Client(version=42)
    asyncio.run(store.insert_decision(_decision("cancel", reason="superseded"), ch=client))  # type: ignore[arg-type]
    ((sql, params, _sent),) = client.reads
    assert sql.startswith("SELECT greatest(") and store.TABLE in sql
    assert sorted(params.values()) == sorted(["acme", "eng", "eng-chat", JOB, "cancel"])
    assert all(f"{column} = " in sql for column in KEY)
    ((table, (row,), settings),) = client.inserts
    assert table == store.TABLE and settings == {"async_insert": 0}
    assert (row["version"], row["row_kind"], row["reason"]) == (42, "cancel", "superseded")


def test_a_job_read_builds_its_view_and_leaves_the_index_row_out() -> None:
    rows = [
        _read_back(store.job_row(_job(), version=1)),
        _read_back(store.decision_row(_decision(), version=1)),
        # A row the statement would never return; the view skips it all the same.
        {"namespace": "eng", "job_id": JOB, "row_kind": "index"},
    ]
    client = _Client(rows)
    view = asyncio.run(store.job("acme", "eng", "eng-chat", JOB, ch=client))  # type: ignore[arg-type]
    assert view is not None
    assert view.job.part_sha256 == ("ab" * 32,) and view.job.channels == ("C0000001",)
    assert view.job.created_at == NOW and view.job.created_at.tzinfo is UTC
    assert list(view.decisions) == ["confirm"]
    assert view.decisions["confirm"].decided_by == "human:alice@example.test"
    ((sql, params, sent),) = client.reads
    assert f"FROM {store.TABLE} FINAL PREWHERE" in sql and "row_kind != 'index'" in sql
    assert params == {"org": "acme", "ns": "eng", "src": "eng-chat", "job": JOB}
    assert sent["select_sequential_consistency"] == 1
    assert sent["use_query_condition_cache"] == 0


def test_decisions_without_their_job_row_build_no_view() -> None:
    rows = [_read_back(store.decision_row(_decision(), version=1))]
    assert asyncio.run(store.job("acme", "eng", "eng-chat", JOB, ch=_Client(rows))) is None  # type: ignore[arg-type]


def test_a_source_s_jobs_are_its_newest_newest_first() -> None:
    older = _job(job_id="ai_" + "b" * 24, created_at=NOW - timedelta(days=1))
    rows = [
        _read_back(store.job_row(older, version=1)),
        _read_back(store.job_row(_job(), version=1)),
    ]
    client = _Client(rows)
    views = asyncio.run(store.jobs_of("acme", "eng", "eng-chat", ch=client))  # type: ignore[arg-type]
    assert [v.job.job_id for v in views] == [JOB, older.job_id]
    ((sql, params, sent),) = client.reads
    assert "ORDER BY created_at DESC, job_id DESC LIMIT {lim:UInt32}" in sql
    assert params["lim"] == 5 and sql.count("FINAL") == 2
    assert f"FROM {store.TABLE} FINAL PREWHERE" in sql and "row_kind != 'index'" in sql
    assert sent["select_sequential_consistency"] == 1
    assert sent["use_query_condition_cache"] == 0


def test_an_org_s_active_jobs_are_those_moved_within_the_stall() -> None:
    client = _Client()
    assert asyncio.run(store.active_in_org("acme", ch=client)) == []  # type: ignore[arg-type]
    ((sql, params, sent),) = client.reads
    assert params == {"org": "acme"}
    assert "INTERVAL 604800 SECOND" in sql and "row_kind IN ('job', 'confirm', 'undo')" in sql
    assert f"FROM {store.TABLE} FINAL PREWHERE" in sql and "row_kind != 'index'" in sql
    assert sent["select_sequential_consistency"] == 1
    assert sent["use_query_condition_cache"] == 0


def test_an_import_s_copies_are_the_sync_worker_s_carrying_the_job() -> None:
    client = _Client([{"source_uri": "chat://acme/C0000001/t1", "revision": 3}])
    got = asyncio.run(
        store.import_copies(
            "acme",
            "eng",
            "chat://acme/",
            "src:eng-chat",
            JOB,
            after="",
            limit=10,
            ch=client,  # type: ignore[arg-type]
        )
    )
    assert got == [("chat://acme/C0000001/t1", 3)]
    ((sql, params, sent),) = client.reads
    assert "FROM loom.documents FINAL" in sql and "startsWith(source_uri, {prefix:String})" in sql
    assert "JSONExtractString(metadata, 'source_import_job') = {job:String}" in sql
    assert params["actor"] == SYNC_WORKER_ACTOR and params["lim"] == 10
    assert sent["select_sequential_consistency"] == 1
    assert sent["use_query_condition_cache"] == 0


def test_the_part_hold_binds_only_the_namespace_and_reads_each_job_once() -> None:
    assert set(re.findall(r"\{(\w+):", store.ARCHIVE_HELD_SQL)) == {"org", "ns"}
    assert store.ARCHIVE_HELD_SQL.count("FINAL") == 1 and "JOIN" not in store.ARCHIVE_HELD_SQL
    assert "GROUP BY job_id" in store.ARCHIVE_HELD_SQL
    # Every state this build knows is named, so an unknown one reads as such.
    for state in ("previewing", "running", "previewed", "done", "undone", "stalled"):
        assert f"'{state}'" in store.ARCHIVE_HELD_SQL
