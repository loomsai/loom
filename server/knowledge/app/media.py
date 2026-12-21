"""What the transcribe stage of an audio or video job asks before a call and books after
it: the deployment's transcription slots, the namespace's daily audio quota and its share
of the spend cap, the job's media stream, and the worker row each answered call writes.

A job that may not run now waits (`Wait`): it goes back to pending with the code and the
time it is asked again, the attempt refunded. A job that can never run as asked fails
(`JobFailed`).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from server.core import leases
from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now
from server.core.errors import BACKEND_NOT_NOW, BackendUnavailableError
from server.core.naming import is_mirror_name
from server.core.pg import PostgresUnavailableError
from server.knowledge.app import ingest_jobs
from server.knowledge.domain import media
from server.knowledge.domain.ingest_states import JobFailed
from server.knowledge.domain.media import MediaCapabilities, MediaJob, Waits
from server.knowledge.store import blobs, transcribed_audio
from server.knowledge.store.ingestions import Lane
from server.observability import budget
from server.settings import settings
from server.workers.cost_event import write_worker_event

OPERATION = "worker.knowledge_transcribe"
QUOTA_RECHECK = timedelta(hours=1)  # not a setting: a quota of 0 is asked again hourly
BUDGET_RECHECK = timedelta(minutes=15)  # not a setting: the spend rollup's own cadence
MIN_WAIT = timedelta(seconds=60)  # not a setting: no wait shorter than a quota re-read
# One lease a running call; their number is knowledge_stt_jobs_in_flight.
SLOT = "knowledge-transcribe-slot:{}"
LEDGER_TRIES = (0.0, 1.0, 5.0)  # not a setting: the pause before each insert try
LEDGER_UNWRITTEN = "Loom couldn't book the transcription's audio seconds; it is transcribed again"
# A store read or write that cannot answer now: ClickHouse's or Postgres's.
STORE_ERRORS = (*BACKEND_NOT_NOW, PostgresUnavailableError)


@dataclass(frozen=True, slots=True)
class Wait:
    code: Waits
    until: datetime  # naive UTC


class Waiting(Exception):
    """Raised from inside a run's step to send the job back to pending with `wait`, the
    attempt refunded; `ingest_run.run` catches it before its generic handler."""

    def __init__(self, wait: Wait) -> None:
        super().__init__(wait.code.value)
        self.wait = wait


def media_job(job: Mapping[str, Any]) -> MediaJob:
    """The job's media record; ValueError for one no build wrote."""
    return MediaJob.of(str(job.get("media") or "{}"))


async def take_slots(n: int, *, ttl_s: float) -> list[leases.Lease]:
    """Up to `n` free slots of the deployment's knowledge_stt_jobs_in_flight, each a lease
    on `SLOT` with its index, taken in index order, a held one skipped. The caller keeps
    each renewed (`Lease.renewed`) while its call runs. Raises LeaseUnavailable when the
    store cannot answer, with every slot it took released."""
    taken: list[leases.Lease] = []
    try:
        for i in range(settings.knowledge_stt_jobs_in_flight):
            if len(taken) >= n:
                break
            if (slot := await leases.take(SLOT.format(i), ttl_s=ttl_s)) is not None:
                taken.append(slot)
    except BaseException:
        # A take that failed leaves no slot held until its TTL: the ones taken go back, to
        # the end even when this task is cancelled again meanwhile.
        await asyncio.gather(*(leases.release_shielded(slot) for slot in taken))
        raise
    return taken


async def audio_seconds_today(org: str, namespace: str) -> tuple[float, datetime | None]:
    """The seconds the namespace booked in the last 24 hours and the oldest booking's time,
    from loom.agent_events, or a mirror's loom.agent_events_private (where its bookings
    go). Each booking is an awaited insert (`ledger_row`), so every replica's last one is
    in the table. Raises what the read raises."""
    return await transcribed_audio.seconds_today(
        org, namespace, operation=OPERATION, private=is_mirror_name(namespace)
    )


async def admit(
    job: Mapping[str, Any], route: MediaCapabilities, *, size: int, lease_s: float
) -> Wait | None:
    """Whether the job may call `route` now, in order: a remote route with no price fails
    `stt_unpriced` and a `size` (the media's bytes) past knowledge_stt_max_media_bytes
    `too_large` with that bound (`JobFailed`); then the namespace's quota and cost share
    (`_held`), with every other transcription of the namespace a live run holds reserved,
    and `quota_unread` when either cannot be read (fail closed)."""
    if route.backend == "openai_compatible" and settings.knowledge_stt_price_per_minute_usd is None:
        raise JobFailed("stt_unpriced", media.STT_UNPRICED_TEXT)
    _bound_size(size)
    try:
        return await _held(job, route, lease_s=lease_s)
    except STORE_ERRORS:
        return Wait(Waits.QUOTA_UNREAD, naive_utc_now() + MIN_WAIT)  # fail closed


async def held(job: Mapping[str, Any], *, size: int) -> Wait | None:
    """What `admit` asks that needs no route, for a job whose route cannot be read: a `size`
    past knowledge_stt_max_media_bytes fails `too_large` (`JobFailed`), as with the route
    up; then the namespace's quota and cost share (`_held`), so a held job keeps its wait
    through a route outage, and the queue's age, which leaves such a wait out, does not
    count it. None when neither holds it or either cannot be read: the job then waits on
    its route."""
    _bound_size(size)
    try:
        return await _held(job, None)
    except STORE_ERRORS:
        return None


def _bound_size(size: int) -> None:
    """JobFailed `too_large`, with knowledge_stt_max_media_bytes as its bound, for media of
    `size` bytes past it."""
    bound = settings.knowledge_stt_max_media_bytes
    if size > bound:
        raise JobFailed("too_large", media.too_large_text(size, bound), bound=bound)


async def _held(
    job: Mapping[str, Any], route: MediaCapabilities | None, *, lease_s: float = 0.0
) -> Wait | None:
    """The wait of a job its namespace's daily audio quota or cost share holds back, or None:
    the quota, then the cost share, each a Wait when spent. The job's own length is unknown
    before the call, so with a `route` every other transcription of the namespace a live run
    holds (saved within `lease_s`) is reserved at the route's effective bound: the bookings
    pass the quota by at most the admitted job's own length across the deployment, since
    each run saves itself processing before it admits, and of two concurrent admits one sees
    the other. Raises STORE_ERRORS when the quota or the spend total cannot be read."""
    at = naive_utc_now()
    quota = settings.knowledge_stt_daily_audio_seconds
    if quota == 0:
        return Wait(Waits.OVER_QUOTA, at + QUOTA_RECHECK)
    org, namespace = str(job["org"]), str(job["namespace"])
    used, oldest = await audio_seconds_today(org, namespace)
    if used >= quota:
        return Wait(Waits.OVER_QUOTA, max(at + MIN_WAIT, (oldest or at) + timedelta(days=1)))
    if route is not None:
        running = await ingest_jobs.running_in_lane(
            org,
            namespace,
            lane=Lane.TRANSCRIBE,
            stale_after_s=lease_s,
            other_than=str(job["ingestion_id"]),
        )
        bound_s = media.effective_max_seconds(settings.knowledge_stt_max_media_seconds, route)
        if used + running * bound_s >= quota:
            return Wait(Waits.OVER_QUOTA, at + MIN_WAIT)  # asked again once a running call ends
    if is_mirror_name(namespace):
        return None  # a mirror's spend charges no namespace's cap
    # Read now, never from a cache: the bookings of the calls just ended count.
    over = await budget.operation_over_share(
        org,
        namespace,
        operation=OPERATION,
        share=settings.knowledge_stt_cap_share,
        serve="uncached",
    )
    return Wait(Waits.OVER_BUDGET, at + BUDGET_RECHECK) if over else None


@dataclass(frozen=True)
class MediaStream:
    size: int
    chunks: AsyncIterator[bytes]


async def stored_upload(job: Mapping[str, Any]) -> blobs.Stored:
    """Where an upload's media is stored, with its size, which `admit` (or `held`, while the
    route cannot be read) bounds before the quota is read; JobFailed `original_gone` when no
    row holds it."""
    # The upload's replica wrote the row, and a worker on any replica may take the job.
    with sequential_reads():
        stored = await blobs.locate(str(job["org"]), str(job["namespace"]), str(job["sha256"]))
    if stored is None:
        raise JobFailed("original_gone", media.CODE_TEXT["original_gone"])
    return stored


@contextlib.asynccontextmanager
async def open_stream(job: Mapping[str, Any], stored: blobs.Stored) -> AsyncIterator[MediaStream]:
    """An upload's media as chunks off its store (`stored_upload`), with its stored size."""
    org, ns, sha = str(job["org"]), str(job["namespace"]), str(job["sha256"])
    async with blobs.stream(org, ns, sha, stored=stored) as chunks:
        yield MediaStream(stored.size, chunks)


async def ledger_row(
    job: Mapping[str, Any],
    route: MediaCapabilities,
    seconds: float,
    started: float,
    *,
    outcome: str,
) -> None:
    """One worker row a call `route` answered, whatever its transcript holds, committed
    before the job goes on: `OPERATION` as agent '-' and user '-', the args audio_seconds,
    backend, model, cost_usd, ingestion_id and `outcome` (`transcribed`, or the code that
    ends the job), the call's price as its spend and the route's model. A job in a mirror
    books into the mirror's loom.agent_events_private, inside the private scope
    `ingest_run.take_and_run` entered. An awaited insert, never the best-effort queue, so a
    booking is neither dropped nor late for the quota read. A store that cannot answer is
    tried once a pause of LEDGER_TRIES, its last failure raised as BackendUnavailableError
    (the run's transient failure); any other failure is raised as it is, which no retry
    mends. Every try names the call by the job and its attempt (one paid call an attempt: a
    wait refunds an attempt that called nothing), so a try that landed but answered an
    error is not booked twice."""
    price = settings.knowledge_stt_price_per_minute_usd
    cost = media.stt_cost_usd(seconds, route.backend, price)
    model = route.model[:128]
    ingestion_id = str(job["ingestion_id"])
    args = {
        "audio_seconds": f"{seconds:.3f}",
        "backend": route.backend,
        "model": model,
        "cost_usd": f"{cost:.6f}",
        "ingestion_id": ingestion_id,
        "outcome": outcome,
    }
    token = f"{OPERATION}:{ingestion_id}:{int(job['attempts'])}"
    for n, pause in enumerate(LEDGER_TRIES):
        await asyncio.sleep(pause)
        try:
            await write_worker_event(
                cost_usd=cost,
                model=model,
                org=str(job["org"]),
                namespace=str(job["namespace"]),
                operation=OPERATION,
                started=started,
                args=args,
                private=is_mirror_name(str(job["namespace"])),
                token=token,
            )
            return
        except STORE_ERRORS as e:
            if n == len(LEDGER_TRIES) - 1:
                raise BackendUnavailableError(LEDGER_UNWRITTEN, operation=OPERATION) from e
