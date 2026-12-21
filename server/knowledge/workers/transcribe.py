"""Runs the transcribe stage of audio and video jobs (`ingest_run._transcribe`), beside the
ingest queue: a call can take hours, and the ingest worker's one-job pass must not wait on
it.

A pass reads the transcribe lane's due jobs (`ingest_jobs.due`), takes a free slot of the
deployment's `knowledge_stt_jobs_in_flight` for each (`app_media.take_slots`) and runs them
at once, each under its own lease, filling a freed slot from the queue again. Nothing runs
until every live replica transcribes (`media.MEDIA_MIGRATION`), which each fill reads
first, so jobs wait rather than run once a replica that does not transcribe appears. A
deployment that routes no audio or video starts nothing: no such job is queued there.

At most once an AGE_EVERY_S, at its next turn, gated or unrouted too, a pass reads for
audio and video each the age of the lane's oldest open job of the format that a run could
take and whether a route declares the format, which the queue-age gauge reports
(`LoomTranscriberQueueOld` fires on an old job of a format no route declares): jobs queued
before their route was removed wait, and page. A job its namespace's quota or spend share
holds back, or of an org the passes refuse, waits whatever the route, and is left out.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from server.auth import machines
from server.core import leases, org_registry
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.core.document_formats import MEDIA_FORMATS
from server.knowledge.app import extractors, ingest_jobs, ingest_run
from server.knowledge.app import media as app_media
from server.knowledge.domain import media
from server.knowledge.store.ingestions import Lane
from server.observability import metrics_gauges
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

# Due jobs one fill reads.
_CANDIDATES = 8  # not a setting: only jobs another process holds are passed over
AGE_EVERY_S = 60.0  # not a setting: the cadence of the queue-age reading
# How long the gauge reports a reading: two of the longest gaps between two readings (the
# pass's longest wait past AGE_EVERY_S), so it stays up between them and the alert's `for`
# completes, and ten minutes at least.
_AGE_FRESH_MIN_S = 600.0  # not a setting: ten readings at the default intervals
# When this process last read the queue's age (monotonic): fills and passes come more often
# than AGE_EVERY_S.
_aged_at: float | None = None


@dataclass(frozen=True)
class TranscribeResult:
    started: int  # the jobs the pass took
    ended: int  # the runs that ended (a job back to wait counts too)
    gated: bool  # a replica that does not transcribe was live: nothing was read


def _longest() -> float:
    """The longest one call may take under the live settings, with a lease's TTL for the
    work around it."""
    return (
        media.call_deadline_s(
            settings.knowledge_stt_max_media_seconds, settings.knowledge_stt_timeout_factor
        )
        + ingest_run.JOB_LEASE_S
    )


def max_pass_seconds() -> float:
    """The pass deadline, read at each pass's admission: two of the longest calls under the
    live settings (about 8.2 hours with the defaults). A pass starts calls only during its
    first longest-call span, and never once less than one longest call is left (`_may_fill`,
    which reads the settings again), so a cut never lands on a running call and a live
    pass ends within two spans; one past it is wedged, and the supervisor cuts it."""
    return 2 * _longest()


def _may_fill(running: int, began: float) -> bool:
    """Whether the pass may start another call: not stopped, a slot of this pass free, and
    within its first longest-call span with at least one longest call left before its
    deadline, so the pass ends when the calls it started end."""
    longest = _longest()
    return (
        not pass_context.stop_requested()
        and running < settings.knowledge_stt_jobs_in_flight
        and time.monotonic() - began < longest
        and pass_context.time_left() > longest
    )


async def _read_queue_age() -> None:
    """The queue-age gauge's reading, at most once an AGE_EVERY_S: for audio and video each,
    the age of the lane's oldest open job of the format that a run could take
    (`ingest_jobs.oldest_open`: mirrors, quota and spend waits in force and the jobs of the
    orgs the passes refuse left out), and whether a service the format can go to declares
    it (`extractors.available_formats`: its own route, else each media type's that names
    it, each read within CAPABILITIES_READ_S; one not read is down). A reading that fails,
    or finds the orgs a pass refuses unknown, sets nothing: the gauge goes stale rather
    than wrong."""
    global _aged_at
    now = time.monotonic()
    if _aged_at is not None and now - _aged_at < AGE_EVERY_S:
        return
    _aged_at = now
    try:
        refused = await org_registry.work_refused()
        if refused is None:
            return
        oldest = await ingest_jobs.oldest_open(Lane.TRANSCRIBE, refused=refused)
        declared = await extractors.available_formats(MEDIA_FORMATS)
    except Exception as e:  # noqa: BLE001 — the queue-age gauge must not cut running calls
        pass_context.note_failure(e, "transcribe.queue_age")
        return
    at = naive_utc_now()
    longest_wait = max(
        settings.knowledge_transcribe_interval_seconds,
        settings.knowledge_transcribe_idle_interval_seconds,
    )
    fresh_s = max(_AGE_FRESH_MIN_S, 2 * (AGE_EVERY_S + longest_wait))
    for fmt in MEDIA_FORMATS:
        age = max(0.0, (at - oldest[fmt]).total_seconds()) if fmt in oldest else 0.0
        metrics_gauges.set_stt_queue_age(fmt, age, route_up=fmt in declared, fresh_s=fresh_s)


async def _run_one(slot: leases.Lease, job: dict[str, Any]) -> str | None:
    async with slot.renewed():
        return await ingest_run.take_and_run(job, lane=Lane.TRANSCRIBE)


async def _fill(running: dict[asyncio.Task[str | None], str]) -> int | None:
    """Start a run for each due job of the lane a free slot takes; how many started, None
    while a replica that does not transcribe is live (nothing is read past the gate). The
    gate is read first, then the queue, then a slot for at most each job found: an idle
    deployment takes no slot lease. A store that cannot answer starts nothing: the calls
    running go on, and the next fill asks again."""
    if not await machines.fleet_at(get_client(), media.MEDIA_MIGRATION):
        return None
    refused = await org_registry.work_refused()
    if refused is None:
        return 0
    free = settings.knowledge_stt_jobs_in_flight - len(running)
    taken = set(running.values())
    try:
        due = await ingest_jobs.due(
            _CANDIDATES,
            stale_after_s=ingest_run.JOB_LEASE_S,
            refused=refused,
            lane=Lane.TRANSCRIBE,
        )
        jobs = [
            j
            for j in due
            if j["ingestion_id"] not in taken and org_registry.takes_work(j["org"], refused)
        ][:free]
        if not jobs:
            return 0
        slots = await app_media.take_slots(len(jobs), ttl_s=ingest_run.JOB_LEASE_S)
    except app_media.STORE_ERRORS as e:
        pass_context.note_failure(e, "transcribe.fill")
        return 0
    for slot, job in zip(slots, jobs, strict=False):
        running[asyncio.create_task(_run_one(slot, job))] = job["ingestion_id"]
    return len(slots)


async def run_pass() -> TranscribeResult:
    with record_pass("knowledge_transcribe") as rec:
        if not extractors.transcribes():
            await _read_queue_age()  # jobs queued before the routes were removed wait
            rec.outcome = {"unrouted": 1}
            pass_context.mark_idle()
            return TranscribeResult(started=0, ended=0, gated=False)
        running: dict[asyncio.Task[str | None], str] = {}
        started = ended = 0
        began = time.monotonic()
        filled: int | None = 0  # what the last fill started; None behind the gate
        try:
            while True:
                await _read_queue_age()  # behind the gate too: the alert reads it then
                if _may_fill(len(running), began):
                    filled = await _fill(running)
                    started += filled or 0
                if not running:
                    break
                # A fill that found nothing to start is read again after the idle interval,
                # as an idle pass is followed: the queue read scans every open job under
                # ClickHouse. A run that ends wakes the pass at once, so its slot is filled.
                done, _ = await asyncio.wait(
                    running,
                    timeout=(
                        settings.knowledge_transcribe_interval_seconds
                        if filled
                        else settings.knowledge_transcribe_idle_interval_seconds
                    ),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in done:
                    running.pop(task)
                    ended += 1
                    if not task.cancelled() and (e := task.exception()) is not None:
                        pass_context.note_failure(e, "transcribe")
        finally:
            for task in running:
                task.cancel()  # the job stays processing: due offers it after JOB_LEASE_S
            await asyncio.gather(*running, return_exceptions=True)
        gated = filled is None and started == 0
        rec.outcome = {"gated": 1} if gated else {"started": started, "ended": ended}
    if started == 0:
        pass_context.mark_idle()
    return TranscribeResult(started=started, ended=ended, gated=gated)
