"""knowledge.source.import_archive against in-memory stores: a dry run records a previewing
job, its preview decision and a sync turn under the org's claim and the sources lease; a
cancel stops a job the worker has not finished; and every refusal comes before anything is
written, in the order the fleet gate, the mode, the source's kind, the upload parts, the
export's size, the source's open job and the org's job cap. A source's removal ends its
open jobs, and inspect lists the newest jobs to the namespace's admins alone."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pydantic
import pytest

from server.auth import authz, machines
from server.core import ch, leases, pg
from server.core.errors import (
    ImportInProgressError,
    LoomServerError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    SourceReplacedError,
    ValidationError,
)
from server.knowledge.api.models_archive_import import (
    KnowledgeSourceImportArchiveInput,
    KnowledgeSourceImportArchiveOutput,
)
from server.knowledge.api.models_sources import KnowledgeSourceRemoveInput
from server.knowledge.api.ops_archive_import import OPERATIONS
from server.knowledge.app import archive_import, document_rules, source_push, sources
from server.knowledge.domain.archive_jobs import (
    SOURCE_REMOVED,
    DecisionRow,
    JobRow,
    JobView,
    effective_state,
    holds_parts,
    new_job_id,
)
from server.knowledge.domain.slack_archive import (
    BY_CHANNEL_MAX,
    MAX_ARCHIVE_PARTS,
    TOO_LARGE_REMEDY,
    ArchiveCounts,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.observability import audit
from server.operations.base import Role
from server.settings import settings
from tests.unit.archive_jobs_fake import FakeJobs
from tests.unit.slack_archive_fake import FakeUploads

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
SID = "11111111-2222-4333-8444-555555555555"
ORG, NS, NAME = "acme", "eng", "eng-chat"
ADMIN = "human:Ana@Acme.example.com"
FOLDED = "human:ana@acme.example.com"
OTHER = "human:ben@acme.example.com"
STARTS = "2026-12-13T12:01:00+00:00"
STOP = "stop it with cancel_job, or wait for it to end"


@dataclass
class World:
    src: KnowledgeSource
    jobs: FakeJobs
    uploads: FakeUploads
    fleet: bool = True
    claim_free: bool = True
    replaced: bool = False  # the source is added again between the two reads
    order: list[str] = field(default_factory=list)  # each read, claim, lease and turn
    audits: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def put(self, size: int = 100, **kw: Any) -> str:
        """One upload part of the caller's in the source's namespace; its id."""
        upload_id, _ = self.uploads.put(ORG, NS, b"x" * size, actor=ADMIN, **kw)
        return upload_id

    def turns(self) -> int:
        return self.order.count("turn")


@pytest.fixture
def w(monkeypatch: pytest.MonkeyPatch) -> World:
    src = KnowledgeSource(org=ORG, namespace=NS, name=NAME, kind="slack", source_id=SID)
    world = World(src, FakeJobs(now=NOW).install(monkeypatch), FakeUploads().install(monkeypatch))

    async def fleet_at(client: Any, migration: int) -> bool:
        world.order.append("fleet")
        return world.fleet

    async def source_or_404(org: str, namespace: str, name: str) -> KnowledgeSource:
        world.order.append("source")
        if (org, namespace, name) != (ORG, NS, world.src.name):
            raise NotFoundError("no source", code="SOURCE_NOT_FOUND")
        reads = world.order.count("source")
        if world.replaced and reads > 1:
            return replace(world.src, source_id=str(uuid.uuid4()))
        return world.src

    @asynccontextmanager
    async def holding(name: str, **_: Any) -> AsyncIterator[bool]:
        world.order.append(f"claim {name}")
        yield world.claim_free

    @asynccontextmanager
    async def sources_lease(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        world.order.append(f"lease {org}/{namespace}")
        yield

    async def ask_turn(src: KnowledgeSource, **_: Any) -> str:
        world.order.append("turn")
        return STARTS

    async def emit(event: str, **kw: Any) -> None:
        world.audits.append((event, kw))

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(ch, "get_client", lambda: object())
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(leases, "holding", holding)
    monkeypatch.setattr(sources, "_source_or_404", source_or_404)
    monkeypatch.setattr(sources, "sources_lease", sources_lease)
    monkeypatch.setattr(sources, "ask_turn", ask_turn)
    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(archive_import, "writer_actor", lambda: ADMIN)
    monkeypatch.setattr(archive_import, "utc_now", lambda: NOW)
    monkeypatch.setattr(document_rules, "review_actor", lambda: ADMIN)
    return world


def _input(**over: Any) -> KnowledgeSourceImportArchiveInput:
    return KnowledgeSourceImportArchiveInput(**{"org": ORG, "namespace": NS, "name": NAME, **over})


def _code(e: LoomServerError) -> str:
    return str(e.to_detail()["code"])


async def _call(**over: Any) -> KnowledgeSourceImportArchiveOutput:
    return await archive_import.handle_import_archive(_input(**over))


async def _refused(**over: Any) -> LoomServerError:
    with pytest.raises(LoomServerError) as caught:
        await _call(**over)
    return caught.value


def _job(
    state: str,
    *,
    ns: str = NS,
    name: str = NAME,
    source_id: str = SID,
    moved: timedelta = timedelta(hours=1),
    **over: Any,
) -> JobRow:
    at = NOW - moved
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": ns,
        "source_name": name,
        "source_id": source_id,
        "job_id": new_job_id(),
        "state": state,
        "created_at": at,
        "changed_at": at,
    }
    return JobRow(**{**fields, **over})


def _decision(job: JobRow, kind: str, *, reason: str = "") -> DecisionRow:
    return DecisionRow(
        org=job.org,
        namespace=job.namespace,
        source_name=job.source_name,
        source_id=job.source_id,
        job_id=job.job_id,
        row_kind=kind,
        decided_by=OTHER,
        created_at=job.changed_at + timedelta(minutes=1),
        reason=reason,
    )


def _previewed(**over: Any) -> JobRow:
    return _job("previewed", expires_at=NOW + timedelta(hours=2), preview_sha256="ab" * 32, **over)


# Each open state a source's job can read, as its rows hold it.
OPEN_JOBS: dict[str, Any] = {
    "previewing": lambda: (_job("previewing"),),
    "running": lambda: (_job("running"),),
    "queued": lambda: (job := _previewed(), _decision(job, "confirm")),
    "cancelling": lambda: (job := _job("running"), _decision(job, "cancel", reason="cancelled")),
    "undo_queued": lambda: (job := _job("done"), _decision(job, "undo")),
    "undoing": lambda: (_job("undoing"),),
    "verifying": lambda: (_job("verifying"),),  # a state a later build writes
}


def _seed(w: World, state: str) -> JobRow:
    job, *decisions = OPEN_JOBS[state]()
    return w.jobs.seed(job, *decisions)


def test_only_a_namespace_admin_imports_an_archive() -> None:
    (op,) = OPERATIONS
    assert op.name == "knowledge.source.import_archive"
    assert op.required_role == Role.ADMIN
    assert not op.idempotent


async def test_a_dry_run_records_a_previewing_job_its_preview_and_a_turn(w: World) -> None:
    parts = [w.put(100), w.put(50)]
    since, until = NOW - timedelta(days=30), NOW - timedelta(days=1)

    out = await _call(
        dry_run=True, upload_ids=parts, channels=["C0000001"], since=since, until=until
    )

    job = w.jobs.of(out.job.job_id)
    assert w.jobs.inserts == [("job", job.job.job_id), ("preview", job.job.job_id)]
    assert job.job.state == "previewing" and job.job.expires_at is None
    assert job.job.upload_ids == tuple(parts)
    assert job.job.archive_bytes == 150
    assert job.job.channels == ("C0000001",)
    assert (job.job.since, job.job.until) == (since, until)
    assert job.decisions["preview"].decided_by == FOLDED
    assert out.job.state == "previewing" and out.job.requested_by == FOLDED
    assert out.starts_after == STARTS and out.name == NAME
    # The org's claim, then the sources lease, then the turn; the uploads read once.
    assert [s for s in w.order if s.startswith(("claim", "lease", "turn"))] == [
        f"claim knowledge_archive_import:{ORG}",
        f"lease {ORG}/{NS}",
        "turn",
    ]
    assert w.uploads.batches == [parts]
    ((event, kw),) = w.audits
    assert event == "knowledge.source.archive_import.preview" and kw["actor"] == ADMIN
    assert kw["subject"] == {
        "source_name": NAME,
        "job_id": job.job.job_id,
        "parts": 2,
        "archive_bytes": 150,
        "channels": 1,
        "superseded": [],
    }


async def test_an_export_over_the_limit_is_refused_in_gib_before_any_claim(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_archive_max_bytes", 2**30)
    part = w.put(10)
    w.uploads.uploads[(ORG, NS, part)]["size"] = 2**30 + 2**29
    _seed(w, "running")  # the size comes before the open job

    e = await _refused(dry_run=True, upload_ids=[part])

    assert isinstance(e, ValidationError) and _code(e) == "ARCHIVE_TOO_LARGE"
    assert e.message.startswith("the export's parts hold 1.5 GiB, over the 1.0 GiB")
    assert e.message.endswith(TOO_LARGE_REMEDY)
    assert e.extra["archive_bytes"] == 2**30 + 2**29 and e.extra["max_bytes"] == 2**30
    assert not w.jobs.inserts and not w.audits
    assert not any(s.startswith(("claim", "lease")) for s in w.order)


@pytest.mark.parametrize("whose", ["another namespace", "another uploader", "nobody"])
async def test_an_upload_the_caller_cannot_use_is_not_found_and_nothing_is_written(
    w: World, whose: str
) -> None:
    ids = [w.put() for _ in range(3)]
    if whose == "another namespace":
        ids[1], _ = w.uploads.put(ORG, "ops", b"x" * 100, actor=ADMIN)
    elif whose == "another uploader":
        ids[1], _ = w.uploads.put(ORG, NS, b"x" * 100, actor=OTHER)
    else:
        ids[1] = str(uuid.uuid4())

    e = await _refused(dry_run=True, upload_ids=ids)

    # One answer for each, which says nothing of the upload it did not find.
    assert isinstance(e, NotFoundError)
    assert e.to_detail() == {
        "code": "RESOURCE_NOT_FOUND",
        "message": "no upload of this id in the namespace",
        "index": 1,
    }
    assert w.uploads.batches == [ids] and not w.jobs.inserts and not w.audits


async def test_the_parts_of_a_full_export_are_read_in_one_batch(w: World) -> None:
    ids = [w.put(1) for _ in range(MAX_ARCHIVE_PARTS - 1)] + [str(uuid.uuid4())]

    e = await _refused(dry_run=True, upload_ids=ids)

    assert isinstance(e, NotFoundError) and e.extra == {"index": MAX_ARCHIVE_PARTS - 1}
    assert len(w.uploads.batches) == 1


async def test_an_expired_upload_is_refused_with_its_index(w: World) -> None:
    ids = [w.put(), w.put(expires_in=timedelta(seconds=-1))]

    e = await _refused(dry_run=True, upload_ids=ids)

    assert isinstance(e, PreconditionFailedError) and e.extra["index"] == 1
    assert e.message == "the upload expired; upload the file again"
    assert not w.jobs.inserts


@pytest.mark.parametrize(
    "mode",
    [
        {"dry_run": True},
        {"dry_run": True, "upload_ids": [uuid.uuid4()]},
        {"cancel_job": "ai_" + "0" * 24},
        {},
    ],
    ids=["probe", "dry run", "cancel", "no mode"],
)
async def test_an_older_fleet_refuses_every_call_before_any_read(
    w: World, mode: dict[str, Any]
) -> None:
    w.fleet = False

    e = await _refused(**mode)

    assert isinstance(e, OverloadedError) and e.status_code == 503
    assert e.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert w.order == ["fleet"] and not w.uploads.batches and not w.jobs.inserts


async def test_an_empty_dry_run_answers_the_limits_and_writes_nothing(w: World) -> None:
    e = await _refused(dry_run=True)

    assert isinstance(e, ValidationError)
    assert e.to_detail() == {
        "code": "MODE_REQUIRED",
        "message": "a dry run needs upload_ids",
        "modes": ["dry_run", "cancel_job"],
        "max_bytes": settings.knowledge_source_archive_max_bytes,
        "max_parts": MAX_ARCHIVE_PARTS,
    }
    assert w.order == ["fleet"] and not w.jobs.inserts


async def test_an_empty_dry_run_at_the_org_s_cap_answers_busy(w: World) -> None:
    w.jobs.seed(_job("running", ns="ops", name="ops-chat"))
    w.jobs.seed(_job("previewing", ns="sales", name="sales-chat"))

    e = await _refused(dry_run=True)

    assert isinstance(e, OverloadedError) and e.extra == {"retry_after_s": 60, "reason": "busy"}
    assert "(knowledge_source_archive_jobs_max_per_org)" in e.message


async def test_a_call_names_one_mode() -> None:
    with pytest.raises(ValidationError) as none:
        archive_import.mode_of(_input())
    assert _code(none.value) == "MODE_REQUIRED"
    assert none.value.extra["modes"] == ["dry_run", "cancel_job"]
    assert "no default mode" in none.value.message

    for over in (
        {"dry_run": True, "cancel_job": "ai_" + "0" * 24},
        {"cancel_job": "ai_" + "0" * 24, "upload_ids": [uuid.uuid4()]},
        {"cancel_job": "ai_" + "0" * 24, "channels": ["C0000001"]},
    ):
        with pytest.raises(ValidationError) as both:
            archive_import.mode_of(_input(**over))
        assert _code(both.value) == "MODES_CONFLICT", over


@pytest.mark.parametrize(
    "over",
    [
        {"upload_ids": [uuid.UUID(int=1), uuid.UUID(int=1)]},
        {"channels": ["C0000001", "C0000001"]},
        {"since": NOW, "until": NOW},
        {"since": datetime(2026, 1, 1)},  # a naive time
        {"channels": ["not a channel"]},
        {"cancel_job": "job-1"},
        {"upload_ids": [uuid.uuid4() for _ in range(MAX_ARCHIVE_PARTS + 1)]},
    ],
)
def test_a_malformed_input_is_refused_by_its_model(over: dict[str, Any]) -> None:
    with pytest.raises(pydantic.ValidationError):
        _input(dry_run=True, **over)


async def test_a_source_of_another_kind_is_refused_before_its_uploads_are_read(
    w: World,
) -> None:
    w.src = replace(w.src, kind="gdrive")

    e = await _refused(dry_run=True, upload_ids=[uuid.uuid4()])

    assert isinstance(e, ValidationError) and _code(e) == "ARCHIVE_KIND_UNSUPPORTED"
    assert not w.uploads.batches


async def test_an_unknown_source_is_not_found(w: World) -> None:
    e = await _refused(name="nope", dry_run=True, upload_ids=[uuid.uuid4()])

    assert isinstance(e, NotFoundError) and _code(e) == "SOURCE_NOT_FOUND"


@pytest.mark.parametrize("state", list(OPEN_JOBS))
async def test_a_source_holds_one_open_job(w: World, state: str) -> None:
    held = _seed(w, state)

    e = await _refused(dry_run=True, upload_ids=[w.put()])

    assert isinstance(e, ImportInProgressError) and e.status_code == 409
    assert e.extra == {"job_id": held.job_id, "state": state}
    assert f"has archive import job {held.job_id} {state}; " in e.message
    stoppable = state in ("previewing", "running", "queued")
    assert e.message.endswith(STOP if stoppable else "wait for it to end")
    assert not w.jobs.inserts and not w.audits


@pytest.mark.parametrize(
    "seeded",
    [
        lambda: (_job("done"),),
        lambda: (_job("cancelled"),),
        lambda: (_job("failed"),),
        lambda: (_job("refused"),),
        lambda: (_job("previewed", expires_at=NOW - timedelta(minutes=1)),),
        lambda: (_job("running", moved=timedelta(days=8)),),  # stalled
        lambda: (_job("running", source_id=str(uuid.uuid4())),),  # an earlier source's
    ],
    ids=["done", "cancelled", "failed", "refused", "expired", "stalled", "earlier source"],
)
async def test_an_ended_job_leaves_room_for_another(w: World, seeded: Any) -> None:
    w.jobs.seed(*seeded())

    out = await _call(dry_run=True, upload_ids=[w.put()])

    assert out.job.state == "previewing"
    assert w.jobs.inserts == [("job", out.job.job_id), ("preview", out.job.job_id)]


async def test_a_new_dry_run_supersedes_a_preview_nobody_confirmed(w: World) -> None:
    old = w.jobs.seed(_previewed())

    out = await _call(dry_run=True, upload_ids=[w.put()])

    assert w.jobs.inserts[0] == ("cancel", old.job_id)
    cancel = w.jobs.of(old.job_id).decisions["cancel"]
    assert (cancel.reason, cancel.decided_by) == ("superseded", FOLDED)
    assert effective_state(w.jobs.of(old.job_id), NOW) == "superseded"
    assert w.audits[0][1]["subject"]["superseded"] == [old.job_id]
    assert out.job.state == "previewing"


async def test_the_org_s_cap_counts_its_active_jobs_in_every_namespace(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w.jobs.seed(_job("running", ns="ops", name="ops-chat"))
    w.jobs.seed(_job("verifying", ns="sales", name="sales-chat"))  # a later build's state

    e = await _refused(dry_run=True, upload_ids=[w.put()])

    assert isinstance(e, OverloadedError) and e.extra == {"retry_after_s": 60, "reason": "busy"}
    assert e.message == (
        "this org already runs 2 archive import jobs, its limit "
        "(knowledge_source_archive_jobs_max_per_org); try again once one ends"
    )
    assert not w.jobs.inserts

    monkeypatch.setattr(settings, "knowledge_source_archive_jobs_max_per_org", 3)
    out = await _call(dry_run=True, upload_ids=[w.put()])
    assert out.job.state == "previewing"


async def test_a_cancelling_or_stalled_job_elsewhere_leaves_the_cap_free(w: World) -> None:
    job = _job("running", ns="ops", name="ops-chat")
    w.jobs.seed(job, _decision(job, "cancel", reason="cancelled"))
    w.jobs.seed(_job("running", ns="sales", name="sales-chat", moved=timedelta(days=8)))
    w.jobs.seed(_job("previewing", ns="docs", name="docs-chat"))

    out = await _call(dry_run=True, upload_ids=[w.put()])

    assert out.job.state == "previewing"


async def test_a_claim_held_elsewhere_answers_busy_before_the_lease(w: World) -> None:
    w.claim_free = False

    e = await _refused(dry_run=True, upload_ids=[w.put()])

    assert isinstance(e, OverloadedError) and e.extra["reason"] == "busy"
    assert e.message.startswith("another archive import of this org is being recorded")
    assert not any(s.startswith("lease") for s in w.order) and not w.jobs.inserts


async def test_a_source_added_again_meanwhile_is_refused(w: World) -> None:
    w.replaced = True

    e = await _refused(dry_run=True, upload_ids=[w.put()])

    assert isinstance(e, SourceReplacedError) and not w.jobs.inserts


async def test_an_unreadable_job_table_refuses_and_writes_nothing(w: World) -> None:
    w.jobs.unreadable = True

    with pytest.raises(ConnectionError):
        await _call(dry_run=True, upload_ids=[w.put()])

    assert not w.jobs.inserts and not w.audits and not w.turns()


@pytest.mark.parametrize("state", ["previewed", "queued"])
async def test_a_cancel_of_a_job_no_worker_runs_ends_it_without_a_turn(
    w: World, state: str
) -> None:
    job = w.jobs.seed(_previewed()) if state == "previewed" else _seed(w, state)

    out = await _call(cancel_job=job.job_id)

    assert w.jobs.inserts == [("cancel", job.job_id)]
    cancel = w.jobs.of(job.job_id).decisions["cancel"]
    assert (cancel.reason, cancel.decided_by) == ("cancelled", FOLDED)
    assert out.job.state == "cancelled" and out.job.cancelled_by == FOLDED
    assert out.starts_after == "" and not w.turns()
    ((event, kw),) = w.audits
    assert event == "knowledge.source.archive_import.cancel"
    assert kw["subject"] == {"source_name": NAME, "job_id": job.job_id, "state": state}
    assert "claim" not in " ".join(w.order)  # a cancel takes the sources lease alone


@pytest.mark.parametrize("state", ["previewing", "running"])
async def test_a_cancel_of_a_job_the_worker_runs_asks_for_the_turn_that_stops_it(
    w: World, state: str
) -> None:
    job = _seed(w, state)

    out = await _call(cancel_job=job.job_id)

    assert out.job.state == "cancelling" and out.starts_after == STARTS
    assert w.turns() == 1


@pytest.mark.parametrize("state", ["done", "cancelling", "undoing"])
async def test_a_cancel_of_a_job_that_cannot_stop_answers_it_unchanged(
    w: World, state: str
) -> None:
    job = _seed(w, state) if state in OPEN_JOBS else w.jobs.seed(_job(state))

    out = await _call(cancel_job=job.job_id)

    assert out.job.state == state
    assert not w.jobs.inserts and not w.audits and not w.turns()


async def test_a_job_out_of_the_source_reads_as_an_unknown_one(w: World) -> None:
    other_source = w.jobs.seed(_job("running", name="ops-chat"))
    other_namespace = w.jobs.seed(_job("running", ns="ops"))
    earlier = w.jobs.seed(_job("running", source_id=str(uuid.uuid4())))
    unknown = "ai_" + "0" * 24

    bodies = []
    for job_id in (other_source.job_id, other_namespace.job_id, earlier.job_id, unknown):
        e = await _refused(cancel_job=job_id)
        assert isinstance(e, NotFoundError)
        bodies.append(e.to_detail() | {"message": e.message.replace(job_id, "<id>")})

    assert bodies == [bodies[-1]] * 4
    assert bodies[-1]["message"] == f"no archive import job <id> on source {NAME!r}"
    assert not w.jobs.inserts


async def test_a_source_s_removal_ends_its_open_and_previewed_jobs(w: World) -> None:
    ending = [
        _seed(w, s) for s in ("previewing", "running", "cancelling", "undo_queued", "verifying")
    ]
    ending.append(w.jobs.seed(_previewed()))
    done = w.jobs.seed(_job("done"))
    other = w.jobs.seed(_job("running", name="ops-chat"))

    await archive_import.end_jobs(w.src)

    assert sorted(j for _, j in w.jobs.inserts) == sorted(j.job_id for j in ending)
    states = {}
    for job in ending:
        ended = w.jobs.of(job.job_id)
        assert ended.decisions["cancel"].reason == SOURCE_REMOVED
        states[job.job_id] = state = effective_state(ended, NOW)
        # A state a later build writes keeps its parts until that build ends the job.
        assert holds_parts(state) is (job.state == "verifying")
    # Each reads cancelled at once, a pending undo the ended state under it.
    assert [states[j.job_id] for j in ending] == [
        "cancelled",
        "cancelled",
        "cancelled",
        "done",
        "verifying",
        "cancelled",
    ]
    assert "cancel" not in w.jobs.of(done.job_id).decisions
    assert "cancel" not in w.jobs.of(other.job_id).decisions


async def test_a_removed_source_s_pending_undo_leaves_the_org_s_cap(w: World) -> None:
    _seed(w, "undo_queued")
    w.jobs.seed(_job("running", ns="ops", name="ops-chat"))
    removed, w.src = w.src, replace(w.src, name="eng-announce", source_id=str(uuid.uuid4()))
    e = await _refused(name="eng-announce", dry_run=True, upload_ids=[w.put()])
    assert isinstance(e, OverloadedError) and e.extra["reason"] == "busy"

    await archive_import.end_jobs(removed)

    out = await _call(name="eng-announce", dry_run=True, upload_ids=[w.put()])
    assert out.job.state == "previewing"


async def _remove(w: World, monkeypatch: pytest.MonkeyPatch) -> list[KnowledgeSource]:
    """`knowledge.source.remove` of `w.src` over stubbed stores; the inactive rows it
    wrote."""
    written: list[KnowledgeSource] = []

    async def get_source(org: str, namespace: str, name: str) -> KnowledgeSource | None:
        return w.src if (org, namespace, name) == (ORG, NS, w.src.name) else None

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def write_removed(row: KnowledgeSource, queued: Any) -> None:
        written.append(row)

    async def drop_governance(*_: Any) -> dict[str, list[str]]:
        return {}

    @asynccontextmanager
    async def removal(*_: Any, **__: Any) -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(sources.store, "get_source", get_source)
    monkeypatch.setattr(sources, "require_manager", nothing)
    monkeypatch.setattr(sources.governance_journal, "removal", removal)
    monkeypatch.setattr(source_push, "retire", nothing)
    monkeypatch.setattr(sources, "_write_removed", write_removed)
    monkeypatch.setattr(sources, "_drop_exclusions", nothing)
    monkeypatch.setattr(sources, "_drop_governance", drop_governance)
    body = KnowledgeSourceRemoveInput(org=ORG, namespace=NS, name=w.src.name, confirm=w.src.name)
    await sources.handle_knowledge_source_remove(body)
    return written


async def test_removing_a_chat_source_ends_its_running_job(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _seed(w, "running")

    (row,) = await _remove(w, monkeypatch)

    assert not row.active and row.source_id == SID
    assert w.jobs.inserts == [("cancel", job.job_id)]
    ended = w.jobs.of(job.job_id)
    assert ended.decisions["cancel"].reason == SOURCE_REMOVED
    assert effective_state(ended, NOW) == "cancelled"


async def test_a_removal_goes_on_when_its_jobs_cannot_be_ended(
    w: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _seed(w, "running")
    w.jobs.unreadable = True

    with caplog.at_level(logging.WARNING):
        (row,) = await _remove(w, monkeypatch)

    assert not row.active and not w.jobs.inserts
    assert "archive import jobs not ended: ConnectionError" in caplog.text


async def test_removing_a_source_of_another_kind_reads_no_job(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w.src = replace(w.src, kind="gdrive")
    _seed(w, "running")
    w.jobs.unreadable = True  # a read would raise and log

    (row,) = await _remove(w, monkeypatch)

    assert not row.active and not w.jobs.inserts


async def test_inspect_lists_the_newest_jobs_to_the_namespace_s_admins_alone(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(7):
        w.jobs.seed(_job("done", moved=timedelta(days=i + 1)))
    admins = {(ORG, NS)}

    async def row_in_scope(org: str, namespace: str, role: Role, **_: Any) -> bool:
        return role == Role.ADMIN and (org, namespace) in admins

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    viewer = sources._WorkerViewer(sources._Caller())

    listed = await sources._archive_imports(w.src, viewer)

    newest = sorted(w.jobs.jobs.values(), key=lambda j: j.created_at, reverse=True)
    assert [j.job_id for j in listed] == [j.job_id for j in newest[:5]]

    admins.clear()
    assert await sources._archive_imports(w.src, sources._WorkerViewer(sources._Caller())) == []
    w.jobs.unreadable = True  # neither reads the jobs
    assert await sources._archive_imports(w.src, sources._WorkerViewer(sources._Caller())) == []
    gdrive = replace(w.src, kind="gdrive")
    admins.add((ORG, NS))
    assert await sources._archive_imports(gdrive, sources._WorkerViewer(sources._Caller())) == []


def test_a_job_s_counts_list_the_busiest_channels_first() -> None:
    counts = ArchiveCounts()
    for i in range(BY_CHANNEL_MAX + 3):
        counts.channel(f"C{i:07d}", f"room-{i}")
        counts.add(f"C{i:07d}", None, i % 7, documents=1)
    job = _job("done", counts=counts.to_json(), preview_sha256="ab" * 32)

    out = archive_import.view(JobView(job, {}), NOW)

    listed = out.counts.by_channel
    assert len(listed) == BY_CHANNEL_MAX and out.counts.channels_omitted == 3
    assert [c.messages for c in listed] == sorted((c.messages for c in listed), reverse=True)
    assert out.preview is not None and out.preview.channels_found == 0
    assert json.loads(job.counts)["messages"] == out.counts.messages
