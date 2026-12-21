"""Audio uploads end to end on the server's ClickHouse: an upload the server stored is queued
for the transcribe lane, transcribed by a stub transcriber, booked in loom.agent_events,
which the next job's quota read counts, and published as its transcript, which
knowledge.ingest_status, knowledge.get and knowledge.search serve with its transcriber;
the ended job's media is held by nothing. An upload no transcriber of the server takes
fails when it is queued, and a job a build that does not transcribe queued fails before
its original is read.

The jobs run in this process, as the transcribe and ingest workers run them, with the
transcriber served in process; the server under test routes no format to a transcriber.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

AUDIO = b"ID3" + bytes(range(256)) * 16
MEDIA = {
    "speakers": True,
    "word_times": True,
    "word_confidence": True,
    "languages": ["*"],
    "max_media_seconds": 7_200,
    "backend": "local",
    "model": "transducer-0.6b-int8",
    "profile": "cpu",
}
SAID = ("We ship the numbat pricing page on Friday.", "Fine by me.")


def _artifact() -> bytes:
    turns = [
        {
            "speaker": f"Speaker {i + 1}",
            "start": 5.0 * i,
            "end": 5.0 * i + 4,
            "text": text,
            "words": [
                {"text": w, "start": 5.0 * i + 0.4 * n, "confidence": 0.95}
                for n, w in enumerate(text.split())
            ],
        }
        for i, text in enumerate(SAID)
    ]
    return json.dumps(
        {
            "schema_version": 1,
            "format": "audio",
            "parser": "stub-transcriber",
            "parser_version": "1",
            "coverage": {"unit": "seconds", "total": 95, "extracted": 95, "lost": []},
            "blocks": [],
            "transcript": {"turns": turns},
        }
    ).encode()


@pytest.fixture
def transcriber(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[bytes]]:
    """A transcriber of audio in this process, as the route of a job run here; the bodies
    of its calls."""
    from server.knowledge.app import extractors
    from server.settings import settings

    bodies: list[bytes] = []

    async def capabilities(request: Request) -> Response:
        entry = {
            "format": "audio",
            "options": ["language", "diarize", "max_media_seconds", "deadline_factor"],
            "media": MEDIA,
        }
        return JSONResponse(
            {
                "contract_version": 1,
                "extractor": {"name": "stub"},
                "max_bytes": 1 << 30,
                "formats": [entry],
            }
        )

    async def extract(request: Request) -> Response:
        bodies.append(await request.body())
        return Response(_artifact())

    app = Starlette(
        routes=[
            Route("/v1/capabilities", capabilities),
            Route("/v1/extract", extract, methods=["POST"]),
        ]
    )
    monkeypatch.setattr(extractors, "transport", httpx.ASGITransport(app=app))
    monkeypatch.setattr(settings, "document_extractors_json", '{"audio": "http://stt"}')
    extractors._declared.clear()
    extractors._unreadable.clear()
    yield bodies
    extractors._declared.clear()
    extractors._unreadable.clear()


async def _op(c: httpx.AsyncClient, op: str, **body: Any) -> dict[str, Any]:
    r = await c.post(f"/v1/{op}", json=body)
    assert r.status_code == 200, r.text
    return dict(r.json())


async def _upload(c: httpx.AsyncClient, org: str, ns: str, data: bytes = AUDIO) -> dict[str, Any]:
    r = await c.post(
        "/v1/knowledge.upload",
        params={
            "org": org,
            "namespace": ns,
            "filename": "standup.mp3",
            "content_type": "audio/mpeg",
            "sha256": hashlib.sha256(data).hexdigest(),
        },
        content=data,
    )
    assert r.status_code == 201, r.text
    return dict(r.json())


async def _queue(org: str, ns: str, upload_id: str, uri: str) -> str:
    """The job `knowledge.ingest` queues for an audio upload, written in this process."""
    from server.knowledge.api.models_knowledge import KnowledgeIngestInput
    from server.knowledge.app import ingest
    from server.knowledge.app.writes import authorship
    from server.knowledge.store import ingestions

    upload = await ingestions.get_upload(org, ns, upload_id)
    assert upload is not None
    input = KnowledgeIngestInput(
        org=org,
        namespace=ns,
        upload_id=upload_id,
        source_uri=uri,
        transcription={"participants": [{"name": "Ana Silva", "email": "ana@example.com"}]},
    )
    out = await ingest._queue_media(input, upload, authorship(input), "audio")
    assert out.state == "pending", out
    return out.ingestion_id


async def _run(org: str, ns: str, ingestion_id: str, lane: Any) -> str | None:
    from server.knowledge.app import ingest_run
    from server.knowledge.store import ingestions

    job = await ingestions.get_ingestion(org, ns, ingestion_id)
    assert job is not None, ingestion_id
    return await ingest_run.take_and_run(job, lane=lane)


@pytest.mark.asyncio
async def test_an_audio_upload_is_transcribed_booked_and_served_as_its_transcript(
    control_plane_url: str,
    transcriber: list[bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.ch import get_client
    from server.knowledge.app import media as app_media
    from server.knowledge.store import ingestions, transcribed_audio
    from server.knowledge.store.ingestions import Lane
    from server.settings import settings

    org, ns = unique_org("transcribe"), "calls"
    uri = f"uploads/standup-{uuid.uuid4().hex[:6]}"
    ch = get_client()
    await ch.connect()
    try:
        async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
            up = await _upload(c, org, ns)
            assert up["format"] == "audio"
            job_id = await _queue(org, ns, up["upload_id"], uri)

            assert await _run(org, ns, job_id, Lane.INGEST) is None  # not the ingest lane's
            assert await _run(org, ns, job_id, Lane.TRANSCRIBE) == "pending"
            assert transcriber == [AUDIO]
            used, oldest = await transcribed_audio.seconds_today(
                org, ns, operation=app_media.OPERATION, private=False
            )
            assert used == 95.0 and oldest is not None
            assert await _run(org, ns, job_id, Lane.INGEST) == "ready"

            status = await _op(
                c, "knowledge.ingest_status", org=org, namespace=ns, ingestion_id=job_id
            )
            assert (status["state"], status["stage"], status["error_code"]) == ("ready", "", "")
            assert status["media"]["seconds"] == 95.0
            assert status["media"]["transcribed_by"] == {
                "backend": "local",
                "model": "transducer-0.6b-int8",
                "lost": [],
            }
            other = await _op(
                c,
                "knowledge.ingest_status",
                org=unique_org("transcribe-other"),
                namespace=ns,
                ingestion_id=job_id,
            )
            assert other["found"] is False and other.get("media") is None

            doc = await _op(c, "knowledge.get", org=org, namespace=ns, source_uri=uri)
            assert "Speaker 1: We ship the numbat pricing page on Friday." in doc["content"]
            assert doc["metadata"]["transcribed_by"]["backend"] == "local"
            assert doc["discussion"]["transcribed_by"]["model"] == "transducer-0.6b-int8"
            hits = await _op(
                c,
                "knowledge.search",
                org=org,
                namespace=ns,
                query="numbat",
                namespace_scope="this",
                search_mode="lexical",
            )
            (hit,) = [h for h in hits["results"] if h["source_uri"] == uri]
            assert hit["discussion"]["transcribed_by"]["backend"] == "local"
            r = await c.get(
                "/v1/knowledge.download", params={"org": org, "namespace": ns, "source_uri": uri}
            )
            assert r.status_code == 200, r.text
            assert [t["speaker"] for t in r.json()["turns"]] == ["Speaker 1", "Speaker 2"]

            # The ended job's media is held by nothing; the document's transcript is its own.
            held = await ch.query_all(ingestions.HELD_SQL, params={"org": org, "ns": ns})
            assert up["sha256"] not in {row["sha"] for row in held}

            # The next job's quota read counts the booking: past it, the job waits a day.
            with monkeypatch.context() as m:
                m.setattr(settings, "knowledge_stt_daily_audio_seconds", 60)
                second = await _queue(org, ns, (await _upload(c, org, ns))["upload_id"], uri + "-2")
                assert await _run(org, ns, second, Lane.TRANSCRIBE) == "pending"
            waiting = await _op(
                c, "knowledge.ingest_status", org=org, namespace=ns, ingestion_id=second
            )
            assert (waiting["state"], waiting["error_code"]) == ("pending", "over_quota")
            assert waiting["next_attempt_at"] is not None and len(transcriber) == 1
    finally:
        await ch.disconnect()


@pytest.mark.asyncio
async def test_an_audio_upload_no_transcriber_takes_fails_when_it_is_queued(
    control_plane_url: str,
) -> None:
    org, ns = unique_org("transcribe-none"), "calls"
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        up = await _upload(c, org, ns)
        out = await _op(
            c,
            "knowledge.ingest",
            org=org,
            namespace=ns,
            upload_id=up["upload_id"],
            source_uri="uploads/no-route",
            transcription={"language": "en"},
        )
        assert (out["state"], out["ignored_args"]) == ("failed", [])
        status = await _op(
            c, "knowledge.ingest_status", org=org, namespace=ns, ingestion_id=out["ingestion_id"]
        )
        assert (status["state"], status["error_code"]) == ("failed", "no_extractor")
        assert status["media"] == {"seconds": None, "transcribed_by": None}
        formats = await _op(c, "knowledge.formats", org=org, namespace=ns)
        audio = next(f for f in formats["formats"] if f["format"] == "audio")
        assert audio["available"] is False and "mp3" in str(audio["extensions"])


@pytest.mark.usefixtures("reference_extractor")
@pytest.mark.asyncio
async def test_an_audio_job_a_build_that_does_not_transcribe_queued_fails_unread(
    control_plane_url: str,
) -> None:
    from server.core.ch import get_client
    from server.knowledge.app import ingest_jobs
    from server.knowledge.domain import media
    from server.knowledge.store import ingestions
    from server.knowledge.store.ingestions import Lane

    org, ns = unique_org("transcribe-old"), "calls"
    ch = get_client()
    await ch.connect()
    try:
        async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
            up = await _upload(c, org, ns)
            row = ingestions.ingestion_row(
                org=org,
                namespace=ns,
                ingestion_id=str(uuid.uuid4()),
                source_uri="uploads/old-build",
                upload_id=up["upload_id"],
                sha256=up["sha256"],
                filename="standup.mp3",
                content_type="audio/mpeg",
                state="pending",
            )
            await ingest_jobs.submit(row)
            job_id = row["ingestion_id"]
            assert await _run(org, ns, job_id, Lane.TRANSCRIBE) is None
            assert await _run(org, ns, job_id, Lane.INGEST) == "failed"
            status = await _op(
                c, "knowledge.ingest_status", org=org, namespace=ns, ingestion_id=job_id
            )
            assert (status["error_code"], status["error_message"]) == (
                "unsupported_format",
                media.UNQUEUED_TEXT,
            )
    finally:
        await ch.disconnect()


def _saved_job(org: str, now: datetime) -> Callable[..., Awaitable[dict[str, Any]]]:
    """Writes a job of `org` queued half an hour before `now` and last saved `ago_s`
    seconds before it."""
    from server.knowledge.store import ingestions

    async def job(ns: str, uri: str, fmt: str, state: str, ago_s: float, **fields: Any) -> Any:
        row = ingestions.ingestion_row(
            org=org,
            namespace=ns,
            ingestion_id=str(uuid.uuid4()),
            source_uri=uri,
            upload_id=str(uuid.uuid4()),
            sha256="a" * 64,
            format=fmt,
            state=state,
            created_at=now - timedelta(minutes=30),
            **fields,
        )
        row["updated_at"] = now - timedelta(seconds=ago_s)
        await ingestions.insert_ingestion(row)
        return row

    return job


@pytest.mark.asyncio
async def test_a_running_transcription_is_no_service_of_the_ingest_queue() -> None:
    """On ClickHouse, each lane turns through namespaces by its own last service, so a long
    call's heartbeat saves never sort its namespace last in the ingest lane; a lane's live
    runs are counted for the quota. The jobs offered are runs a minute old, stale only under
    the stale bound this test reads with, so no worker of the server under test takes them."""
    from server.core.ch import get_client, sequential_reads
    from server.knowledge.store import ingestions
    from server.knowledge.store.ingestions import Lane

    org, now = unique_org("transcribe-lanes"), datetime.now(UTC).replace(tzinfo=None)
    job = _saved_job(org, now)
    ch = get_client()
    await ch.connect()
    try:
        await job("served", "up://done", "markdown", "ready", 10)
        served = await job("served", "up://next", "markdown", "processing", 60)
        call = await job("calls", "up://call", "audio", "processing", 0)
        waiting = await job("calls", "up://notes", "markdown", "processing", 60)
        # Its transcript is stored: the ingest lane's.
        handed = await job(
            "handed", "up://a", "video", "processing", 60, transcript_sha256="b" * 64
        )
        with sequential_reads():
            offered = await ingestions.due(10_000, stale_after_s=30, refused=[], lane=Lane.INGEST)
            transcribe = await ingestions.due(
                10_000, stale_after_s=30, refused=[], lane=Lane.TRANSCRIBE
            )
        mine = [j["ingestion_id"] for j in offered if j["org"] == org]
        assert mine.index(waiting["ingestion_id"]) < mine.index(served["ingestion_id"])
        assert handed["ingestion_id"] in mine
        assert not [j for j in transcribe if j["org"] == org]  # the call is live

        async def running(lane: Lane, other_than: str) -> int:
            return await ingestions.running_in_lane(
                org, "calls", lane=lane, stale_after_s=120, other_than=other_than
            )

        assert await running(Lane.TRANSCRIBE, waiting["ingestion_id"]) == 1
        assert await running(Lane.TRANSCRIBE, call["ingestion_id"]) == 0
        assert await running(Lane.INGEST, call["ingestion_id"]) == 1
    finally:
        await ch.disconnect()


@pytest.mark.asyncio
async def test_a_transcription_handed_on_is_the_transcribe_lanes_service() -> None:
    """On ClickHouse, a namespace whose call just ended handed its job on to the ingest
    queue, where it waits pending with its transcript: the transcribe lane served it, so
    another namespace's job is offered before the first one's older backlog. The handed-on
    job is due only in an hour and the jobs offered are runs under a minute old, stale only
    under the stale bound this test reads with, so no worker of the server takes them."""
    from server.core.ch import get_client, sequential_reads
    from server.knowledge.store import ingestions
    from server.knowledge.store.ingestions import Lane

    org, now = unique_org("transcribe-served"), datetime.now(UTC).replace(tzinfo=None)
    job = _saved_job(org, now)
    ch = get_client()
    await ch.connect()
    try:
        await job(
            "backlog",
            "up://handed",
            "audio",
            "pending",
            1,
            transcript_sha256="b" * 64,
            next_attempt_at=now + timedelta(hours=1),
        )
        # Read without the handed-on job, the backlog's run is the older service: first.
        older = await job("backlog", "up://older", "audio", "processing", 60)
        fresh = await job("fresh", "up://fresh", "audio", "processing", 45)
        with sequential_reads():
            offered = await ingestions.due(
                10_000, stale_after_s=30, refused=[], lane=Lane.TRANSCRIBE
            )
        mine = [j["ingestion_id"] for j in offered if j["org"] == org]
        assert mine == [fresh["ingestion_id"], older["ingestion_id"]]
    finally:
        await ch.disconnect()
