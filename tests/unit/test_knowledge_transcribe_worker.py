"""The transcribe worker and what its runs book: a deployment that routes no audio or video
starts nothing and reads only the queue's age; a pass reads the queue's age at most once a
minute, behind the gate too, and the gate before the queue and the queue before any slot,
once at every fill, runs each due job on a slot of its own, never twice, and leaves the rest
waiting; its deadline follows the live settings; a store that cannot answer mid-pass starts
nothing and cuts no running call, and a cancelled pass cancels its runs; a mirror's job runs
inside the private scope, books into the mirror's private events and charges no namespace's
cap; a booking is an awaited insert, never the best-effort queue, which a retry names by its
token."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest

from server.auth import machines
from server.core import diagnostics, leases, org_registry
from server.core.errors import BackendUnavailableError
from server.knowledge.app import extractors, ingest_jobs, ingest_run
from server.knowledge.app import media as app_media
from server.knowledge.domain.media import MediaCapabilities
from server.knowledge.store import transcribed_audio
from server.knowledge.store.ingestions import Lane
from server.knowledge.workers import transcribe
from server.observability import budget, events, metrics, metrics_gauges
from server.observability.events import AgentEvent
from server.workers import cost_event, pass_context

MIRROR = "acl-" + "1" * 24
ROUTE = MediaCapabilities(
    speakers=True,
    word_times=True,
    word_confidence=True,
    languages=("*",),
    max_media_seconds=7_200,
    backend="local",
    model="transducer-0.6b-int8",
    profile="cpu",
    options=("language", "max_media_seconds"),
)


class _Slot:
    """A slot lease, released when its block ends, as `Lease.renewed` releases it."""

    def __init__(self, name: str, held: set[str]) -> None:
        self.name, self.held = name, held

    async def release(self) -> None:
        self.held.discard(self.name)

    @contextlib.asynccontextmanager
    async def renewed(self) -> AsyncIterator[_Slot]:
        try:
            yield self
        finally:
            await self.release()


class Fleet:
    """What a pass reads: the gate, the due jobs, the slots others hold, and the runs."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.routed = True  # a route takes audio or video
        self.ready = True
        self.due: list[dict[str, Any]] = []
        self.held: set[str] = set()
        self.reads: list[str] = []
        self.ran: list[tuple[str, Lane]] = []
        self.cut: list[str] = []  # runs cancelled before they ended
        self.release = asyncio.Event()
        self.started = asyncio.Event()  # a run began
        self.due_fails = 0  # due reads that fail next
        self.take_fails: set[str] = set()  # slot names whose take fails
        self.read: dict[str, asyncio.Event] = {"gate": asyncio.Event(), "due": asyncio.Event()}
        self.aged: list[tuple[str, float]] = []  # each format's reading, as the gauge was set

        async def oldest_open(lane: Lane, **_: Any) -> Any:
            assert lane is Lane.TRANSCRIBE
            return {}

        async def available_formats(formats: Any, **_: Any) -> dict[str, str]:
            return {f: "http://stt" for f in formats}

        async def fleet_at(ch: Any, migration: int) -> bool:
            self.reads.append("gate")
            self.read["gate"].set()
            return self.ready

        async def due(limit: int, *, lane: Lane, **_: Any) -> list[dict[str, Any]]:
            assert lane is Lane.TRANSCRIBE
            self.reads.append("due")
            self.read["due"].set()
            if self.due_fails:
                self.due_fails -= 1
                raise BackendUnavailableError("the queue read failed", operation="query")
            return list(self.due)

        async def take(name: str, **_: Any) -> Any:
            self.reads.append(name)
            if name in self.take_fails:
                raise leases.LeaseUnavailable("the lease store did not answer", operation=name)
            if name in self.held:
                return None
            self.held.add(name)
            return _Slot(name, self.held)

        async def take_and_run(job: dict[str, Any], *, lane: Lane) -> str:
            self.ran.append((job["ingestion_id"], lane))
            self.started.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cut.append(job["ingestion_id"])
                raise
            self.due = [j for j in self.due if j["ingestion_id"] != job["ingestion_id"]]
            return "pending"

        async def work_refused() -> list[str]:
            return []

        monkeypatch.setattr(extractors, "transcribes", lambda: self.routed)
        monkeypatch.setattr(machines, "fleet_at", fleet_at)
        monkeypatch.setattr(ingest_jobs, "due", due)
        monkeypatch.setattr(leases, "take", take)
        monkeypatch.setattr(ingest_run, "take_and_run", take_and_run)
        monkeypatch.setattr(org_registry, "work_refused", work_refused)
        monkeypatch.setattr(ingest_jobs, "oldest_open", oldest_open)
        monkeypatch.setattr(extractors, "available_formats", available_formats)
        monkeypatch.setattr(
            metrics_gauges,
            "set_stt_queue_age",
            lambda fmt, age, *, route_up, fresh_s: self.aged.append((fmt, age)),
        )
        monkeypatch.setattr(transcribe, "_aged_at", None)


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> Fleet:
    return Fleet(monkeypatch)


def _job(n: int) -> dict[str, Any]:
    return {"ingestion_id": f"job-{n}", "org": "o", "namespace": "ns"}


def test_a_pass_reads_the_gate_before_the_queue_and_runs_nothing_behind_it(fleet: Fleet) -> None:
    fleet.ready = False
    fleet.due = [_job(1)]
    result = asyncio.run(transcribe.run_pass())
    assert result == transcribe.TranscribeResult(started=0, ended=0, gated=True)
    assert fleet.reads == ["gate"] and fleet.ran == []


def test_a_pass_reads_the_queues_age_behind_the_gate_too_at_most_once_a_minute(
    fleet: Fleet,
) -> None:
    """The alert on an old queue works while an upgrade holds the gate shut, and once the
    routes are removed: the jobs queued before then wait."""
    fleet.ready = False
    asyncio.run(transcribe.run_pass())
    asyncio.run(transcribe.run_pass())
    assert fleet.aged == [("audio", 0.0), ("video", 0.0)]
    transcribe._aged_at = None
    fleet.routed = False
    asyncio.run(transcribe.run_pass())
    assert len(fleet.aged) == 4


def test_an_idle_pass_takes_no_slot(fleet: Fleet) -> None:
    result = asyncio.run(transcribe.run_pass())
    assert result == transcribe.TranscribeResult(started=0, ended=0, gated=False)
    assert fleet.reads == ["gate", "due"]


def test_a_deployment_that_routes_no_audio_or_video_starts_nothing(fleet: Fleet) -> None:
    fleet.routed = False
    fleet.due = [_job(1)]
    result = asyncio.run(transcribe.run_pass())
    assert result == transcribe.TranscribeResult(started=0, ended=0, gated=False)
    assert fleet.reads == [] and fleet.ran == []


@pytest.mark.parametrize(
    ("routes", "routed"),
    [
        ("", False),
        ('{"markdown": "http://docs"}', False),
        ('{"audio": "http://stt"}', True),
        ('{"video/mp4": "http://stt"}', True),
        ('{"text/markdown": "http://docs"}', False),
    ],
)
def test_a_media_route_is_one_of_a_media_format_or_its_media_type(
    settings_override: Any, routes: str, routed: bool
) -> None:
    settings_override(document_extractors_json=routes)
    assert extractors.transcribes() is routed


def test_a_pass_that_started_no_call_is_followed_after_the_idle_interval(
    settings_override: Any,
) -> None:
    """The queue read scans every open job under ClickHouse: an idle deployment reads it
    once per knowledge_transcribe_idle_interval_seconds, not every interval."""
    from server.workers import registry

    settings_override(
        knowledge_transcribe_interval_seconds=5, knowledge_transcribe_idle_interval_seconds=45
    )
    spec = registry.worker_spec("knowledge_transcribe")
    assert (spec.interval_seconds, spec.idle_interval_seconds) == (5, 45)


def test_each_due_job_runs_on_a_slot_of_its_own_and_the_rest_wait(
    fleet: Fleet, settings_override: Any
) -> None:
    settings_override(knowledge_stt_jobs_in_flight=2, knowledge_transcribe_interval_seconds=1)
    fleet.due = [_job(1), _job(2), _job(3)]
    fleet.held = {app_media.SLOT.format(0)}  # another replica's call holds the first slot

    async def scenario() -> transcribe.TranscribeResult:
        run = asyncio.ensure_future(transcribe.run_pass())
        await asyncio.wait_for(fleet.started.wait(), timeout=5)
        await asyncio.sleep(0.05)
        assert fleet.ran == [("job-1", Lane.TRANSCRIBE)]  # one free slot: one call
        fleet.release.set()
        return await asyncio.wait_for(run, timeout=10)

    result = asyncio.run(scenario())
    # The freed slot is filled again from the queue until it is empty.
    assert [r[0] for r in fleet.ran] == ["job-1", "job-2", "job-3"]
    assert result == transcribe.TranscribeResult(started=3, ended=3, gated=False)
    assert fleet.held == {app_media.SLOT.format(0)}  # each run gave its slot back


def test_a_pass_starts_no_call_it_could_not_finish_before_its_deadline(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.due = [_job(1)]
    monkeypatch.setattr(pass_context, "time_left", lambda: transcribe._longest() - 1)
    assert asyncio.run(transcribe.run_pass()).started == 0
    assert fleet.ran == []


def test_the_pass_deadline_is_two_longest_calls_under_the_live_settings(
    settings_override: Any,
) -> None:
    """Read at each pass's admission, so a wedged pass is cut within hours, and a raised
    bound raises it for the next pass."""
    from server.workers import registry

    spec = registry.worker_spec("knowledge_transcribe")
    # (14,400 s x 1.0 + 300 s + the 120 s lease) x 2
    assert spec.deadline_seconds() == transcribe.max_pass_seconds() == 29_640.0
    settings_override(knowledge_stt_max_media_seconds=43_200, knowledge_stt_timeout_factor=4.0)
    assert spec.deadline_seconds() == 2 * transcribe._longest() == 346_440.0


def test_a_pass_starts_calls_only_in_its_first_longest_call_span() -> None:
    """Past one longest call since it began, a pass only waits for the calls it started,
    so it ends within two spans; a full pass starts no more."""
    now = time.monotonic()
    assert transcribe._may_fill(0, now)
    assert not transcribe._may_fill(0, now - transcribe._longest() - 1)
    assert not transcribe._may_fill(2, now)  # every slot of the pass runs a call


async def _next_read(fleet: Fleet, what: str) -> None:
    """Wait for the pass's next `what` read, then a moment for the step that follows it."""
    fleet.read[what].clear()
    await asyncio.wait_for(fleet.read[what].wait(), timeout=5)
    await asyncio.sleep(0.05)


def _scenario(fleet: Fleet, between: Callable[[], Awaitable[None]]) -> transcribe.TranscribeResult:
    """A pass whose first run is held until `between` has run, then let go."""

    async def scenario() -> transcribe.TranscribeResult:
        run = asyncio.ensure_future(transcribe.run_pass())
        await asyncio.wait_for(fleet.started.wait(), timeout=5)
        await between()
        fleet.release.set()
        return await asyncio.wait_for(run, timeout=10)

    return asyncio.run(scenario())


def test_a_store_that_cannot_answer_mid_pass_cuts_no_running_call(
    fleet: Fleet, settings_override: Any
) -> None:
    settings_override(knowledge_stt_jobs_in_flight=2, knowledge_transcribe_interval_seconds=1)
    fleet.due = [_job(1)]

    async def queue_down() -> None:
        fleet.due_fails = 1
        await _next_read(fleet, "due")  # the next fill reads the queue and fails

    result = _scenario(fleet, queue_down)
    # The running call ends as its own; the failed read started nothing and was noted.
    assert fleet.cut == [] and fleet.ran == [("job-1", Lane.TRANSCRIBE)]
    assert result == transcribe.TranscribeResult(started=1, ended=1, gated=False)


def test_a_slot_take_that_fails_gives_back_the_slots_it_took(
    fleet: Fleet, settings_override: Any
) -> None:
    settings_override(knowledge_stt_jobs_in_flight=2)
    fleet.due = [_job(1), _job(2)]
    fleet.take_fails = {app_media.SLOT.format(1)}
    result = asyncio.run(transcribe.run_pass())
    assert result == transcribe.TranscribeResult(started=0, ended=0, gated=False)
    assert fleet.ran == [] and fleet.held == set()  # slot 0 went back at once


def test_a_gate_that_closes_mid_pass_stops_the_next_fill(
    fleet: Fleet, settings_override: Any
) -> None:
    settings_override(knowledge_stt_jobs_in_flight=2, knowledge_transcribe_interval_seconds=1)
    fleet.due = [_job(1)]

    async def older_replica_joins() -> None:
        fleet.ready = False
        fleet.due.append(_job(2))
        fleet.reads.clear()
        await _next_read(fleet, "gate")  # the next fill

    result = _scenario(fleet, older_replica_joins)
    # The fill read the gate alone: no queue read, no slot taken, no second call.
    assert fleet.reads and set(fleet.reads) == {"gate"}
    assert fleet.ran == [("job-1", Lane.TRANSCRIBE)]
    assert result == transcribe.TranscribeResult(started=1, ended=1, gated=False)


def test_a_fill_that_found_nothing_to_start_waits_the_idle_interval(
    fleet: Fleet, settings_override: Any
) -> None:
    """A call running with a slot free and nothing else due: the queue is read again after
    the idle interval, not every interval, and the call's end wakes the pass at once."""
    settings_override(
        knowledge_stt_jobs_in_flight=2,
        knowledge_transcribe_interval_seconds=0.02,
        knowledge_transcribe_idle_interval_seconds=60,
    )
    fleet.due = [_job(1)]

    async def many_intervals() -> None:
        await asyncio.sleep(0.5)

    result = _scenario(fleet, many_intervals)
    # The fill that started the call, the one that found nothing, the one after its end.
    assert fleet.reads.count("due") == 3
    assert result == transcribe.TranscribeResult(started=1, ended=1, gated=False)


def test_a_running_job_is_never_started_twice(fleet: Fleet, settings_override: Any) -> None:
    """The queue offers a job until its run saves it; the pass skips the ones it runs."""
    settings_override(knowledge_stt_jobs_in_flight=2, knowledge_transcribe_interval_seconds=1)
    fleet.due = [_job(1)]

    async def next_fill() -> None:
        fleet.reads.clear()
        await _next_read(fleet, "due")

    result = _scenario(fleet, next_fill)
    assert "due" in fleet.reads and app_media.SLOT.format(1) not in fleet.reads
    assert fleet.ran == [("job-1", Lane.TRANSCRIBE)]
    assert result.started == 1


def test_a_cancelled_pass_cancels_its_runs(fleet: Fleet, settings_override: Any) -> None:
    settings_override(knowledge_stt_jobs_in_flight=2)
    fleet.due = [_job(1), _job(2)]

    async def scenario() -> None:
        run = asyncio.ensure_future(transcribe.run_pass())
        await asyncio.wait_for(fleet.started.wait(), timeout=5)
        await asyncio.sleep(0.05)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run

    asyncio.run(scenario())
    # Each job stays processing for the queue to offer once its lease lapses.
    assert sorted(fleet.cut) == ["job-1", "job-2"] and fleet.held == set()


# ---- admission and the booking of a mirror's job ------------------------------------


def test_a_mirrors_job_reads_its_private_ledger_and_charges_no_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read: list[bool] = []

    async def seconds_today(org: str, ns: str, *, private: bool, **_: Any) -> Any:
        read.append(private)
        return 0.0, None

    async def running(*a: Any, **k: Any) -> int:
        return 0

    async def over_share(*a: Any, **k: Any) -> bool:
        raise AssertionError("a mirror's spend charges no namespace's cap")

    monkeypatch.setattr(transcribed_audio, "seconds_today", seconds_today)
    monkeypatch.setattr(ingest_jobs, "running_in_lane", running)
    monkeypatch.setattr(budget, "operation_over_share", over_share)
    job = {"org": "o", "namespace": MIRROR, "ingestion_id": "job-1", "media": ""}
    assert asyncio.run(app_media.admit(job, ROUTE, size=1024, lease_s=120)) is None
    assert read == [True]


def test_a_booking_names_the_call_and_goes_where_its_namespace_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    booked: list[dict[str, Any]] = []

    async def write(**kw: Any) -> None:
        booked.append(kw)

    monkeypatch.setattr(app_media, "write_worker_event", write)
    for ns in ("ns", MIRROR):
        job = {"org": "o", "namespace": ns, "ingestion_id": "job-1", "attempts": 2}
        asyncio.run(app_media.ledger_row(job, ROUTE, 61.25, 0.0, outcome="transcribed"))
    public, private = booked
    assert public["private"] is False and private["private"] is True
    assert public["token"] == "worker.knowledge_transcribe:job-1:2"
    assert public["args"] == {
        "audio_seconds": "61.250",
        "backend": "local",
        "model": "transducer-0.6b-int8",
        "cost_usd": "0.000000",
        "ingestion_id": "job-1",
        "outcome": "transcribed",
    }
    assert (public["operation"], public["model"]) == ("worker.knowledge_transcribe", ROUTE.model)


def test_a_worker_event_is_committed_before_it_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[tuple[str, AgentEvent]] = []
    costs: list[tuple[str, float]] = []

    async def write_event(event: AgentEvent, *, token: str) -> None:
        assert token == "call-1"
        written.append(("public", event))

    async def write_private_event(event: AgentEvent, *, token: str) -> None:
        assert token == "call-1"
        written.append(("private", event))

    monkeypatch.setattr(events, "write_event", write_event)
    monkeypatch.setattr(events, "write_private_event", write_private_event)
    monkeypatch.setattr(
        metrics, "record_cost", lambda op, *, cost_usd, **_: costs.append((op, cost_usd))
    )
    for ns, private in (("ns", False), (MIRROR, True)):
        asyncio.run(
            cost_event.write_worker_event(
                cost_usd=0.25,
                model="m",
                org="o",
                namespace=ns,
                operation="worker.knowledge_transcribe",
                started=0.0,
                args={"audio_seconds": "60.000"},
                private=private,
                token="call-1",
            )
        )
    (where, public), (other, mirror) = written
    assert (where, other) == ("public", "private")
    assert (public.kind, public.agent, public.user_id) == ("worker", "-", "-")
    assert (public.upstream_cost_usd, public.model, public.args) == (
        0.25,
        "m",
        {"audio_seconds": "60.000"},
    )
    assert mirror.namespace == MIRROR
    assert costs == [("worker.knowledge_transcribe", 0.25)]  # a mirror's is never counted


def test_a_committed_event_named_by_a_token_is_deduplicated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[dict[str, Any]] = []

    class _Client:
        async def insert(self, table: str, rows: Any, settings: dict[str, Any]) -> None:
            sent.append(settings)

    monkeypatch.setattr(events, "get_client", _Client)
    event = cost_event._worker_event(
        None, org="o", namespace="ns", operation="worker.x", started=0.0, args={}
    )
    for token in ("call-1", ""):
        asyncio.run(events.write_event(event, token=token))
    tokened, plain = sent
    assert tokened["insert_deduplication_token"] == "call-1"
    assert tokened.get("async_insert_deduplicate", tokened.get("insert_deduplicate")) == 1
    assert "insert_deduplication_token" not in plain


def test_the_direct_insert_refuses_a_mirrors_event() -> None:
    event = cost_event._worker_event(
        None, org="o", namespace=MIRROR, operation="worker.x", started=0.0, args={}
    )
    for refused in (dataclasses.replace(event, mirror_marked=True), event):
        with pytest.raises(ValueError, match="not written here"):
            asyncio.run(events.write_event(refused))


def test_a_mirrors_job_runs_inside_the_private_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bool] = []

    async def inner(job: dict[str, Any], lane: Lane) -> str:
        seen.append(diagnostics.codes_only())
        return "pending"

    monkeypatch.setattr(ingest_run, "_take_and_run", inner)
    for ns in ("ns", MIRROR):
        asyncio.run(ingest_run.take_and_run({"namespace": ns}, lane=Lane.TRANSCRIBE))
    assert seen == [False, True]


def test_the_worker_is_switched_by_its_own_setting(settings_override: Any) -> None:
    from server.workers import registry

    assert "knowledge_transcribe" in registry.enabled_worker_names()
    settings_override(knowledge_transcribe_enabled=False)
    assert "knowledge_transcribe" not in registry.enabled_worker_names()
