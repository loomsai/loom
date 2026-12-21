"""Knowledge ingestion jobs held by their row's lease, against Postgres, on a database of
the test's own (LOOM_PG_DSN): a take claims a job only once its `lease_until` has passed, a
renewal and a release name the take's token, a lapsed lease goes to the next taker with the
next token, the queue reads one org a statement, the orgs in turn, offering no leased job,
each lane (ingest, transcribe) its own jobs and namespaces in the order of its own service,
the transcribe lane's open jobs counted and its oldest found on its own index, mirrors,
quota and spend waits and refused orgs left out of the oldest, and the open jobs with a
cancel are read a page at a time (`server/knowledge/store/pg_jobs.py`, `JobLease`, `due`,
`running_in_lane`, `open_in_lane`, `oldest_open` and `cancelled_open`)."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import pg
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    from server.knowledge.store import pg_jobs

    async def unprojected(row: dict[str, Any]) -> None:
        return None  # no ClickHouse here

    monkeypatch.setattr(pg_jobs, "project", unprojected)
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        try:
            yield target
        finally:
            await pg.close_pool()


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def _job(org: str, updated_at: datetime | None = None, **fields: Any) -> dict[str, Any]:
    """A job held in Postgres, pending and due unless `fields` say otherwise, last saved
    at `updated_at` (now by default)."""
    from server.knowledge.store import ingestions, pg_jobs

    row = ingestions.ingestion_row(
        **{
            "org": org,
            "namespace": "docs",
            "ingestion_id": str(uuid.uuid4()),
            "source_uri": "repo://a.sql",
            "upload_id": str(uuid.uuid4()),
            "sha256": "a" * 64,
            "state": "pending",
            "created_at": _now() - timedelta(minutes=5),
            "next_attempt_at": _now() - timedelta(minutes=1),
            **fields,
        }
    )
    if updated_at is not None:
        row["updated_at"] = updated_at
    await pg_jobs._write(pg_jobs._INSERT, *pg_jobs._args(row))
    return row


def _key(row: dict[str, Any]) -> tuple[str, str, str]:
    return row["org"], row["namespace"], row["ingestion_id"]


async def _offered(after: str = "") -> list[str]:
    from server.knowledge.store import pg_jobs

    return [
        j["ingestion_id"] for j in await pg_jobs.due(10, stale_after_s=120, refused=[], after=after)
    ]


async def test_a_second_run_cannot_take_a_job_whose_lease_is_ahead(dsn: str) -> None:
    from server.knowledge.store import ingestions, pg_jobs

    row = await _job("acme")
    first = await pg_jobs.take(*_key(row), ttl_s=30)
    assert first is not None and first.token == 1 and first.row == row
    assert await pg_jobs.take(*_key(row), ttl_s=30) is None
    assert await pg.fetchval("SELECT lease_token FROM loom.knowledge_jobs") == 1
    assert await first.renew()
    await first.release()
    second = await pg_jobs.take(*_key(row), ttl_s=30)
    assert second is not None and second.token == 2
    # The first run's renewal, release and save find another run's token.
    assert not await first.renew()
    await first.release()
    assert await pg_jobs.take(*_key(row), ttl_s=30) is None
    saved = ingestions.ingestion_row(row, state="processing", stage="parse")
    assert await pg_jobs.save(saved, 1) == "taken"
    assert await pg_jobs.save(saved, 2) == "saved"
    await second.release()


async def test_a_lapsed_lease_goes_to_the_next_taker(dsn: str) -> None:
    from server.knowledge.store import pg_jobs

    row = await _job("acme")
    first = await pg_jobs.take(*_key(row), ttl_s=1)
    assert first is not None
    await asyncio.sleep(1.2)  # past `lease_until` on the Postgres clock
    second = await pg_jobs.take(*_key(row), ttl_s=30)
    assert second is not None and second.token == first.token + 1
    assert not await first.renew()
    await second.release()


async def test_the_queue_reads_one_org_a_statement_in_turn(dsn: str) -> None:
    from server.knowledge.store import pg_jobs

    a = await _job("org-a")
    b1 = await _job("org-b", source_uri="repo://1.sql")
    b2 = await _job("org-b", source_uri="repo://2.sql", namespace="wiki")
    c = await _job("org-c")
    assert await _offered() == [a["ingestion_id"]]
    assert sorted(await _offered("org-a")) == sorted([b1["ingestion_id"], b2["ingestion_id"]])
    assert await _offered("org-b") == [c["ingestion_id"]]
    assert await _offered("org-c") == [a["ingestion_id"]]  # wraps to the first
    # A leased job is not offered, and an org with nothing else to offer is passed over.
    taken = await pg_jobs.take(*_key(c), ttl_s=30)
    assert taken is not None
    assert await _offered("org-b") == [a["ingestion_id"]]
    await taken.release()
    assert await _offered("org-b") == [c["ingestion_id"]]
    # A source's oldest job waiting out a retry holds its later one back.
    await pg.execute(
        "UPDATE loom.knowledge_jobs SET next_attempt_at = now() + interval '1 hour'"
        " WHERE ingestion_id = $1",
        a["ingestion_id"],
    )
    await _job("org-a", created_at=_now())
    assert sorted(await _offered("org-c")) == sorted([b1["ingestion_id"], b2["ingestion_id"]])


async def test_a_stale_run_is_offered_once_its_lease_has_passed(dsn: str) -> None:
    from server.knowledge.store import ingestions, pg_jobs

    run = await _job("acme", source_uri="repo://run.sql")
    later = await _job("acme", source_uri="repo://run.sql", created_at=_now())
    taken = await pg_jobs.take(*_key(run), ttl_s=30)
    assert taken is not None
    stale = {
        **ingestions.ingestion_row(run, state="processing"),
        "updated_at": _now() - timedelta(minutes=9),
    }
    assert await pg_jobs.save(stale, taken.token) == "saved"
    # Not saved for 9 minutes, but its lease is ahead: neither it nor its source's later
    # job is offered, and the org is passed over.
    assert await _offered() == []
    await taken.release()
    assert await _offered() == [run["ingestion_id"]]
    assert later["ingestion_id"] not in await _offered()


async def test_an_org_s_namespaces_take_turns_and_a_stale_run_goes_first(dsn: str) -> None:
    from server.knowledge.store import pg_jobs

    now = _now()
    await _job("acme", source_uri="repo://done.sql", state="ready", updated_at=now)
    served = await _job("acme", created_at=now - timedelta(minutes=30))
    stale = await _job(
        "acme",
        source_uri="repo://b.sql",
        state="processing",
        created_at=now - timedelta(minutes=30),
        updated_at=now - timedelta(minutes=9),
    )
    quiet = await _job("acme", namespace="quiet", created_at=now - timedelta(minutes=1))
    assert await _offered() == [quiet["ingestion_id"], stale["ingestion_id"]]
    assert served["ingestion_id"] not in await _offered()
    assert await pg_jobs.take(*_key(stale), ttl_s=30) is not None


async def test_an_expired_job_is_neither_offered_nor_waited_on(dsn: str) -> None:
    from server.knowledge.store import pg_jobs

    now = _now()
    expired = await _job(
        "acme", created_at=now - timedelta(days=40), updated_at=now - timedelta(days=31)
    )
    later = await _job("acme", created_at=now - timedelta(hours=1))
    assert await _offered() == [later["ingestion_id"]]
    assert expired["ingestion_id"] not in await _offered()
    assert not await pg_jobs.earlier_open(later)


async def test_the_open_jobs_with_a_cancel_are_read_up_to_a_page(dsn: str) -> None:
    """`cancelled_open`, which `knowledge.inspect` binds in place of ClickHouse's cancels
    table: the namespace's live open jobs with a cancel, a page at most, and whether more
    carry one."""
    from server.knowledge.store import pg_jobs

    now = _now()
    pending = await _job("acme", source_uri="repo://a.sql")
    running = await _job("acme", source_uri="repo://b.sql", state="processing")
    ended = await _job("acme", source_uri="repo://c.sql", state="cancelled")
    expired = await _job("acme", source_uri="repo://d.sql", updated_at=now - timedelta(days=31))
    uncancelled = await _job("acme", source_uri="repo://e.sql")
    elsewhere = await _job("acme", namespace="wiki")
    for row in (pending, running, ended, expired, elsewhere):
        await pg_jobs.request_cancel(*_key(row))
    ids = [pending["ingestion_id"], running["ingestion_id"]]
    assert await pg_jobs.cancelled_open("acme", "docs", 2) == (ids, False)
    assert await pg_jobs.cancelled_open("acme", "docs", 1) == (ids[:1], True)
    assert uncancelled["ingestion_id"] not in (await pg_jobs.cancelled_open("acme", "docs", 9))[0]
    assert await pg_jobs.cancelled_open("acme", "wiki", 9) == ([elsewhere["ingestion_id"]], False)
    assert await pg_jobs.cancelled_open("acme", "do\x00cs", 9) == ([], False)


async def test_the_open_jobs_with_a_cancel_are_read_on_their_own_index(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Few of the namespace's many open jobs carry a cancel: the read takes the index of
    the open jobs with a cancel, so its page bounds it, and reads no other open job."""
    from server.knowledge.store import pg_jobs

    cancelled = await _job("acme", source_uri="repo://m.sql")
    await pg_jobs.request_cancel(*_key(cancelled))
    await pg.execute(
        "INSERT INTO loom.knowledge_jobs (org, namespace, ingestion_id, source_uri, state,"
        " next_attempt_at, created_at, updated_at, user_id, version, row)"
        " SELECT 'acme', 'docs', 'open-' || n, 'repo://' || n, 'pending', now(), now(),"
        " now(), '-', 1, '{}' FROM generate_series(1, 5000) AS n"
    )
    await pg.execute("ANALYZE loom.knowledge_jobs")
    sent: list[tuple[str, tuple[Any, ...]]] = []
    fetch = pg.fetch

    async def recorded(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return await fetch(sql, *args)

    monkeypatch.setattr(pg, "fetch", recorded)
    assert await pg_jobs.cancelled_open("acme", "docs", 10) == ([cancelled["ingestion_id"]], False)
    ((sql, args),) = sent
    plan = json.dumps(await pg.fetchval(f"EXPLAIN (FORMAT JSON) {sql}", *args))
    assert '"Index Name": "knowledge_jobs_cancelled_open"' in plan, plan
    assert '"Index Name": "knowledge_jobs_open"' not in plan


# ---- the transcribe lane --------------------------------------------------------------


async def _lane(lane: Any) -> list[str]:
    from server.knowledge.store import pg_jobs

    rows = await pg_jobs.due(10, stale_after_s=120, refused=[], lane=lane)
    return [j["ingestion_id"] for j in rows]


async def test_each_lane_offers_its_own_jobs_and_a_source_keeps_its_order(dsn: str) -> None:
    """A media job waiting for its transcript is the transcribe lane's, every other job the
    ingest lane's, a row an older build saved without the transcript key included (as
    ClickHouse reads its column's default); a source's oldest open job holds back its later
    one across both lanes."""
    from server.knowledge.domain import media
    from server.knowledge.store import pg_jobs
    from server.knowledge.store.ingestions import Lane

    before = _now() - timedelta(minutes=10)
    audio = await _job("acme", source_uri="up://a", format="audio", created_at=before)
    behind = await _job("acme", source_uri="up://a", format="markdown")
    handed = await _job("acme", source_uri="up://b", format="video", transcript_sha256="b" * 64)
    notes = await _job("acme", source_uri="up://c", format="markdown", namespace="wiki")
    older = await _job("acme", source_uri="up://d", format="audio", namespace="calls")
    await pg.execute(
        "UPDATE loom.knowledge_jobs SET row = row - 'transcript_sha256' - 'media'"
        " WHERE ingestion_id = $1",
        older["ingestion_id"],
    )
    transcribe, ingest = await _lane(Lane.TRANSCRIBE), await _lane(Lane.INGEST)
    assert sorted(transcribe) == sorted([audio["ingestion_id"], older["ingestion_id"]])
    assert sorted(ingest) == sorted([handed["ingestion_id"], notes["ingestion_id"]])
    assert behind["ingestion_id"] not in transcribe + ingest
    read = await pg_jobs.get(*_key(older))
    assert read is not None and "transcript_sha256" not in read
    assert media.in_transcribe_lane(read)  # the run agrees with the queue that offered it


async def test_a_running_transcription_is_no_service_of_the_ingest_queue(dsn: str) -> None:
    """Each lane turns through namespaces by its own last service: a long call's heartbeat
    saves never sort its namespace last in the ingest lane."""
    from server.knowledge.store.ingestions import Lane

    now = _now()
    await _job(
        "acme",
        source_uri="up://done",
        format="markdown",
        state="ready",
        updated_at=now - timedelta(minutes=10),
    )
    served = await _job("acme", source_uri="up://next", format="markdown")
    await _job(
        "acme",
        source_uri="up://call",
        format="audio",
        namespace="calls",
        state="processing",
        updated_at=now,
    )
    waiting = await _job("acme", source_uri="up://notes", format="markdown", namespace="calls")
    assert await _lane(Lane.INGEST) == [waiting["ingestion_id"], served["ingestion_id"]]
    assert await _lane(Lane.TRANSCRIBE) == []  # the call is live: not stale yet


async def test_a_transcription_handed_on_is_the_transcribe_lanes_service(dsn: str) -> None:
    """The namespace with the older backlog just handed a job on to the ingest queue, where
    it waits pending with its transcript: the transcribe lane served it, so the other
    namespace is offered first. Read without the handed-on job, neither was ever served,
    and the older backlog would win the tie."""
    from server.knowledge.store.ingestions import Lane

    now = _now()
    await _job(
        "acme",
        source_uri="up://handed",
        format="audio",
        namespace="backlog",
        transcript_sha256="b" * 64,
        next_attempt_at=now + timedelta(hours=1),
    )
    older = await _job(
        "acme",
        source_uri="up://older",
        format="audio",
        namespace="backlog",
        created_at=now - timedelta(hours=1),
        next_attempt_at=now - timedelta(hours=1),
    )
    fresh = await _job("acme", source_uri="up://fresh", format="audio", namespace="fresh")
    assert await _lane(Lane.TRANSCRIBE) == [fresh["ingestion_id"], older["ingestion_id"]]


async def test_a_lanes_running_jobs_are_its_live_runs_of_the_namespace(dsn: str) -> None:
    from server.knowledge.store import pg_jobs
    from server.knowledge.store.ingestions import Lane

    now = _now()
    mine = await _job("acme", source_uri="up://0", format="audio", state="processing")
    await _job("acme", source_uri="up://1", format="audio", state="processing", updated_at=now)
    await _job(
        "acme",
        source_uri="up://2",
        format="audio",
        state="processing",
        updated_at=now - timedelta(minutes=5),
    )  # stale: its run is gone
    await _job("acme", source_uri="up://3", format="audio")  # pending
    await _job("acme", source_uri="up://4", format="markdown", state="processing")
    await _job("acme", source_uri="up://5", format="audio", state="processing", namespace="wiki")

    async def running(lane: Lane) -> int:
        return await pg_jobs.running_in_lane(
            "acme", "docs", lane=lane, stale_after_s=120, other_than=mine["ingestion_id"]
        )

    assert await running(Lane.TRANSCRIBE) == 1
    assert await running(Lane.INGEST) == 1


async def test_the_transcribe_lane_is_read_on_its_own_index(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Among many open documents' jobs, the lane's queue finds its jobs on the index of its
    own open jobs; only a found job's probe of its source reads `knowledge_jobs_open`, by
    that source's key."""
    from server.knowledge.store import pg_jobs
    from server.knowledge.store.ingestions import Lane

    audio = await _job("acme", source_uri="up://call", format="audio")
    await pg.execute(
        "INSERT INTO loom.knowledge_jobs (org, namespace, ingestion_id, source_uri, state,"
        " next_attempt_at, created_at, updated_at, user_id, version, row)"
        " SELECT 'acme', 'docs', 'open-' || n, 'repo://' || n, 'pending', now(), now(),"
        " now(), '-', 1, '{\"format\": \"markdown\"}' FROM generate_series(1, 5000) AS n"
    )
    await pg.execute("ANALYZE loom.knowledge_jobs")
    sent: list[tuple[str, tuple[Any, ...]]] = []
    fetch = pg.fetch

    async def recorded(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return await fetch(sql, *args)

    monkeypatch.setattr(pg, "fetch", recorded)
    assert await _lane(Lane.TRANSCRIBE) == [audio["ingestion_id"]]
    ((sql, args),) = sent
    plan = json.dumps(await pg.fetchval(f"EXPLAIN (FORMAT JSON) {sql}", *args))
    assert '"Index Name": "knowledge_jobs_transcribe_open"' in plan, plan
    assert pg_jobs.TRANSCRIBE_LANE_SQL in sql


async def test_the_transcribe_lanes_count_and_oldest_job_are_read_on_its_own_index(
    dsn: str,
) -> None:
    """An erasure's count of a scope's transcriptions takes its open audio and video jobs,
    the mirror's too, and no job whose transcript is stored, ended or expired; the queue's
    age, by org, leaves out an older mirror job, older jobs their namespace's quota or spend
    share holds back while the wait lasts, and a refused org's job. Both read
    `knowledge_jobs_transcribe_open` among many open documents' jobs."""
    from server.core.naming import new_mirror_name
    from server.knowledge.store import pg_jobs
    from server.knowledge.store.ingestions import Lane

    now, mirror = _now(), new_mirror_name()
    await _job("acme", source_uri="up://call", format="audio")
    await _job("acme", source_uri="up://clip", format="video", namespace=mirror)
    await _job(
        "acme",
        source_uri="up://older",
        format="audio",
        namespace=mirror,
        created_at=now - timedelta(days=2),
    )
    await _job("acme", source_uri="up://read", format="audio", transcript_sha256="b" * 64)
    await _job("acme", source_uri="up://done", format="audio", state="ready")
    await _job(
        "acme",
        source_uri="up://stale",
        format="audio",
        created_at=now - timedelta(days=40),
        updated_at=now - timedelta(days=31),
    )
    await _job("acme", source_uri="up://other", format="audio", namespace="wiki")
    for code in ("over_quota", "over_budget"):
        await _job(
            "acme",
            source_uri=f"up://{code}",
            format="audio",
            namespace="wiki",
            error_code=code,
            created_at=now - timedelta(hours=5),
            next_attempt_at=now + timedelta(hours=1),
        )
    ended = await _job(
        "acme",
        source_uri="up://ended",
        format="audio",
        namespace="wiki",
        error_code="over_quota",
        created_at=now - timedelta(hours=4),
    )
    held = await _job(
        "suspended", source_uri="up://held", format="audio", created_at=now - timedelta(hours=3)
    )
    await pg.execute(
        "INSERT INTO loom.knowledge_jobs (org, namespace, ingestion_id, source_uri, state,"
        " next_attempt_at, created_at, updated_at, user_id, version, row)"
        " SELECT 'acme', 'docs', 'open-' || n, 'repo://' || n, 'pending', now(), now(),"
        " now(), '-', 1, '{\"format\": \"markdown\"}' FROM generate_series(1, 5000) AS n"
    )
    await pg.execute("ANALYZE loom.knowledge_jobs")

    assert await pg_jobs.open_in_lane("acme", ["docs", mirror], lane=Lane.TRANSCRIBE) == 3
    assert await pg_jobs.open_in_lane("acme", ["docs"], lane=Lane.TRANSCRIBE) == 1
    acme = {("audio", "acme"): ended["created_at"]}
    assert await pg_jobs.oldest_open(Lane.TRANSCRIBE, refused=["suspended"]) == acme
    assert await pg_jobs.oldest_open(Lane.TRANSCRIBE, refused=[]) == {
        **acme,
        ("audio", "suspended"): held["created_at"],
    }

    sent: list[tuple[str, tuple[Any, ...]]] = []
    fetch, fetchval = pg.fetch, pg.fetchval

    async def recorded(sql: str, *args: Any) -> Any:
        sent.append((sql, args))
        return await fetch(sql, *args)

    async def recorded_val(sql: str, *args: Any) -> Any:
        sent.append((sql, args))
        return await fetchval(sql, *args)

    with pytest.MonkeyPatch.context() as m:
        m.setattr(pg, "fetch", recorded)
        m.setattr(pg, "fetchval", recorded_val)
        await pg_jobs.open_in_lane("acme", ["docs", mirror], lane=Lane.TRANSCRIBE)
        await pg_jobs.oldest_open(Lane.TRANSCRIBE, refused=["suspended"])
    for sql, args in sent:
        plan = json.dumps(await pg.fetchval(f"EXPLAIN (FORMAT JSON) {sql}", *args))
        assert '"Index Name": "knowledge_jobs_transcribe_open"' in plan, plan


async def test_an_open_jobs_transcript_is_owed_until_it_ends(dsn: str) -> None:
    from server.knowledge.store import ingestions, pg_documents, pg_jobs

    job = await _job("acme", format="audio", transcript_sha256="b" * 64, sha256="a" * 64)
    assert {"a" * 64, "b" * 64} <= await pg_documents.owed_originals("acme", "docs")
    taken = await pg_jobs.take(*_key(job), ttl_s=30)
    assert taken is not None
    assert await pg_jobs.save(ingestions.ingestion_row(job, state="ready"), taken.token) == "saved"
    await taken.release()
    assert not {"a" * 64, "b" * 64} & await pg_documents.owed_originals("acme", "docs")
