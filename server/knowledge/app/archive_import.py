"""Archive imports of chat sources (docs/architecture/document-sources.md#archive-import):
the fleet gate every writer of an import job passes first, and
`knowledge.source.import_archive`, which records a dry run as a job or cancels one.

Every refusal comes before anything is written, in this order: the fleet gate, the mode,
the source's kind, the caller's upload parts (scope, uploader and expiry), the export's
size, then, under the org's claim and the namespace's sources lease, the source's one
open job and the org's job cap. No sync worker turn takes a job on yet, so a recorded job
stays previewing, or cancelling after a cancel, until it stalls.
"""

from __future__ import annotations

import heapq
import logging
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final, Literal, NoReturn
from uuid import UUID

from server.auth import machines
from server.core import ch, leases, pg
from server.core.datetimes import naive_utc_now, utc_now
from server.core.errors import (
    ImportInProgressError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    SourceReplacedError,
    ValidationError,
)
from server.knowledge.api.models_archive_import import (
    ArchiveChannelCountOut,
    ArchiveCountsOut,
    KnowledgeSourceArchiveImport,
    KnowledgeSourceImportArchiveInput,
    KnowledgeSourceImportArchiveOutput,
)
from server.knowledge.app import document_rules, sources
from server.knowledge.domain.archive_jobs import (
    ARCHIVE_IMPORT_MIGRATION,
    SOURCE_REMOVED,
    DecisionRow,
    JobRow,
    JobView,
    effective_state,
    is_active,
    is_open,
    new_job_id,
)
from server.knowledge.domain.slack_archive import (
    ARCHIVE_KINDS,
    BY_CHANNEL_MAX,
    MAX_ARCHIVE_PARTS,
    TOO_LARGE_REMEDY,
    ArchiveCounts,
    gib,
)
from server.knowledge.domain.source_controls import utc_instant
from server.knowledge.domain.sources import KnowledgeSource, shown
from server.knowledge.store import archive_imports, ingestions, pg_uploads
from server.memory.app.provenance import writer_actor
from server.memory.domain.trust import fold_principal
from server.observability import audit
from server.settings import settings

log = logging.getLogger(__name__)

# The modes this build serves, in the order a refusal names them.
SERVED_MODES: Final = ("dry_run", "cancel_job")
_MODE_TEXT = (
    "an archive import has no default mode: send dry_run with upload_ids to preview one, or "
    "cancel_job to stop one"
)
# The org's claim, which serializes the cap check and a new job's insert across the org's
# namespaces.
ORG_CLAIM_TTL_S: Final = 30.0  # not a setting: a bound on a few reads and three inserts
# not a setting: a dry run waits for the org's claim as long as for the sources lease
ORG_CLAIM_WAIT_S: Final = 5.0
BUSY_RETRY_S: Final = 60  # not a setting: a hint, and an import job runs for minutes to hours
# Jobs of a source read to find its open one: a source holds one open job at a time, and
# an older one is history.
JOBS_READ: Final = 20
# Jobs `knowledge.source.inspect` lists.
INSPECT_JOBS: Final = 5
# The states a cancel stops; any other is answered as it is.
STOPPABLE: Final = frozenset({"previewing", "previewed", "queued", "running"})


async def require_fleet() -> None:
    """503 `rollout_incomplete` until every live process runs the archive import table's
    migration (docs/architecture/rolling-upgrades.md): a build before it would sweep an
    open job's upload parts and retire an imported copy the chat API no longer returns. An
    unread fleet refuses too."""
    if not await machines.fleet_at(ch.get_client(), ARCHIVE_IMPORT_MIGRATION):
        raise OverloadedError(
            machines.ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete"
        )


async def handle_import_archive(
    input: KnowledgeSourceImportArchiveInput,
) -> KnowledgeSourceImportArchiveOutput:
    with ch.query_tag("knowledge.archive_import.op"):
        # The gate first: a client's empty probe learns a rollout before it uploads.
        await require_fleet()
        mode = mode_of(input)
        if mode == "probe":
            await _probe(input.org)
        src = await sources._source_or_404(input.org, input.namespace, input.name)
        sources._require_served(src)
        if src.kind not in ARCHIVE_KINDS:
            raise ValidationError(
                f"source {shown(src.name)} is a {src.kind} source; only a chat source imports "
                "its platform's workspace export",
                code="ARCHIVE_KIND_UNSUPPORTED",
            )
        return await (_dry_run if mode == "dry_run" else _cancel)(input, src)


def mode_of(input: KnowledgeSourceImportArchiveInput) -> Literal["dry_run", "cancel", "probe"]:
    """The one mode `input` asks for; `probe` for a dry run with no `upload_ids`, which a
    client sends to learn the limits before it uploads."""
    sent = [m for m, on in (("dry_run", input.dry_run), ("cancel_job", input.cancel_job)) if on]
    if len(sent) > 1:
        raise _conflict(f"send one mode per request: {' and '.join(sent)} were sent together")
    if input.cancel_job and (input.upload_ids or input.channels or input.since or input.until):
        raise _conflict("cancel_job is sent alone")
    if input.dry_run:
        return "dry_run" if input.upload_ids else "probe"
    if not sent:
        raise ValidationError(_MODE_TEXT, code="MODE_REQUIRED", modes=list(SERVED_MODES))
    return "cancel"


def _conflict(message: str) -> ValidationError:
    return ValidationError(message, code="MODES_CONFLICT", modes=list(SERVED_MODES))


async def _probe(org: str) -> NoReturn:
    """The empty dry run: 503 `busy` when the org is at its job cap, else 422
    MODE_REQUIRED with the limits, so a client learns both before it uploads anything. One
    read, no write; the dry run checks the cap again under the org's claim."""
    _refuse_cap(await archive_imports.active_in_org(org), utc_now())
    raise ValidationError(
        "a dry run needs upload_ids",
        code="MODE_REQUIRED",
        modes=list(SERVED_MODES),
        max_bytes=settings.knowledge_source_archive_max_bytes,
        max_parts=MAX_ARCHIVE_PARTS,
    )


async def _dry_run(
    input: KnowledgeSourceImportArchiveInput, src: KnowledgeSource
) -> KnowledgeSourceImportArchiveOutput:
    actor = writer_actor()
    parts = await _parts(src, input.upload_ids)
    total = sum(int(p["size"]) for p in parts)
    limit = settings.knowledge_source_archive_max_bytes
    if total > limit:
        raise ValidationError(
            f"the export's parts hold {gib(total)} GiB, over the {gib(limit)} GiB this server "
            f"takes; {TOO_LARGE_REMEDY}",
            code="ARCHIVE_TOO_LARGE",
            archive_bytes=total,
            max_bytes=limit,
        )
    # The org's claim before the sources lease, the order every writer of a job takes them.
    async with leases.holding(
        f"knowledge_archive_import:{src.org}",
        ttl_s=ORG_CLAIM_TTL_S,
        wait_s=ORG_CLAIM_WAIT_S,
        settle_writes=True,
    ) as mine:
        if not mine:
            raise _busy("another archive import of this org is being recorded")
        async with sources.sources_lease(src.org, src.namespace):
            fresh = await _fresh(src)
            now = utc_instant(utc_now())
            jobs = await _jobs_of(fresh)
            _refuse_open(fresh, jobs, now)
            _refuse_cap(await archive_imports.active_in_org(fresh.org), now)
            # A newer dry run replaces a preview nobody confirmed.
            superseded = [v.job for v in jobs if effective_state(v, now) == "previewed"]
            for old in superseded:
                await archive_imports.insert_decision(
                    _decision(old, "cancel", actor, now, reason="superseded")
                )
            job = _new_job(fresh, input, parts, total, now)
            preview = _decision(job, "preview", actor, now)
            await archive_imports.insert_job(job)
            await archive_imports.insert_decision(preview)
            starts_after = await sources.ask_turn(fresh)
    await audit.emit(
        "knowledge.source.archive_import.preview",
        org=fresh.org,
        namespace=fresh.namespace,
        actor=actor,
        subject={
            "source_name": fresh.name,
            "job_id": job.job_id,
            "parts": len(parts),
            "archive_bytes": total,
            "channels": len(input.channels),
            "superseded": [j.job_id for j in superseded],
        },
    )
    log.info("archive import %s/%s: job %s dry_run", fresh.namespace, fresh.name, job.job_id)
    return KnowledgeSourceImportArchiveOutput(
        name=fresh.name,
        job=view(JobView(job, {"preview": preview}), now),
        starts_after=starts_after,
    )


async def _cancel(
    input: KnowledgeSourceImportArchiveInput, src: KnowledgeSource
) -> KnowledgeSourceImportArchiveOutput:
    async with sources.sources_lease(src.org, src.namespace):
        fresh = await _fresh(src)
        found = await archive_imports.job(fresh.org, fresh.namespace, fresh.name, input.cancel_job)
        if found is None or found.job.source_id != fresh.source_id:
            raise no_job(input.cancel_job, fresh)
        now = utc_instant(utc_now())
        state = effective_state(found, now)
        if state not in STOPPABLE:  # ended, or already stopping: nothing to stop
            return KnowledgeSourceImportArchiveOutput(
                name=fresh.name, job=view(found, now), starts_after=""
            )
        actor = writer_actor()
        cancel = _decision(found.job, "cancel", actor, now, reason="cancelled")
        await archive_imports.insert_decision(cancel)
        # A previewed or queued job reads cancelled at once; a previewing or running job
        # stops at its next member, in the turn asked for here.
        starts_after = ""
        if state in ("previewing", "running"):
            starts_after = await sources.ask_turn(fresh)
    await audit.emit(
        "knowledge.source.archive_import.cancel",
        org=fresh.org,
        namespace=fresh.namespace,
        actor=actor,
        subject={"source_name": fresh.name, "job_id": found.job.job_id, "state": state},
    )
    log.info("archive import %s/%s: job %s cancel", fresh.namespace, fresh.name, input.cancel_job)
    cancelled = JobView(found.job, {**found.decisions, "cancel": cancel})
    return KnowledgeSourceImportArchiveOutput(
        name=fresh.name, job=view(cancelled, now), starts_after=starts_after
    )


async def _parts(src: KnowledgeSource, upload_ids: Sequence[UUID]) -> list[Mapping[str, Any]]:
    """The upload rows of `upload_ids`, in their order, read at once: each must be the
    caller's, in the source's namespace and unexpired, as an ingest checks its upload."""
    wanted = [str(u) for u in upload_ids]
    if pg.enabled():
        found = await pg_uploads.get_many(src.org, src.namespace, wanted)
    else:
        # The uploads' replica wrote the rows; this call may land on another one.
        with ch.own_write_reads():
            found = await ingestions.get_uploads(src.org, src.namespace, wanted)
    actor = document_rules.review_actor()
    now = naive_utc_now()  # both stores answer naive UTC
    parts: list[Mapping[str, Any]] = []
    for i, upload_id in enumerate(wanted):
        row = found.get(upload_id)
        # Another writer's upload, or one of another namespace, is not found either.
        if row is None or row["actor"] != actor:
            raise NotFoundError("no upload of this id in the namespace", index=i)
        if row["expires_at"] <= now:
            raise PreconditionFailedError("the upload expired; upload the file again", index=i)
        parts.append(row)
    return parts


async def _fresh(src: KnowledgeSource) -> KnowledgeSource:
    """The source read again under the sources lease: a call meant for the source it read
    must not act on another added under the name meanwhile."""
    with ch.sequential_reads():
        fresh = await sources._source_or_404(src.org, src.namespace, src.name)
    if fresh.source_id != src.source_id:
        raise SourceReplacedError(
            f"source {shown(src.name)} was removed and added again; send the call again for "
            "the current source"
        )
    return fresh


async def _jobs_of(src: KnowledgeSource, limit: int = JOBS_READ) -> list[JobView]:
    """The source's newest jobs, leaving out those of an earlier source of the name."""
    jobs = await archive_imports.jobs_of(src.org, src.namespace, src.name, limit=limit)
    return [v for v in jobs if v.job.source_id == src.source_id]


def _refuse_open(src: KnowledgeSource, jobs: Iterable[JobView], now: datetime) -> None:
    """409 IMPORT_IN_PROGRESS while the source holds an open job: one job at a time."""
    for found in jobs:
        state = effective_state(found, now)
        if is_open(state):
            # A cancel stops a previewing, queued or running job, and nothing else.
            step = "stop it with cancel_job, or wait for it to end"
            raise ImportInProgressError(
                f"source {shown(src.name)} has archive import job {found.job.job_id} {state}; "
                + (step if state in STOPPABLE else "wait for it to end"),
                job_id=found.job.job_id,
                state=state,
            )


def _refuse_cap(jobs: Iterable[JobView], now: datetime) -> None:
    """503 `busy` while the org runs its limit of jobs. A state this build does not know
    counts, so the cap fails closed while two builds serve."""
    limit = settings.knowledge_source_archive_jobs_max_per_org
    if sum(is_active(effective_state(v, now)) for v in jobs) >= limit:
        raise _busy(
            f"this org already runs {limit} archive import jobs, its limit "
            "(knowledge_source_archive_jobs_max_per_org)"
        )


def _busy(why: str) -> OverloadedError:
    return OverloadedError(
        f"{why}; try again once one ends", retry_after_s=BUSY_RETRY_S, reason="busy"
    )


def no_job(job_id: str, src: KnowledgeSource) -> NotFoundError:
    """The one answer for a job that is unknown, another source's, or out of the caller's
    scope: the same text and body for each."""
    return NotFoundError(f"no archive import job {job_id} on source {shown(src.name)}")


def _new_job(
    src: KnowledgeSource,
    input: KnowledgeSourceImportArchiveInput,
    parts: Sequence[Mapping[str, Any]],
    total: int,
    now: datetime,
) -> JobRow:
    """A previewing job. It has no expiry: its parts were checked unexpired just now, and
    from its insert on the job holds them; the preview's expiry is set when it ends."""
    return JobRow(
        org=src.org,
        namespace=src.namespace,
        source_name=src.name,
        source_id=src.source_id,
        job_id=new_job_id(),
        state="previewing",
        created_at=now,
        changed_at=now,
        upload_ids=tuple(str(p["upload_id"]) for p in parts),
        part_sha256=tuple(str(p["sha256"]) for p in parts),
        archive_bytes=total,
        channels=tuple(input.channels),
        since=utc_instant(input.since) if input.since else None,
        until=utc_instant(input.until) if input.until else None,
    )


def _decision(
    job: JobRow, kind: str, actor: str, now: datetime, *, reason: str = ""
) -> DecisionRow:
    # Folded as the store writes it, so an answer names the decider as inspect does.
    return DecisionRow(
        org=job.org,
        namespace=job.namespace,
        source_name=job.source_name,
        source_id=job.source_id,
        job_id=job.job_id,
        row_kind=kind,
        decided_by=fold_principal(actor),
        created_at=now,
        reason=reason,
    )


async def end_jobs(src: KnowledgeSource) -> None:
    """Write a `source_removed` cancel on every open or previewed job of a removed source.
    No turn of a removed source runs again, so the cancel ends a job in a state this build
    knows at once (`archive_jobs.live_state`): it leaves the caps and frees its parts. A
    job in a later build's state is ended by that build, or stalls. The caller holds the
    sources lease."""
    now = utc_instant(utc_now())
    actor = writer_actor()
    for found in await _jobs_of(src):
        state = effective_state(found, now)
        if state == "previewed" or is_open(state):
            await archive_imports.insert_decision(
                _decision(found.job, "cancel", actor, now, reason=SOURCE_REMOVED)
            )


async def jobs_for_inspect(src: KnowledgeSource) -> list[KnowledgeSourceArchiveImport]:
    """The source's newest jobs as inspect lists them, newest first."""
    now = utc_now()
    return [view(v, now) for v in await _jobs_of(src, INSPECT_JOBS)]


def view(found: JobView, now: datetime) -> KnowledgeSourceArchiveImport:
    """A job as the op and inspect answer it."""
    job, decisions = found.job, found.decisions
    counts = ArchiveCounts.from_json(job.counts)
    previewed = bool(job.preview_sha256)
    return KnowledgeSourceArchiveImport(
        job_id=job.job_id,
        state=effective_state(found, now),
        error=job.error,
        error_reason=str(counts.extra.get("error_reason") or ""),
        paused_reason=job.paused_reason,
        requested_by=_decided_by(decisions, "preview"),
        cancelled_by=_decided_by(decisions, "cancel"),
        created_at=sources._iso(job.created_at),
        started_at=sources._iso(job.started_at),
        ended_at=sources._iso(job.ended_at),
        preview=_counts_out(ArchiveCounts.from_json(job.preview)) if previewed else None,
        preview_sha256=job.preview_sha256,
        preview_expires_at=sources._iso(job.expires_at) if previewed else "",
        counts=_counts_out(counts),
    )


def _decided_by(decisions: Mapping[str, DecisionRow], kind: str) -> str:
    found = decisions.get(kind)
    return found.decided_by if found is not None else ""


def _counts_out(counts: ArchiveCounts) -> ArchiveCountsOut:
    """`counts` on the wire: the channels with the most messages, then the most day files
    never read, at most BY_CHANNEL_MAX of them."""
    shown_channels = heapq.nsmallest(
        BY_CHANNEL_MAX,
        counts.by_channel.items(),
        key=lambda kv: (-kv[1].messages, -kv[1].days, kv[0]),
    )
    return ArchiveCountsOut(
        channels_found=counts.channels_found,
        channels_importable=counts.channels_importable,
        messages=counts.messages,
        threads=counts.threads,
        documents=counts.documents,
        documents_held_live=counts.documents_held_live,
        days_total=counts.days_total,
        days_read=counts.days_read,
        skipped=dict(counts.skipped),
        not_read=dict(counts.not_read),
        by_channel=[
            ArchiveChannelCountOut(
                channel_id=channel_id,
                name=c.name,
                reason=c.reason,
                live_status=c.live_status,
                messages=c.messages,
                documents=c.documents,
                days=c.days,
            )
            for channel_id, c in shown_channels
        ],
        channels_omitted=len(counts.by_channel) - len(shown_channels),
        oldest_at=counts.oldest_at,
        newest_at=counts.newest_at,
    )
