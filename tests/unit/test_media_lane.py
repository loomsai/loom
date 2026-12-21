"""The two lanes over the ingestion jobs: an audio or video job waits for its transcript in
the transcribe lane and then joins the ingest lane, each lane's queue offers only its own
jobs while a source's jobs keep their order across both, and an ended media upload holds
no original. The ClickHouse statements run on clickhouse-local against the real tables;
the Postgres ones are checked against the partial index they must match."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from server.core import org_registry, pg
from server.core.datetimes import naive_utc_now
from server.core.schema import pg_online_index
from server.knowledge.app import ingest_jobs
from server.knowledge.domain import media
from server.knowledge.store import ingestions, pg_jobs
from server.knowledge.store.ingestions import Lane
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl, run

ROOT = Path(__file__).resolve().parents[2]
SHA = "a" * 64
TRANSCRIPT = "c" * 64


def test_a_media_job_is_in_the_transcribe_lane_until_its_transcript_is_stored() -> None:
    assert media.in_transcribe_lane({"format": "audio", "transcript_sha256": ""})
    assert media.in_transcribe_lane({"format": "video", "transcript_sha256": ""})
    assert not media.in_transcribe_lane({"format": "audio", "transcript_sha256": TRANSCRIPT})
    assert not media.in_transcribe_lane({"format": "markdown", "transcript_sha256": ""})
    assert not media.in_transcribe_lane({"format": "", "transcript_sha256": ""})
    assert ingestions.lane_sql(Lane.TRANSCRIBE, "h") == (
        "(h.format IN ('audio', 'video') AND h.transcript_sha256 = '')"
    )
    assert ingestions.lane_sql(Lane.INGEST) == (
        "NOT (format IN ('audio', 'video') AND transcript_sha256 = '')"
    )


def test_a_job_row_carries_the_transcript_and_the_media_record() -> None:
    row = ingestions.ingestion_row(
        org="o",
        namespace="ns",
        ingestion_id="00000000-0000-0000-0000-000000000001",
        source_uri="files/call",
        upload_id="00000000-0000-0000-0000-000000000002",
        sha256=SHA,
        state="pending",
    )
    assert (row["transcript_sha256"], row["media"]) == ("", "")
    kept = ingestions.ingestion_row(row, transcript_sha256=TRANSCRIPT, media='{"seconds":3}')
    again = ingestions.ingestion_row(kept, state="processing")
    assert (again["transcript_sha256"], again["media"]) == (TRANSCRIPT, '{"seconds":3}')
    with pytest.raises(ValueError, match="not a column"):
        ingestions.ingestion_row(row, transcript="x")


def test_the_postgres_transcribe_lane_is_its_index_predicate() -> None:
    """The planner uses a partial index only for a query that implies its predicate, so
    the lane's open jobs are written exactly as the migration's WHERE."""
    sql = (ROOT / "schemas/pg_migrations/135_knowledge_jobs_transcribe_open.sql").read_text()
    index = pg_online_index.parse(sql)
    assert index is not None and index.name == "knowledge_jobs_transcribe_open"
    assert index.columns == ("org", "namespace", "source_uri", "created_at", "ingestion_id")
    assert index.predicate == pg_jobs.TRANSCRIBE_LANE_SQL


def test_each_postgres_queue_reads_its_lane_and_probes_both_for_a_sources_order() -> None:
    transcribe, ingest = pg_jobs._DUE_SQL[Lane.TRANSCRIBE], pg_jobs._DUE_SQL[Lane.INGEST]
    assert transcribe.count(pg_jobs.TRANSCRIBE_LANE_SQL) == 3  # both org picks and the org's
    assert pg_jobs.TRANSCRIBE_LANE_SQL not in ingest
    assert ingest.count("NOT (coalesce(row->>'format', '') IN ('audio', 'video')") == 3
    # The earlier-job probe reads every open job of the source, of either lane.
    probe = "e.source_uri = j.source_uri AND "
    for sql in (transcribe, ingest):
        assert sql.count(probe) == 3
        tail = sql.split(probe, 1)[1].split("LIMIT 1", 1)[0]
        assert "audio" not in tail
    # Each lane turns through namespaces by its own service; the transcribe lane's counts
    # the jobs it handed on, pending in the ingest queue with their transcript.
    assert pg_jobs._served_sql(Lane.TRANSCRIBE) in transcribe
    assert (
        "j.state = 'pending' AND coalesce(j.row->>'format', '') IN ('audio', 'video')"
        " AND coalesce(j.row->>'transcript_sha256', '') <> ''"
    ) in transcribe
    assert "j.state <> 'pending' AND NOT (coalesce(j.row->>'format', '')" in ingest
    assert "transcript_sha256', '') <> ''" not in ingest


def test_each_lane_turns_through_the_orgs_from_where_it_last_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Lane, str]] = []

    async def due(limit: int, *, after: str, lane: Lane, **_: Any) -> list[dict[str, Any]]:
        calls.append((lane, after))
        return [{"org": f"{lane.value}-org"}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_jobs, "due", due)
    monkeypatch.setattr(ingest_jobs, "_last_org", {})
    for lane in (Lane.INGEST, Lane.TRANSCRIBE, Lane.INGEST, Lane.TRANSCRIBE):
        asyncio.run(ingest_jobs.due(1, stale_after_s=120, refused=[], lane=lane))
    assert calls == [
        (Lane.INGEST, ""),
        (Lane.TRANSCRIBE, ""),
        (Lane.INGEST, "ingest-org"),
        (Lane.TRANSCRIBE, "transcribe-org"),
    ]


def _job(
    n: int,
    *,
    org: str = "o",
    ns: str = "ns",
    uri: str = "",
    fmt: str = "",
    transcript: str = "",
    state: str = "pending",
    code: str = "",
    created: str = "now64(3) - 60",
    updated: str = "now64(3) - 10",
    due: str = "now64(3) - 1",
    upload: int | None = None,
) -> str:
    return (
        "INSERT INTO loom.knowledge_ingestions (org, namespace, ingestion_id, source_uri,"
        " upload_id, sha256, state, error_code, format, transcript_sha256, created_at,"
        f" updated_at, next_attempt_at, version) VALUES ('{org}', '{ns}',"
        f" '00000000-0000-0000-0000-{n:012d}', '{uri or f'files/{n}'}',"
        f" '00000000-0000-0000-0001-{upload or n:012d}', '{SHA}', '{state}', '{code}', '{fmt}',"
        f" '{transcript}', {created}, {updated}, {due}, 2)"
    )


def _ids(jobs: list[dict[str, Any]]) -> list[int]:
    return sorted(int(str(j["ingestion_id"])[-12:]) for j in jobs)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_each_clickhouse_queue_offers_its_own_lane_and_keeps_a_sources_order() -> None:
    ch = LocalCH(
        ddl("knowledge_ingestions"),
        _job(1, ns="a", fmt="markdown"),
        _job(2, ns="b", fmt="audio"),
        _job(3, ns="c", fmt="video", transcript=TRANSCRIPT),  # handed on: the ingest lane's
        # One source: its audio job came first, so its Markdown job waits in either lane.
        _job(4, ns="d", uri="files/call", fmt="audio", created="now64(3) - 90"),
        _job(5, ns="d", uri="files/call", fmt="markdown", created="now64(3) - 30"),
    )

    def due(lane: Lane) -> list[int]:
        return _ids(asyncio.run(ingestions.due(8, stale_after_s=120, refused=[], lane=lane, ch=ch)))

    assert due(Lane.INGEST) == [1, 3]
    assert due(Lane.TRANSCRIBE) == [2, 4]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_running_transcription_is_no_service_of_the_ingest_queue() -> None:
    """Each lane sorts namespaces by its own last service: nine namespaces served by the
    ingest queue ten minutes ago, and a tenth whose only service is a call saving itself
    every minute. The ingest queue offers the tenth first; read with its saves counted, it
    would sort last and fall past the limit."""
    served = [
        sql
        for n in range(9)
        for sql in (
            _job(10 + n, ns=f"ns{n}", fmt="markdown", state="ready", updated="now64(3) - 600"),
            _job(20 + n, ns=f"ns{n}", fmt="markdown"),
        )
    ]
    ch = LocalCH(
        ddl("knowledge_ingestions"),
        *served,
        _job(1, ns="calls", fmt="audio", state="processing", updated="now64(3) - 1"),
        _job(2, ns="calls", fmt="markdown"),
    )
    offered = asyncio.run(ingestions.due(8, stale_after_s=120, refused=[], lane=Lane.INGEST, ch=ch))
    assert [int(str(j["ingestion_id"])[-12:]) for j in offered][0] == 2


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_transcription_handed_on_is_the_transcribe_lanes_service() -> None:
    """A namespace whose call just ended handed its job on to the ingest queue, where it
    waits pending with its transcript: the transcribe lane served it, so another
    namespace's job is offered first, though the first namespace's backlog is older. Read
    without the handed-on job, both namespaces were never served, and the older backlog
    would win the tie."""
    ch = LocalCH(
        ddl("knowledge_ingestions"),
        _job(1, ns="backlog", fmt="audio", transcript=TRANSCRIPT, updated="now64(3) - 1"),
        _job(2, ns="backlog", fmt="audio", created="now64(3) - 3600", due="now64(3) - 3600"),
        _job(3, ns="fresh", fmt="audio"),
    )
    offered = asyncio.run(
        ingestions.due(8, stale_after_s=120, refused=[], lane=Lane.TRANSCRIBE, ch=ch)
    )
    assert [int(str(j["ingestion_id"])[-12:]) for j in offered] == [3, 2]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_lanes_running_jobs_are_its_live_runs_of_the_namespace() -> None:
    ch = LocalCH(
        ddl("knowledge_ingestions"),
        _job(1, fmt="audio", state="processing"),
        _job(2, fmt="audio", state="processing", updated="now64(3) - 600"),  # a dead run
        _job(3, fmt="audio", state="pending"),
        _job(4, fmt="markdown", state="processing"),
        _job(5, fmt="audio", state="processing", ns="other"),
        _job(6, fmt="video", state="processing"),  # the caller's own
    )

    def running(lane: Lane) -> int:
        return asyncio.run(
            ingestions.running_in_lane(
                "o",
                "ns",
                lane=lane,
                stale_after_s=120,
                other_than="00000000-0000-0000-0000-000000000006",
                ch=ch,
            )
        )

    assert running(Lane.TRANSCRIBE) == 1
    assert running(Lane.INGEST) == 1


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_queue_age_counts_only_the_jobs_a_run_could_take(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a job its namespace's quota or spend share holds back, or a job of an org
    no pass takes work of (refused, or deleted and not yet erased), sets the age: a route
    restarting beside a day-long quota wait would then page `LoomTranscriberQueueOld` at
    once. A quota or spend wait that has ended counts: the job waits for a run."""
    later = "now64(3) + 3600"
    ch = KeptCH(
        tmp_path,
        ddl("knowledge_ingestions"),
        _job(1, fmt="audio", code="over_quota", created="now64(3) - 18000", due=later),
        _job(2, fmt="audio", code="over_budget", created="now64(3) - 14400", due=later),
        _job(3, org="suspended", fmt="audio", created="now64(3) - 10800"),
        _job(4, org="gone", fmt="audio", created="now64(3) - 9000"),
        _job(5, fmt="audio", code="extractor_unavailable", created="now64(3) - 600"),
        _job(6, fmt="video", code="over_quota", created="now64(3) - 7200", due=later),
        _job(7, fmt="video", code="over_budget", created="now64(3) - 3600"),
    )
    monkeypatch.setattr(ingestions, "_default_client", lambda: ch)
    monkeypatch.setattr(org_registry, "retired", lambda org: org == "gone")

    def ages(refused: list[str]) -> dict[str, float]:
        oldest = asyncio.run(ingest_jobs.oldest_open(Lane.TRANSCRIBE, refused=refused))
        return {f: (naive_utc_now() - at).total_seconds() for f, at in oldest.items()}

    # The audio job waiting for its route counts, and the video job whose spend wait ended.
    by = ages(["suspended"])
    assert 600 <= by["audio"] < 900 and 3_600 <= by["video"] < 3_900
    assert 10_800 <= ages([])["audio"] < 11_100


def _upload(n: int, fmt: str, sha: str) -> str:
    return (
        "INSERT INTO loom.knowledge_uploads (org, namespace, upload_id, sha256, size, format,"
        f" expires_at) VALUES ('o', 'ns', '00000000-0000-0000-0001-{n:012d}', '{sha}', 3,"
        f" '{fmt}', now64(3) + INTERVAL 1 HOUR)"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_an_ended_media_upload_holds_nothing_and_an_open_job_holds_its_transcript() -> None:
    media_ended, media_open, doc_ended, unused = "1" * 64, "2" * 64, "3" * 64, "4" * 64
    held_transcript = "5" * 64
    setup = [
        ddl("knowledge_uploads"),
        ddl("knowledge_ingestions"),
        _upload(1, "audio", media_ended),
        _upload(2, "video", media_open),
        _upload(3, "markdown", doc_ended),
        _upload(4, "audio", unused),  # no job yet: held until it expires
        _job(1, fmt="audio", state="ready", upload=1).replace(SHA, media_ended),
        _job(2, fmt="video", state="pending", transcript=held_transcript, upload=2).replace(
            SHA, media_open
        ),
        _job(3, fmt="markdown", state="ready", upload=3).replace(SHA, doc_ended),
    ]
    held = {r["sha"] for r in run(setup, ingestions.HELD_SQL, {"org": "o", "ns": "ns"})} - {""}
    assert held == {media_open, held_transcript, doc_ended, unused}
