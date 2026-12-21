"""The store check and follow-the-store sweeps of a recording source
(`server.knowledge.app.store_check`, `server.knowledge.domain.store_check`): the verdict
on one store answer, the series a stored transcript belongs to, the slices of a check and
of a follow sweep, the lanes per credential and their pacing on a virtual clock, the
pass's discovery, cursor and behind mark, and the state row. Zoom, the state rows, the
stored transcripts and the removal records are in-memory fakes."""

from __future__ import annotations

import asyncio
import heapq
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

import pytest

from server.clients import recording
from server.core import leases, org_registry
from server.knowledge.app import document_removals
from server.knowledge.app import sources as source_ops
from server.knowledge.app import store_check as app
from server.knowledge.domain import store_check as check
from server.knowledge.domain.removals import Decided
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.domain.store_check import (
    FOLLOW_FLOOR,
    PACE_S,
    USABLE_FOR,
    CheckState,
    Sweep,
)
from server.knowledge.store import source_controls as store_controls
from server.knowledge.store import sources as sources_store
from server.knowledge.store import store_check as check_store
from server.knowledge.store.store_check import CheckRow, StoredCheck, Transcript
from server.observability import metrics
from server.workers import pass_context, registry

ORG = "acme"
NS = "legal"
NOW = datetime(2026, 12, 13, 13, 0, tzinfo=UTC)
MEETING = "84512345678"
T = TypeVar("T")


def sid(n: int) -> str:
    return f"11111111-2222-4333-8444-{n:012d}"


class Clock:
    """Virtual time for the pacers: `sleep` parks its task until the driver moves the
    clock to its wake time, once every other task is parked too, so lanes run side by
    side as they would on a real clock."""

    def __init__(self) -> None:
        self.now = 1000.0
        self._parked: list[tuple[float, int, asyncio.Future[None]]] = []
        self._seq = 0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._seq += 1
        heapq.heappush(self._parked, (self.now + seconds, self._seq, fut))
        await fut

    def run(self, main: Awaitable[T]) -> T:
        async def drive() -> T:
            task = asyncio.ensure_future(main)
            while not task.done():
                for _ in range(50):
                    await asyncio.sleep(0)
                    if task.done():
                        break
                if task.done() or not self._parked:
                    continue
                at, _, fut = heapq.heappop(self._parked)
                self.now = max(self.now, at)
                fut.set_result(None)
            return task.result()

        return asyncio.run(drive())


@dataclass
class World:
    clock: Clock = field(default_factory=Clock)
    now: datetime = NOW
    sources: list[KnowledgeSource] = field(default_factory=list)
    creds: dict[str, str] = field(default_factory=dict)  # source name -> credential
    following: set[tuple[str, str, str, str]] = field(default_factory=set)
    rows: dict[tuple[str, str, str], StoredCheck] = field(default_factory=dict)
    docs: dict[str, list[Transcript]] = field(default_factory=dict)  # source name -> copies
    answers: dict[str, Any] = field(default_factory=dict)  # uuid -> state, or an error
    instances: dict[str, Any] = field(default_factory=dict)  # meeting id -> list, or error
    token_error: Exception | None = None
    inactive: set[tuple[str, str]] = field(default_factory=set)  # retired namespaces
    busy: set[str] = field(default_factory=set)  # lease names another holder keeps
    # (virtual time, credential, what): every request Zoom saw
    requests: list[tuple[float, str, str]] = field(default_factory=list)
    candidates: list[tuple[str, list[str]]] = field(default_factory=list)  # (change id, uris)
    cancelled: list[str] = field(default_factory=list)
    verdicts: list[tuple[str, str]] = field(default_factory=list)  # (mode, verdict)
    writes: int = 0
    # Run once before the recording request for that uuid answers (then dropped).
    before: dict[str, Callable[[], None]] = field(default_factory=dict)

    # ---- seeding ----

    def source(
        self, name: str, *, n: int = 1, cred: str = "cred-a", ids: tuple[str, ...] = (MEETING,)
    ) -> KnowledgeSource:
        src = KnowledgeSource(
            org=ORG,
            namespace=NS,
            name=name,
            kind="recording",
            source_id=sid(n),
            config={"provider": "zoom", "ids": list(ids)},
        )
        self.sources.append(src)
        self.creds[name] = cred
        for mid in ids:
            self.instances.setdefault(mid, [])
        return src

    def transcripts(
        self, src: KnowledgeSource, count: int, *, days_old: float = 40, answer: Any = "present"
    ) -> list[Transcript]:
        out = [
            self.transcript(src, f"zoom://{src.name}/{i:05}", days_old=days_old, answer=answer)
            for i in range(count)
        ]
        return out

    def transcript(
        self,
        src: KnowledgeSource,
        uri: str,
        *,
        days_old: float = 40,
        answer: Any = "present",
        meeting_id: str = MEETING,
        title: str = "Weekly sync",
    ) -> Transcript:
        uuid = "u" + uri.rsplit("/", 1)[-1] + src.name
        t = Transcript(uri, title, uuid, meeting_id, self.now - timedelta(days=days_old))
        self.docs.setdefault(src.name, []).append(t)
        self.docs[src.name].sort()
        self.answers[uuid] = answer
        return t

    def running(self, src: KnowledgeSource, check_id: str = "sc_1", **more: Any) -> CheckState:
        state = CheckState(
            state="running",
            check_id=check_id,
            total=len(self.docs.get(src.name, [])),
            started_at=self.now - timedelta(minutes=5),
            **more,
        )
        self.put(src, state)
        return state

    def put(self, src: KnowledgeSource, state: CheckState) -> None:
        self.rows[(src.org, src.namespace, src.name)] = StoredCheck(
            src.source_id, check.encode(state)
        )

    def follow(self, src: KnowledgeSource) -> None:
        self.following.add((src.org, src.namespace, src.name, src.source_id))

    # ---- reading back ----

    def state(self, src: KnowledgeSource) -> CheckState:
        row = self.rows.get((src.org, src.namespace, src.name))
        if row is None:
            return CheckState()
        return check.decode(row.source_id, row.detail, source_id=src.source_id)

    def asked(self, cred: str | None = None) -> list[tuple[float, str, str]]:
        """The recording requests (not the token or the listings), of `cred` if named."""
        return [
            r
            for r in self.requests
            if r[2].startswith("recording:") and (cred is None or r[1] == cred)
        ]

    def missing(self, change_id: str) -> list[str]:
        return [u for cid, uris in self.candidates if cid == change_id for u in uris]

    # ---- the fakes ----

    def install(self, monkeypatch: pytest.MonkeyPatch) -> World:
        w = self

        async def read_checks(org: str, ns: str, names: Any, **_: Any) -> dict[str, StoredCheck]:
            return {n: r for (o, s, n), r in w.rows.items() if o == org and s == ns and n in names}

        async def write_checks(org: str, ns: str, rows: Any, **_: Any) -> None:
            w.writes += 1
            for name, row in rows.items():
                w.rows[(org, ns, name)] = row

        async def check_rows(**_: Any) -> list[CheckRow]:
            return [CheckRow(*key, row) for key, row in w.rows.items() if row.source_id]

        async def inactive_namespaces(pairs: Any, **_: Any) -> set[tuple[str, str]]:
            return {p for p in pairs if p in w.inactive}

        def own(name: str) -> list[Transcript]:
            return w.docs.get(name.removeprefix("source:"), [])

        async def stored_transcripts(
            org: str, ns: str, tag: str, *, after: str, recent_after: Any, limit: int = 500
        ) -> list[Transcript]:
            found = [
                t
                for t in own(tag)
                if t.uri > after
                and (recent_after is None or (t.item_time and t.item_time >= recent_after))
            ]
            return found[: min(limit, check_store.PAGE)]

        async def transcripts_at(org: str, ns: str, tag: str, uris: Any) -> list[Transcript]:
            return [t for t in own(tag) if t.uri in set(uris)]

        async def following_sources(**_: Any) -> set[tuple[str, str, str, str]]:
            return set(w.following)

        async def read_controls(org: str, ns: str, names: Any, **_: Any) -> dict[str, Any]:
            return {
                n: {"source_name": n, "source_id": i, "follow_store": 1}
                for o, s, n, i in w.following
                if o == org and s == ns and n in names
            }

        async def all_active_sources(**_: Any) -> list[KnowledgeSource]:
            return list(w.sources)

        async def zoom_token(credential: str) -> recording.ZoomToken:
            w.requests.append((w.clock.now, credential, "token"))
            if w.token_error is not None:
                raise w.token_error
            return recording.ZoomToken("tok:" + credential, frozenset())

        async def zoom_instances(token: str, mid: str) -> list[dict[str, Any]]:
            w.requests.append((w.clock.now, token.removeprefix("tok:"), "instances:" + mid))
            found = w.instances.get(mid, recording.NotFound("no meeting", status=404))
            if isinstance(found, Exception):
                raise found
            return list(found)

        async def recording_state(token: str, uuid: str) -> str:
            w.requests.append((w.clock.now, token.removeprefix("tok:"), "recording:" + uuid))
            hook = w.before.pop(uuid, None)
            if hook is not None:
                hook()
            found = w.answers[uuid]
            if isinstance(found, list):  # answers in turn
                found = found.pop(0) if len(found) > 1 else found[0]
            if isinstance(found, Exception):
                raise found
            return str(found)

        async def record_candidates(org: str, ns: str, uris: Any, **kw: Any) -> int:
            assert kw["cause"] == "store_deleted" and kw["deletes_at"] is None
            # The store answered each transcript missing when asked: its lookup decided.
            assert kw["decided"] == Decided("lookup")
            w.candidates.append((kw["change_id"], list(uris)))
            return len(uris)

        async def cancel_candidates(org: str, ns: str, change_id: str) -> int:
            w.cancelled.append(change_id)
            return 0

        @asynccontextmanager
        async def lease(*_: Any, **__: Any) -> AsyncIterator[None]:
            yield

        @asynccontextmanager
        async def cluster_lease(name: str, **__: Any) -> AsyncIterator[None]:
            if name in w.busy:
                raise leases.LeaseBusy(name)
            yield

        async def work_refused() -> list[str]:
            return []

        for target, name, fn in [
            (check_store, "read_checks", read_checks),
            (check_store, "write_checks", write_checks),
            (check_store, "check_rows", check_rows),
            (check_store, "stored_transcripts", stored_transcripts),
            (check_store, "transcripts_at", transcripts_at),
            (store_controls, "following_sources", following_sources),
            (store_controls, "read_controls", read_controls),
            (sources_store, "all_active_sources", all_active_sources),
            (sources_store, "inactive_namespaces", inactive_namespaces),
            (recording, "zoom_token", zoom_token),
            (recording, "zoom_instances", zoom_instances),
            (recording, "recording_state", recording_state),
            (document_removals, "record_candidates", record_candidates),
            (document_removals, "cancel_candidates", cancel_candidates),
            (leases, "cluster_lease", cluster_lease),
            (source_ops, "sources_lease", lease),
            (source_ops, "credential_of", lambda src, warn=True: w.creds.get(src.name, "")),
            (
                metrics,
                "record_store_check",
                lambda **kw: w.verdicts.append((kw["mode"], kw["verdict"])),
            ),
            (org_registry, "work_refused", work_refused),
            (app, "_clock", w.clock),
            (app, "_sleep", w.clock.sleep),
            (app, "utc_now", lambda: w.now),
        ]:
            monkeypatch.setattr(target, name, fn)
        return w

    # ---- running ----

    def check_slice(self, src: KnowledgeSource, seconds: float = 1000.0) -> tuple[CheckState, Any]:
        lane = app.Lane()
        until = self.clock.now + seconds
        return self.clock.run(app.check_slice(src, self.state(src), lane, until))

    def follow_slice(self, src: KnowledgeSource, seconds: float = 1000.0) -> tuple[CheckState, Any]:
        lane = app.Lane()
        until = self.clock.now + seconds
        return self.clock.run(app.follow_slice(src, self.state(src), lane, until))

    def lane(self, *srcs: KnowledgeSource, seconds: float) -> app.Tally:
        async def go() -> app.Tally:
            dues = [d for d in (await app.due_sources(refused=[])).due if d.src in srcs]
            return await app.run_lane(dues, self.clock.now + seconds, refused=[])

        return self.clock.run(go())

    def pass_(self, *, cursor: str = "") -> tuple[app.Tally, pass_context.PassContext]:
        ctx = pass_context.begin(app.WORKER, resume_cursor=cursor)
        try:
            return self.clock.run(app.run_once()), ctx
        finally:
            pass_context.clear()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World().install(monkeypatch)


# ---- the verdict ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "visible", "expected"),
    [
        ("present", True, "present"),
        ("present", False, "present"),
        ("no_transcript", True, "missing"),
        ("not_found", True, "missing"),
        ("not_found", False, "unknown"),
        ("no_transcript", False, "unknown"),
        ("something else", True, "unknown"),
    ],
)
def test_only_the_store_saying_so_with_the_series_shown_is_missing(
    answer: str, visible: bool, expected: str
) -> None:
    assert check.verdict(answer, series_visible=visible) == expected


# ---- the series of a stored transcript ------------------------------------------------


def _series(visible: dict[str, bool], by_uuid: dict[str, str] | None = None) -> Any:
    return app._Series(tuple(visible), visible, by_uuid or {})


def _t(*, meeting_id: str = "", title: str = "Weekly sync", uuid: str = "u1") -> Transcript:
    return Transcript("zoom://x/1", title, uuid, meeting_id, NOW)


def test_a_transcript_names_its_series_by_its_meeting_id_then_its_listing_title() -> None:
    series = _series({"84512345678": True, "91234567890": False})
    assert series.meeting_of(_t(meeting_id="84512345678")) == "84512345678"
    assert series.meeting_of(_t(meeting_id="99999999999")) == "99999999999"
    titled = _t(title="Meeting 91234567890 2026-11-04 11:15 UTC")
    assert series.meeting_of(titled) == "91234567890"
    assert series.meeting_of(_t(meeting_id="not-an-id", title="Weekly sync")) == ""


def test_with_neither_the_listings_map_then_the_one_configured_id_name_it() -> None:
    two = _series({"84512345678": False, "91234567890": True}, {"u1": "91234567890"})
    assert two.meeting_of(_t(uuid="u1")) == "91234567890"
    assert two.meeting_of(_t(uuid="u9")) == ""
    assert _series({"84512345678": False}).meeting_of(_t(uuid="u9")) == "84512345678"


def test_a_transcript_with_no_meeting_id_is_shown_only_while_every_configured_one_is() -> None:
    assert _series({"84512345678": True, "91234567890": True}).every_configured_shown()
    assert not _series({"84512345678": True, "91234567890": False}).every_configured_shown()


# Fails when a meeting the source no longer configures counts as shown whenever every
# configured one is: a 404 for its recording then reads missing without Zoom's word.
def test_a_meeting_no_longer_configured_is_listed_once_a_slice_for_an_absence(
    world: World,
) -> None:
    src = world.source("board")
    world.instances.update({"91234567890": [], "92345678901": recording.NotFound("x", status=404)})
    world.transcript(src, "zoom://board/1", answer="present", meeting_id="91234567890")
    world.transcript(src, "zoom://board/2", answer="not_found", meeting_id="91234567890")
    world.transcript(src, "zoom://board/3", answer="not_found", meeting_id="91234567890")
    world.transcript(src, "zoom://board/4", answer="not_found", meeting_id="92345678901")
    world.running(src)
    world.check_slice(src)
    listed = [r[2] for r in world.requests if r[2].startswith("instances:")]
    assert listed == [f"instances:{MEETING}", "instances:91234567890", "instances:92345678901"]
    assert world.missing("sc_1") == ["zoom://board/2", "zoom://board/3"]
    assert world.verdicts[-1] == ("check", "unknown")


# ---- a check's slice -----------------------------------------------------------------


def test_a_slice_counts_each_verdict_and_records_only_the_missing(world: World) -> None:
    src = world.source("board")
    world.transcript(src, "zoom://board/1", answer="present")
    world.transcript(src, "zoom://board/2", answer="not_found")
    world.transcript(src, "zoom://board/3", answer=recording.CredentialRefused("no", status=403))
    world.running(src)
    state, tally = world.check_slice(src)
    assert world.verdicts == [("check", "present"), ("check", "missing"), ("check", "unknown")]
    assert world.missing("sc_1") == ["zoom://board/2"]
    assert (state.state, state.checked, state.missing_at_store) == ("done", 3, 1)
    assert state.finished_at == NOW and state.usable_until() == NOW + USABLE_FOR
    assert (tally.checked, tally.missing, tally.failed) == (3, 1, 0)


def test_a_403_on_one_recording_is_no_evidence_and_writes_nothing(world: World) -> None:
    src = world.source("board")
    world.transcript(src, "zoom://board/1", answer=recording.CredentialRefused("no", status=403))
    world.running(src)
    state, _ = world.check_slice(src)
    assert world.candidates == [] and state.missing_at_store == 0 and state.state == "done"


def test_a_rate_limit_ends_the_slice_with_no_verdict_and_a_wait(world: World) -> None:
    src = world.source("board")
    world.transcript(src, "zoom://board/1", answer="present")
    world.transcript(src, "zoom://board/2", answer=recording.RateLimited("slow", status=429))
    world.transcript(src, "zoom://board/3", answer="not_found")
    world.running(src)
    state, _ = world.check_slice(src)
    assert world.verdicts == [("check", "present")]  # the limited request is not a verdict
    assert state.state == "running" and state.cursor == "zoom://board/1"
    assert state.next_attempt_at == NOW + app.STORE_WAIT
    assert state.waits(NOW) and not state.waits(NOW + app.STORE_WAIT)
    calls = len(world.requests)
    again, _ = world.clock.run(app.check_slice(src, state, app.Lane(), world.clock.now + 100))
    assert again == state and len(world.requests) == calls  # still waiting: nothing asked


def test_a_server_error_is_asked_once_more_at_the_end(world: World) -> None:
    src = world.source("board")
    flaky = recording.VendorError("down", status=502)
    world.transcript(src, "zoom://board/1", answer=[flaky, "not_found"])
    world.transcript(src, "zoom://board/2", answer=[flaky, flaky])
    world.transcript(src, "zoom://board/3", answer="present")
    world.running(src)
    state, _ = world.check_slice(src)
    order = [r[2].removeprefix("recording:u") for r in world.asked()]
    assert order == ["1board", "2board", "3board", "1board", "2board"]
    assert world.verdicts == [("check", "present"), ("check", "missing"), ("check", "unknown")]
    assert world.missing("sc_1") == ["zoom://board/1"]
    assert (state.state, state.checked, state.retry) == ("done", 3, ())


def test_no_configured_meeting_shown_fails_the_check(world: World) -> None:
    src = world.source("board")
    world.instances[MEETING] = recording.NotFound("gone", status=404)
    world.transcript(src, "zoom://board/1", answer="not_found")
    world.running(src)
    state, tally = world.check_slice(src)
    assert (state.state, state.error) == ("failed", check.NOTHING_VISIBLE)
    assert world.asked() == [] and world.candidates == [] and tally.failed == 1


def test_a_refused_credential_fails_the_check(world: World) -> None:
    src = world.source("board")
    world.transcript(src, "zoom://board/1", answer=recording.CredentialRefused("no", status=401))
    world.running(src)
    state, _ = world.check_slice(src)
    assert (state.state, state.error) == ("failed", check.CREDENTIAL_REFUSED)
    world.running(src, "sc_2")
    world.token_error = recording.CredentialRefused("invalid_grant", status=400)
    state, _ = world.check_slice(src)
    assert (state.state, state.error) == ("failed", check.CREDENTIAL_REFUSED)


def test_a_meeting_hidden_from_the_credential_makes_a_404_unknown(world: World) -> None:
    src = world.source("board", ids=(MEETING, "91234567890"))
    world.instances["91234567890"] = recording.CredentialRefused("not yours", status=403)
    world.transcript(src, "zoom://board/1", answer="not_found", meeting_id="91234567890")
    world.transcript(src, "zoom://board/2", answer="not_found")
    world.running(src)
    world.check_slice(src)
    assert world.missing("sc_1") == ["zoom://board/2"]


def test_a_present_transcript_past_the_listing_window_is_not_missing(world: World) -> None:
    src = world.source("board")
    world.transcript(src, "zoom://board/1", days_old=400, answer="present")
    world.running(src)
    state, _ = world.check_slice(src)
    assert state.missing_at_store == 0 and world.candidates == []


def test_a_slice_is_paced_and_stops_when_its_share_ends(world: World) -> None:
    src = world.source("board")
    world.transcripts(src, 40)
    world.running(src)
    state, _ = world.check_slice(src, seconds=5.0)
    times = [t for t, *_ in world.requests]
    assert all(b - a >= PACE_S for a, b in zip(times, times[1:], strict=False))
    # 5 s at 2 a second: the token, the listing and 8 recordings
    assert len(world.requests) == 10 and state.checked == 8
    assert state.state == "running" and state.cursor == "zoom://board/00007"
    world.put(src, state)
    resumed, _ = world.check_slice(src)
    assert resumed.state == "done" and resumed.checked == 40
    assert world.asked()[8][2] == "recording:u00008board"


def test_a_check_replaced_meanwhile_keeps_the_new_one_and_cancels_the_old(
    world: World,
) -> None:
    src = world.source("board")
    world.transcript(src, "zoom://board/1", answer="not_found")
    world.running(src, "sc_old")
    fresh = replace(world.state(src), check_id="sc_new", started_at=NOW)
    world.before["u1board"] = lambda: world.put(src, fresh)
    tally = world.lane(src, seconds=100)
    assert world.state(src).check_id == "sc_new" and world.state(src).state == "running"
    assert world.cancelled == ["sc_old"] and tally.checked == 1


def test_a_checks_first_slice_cancels_the_check_it_replaced_before_recording(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = world.source("board")
    world.transcript(src, "zoom://board/1", answer="not_found")
    world.running(src, replaces="sc_old")
    seen: list[list[str]] = []
    real = document_removals.record_candidates

    async def record(org: str, ns: str, uris: Any, **kw: Any) -> int:
        seen.append(list(world.cancelled))
        return await real(org, ns, uris, **kw)

    monkeypatch.setattr(document_removals, "record_candidates", record)
    world.lane(src, seconds=100)
    assert seen == [["sc_old"]] and world.missing("sc_1") == ["zoom://board/1"]
    assert world.state(src).replaces == "" and world.state(src).state == "done"


def test_a_failed_cancel_leaves_the_replaced_check_for_the_next_slice(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = world.source("board")
    world.transcript(src, "zoom://board/1", answer="not_found")
    world.running(src, replaces="sc_old")

    async def down(*_: Any, **__: Any) -> int:
        raise RuntimeError("ClickHouse is away")

    monkeypatch.setattr(document_removals, "cancel_candidates", down)
    tally, ctx = world.pass_()
    assert world.state(src).replaces == "sc_old" and world.asked() == []
    assert ctx.count == 1 and not ctx.behind and not tally.behind  # the retry wait, not 15 s


def test_a_slice_that_changes_nothing_writes_nothing(world: World) -> None:
    src = world.source("board")
    world.transcripts(src, 3)
    world.running(src)
    tally = world.lane(src, seconds=0.2)  # the token, then the slice's time is out
    assert world.writes == 0 and world.state(src).checked == 0 and tally.behind


# ---- follow sweeps -------------------------------------------------------------------


def test_a_sweep_records_missing_under_the_sources_follow_id(world: World) -> None:
    src = world.source("board")
    world.transcript(src, "zoom://board/1", days_old=3, answer="not_found")
    world.transcript(src, "zoom://board/2", days_old=90, answer="no_transcript")
    world.follow(src)
    state, _ = world.follow_slice(src)
    follow = check.follow_change_id(src.source_id)
    assert follow == f"follow_store:{src.source_id}"
    # the recent sweep finds the first, the sweep over all finds both
    assert world.missing(follow) == ["zoom://board/1", "zoom://board/1", "zoom://board/2"]
    assert set(world.verdicts) == {("follow", "missing")}
    assert state.recent == Sweep("", NOW) and state.all == Sweep("", NOW)
    assert state.state == "none"  # a sweep never moves the check


# Fails when a sweep that records after `follow_store: false` cancelled the follow id
# leaves those records open, which hide their addresses from the next check.
@pytest.mark.parametrize("turned_off", [False, True])
def test_a_sweep_that_outlives_its_follow_cancels_what_it_recorded(
    world: World, monkeypatch: pytest.MonkeyPatch, turned_off: bool
) -> None:
    src = world.source("board")
    world.transcript(src, "zoom://board/1", days_old=3, answer="not_found")
    world.follow(src)
    follow = check.follow_change_id(src.source_id)

    def follow_off() -> None:  # the op writes the controls, then cancels, mid-slice
        world.following.clear()
        world.cancelled.append(follow)

    if turned_off:
        world.before["u1board"] = follow_off
    cancels_seen: list[int] = []
    real = document_removals.record_candidates

    async def record(org: str, ns: str, uris: Any, **kw: Any) -> int:
        cancels_seen.append(len(world.cancelled))
        return await real(org, ns, uris, **kw)

    monkeypatch.setattr(document_removals, "record_candidates", record)
    world.lane(src, seconds=100)
    assert world.missing(follow) == ["zoom://board/1", "zoom://board/1"]  # recent, then all
    if turned_off:  # recorded after the op's cancel, then cancelled by the slice
        assert cancels_seen == [1, 1] and world.cancelled == [follow, follow]
    else:
        assert world.cancelled == []


# Fails when only a sweep that saved checks the controls again: its records are written
# before the save raises.
def test_a_failed_sweep_that_outlives_its_follow_cancels_what_it_recorded(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = world.source("board")
    world.transcript(src, "zoom://board/1", days_old=3, answer="not_found")
    world.follow(src)
    follow = check.follow_change_id(src.source_id)

    def follow_off() -> None:
        world.following.clear()
        world.cancelled.append(follow)

    async def down(*_: Any, **__: Any) -> None:
        raise RuntimeError("ClickHouse down")

    world.before["u1board"] = follow_off
    monkeypatch.setattr(check_store, "write_checks", down)
    _, ctx = world.pass_()
    assert world.missing(follow) == ["zoom://board/1", "zoom://board/1"]
    assert world.cancelled == [follow, follow] and ctx.failures


def test_sweeps_resume_from_their_cursors_and_restart_after_their_interval(
    world: World,
) -> None:
    src = world.source("board")
    world.transcripts(src, 12, days_old=3)
    world.follow(src)
    state, _ = world.follow_slice(src, seconds=4.0)  # token, listing, 6 recordings
    assert state.recent == Sweep("zoom://board/00005", NOW) and state.all == Sweep()
    world.put(src, state)
    state, _ = world.follow_slice(src)
    assert state.recent == Sweep("", NOW) and state.all == Sweep("", NOW)
    world.put(src, state)
    calls = len(world.requests)
    state, _ = world.follow_slice(src)
    assert len(world.requests) == calls  # nothing due
    world.now = NOW + timedelta(days=1)
    world.follow_slice(src)
    assert world.asked()[-1][2] == "recording:u00011board"
    # 6 + 18 before; then the recent sweep again, the weekly one not due
    assert len(world.asked()) == 24 + 12


def test_a_refused_follow_source_waits_an_hour(world: World) -> None:
    src = world.source("board")
    world.transcript(src, "zoom://board/1", days_old=3)
    world.follow(src)
    world.token_error = recording.CredentialRefused("no", status=401)
    state, tally = world.follow_slice(src)
    assert state.next_attempt_at == NOW + app.FOLLOW_WAIT and state.state == "none"
    assert tally.failed == 0


def test_a_refused_follow_source_leaves_the_pass_idle_and_unwritten(world: World) -> None:
    src = world.source("board")
    world.transcript(src, "zoom://board/1", days_old=3)
    world.follow(src)
    world.token_error = recording.CredentialRefused("no", status=401)
    tally, ctx = world.pass_()
    assert world.state(src).waits(NOW) and not tally.behind and not ctx.behind
    writes, calls = world.writes, len(world.requests)
    for _ in range(3):  # every pass of the hour it waits
        tally, ctx = world.pass_()
        assert ctx.idle and not ctx.behind and not tally.behind
    assert world.writes == writes and len(world.requests) == calls
    world.now = NOW + app.FOLLOW_WAIT
    world.token_error = None
    world.pass_()
    assert len(world.asked()) == 2  # the recent sweep, then the one over all


def test_a_server_error_on_the_listing_waits_a_minute_and_is_not_left_work(
    world: World,
) -> None:
    src = world.source("board")
    world.transcript(src, "zoom://board/1", answer="not_found")
    world.running(src)
    world.instances[MEETING] = recording.VendorError("down", status=502)
    tally, ctx = world.pass_()
    state = world.state(src)
    assert state.state == "running" and state.next_attempt_at == NOW + app.STORE_WAIT
    assert not tally.behind and not ctx.behind and world.asked() == []
    world.instances[MEETING] = []
    world.now = NOW + app.STORE_WAIT
    world.pass_()
    assert world.state(src).state == "done" and world.missing("sc_1") == ["zoom://board/1"]


@pytest.mark.parametrize("where", ["token", "listing", "recording"])
def test_a_credential_made_to_wait_sends_nothing_for_its_other_sources(
    world: World, where: str
) -> None:
    a = world.source("a", n=1)
    b = world.source("b", n=2)
    world.transcript(a, "zoom://a/1", answer="present")
    world.transcripts(b, 3)
    world.running(a, "sc_a")
    world.running(b, "sc_b")
    limited = recording.RateLimited("slow", status=429)
    if where == "token":
        world.token_error = limited
    elif where == "listing":
        world.instances[MEETING] = recording.VendorError("down", status=502)
    else:
        world.answers["u1a"] = limited
    tally = world.lane(a, b, seconds=40.0)
    # a's own requests only: the token, the listing, the recording, up to the limited one
    assert len(world.requests) == {"token": 1, "listing": 2, "recording": 3}[where]
    assert not tally.behind
    for src in (a, b):
        state = world.state(src)
        assert state.state == "running" and state.next_attempt_at == NOW + app.STORE_WAIT


# ---- lanes and the pass --------------------------------------------------------------


def test_two_checks_on_two_credentials_advance_side_by_side(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "MAX_PASS_SECONDS", 10.0)
    a = world.source("a", n=1, cred="cred-a")
    b = world.source("b", n=2, cred="cred-b")
    world.transcripts(a, 50)
    world.transcripts(b, 50)
    world.running(a)
    world.running(b)
    tally, _ = world.pass_()
    ta = [t for t, *_ in world.asked("cred-a")]
    tb = [t for t, *_ in world.asked("cred-b")]
    assert ta and tb and ta[0] < tb[-1] and tb[0] < ta[-1]  # the lanes overlap
    assert abs(len(ta) - len(tb)) <= 1 and tally.checked == len(ta) + len(tb)


def test_two_checks_on_one_credential_share_it_and_a_follow_source_keeps_its_floor(
    world: World,
) -> None:
    a = world.source("a", n=1)
    b = world.source("b", n=2)
    f = world.source("f", n=3)
    for src in (a, b, f):
        world.transcripts(src, 200, days_old=3)
    world.running(a, "sc_a")
    world.running(b, "sc_b")
    world.follow(f)
    world.lane(a, b, f, seconds=40.0)
    by = {s: len([r for r in world.asked() if r[2].endswith(s)]) for s in ("a", "b", "f")}
    assert abs(by["a"] - by["b"]) <= 2
    assert by["f"] >= FOLLOW_FLOOR * 40 / PACE_S - 3


def test_a_check_that_ends_early_hands_its_time_on(world: World) -> None:
    a = world.source("a", n=1)
    b = world.source("b", n=2)
    world.transcripts(a, 2)
    world.transcripts(b, 200)
    world.running(a, "sc_a")
    world.running(b, "sc_b")
    world.lane(a, b, seconds=40.0)
    assert world.state(a).state == "done"
    assert len([r for r in world.asked() if r[2].endswith("b")]) > 40


def test_more_credentials_than_lanes_leave_the_rest_first_for_the_next_pass(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "MAX_PASS_SECONDS", 2.0)
    srcs = [world.source(f"s{i:02}", n=i, cred=f"cred-{i:02}") for i in range(check.LANES + 1)]
    for src in srcs:
        world.transcripts(src, 3)
        world.running(src)
    tally, ctx = world.pass_()
    left = srcs[check.LANES]  # lanes go by their first source's id, never the pace key
    served = {r[1] for r in world.requests}
    assert len(served) == check.LANES and ctx.cursor == left.source_id
    assert tally.behind and ctx.behind and ctx.behind_despite_failures
    assert world.creds[left.name] not in served
    world.requests.clear()
    world.pass_(cursor=ctx.cursor)
    assert world.creds[left.name] in {r[1] for r in world.requests}


@pytest.mark.parametrize("moved", ["first_source_gone", "earlier_source_joined"])
def test_a_left_out_lane_whose_first_source_changed_goes_first_next_pass(
    world: World, monkeypatch: pytest.MonkeyPatch, moved: str
) -> None:
    monkeypatch.setattr(app, "MAX_PASS_SECONDS", 2.0)
    for i in range(check.LANES):
        world.source(f"s{i:02}", n=100 + i, cred=f"cred-{i:02}")
    first = world.source("t-first", n=200, cred="cred-left")
    world.source("t-second", n=201, cred="cred-left")
    for src in world.sources:
        world.transcripts(src, 3)
        world.running(src)
    _, ctx = world.pass_()
    assert ctx.cursor == first.source_id and "cred-left" not in {r[1] for r in world.requests}
    if moved == "first_source_gone":  # the lane is named by its next source now
        world.sources.remove(first)
    else:  # a source that sorts first by name renames the lane with an id before the cursor
        joined = world.source("a-joined", n=150, cred="cred-left")
        world.transcripts(joined, 3)
        world.running(joined)
    world.requests.clear()
    world.pass_(cursor=ctx.cursor)
    assert "cred-left" in {r[1] for r in world.requests}


def test_a_pass_that_finishes_is_not_behind_and_counts_what_it_did(world: World) -> None:
    src = world.source("board")
    world.transcript(src, "zoom://board/1", answer="not_found")
    world.running(src)
    tally, ctx = world.pass_()
    assert not ctx.behind and ctx.public_counts == {"checked": 1, "missing": 1, "failed": 0}
    assert (tally.checked, tally.missing) == (1, 1)
    _, idle = world.pass_()
    assert idle.idle and not idle.behind


def test_the_worker_row_names_its_behind_interval_and_its_pass_bound() -> None:
    row = next(r for r in registry._WORKERS if r.name == app.WORKER)
    assert row.behind_interval == "knowledge_store_check_behind_interval_seconds"
    assert row.max_pass_attr == "MAX_PASS_SECONDS"
    from server.knowledge.workers import store_check as shim

    assert shim.MAX_PASS_SECONDS == app.MAX_PASS_SECONDS == 240.0


def test_discovery_leaves_out_refused_orgs_and_everything_while_unknown(world: World) -> None:
    src = world.source("board")
    world.running(src)
    other = world.source("calls", n=2)
    world.follow(other)
    world.rows[(ORG, NS, "gone")] = StoredCheck(sid(9), "")
    assert asyncio.run(app.due_sources(refused=None)) == app.Found([], [])
    assert asyncio.run(app.due_sources(refused=["acme"])) == app.Found([], [])
    found = asyncio.run(app.due_sources(refused=[]))
    assert [r.name for r in found.orphans] == ["gone"]
    assert [(d.src.name, d.state.state, d.follows) for d in found.due] == [
        ("board", "running", False),
        ("calls", "none", True),
    ]


def test_discovery_skips_a_follow_row_of_another_source_id_and_unserved_sources(
    world: World,
) -> None:
    src = world.source("board")
    world.following.add((ORG, NS, "board", sid(99)))
    gdrive = replace(world.source("drive", n=2), kind="gdrive")
    world.sources[-1] = gdrive
    world.running(gdrive)
    world.put(src, replace(CheckState(), state="done", check_id="sc_1"))
    assert asyncio.run(app.due_sources(refused=[])) == app.Found([], [])


def test_a_lane_skips_a_source_whose_org_takes_no_work(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = world.source("board")
    world.transcripts(src, 2)
    world.running(src)
    dues = asyncio.run(app.due_sources(refused=[])).due
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: False)
    tally = world.clock.run(app.run_lane(dues, world.clock.now + 100, refused=[]))
    assert world.requests == [] and tally.checked == 0


# ---- a state row no active source holds ----------------------------------------------


def _orphan(world: World, name: str, n: int, **state: Any) -> StoredCheck:
    """The row a removal by a build without the store check leaves for source id sid(n)."""
    row = StoredCheck(sid(n), check.encode(CheckState(**state)))
    world.rows[(ORG, NS, name)] = row
    return row


# Fails when a row a removal left keeps its candidates open: they hide their addresses
# from a later check's records and from the follow sweeps.
def test_a_row_no_active_source_holds_has_its_candidates_cancelled_and_is_emptied(
    world: World,
) -> None:
    _orphan(world, "old-calls", 7, state="done", check_id="sc_7", replaces="sc_6")
    tally, ctx = world.pass_()
    assert world.cancelled == [check.follow_change_id(sid(7)), "sc_7", "sc_6"]
    assert world.rows[(ORG, NS, "old-calls")] == StoredCheck("", "")
    assert not tally.behind and not ctx.behind
    world.cancelled.clear()
    world.pass_()
    assert world.cancelled == []  # an emptied row names no source id


def test_a_source_added_again_under_the_name_waits_until_the_row_is_settled(
    world: World,
) -> None:
    _orphan(world, "board", 1, state="running", check_id="sc_1")
    src = world.source("board", n=2)
    world.transcript(src, "zoom://board/1", days_old=3, answer="not_found")
    world.follow(src)
    world.busy.add(check.check_lease_name(ORG, NS, "board"))
    tally, _ = world.pass_()
    assert world.requests == [] and world.cancelled == [] and tally.behind
    world.busy.clear()
    world.pass_()
    assert world.cancelled == [check.follow_change_id(sid(1)), "sc_1"]
    assert world.rows[(ORG, NS, "board")].source_id == sid(2)
    assert world.missing(check.follow_change_id(sid(2))) == ["zoom://board/1"] * 2


def test_an_orphan_row_written_meanwhile_or_of_a_retired_namespace_stays(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    retired = StoredCheck(sid(8), check.encode(CheckState(state="done", check_id="sc_8")))
    world.rows[(ORG, "retired", "calls")] = retired
    world.inactive.add((ORG, "retired"))
    _orphan(world, "old-calls", 7, state="done", check_id="sc_7")
    moved = StoredCheck(sid(7), check.encode(CheckState(state="done", check_id="sc_9")))
    real = document_removals.cancel_candidates

    async def cancel(org: str, ns: str, change_id: str) -> int:
        world.rows[(ORG, NS, "old-calls")] = moved  # a slice still running saved
        return await real(org, ns, change_id)

    monkeypatch.setattr(document_removals, "cancel_candidates", cancel)
    world.pass_()
    assert world.rows[(ORG, NS, "old-calls")] == moved  # the next pass settles it
    assert world.rows[(ORG, "retired", "calls")] == retired
    assert "sc_8" not in world.cancelled


# ---- the state row and its wire form -------------------------------------------------


def test_a_done_check_is_usable_for_seven_days_then_stale() -> None:
    done = CheckState(state="done", check_id="sc_1", finished_at=NOW, checked=3, total=3)
    assert app.view(done, NOW).usable_until == NOW + timedelta(days=7)
    assert app.view(done, NOW + timedelta(days=6)).state == "done"
    stale = app.view(done, NOW + timedelta(days=8))
    assert stale.state == "stale" and stale.usable_until == NOW + timedelta(days=7)
    assert app.view(CheckState(), NOW).state == "none"


def test_the_row_round_trips_and_a_bad_one_reads_failed_never_done() -> None:
    state = CheckState(
        state="running",
        check_id="sc_1",
        checked=4,
        total=9,
        started_at=NOW,
        cursor="zoom://x/4",
        retry=("zoom://x/2",),
        next_attempt_at=NOW,
        recent=Sweep("zoom://x/1", NOW),
    )
    assert check.decode(sid(1), check.encode(state), source_id=sid(1)) == state
    assert check.decode(sid(2), check.encode(state), source_id=sid(1)) == CheckState()
    for bad in ("{", "[]", '{"state": "done", "checked": -1}', '{"state": "finished"}'):
        read = check.decode(sid(1), bad, source_id=sid(1))
        assert (read.state, read.error) == ("failed", check.UNREADABLE)
    assert check.decode(sid(1), "", source_id=sid(1)) == CheckState()


def test_a_slice_writes_the_check_only_while_it_is_still_the_one_it_ran() -> None:
    ran = CheckState(state="running", check_id="sc_1", started_at=NOW)
    after = replace(ran, checked=5, recent=Sweep("zoom://x/9", NOW))
    assert check.merged(ran, ran, after) == after
    other = CheckState(state="running", check_id="sc_2", started_at=NOW)
    out = check.merged(other, ran, after)
    assert out.check_id == "sc_2" and out.checked == 0 and out.recent == after.recent


def test_a_new_check_keeps_the_sweeps_and_the_wait() -> None:
    old = CheckState(
        state="done",
        check_id="sc_1",
        checked=3,
        missing_at_store=2,
        finished_at=NOW,
        recent=Sweep("", NOW),
        next_attempt_at=NOW,
    )
    new = check.started(old, "sc_2", 10, NOW)
    assert (new.state, new.check_id, new.checked, new.total, new.missing_at_store) == (
        "running",
        "sc_2",
        0,
        10,
        0,
    )
    assert new.recent == old.recent and new.next_attempt_at == NOW and new.finished_at is None


def test_shares_hand_time_on_and_the_follow_floor_is_left_while_a_sweep_is_due() -> None:
    assert check.share_until(0.0, 90.0, 3) == 30.0
    assert check.share_until(80.0, 90.0, 1) == 90.0
    assert check.checks_end(0.0, 100.0, follow_due=True) == 75.0
    assert check.checks_end(0.0, 100.0, follow_due=False) == 100.0


def test_the_pace_key_is_per_credential_and_never_the_credential() -> None:
    a = KnowledgeSource(org=ORG, namespace=NS, name="a", kind="recording", source_id=sid(1))
    b = replace(a, name="b", source_id=sid(2))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(source_ops, "credential_of", lambda src, warn=True: "secret-json")
        ka, kb = app.pace_key(a), app.pace_key(b)
    assert ka == kb and len(ka) == 16 and "secret" not in ka
