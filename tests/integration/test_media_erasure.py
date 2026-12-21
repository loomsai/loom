"""An erasure stops a running transcription and its receipt counts it, on the server's
ClickHouse. A job runs in this process, as the transcribe worker runs it, on a slot of the
deployment, its call held open by a stub transcriber; the server under test runs the
erasure. Its step `media_jobs.cut` counts the scope's audio and video jobs that wait for or
run their transcription, those of the namespace's mirrors too, before the step that deletes
them; the running call reads its job gone within the watch's interval and closes its
stream, books nothing and frees its slot. An erasure of another namespace leaves the call alone, and a receipt marked for a
mirror withholds its steps. The queue-age reading leaves mirrors out."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from tests.integration._resources import unique_org

pytestmark = [pytest.mark.usefixtures("ch_target_required"), pytest.mark.slow]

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
CUT = "media_jobs.cut"


@dataclass
class Stub:
    """A transcriber whose calls are held open until cut: when each began, and when each
    saw its request stream closed."""

    started: asyncio.Event = field(default_factory=asyncio.Event)
    calls: list[float] = field(default_factory=list)
    cut: list[float] = field(default_factory=list)


@pytest.fixture
def transcriber(monkeypatch: pytest.MonkeyPatch) -> Iterator[Stub]:
    """The route of audio for the jobs run here, a call cut at a watch of 0.1 s."""
    from server.knowledge.app import extractors, ingest_run
    from server.settings import settings

    stub = Stub()

    async def capabilities(request: Request) -> Response:
        entry = {"format": "audio", "options": ["language", "max_media_seconds"], "media": MEDIA}
        return JSONResponse(
            {
                "contract_version": 1,
                "extractor": {"name": "stub"},
                "max_bytes": 1 << 30,
                "formats": [entry],
            }
        )

    async def extract(request: Request) -> Response:
        await request.body()
        stub.calls.append(time.monotonic())
        stub.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stub.cut.append(time.monotonic())
            raise
        return Response(b"")

    app = Starlette(
        routes=[
            Route("/v1/capabilities", capabilities),
            Route("/v1/extract", extract, methods=["POST"]),
        ]
    )
    monkeypatch.setattr(extractors, "transport", httpx.ASGITransport(app=app))
    monkeypatch.setattr(settings, "document_extractors_json", '{"audio": "http://stt"}')
    monkeypatch.setattr(ingest_run, "WATCH_S", 0.1)
    # No heartbeat save while the call is held: a save after the delete writes the row
    # back, which the census counts as residue (the fail-closed case is a unit test's).
    monkeypatch.setattr(ingest_run, "HEARTBEAT_TICKS", 10_000)
    extractors._declared.clear()
    extractors._unreadable.clear()
    yield stub
    extractors._declared.clear()
    extractors._unreadable.clear()


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    """The deployment's client, connected: the jobs run here read and write through it."""
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()


async def _upload(c: httpx.AsyncClient, org: str, ns: str) -> dict[str, Any]:
    r = await c.post(
        "/v1/knowledge.upload",
        params={
            "org": org,
            "namespace": ns,
            "filename": "standup.mp3",
            "content_type": "audio/mpeg",
            "sha256": hashlib.sha256(AUDIO).hexdigest(),
        },
        content=AUDIO,
    )
    assert r.status_code == 201, r.text
    return dict(r.json())


def _job_row(org: str, ns: str, up: dict[str, Any], *, user_id: str = "-") -> dict[str, Any]:
    """An audio job queued for the transcribe lane, as `knowledge.ingest` writes one."""
    from server.knowledge.domain import media
    from server.knowledge.store import ingestions

    return ingestions.ingestion_row(
        org=org,
        namespace=ns,
        user_id=user_id,
        ingestion_id=str(uuid.uuid4()),
        source_uri=f"uploads/standup-{uuid.uuid4().hex[:6]}",
        upload_id=up["upload_id"],
        sha256=up["sha256"],
        filename="standup.mp3",
        content_type="audio/mpeg",
        options=json.dumps({"transcription": {}}),
        state="pending",
        stage=ingestions.TRANSCRIBE,
        format="audio",
        media=media.MediaJob().to_json(),
    )


async def _queue(org: str, ns: str, up: dict[str, Any], *, user_id: str = "-") -> dict[str, Any]:
    from server.knowledge.app import ingest_jobs

    row = _job_row(org, ns, up, user_id=user_id)
    await ingest_jobs.submit(row)
    return row


@dataclass
class Running:
    """A job's transcribe run on a slot of the deployment."""

    task: asyncio.Task[str | None]
    slot: str


async def _start(job: dict[str, Any], stub: Stub) -> Running:
    """Run `job` as the transcribe worker does, on a slot it takes, until its call opened."""
    from server.knowledge.app import ingest_run
    from server.knowledge.app import media as app_media
    from server.knowledge.store import ingestions
    from server.knowledge.workers import transcribe

    current = await ingestions.get_ingestion(job["org"], job["namespace"], job["ingestion_id"])
    assert current is not None
    (slot,) = await app_media.take_slots(1, ttl_s=ingest_run.JOB_LEASE_S)
    task = asyncio.ensure_future(transcribe._run_one(slot, current))
    await asyncio.wait_for(stub.started.wait(), timeout=30)
    return Running(task, slot.name)


async def _slot_free(name: str) -> bool:
    from server.core import leases

    lease = await leases.take(name, ttl_s=5)
    if lease is None:
        return False
    await lease.release()
    return True


async def _forget_jobs(ch: Any, org: str) -> None:
    """Delete the org's jobs: an open job left behind stays the oldest of the store's
    cross-org queue age for 30 days, which a later run's assertion would read."""
    await ch.execute(
        "DELETE FROM loom.knowledge_ingestions WHERE org = {org:String}"
        " SETTINGS lightweight_deletes_sync = 2",
        {"org": org},
    )


def _step(steps: list[dict[str, Any]], name: str) -> tuple[int, int]:
    """The step's place in the receipt and its rows."""
    ((i, step),) = [(i, s) for i, s in enumerate(steps) if s["step"] == name]
    return i, int(step["rows_affected"])


async def _audited_steps(ch: Any, erasure_id: str) -> list[dict[str, Any]]:
    row = await ch.query_one(
        "SELECT subject FROM loom.audit_log WHERE request_id = {rid:String}"
        " AND event_type = 'erasure.completed'",
        params={"rid": erasure_id},
    )
    assert row is not None
    return list(json.loads(row["subject"])["steps"])


async def _erase(
    base_url: str, token: str, org: str, scope_type: str, value: str
) -> dict[str, Any]:
    async with httpx.AsyncClient(base_url=base_url, timeout=300) as c:
        r = await c.post(
            "/v1/erasure.request",
            json={
                "org": org,
                "scope_type": scope_type,
                "scope_value": value,
                "requester": "ops@example.com",
            },
            headers={"Authorization": f"Bearer {token}"},
        )
    assert r.status_code == 200, r.text
    return dict(r.json())


@pytest.mark.asyncio
async def test_a_namespace_erasure_cuts_a_running_transcription_and_counts_it(
    control_plane_url: str,
    mint_test_token: Any,
    transcriber: Stub,
    ch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import ingest_jobs
    from server.knowledge.app import media as app_media
    from server.knowledge.store import blobs, ingestions

    stored: list[str] = []  # the namespaces the run stored a transcript in
    put = blobs.put

    async def recorded_put(org: str, namespace: str, data: bytes, **kw: Any) -> str:
        stored.append(namespace)
        return await put(org, namespace, data, **kw)

    monkeypatch.setattr(blobs, "put", recorded_put)
    org, ns = unique_org("media-erase"), "calls"
    token = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        up = await _upload(c, org, ns)
    job = await _queue(org, ns, up)
    run = await _start(job, transcriber)
    # A job whose transcript is stored waits for its parse: it holds no call, and is not
    # counted. Due hours ahead, so no worker takes it first.
    later = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=6)
    read = {**_job_row(org, ns, up), "transcript_sha256": "b" * 64, "next_attempt_at": later}
    await ingest_jobs.submit(read)

    out = await _erase(control_plane_url, token, org, "namespace", ns)
    ended = time.monotonic()
    assert out["status"] == "completed", out
    # The call read its job gone and closed its stream within the watch's interval of the
    # delete, which the erasure's answer follows.
    assert await asyncio.wait_for(run.task, timeout=5) is None
    (cut_at,) = transcriber.cut
    assert cut_at <= ended + 1.0
    assert await ingestions.get_ingestion(org, ns, job["ingestion_id"]) is None
    assert await ingestions.get_ingestion(org, ns, read["ingestion_id"]) is None
    assert await _slot_free(run.slot)

    at, rows = _step(out["steps"], CUT)
    assert rows == 1
    assert at < _step(out["steps"], "documents.tombstone")[0]
    assert [s for s in await _audited_steps(ch, out["erasure_id"]) if s["step"] == CUT] == [
        out["steps"][at]
    ]
    assert out["census"]["loom.knowledge_ingestions"] == 0
    # The call answered nothing: no booking, and no transcript stored.
    used, oldest = await app_media.audio_seconds_today(org, ns)
    assert (used, oldest) == (0.0, None)
    assert stored == []


@pytest.mark.asyncio
async def test_a_user_erasure_cuts_the_users_running_transcription(
    control_plane_url: str,
    mint_test_token: Any,
    transcriber: Stub,
    ch: Any,
) -> None:
    from server.knowledge.store import ingestions

    org, ns, user = unique_org("media-erase-user"), "calls", f"u-{uuid.uuid4().hex[:6]}"
    token = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        up = await _upload(c, org, ns)
    job = await _queue(org, ns, up, user_id=user)
    run = await _start(job, transcriber)

    out = await _erase(control_plane_url, token, org, "user_id", user)
    assert out["status"] == "completed", out
    assert await asyncio.wait_for(run.task, timeout=5) is None
    assert len(transcriber.cut) == 1
    assert await ingestions.get_ingestion(org, ns, job["ingestion_id"]) is None
    assert await _slot_free(run.slot)


@pytest.mark.asyncio
async def test_an_erasure_of_another_namespace_leaves_a_running_transcription_alone(
    control_plane_url: str,
    mint_test_token: Any,
    transcriber: Stub,
    ch: Any,
) -> None:
    from server.knowledge.store import ingestions

    org, kept, erased = unique_org("media-erase-other"), "calls", "notes"
    token = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        up = await _upload(c, org, kept)
    job = await _queue(org, kept, up)
    run = await _start(job, transcriber)
    try:
        out = await _erase(control_plane_url, token, org, "namespace", erased)
        assert out["status"] == "completed", out
        assert _step(out["steps"], CUT)[1] == 0
        await asyncio.sleep(0.5)  # five watch reads
        assert transcriber.cut == [] and not run.task.done()
        current = await ingestions.get_ingestion(org, kept, job["ingestion_id"])
        assert current is not None and current["state"] == "processing"
    finally:
        run.task.cancel()
        await asyncio.gather(run.task, return_exceptions=True)
        await _forget_jobs(ch, org)


@pytest.mark.asyncio
async def test_a_mirrors_open_job_is_counted_and_its_receipt_withheld(
    control_plane_url: str,
    mint_test_token: Any,
    ch: Any,
) -> None:
    """A job a mirrored source submitted is in the namespace's mirror: the step counts it
    over the saga's scope, which takes in the mirror, and the erasure deletes it. The
    receipt, marked for the mirror, shows the namespace's admin no step and no census; a
    platform admin reads the census, the mirror's job table at 0."""
    from server.core.naming import new_mirror_name
    from server.erasure.app import saga_steps
    from server.knowledge.store import ingestions, mirrors

    org, ns = unique_org("media-erase-mirror"), "calls"
    mirror = new_mirror_name()
    await mirrors.add_mirror(org, ns, mirror)
    up = {"upload_id": str(uuid.uuid4()), "sha256": hashlib.sha256(AUDIO).hexdigest()}
    job = await _queue(org, mirror, up)
    async with saga_steps.erased_scope(org, "namespace", ns) as scope:
        assert await saga_steps._step_count_media_jobs_by_ns(org, scope) == 1

    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin", "writer"])
    out = await _erase(control_plane_url, admin, org, "namespace", ns)
    assert out["status"] == "completed", out
    assert out["steps"] == [] and out["census"] is None
    assert await ingestions.get_ingestion(org, mirror, job["ingestion_id"]) is None
    assert [s for s in await _audited_steps(ch, out["erasure_id"]) if s["step"] == CUT] == []

    platform = mint_test_token(org=org, namespaces=["*"], roles=["platform_admin"])
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        r = await c.post(
            "/v1/erasure.status",
            json={"org": org, "erasure_id": out["erasure_id"]},
            headers={"Authorization": f"Bearer {platform}"},
        )
    assert r.status_code == 200, r.text
    assert r.json()["census"]["loom.knowledge_ingestions"] == 0


@pytest.mark.asyncio
async def test_the_queue_age_leaves_a_mirrors_older_job_out(ch: Any) -> None:
    from server.core.naming import new_mirror_name
    from server.knowledge.app import ingest_jobs
    from server.knowledge.store import ingestions
    from server.knowledge.store.ingestions import Lane

    org = unique_org("media-queue-age")
    up = {"upload_id": str(uuid.uuid4()), "sha256": hashlib.sha256(AUDIO).hexdigest()}
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    older, newer = now - timedelta(days=20), now - timedelta(days=10)
    mirrored = {**_job_row(org, new_mirror_name(), up), "created_at": older}
    public = {**_job_row(org, "calls", up), "created_at": newer}
    try:
        for row in (mirrored, public):
            await ingest_jobs.submit(row)
        oldest = await ingestions.oldest_open(Lane.TRANSCRIBE, ch=ch)
        assert oldest.get(("audio", org)) == newer  # never the mirror's older job
    finally:
        await _forget_jobs(ch, org)
