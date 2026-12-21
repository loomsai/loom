"""The `knowledge_store_check` worker: asks Zoom about each stored transcript of a
recording source whose store check runs or which follows the store
(docs/architecture/source-governance.md, "Follow-the-store").

Only positive evidence counts: a transcript is missing at the store when Zoom answers it
has no transcript or no recording for the instance while it still shows the meeting
series to the source's credential. A refusal, a rate limit, a server error or absence
from a listing window is never a deletion.

A check writes a `candidate` removal record (cause `store_deleted`) for each missing
transcript under its check id; an admin then turns follow-the-store on against them
(`knowledge.source.set_retention`). A following source is swept again, its recent
transcripts every day and all of them every week, and its missing ones get candidates
under `follow_change_id`, which the governance worker removes at its next pass. This
worker never deletes and never takes the sync turn's lease. A state row that no active
source holds any more (a removal by a build without the store check, or a slice that
saved after its source was removed) has its candidates cancelled and is emptied.

Requests are paced per credential (Zoom limits per account): one lane per credential, up
to LANES lanes side by side in one pass, the rest taking turns from the pass cursor. Each
request also draws from the source's upstream budget, shared with its sync turns.
Inside a lane the running checks share its time first, oldest first; while a follow
source of the lane has a sweep due, FOLLOW_FLOOR of the time is left to the sweeps. A
slice that ends early hands its time on.
"""

from __future__ import annotations

import asyncio
import bisect
import hashlib
import logging
import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from server.clients import recording
from server.core import leases, org_registry
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.knowledge.api.models_sources import StoreCheck
from server.knowledge.app import document_removals, source_draw
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import sources as domain
from server.knowledge.domain import store_check as check
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.domain.store_check import (
    FOLLOW_ALL_EVERY,
    FOLLOW_RECENT,
    FOLLOW_RECENT_EVERY,
    LANES,
    PACE_S,
    RETRY_RECORDED,
    CheckState,
    Sweep,
)
from server.knowledge.store import source_controls as store_controls
from server.knowledge.store import sources as store
from server.knowledge.store import store_check as check_store
from server.knowledge.store.store_check import CheckRow, StoredCheck, Transcript
from server.llm import customer
from server.observability import metrics
from server.workers import pass_context
from server.workers.status import set_worker_identity

log = logging.getLogger(__name__)

WORKER = "knowledge_store_check"
MAX_PASS_SECONDS = 240.0  # not a setting: within the 300 s cadence
LANE_SHARE = 0.8  # not a setting: lanes stop asking at this share of the pass deadline
# not a setting: how long a credential waits after the store limited its rate or failed to
# answer its token or listing request
STORE_WAIT = timedelta(seconds=60)
# not a setting: how long a following source waits after the store refused its credential
# or showed none of its meetings (a check fails instead)
FOLLOW_WAIT = timedelta(hours=1)
LEASE_TTL_S = 120.0  # not a setting: the shape of every per-source lease
NO_CREDENTIAL = "Loom couldn't open this source's stored credential: rotate it."

# The clock and the wait every pacer uses; tests replace both.
_clock = time.monotonic
_sleep = asyncio.sleep


class Due(NamedTuple):
    src: KnowledgeSource
    state: CheckState  # as discovery read it; a slice reads it again under its lease
    follows: bool  # the source's controls follow the store


class Found(NamedTuple):
    due: list[Due]
    orphans: list[CheckRow]  # state rows of a source id no active source holds


@dataclass(slots=True)
class Tally:
    checked: int = 0  # stored transcripts whose store answer became a verdict
    missing: int = 0
    failed: int = 0  # checks that failed this pass
    behind: bool = False  # a check or a due sweep is left unfinished

    def add(self, other: Tally) -> None:
        self.checked += other.checked
        self.missing += other.missing
        self.failed += other.failed
        self.behind = self.behind or other.behind

    def counts(self) -> dict[str, int]:
        return {"checked": self.checked, "missing": self.missing, "failed": self.failed}


class Pacer:
    """One request every PACE_S for one credential."""

    def __init__(self) -> None:
        self._next = 0.0

    async def wait(self, until: float) -> bool:
        """Wait for the next request's turn; False, without waiting, when it comes at or
        past `until`."""
        now = _clock()
        at = max(now, self._next)
        if at >= until:
            return False
        if at > now:
            await _sleep(at - now)
        self._next = at + PACE_S
        return True


@dataclass(slots=True)
class Lane:
    """The sources of one credential: one pacer, one store session, and the wait the store
    set the credential, which every later slice of the lane takes without asking."""

    pacer: Pacer = field(default_factory=Pacer)
    token: str = ""
    waits_until: datetime | None = None


def pace_key(src: KnowledgeSource) -> str:
    """The first 16 hex of the SHA-256 of the source's credential: one lane per
    credential. A credential that no longer opens is a lane of its own."""
    credential = source_ops.credential_of(src, warn=False)
    material = f"credential:{credential}" if credential else f"source:{src.source_id}"
    return hashlib.sha256(material.encode()).hexdigest()[:16]


# ======================================================================================
# The pass
# ======================================================================================


async def run_once() -> Tally:
    """One pass: the sources with checking to do, one lane per credential, at most LANES
    lanes side by side; the rest take turns from the pass cursor."""
    stop_at = _clock() + MAX_PASS_SECONDS * LANE_SHARE
    tally = Tally()
    try:
        refused = await org_registry.work_refused()
        found = await due_sources(refused=refused)
        # A source added again under an orphan's name waits until the orphan is settled,
        # since its slice's save would write over the ids that row holds.
        left = await settle_orphans(found.orphans, stop_at)
        tally.behind = bool(left)
        by_key: dict[str, list[Due]] = {}
        for due in found.due:
            if _key(due.src) not in left:
                by_key.setdefault(pace_key(due.src), []).append(due)
        lanes = _from_cursor(sorted(by_key.values(), key=_lane_name), pass_context.resume_cursor())
        if len(lanes) > LANES:
            pass_context.set_cursor(_lane_name(lanes[LANES]))
            tally.behind = True
        for result in await asyncio.gather(
            *(run_lane(dues, stop_at, refused=refused) for dues in lanes[:LANES])
        ):
            tally.add(result)
        pass_context.check_stop()
    finally:
        pass_context.public_counts(**tally.counts())
    if tally.behind:
        # One source's failure is caught and noted: it must not stretch the behind wait.
        pass_context.mark_behind(despite_failures=True)
    elif not any(tally.counts().values()):
        pass_context.mark_idle()
    return tally


def _lane_name(dues: list[Due]) -> str:
    """A lane's name in the pass cursor: the id of its first source (discovery's order), so
    nothing derived from a credential leaves memory."""
    return dues[0].src.source_id


def _from_cursor(lanes: list[list[Due]], cursor: str) -> list[list[Due]]:
    """The lanes, sorted by name, from the one that holds the cursor's source, else from
    the first named after it: a lane whose first source changed since keeps its turn."""
    start = next(
        (i for i, dues in enumerate(lanes) if any(d.src.source_id == cursor for d in dues)),
        bisect.bisect_left(lanes, cursor, key=_lane_name),
    )
    return lanes[start:] + lanes[:start]


def _key(src: KnowledgeSource) -> tuple[str, str, str]:
    return (src.org, src.namespace, src.name)


async def due_sources(*, refused: Collection[str] | None) -> Found:
    """Served recording sources with a running check or follow-the-store on, each with
    its decoded state, and the state rows no active source holds: none of an org in
    `refused`, none at all when `refused` is None. Three deployment-wide statements."""
    if refused is None:
        return Found([], [])
    following = await store_controls.following_sources()
    rows = await check_store.check_rows()
    active = await store.all_active_sources()
    holder = {_key(s): s.source_id for s in active}
    found = {
        _key(s): s
        for s in active
        if s.kind == "recording" and domain.served(s) and org_registry.takes_work(s.org, refused)
    }
    follows = {
        (org, ns, name)
        for org, ns, name, sid in following
        if (src := found.get((org, ns, name))) is not None and src.source_id == sid
    }
    states: dict[tuple[str, str, str], CheckState] = {}
    orphans: list[CheckRow] = []
    for r in rows:
        key = (r.org, r.namespace, r.name)
        if holder.get(key) != r.stored.source_id:
            if org_registry.takes_work(r.org, refused):
                orphans.append(r)
        elif key in found:
            states[key] = check.decode(
                r.stored.source_id, r.stored.detail, source_id=found[key].source_id
            )
    out: list[Due] = []
    for key, src in sorted(found.items()):
        state = states.get(key, CheckState())
        if state.state == "running" or key in follows:
            out.append(Due(src, state, key in follows))
    return Found(out, orphans)


async def settle_orphans(rows: Sequence[CheckRow], stop_at: float) -> set[tuple[str, str, str]]:
    """Each state row no active source holds, of an active namespace: its candidates
    cancelled (`check.left_open`), then the row emptied unless it changed meanwhile.
    Answers the keys left for the next pass; one more statement when there are any."""
    if not rows:
        return set()
    inactive = await store.inactive_namespaces(sorted({(r.org, r.namespace) for r in rows}))
    left: set[tuple[str, str, str]] = set()
    for row in rows:
        key = (row.org, row.namespace, row.name)
        if (row.org, row.namespace) in inactive:
            continue
        if pass_context.stop_requested() or _clock() >= stop_at:
            left.add(key)
            continue
        try:
            await _settle_orphan(row)
        except (leases.LeaseBusy, leases.LeaseLost):
            left.add(key)
        except Exception as e:  # noqa: BLE001 — one orphan row must not stop the pass
            pass_context.note_failure(e, "store check orphan")
            left.add(key)
    return left


async def _settle_orphan(row: CheckRow) -> None:
    """Under the row's store-check lease, so no slice of its name runs meanwhile: its
    candidates cancelled outside the sources lease (paged), then the row read again and
    emptied under it."""
    org, ns, name = row.org, row.namespace, row.name
    async with leases.cluster_lease(check.check_lease_name(org, ns, name), ttl_s=LEASE_TTL_S):
        set_worker_identity(WORKER, org=org, namespace=ns)
        pass_context.set_namespace(ns)
        for change_id in check.left_open(row.stored.source_id, row.stored.detail):
            await document_removals.cancel_candidates(org, ns, change_id)
        async with source_ops.sources_lease(org, ns):
            with sequential_reads():
                now = (await check_store.read_checks(org, ns, [name])).get(name)
            if now == row.stored:
                await check_store.write_checks(org, ns, {name: StoredCheck("", "")})


def _sweep_due(state: CheckState, now: datetime) -> bool:
    return state.recent.due(now, FOLLOW_RECENT_EVERY) or state.all.due(now, FOLLOW_ALL_EVERY)


async def run_lane(
    sources: Sequence[Due], stop_at: float, *, refused: Collection[str] | None
) -> Tally:
    """The slices of one credential's sources until `stop_at`: running checks first,
    oldest first, each an equal share of the checks' time, which leaves FOLLOW_FLOOR of
    the lane to the follow sources while one of them has a sweep due; the follow sources
    share the rest. Each source only while `org_registry.takes_work` says its org may
    be served. A source the store made wait has no slice and is not left work: the
    first pass after its wait takes it up. Once a slice makes the credential wait, the
    lane's later slices write the same wait without asking the store."""
    lane = Lane()
    tally = Tally()
    now = utc_now()
    ready = [d for d in sources if not d.state.waits(now)]
    running = sorted(
        (d for d in ready if d.state.state == "running"),
        key=lambda d: (d.state.started_at or now, d.src.name),
    )
    sweeping = [d for d in ready if d.follows and _sweep_due(d.state, now)]
    end = check.checks_end(_clock(), stop_at, follow_due=bool(sweeping))
    for i, due in enumerate(running):
        if org_registry.takes_work(due.src.org, refused):
            until = check.share_until(_clock(), end, len(running) - i)
            await _slice(due.src, "check", lane, until, tally)
    for i, due in enumerate(sweeping):
        if org_registry.takes_work(due.src.org, refused):
            until = check.share_until(_clock(), stop_at, len(sweeping) - i)
            await _slice(due.src, "follow", lane, until, tally)
    return tally


async def _slice(src: KnowledgeSource, mode: str, lane: Lane, until: float, tally: Tally) -> None:
    """One source's check or sweep slice under its store-check lease, the state row read
    again under it and written back under the sources lease."""
    if pass_context.stop_requested() or _clock() >= until:
        tally.behind = True
        return
    try:
        async with leases.cluster_lease(
            check.check_lease_name(src.org, src.namespace, src.name), ttl_s=LEASE_TTL_S
        ):
            # The store's calls draw from the source's budget until the slice ends.
            with (
                customer.for_org(src.org, namespace=src.namespace),
                source_draw.sync_scope(src, deadline=until, principal="store_check"),
            ):
                set_worker_identity(WORKER, org=src.org, namespace=src.namespace)
                pass_context.set_namespace(src.namespace)
                ran = await read_check(src)
                if mode == "check":
                    if ran.state != "running":
                        return  # finished, failed or replaced since discovery
                    after, part = await check_slice(src, ran, lane, until)
                    written = await save(src, ran, after) if after != ran else ran
                else:
                    try:
                        after, part = await follow_slice(src, ran, lane, until)
                        written = await save(src, ran, after) if after != ran else ran
                    finally:
                        await _cancel_unfollowed(src)
                if written.check_id != ran.check_id and ran.check_id:
                    # An op started another check meanwhile: what this slice wrote under the
                    # old id is never confirmed.
                    await document_removals.cancel_candidates(src.org, src.namespace, ran.check_id)
                tally.add(part)
                tally.behind = tally.behind or _left(written, mode, utc_now())
    except (leases.LeaseBusy, leases.LeaseLost):
        tally.behind = True
    except Exception as e:  # noqa: BLE001 — one source's failure must not stop the lane
        # Not left work: the noted failure takes the supervisor's retry wait, which backs off.
        pass_context.note_failure(e, "store check")


async def _cancel_unfollowed(src: KnowledgeSource) -> None:
    """After a follow slice, failed ones too (records are written before a later page or
    the save raises): when the source no longer follows, its follow candidates are
    cancelled. `follow_store: false` or a removal may have cancelled them before this
    slice's records were written, and nothing else is sure to cancel them later. One
    keyed statement; a removal writes the controls back under the nil id, which reads as
    not following."""
    with sequential_reads():
        rows = await store_controls.read_controls(src.org, src.namespace, [src.name])
    row = rows.get(src.name)
    if row is None or str(row["source_id"]) != src.source_id or not row["follow_store"]:
        await document_removals.cancel_candidates(
            src.org, src.namespace, check.follow_change_id(src.source_id)
        )


def _left(state: CheckState, mode: str, now: datetime) -> bool:
    """Whether the source has work the next pass can do at once."""
    if state.waits(now):
        return False
    if mode == "check":
        return state.state == "running"
    return _sweep_due(state, now)


# ======================================================================================
# The state row
# ======================================================================================


async def read_row(src: KnowledgeSource) -> StoredCheck | None:
    """The source's state row as stored, whatever source id it was written for: one keyed
    statement."""
    with sequential_reads():
        return (await check_store.read_checks(src.org, src.namespace, [src.name])).get(src.name)


def decoded(row: StoredCheck | None, src: KnowledgeSource) -> CheckState:
    """The source's check state from its row; `none` for no row or one of another id."""
    return check.decode(row.source_id, row.detail, source_id=src.source_id) if row else CheckState()


async def read_check(src: KnowledgeSource) -> CheckState:
    """The source's check state: one keyed statement."""
    return decoded(await read_row(src), src)


async def save(src: KnowledgeSource, ran: CheckState, after: CheckState) -> CheckState:
    """Under the sources lease: the row read again and `after` merged over it
    (`check.merged`), then written. Answers what was written."""
    async with source_ops.sources_lease(src.org, src.namespace):
        stored = await read_check(src)
        out = check.merged(stored, ran, after)
        await check_store.write_checks(
            src.org, src.namespace, {src.name: StoredCheck(src.source_id, check.encode(out))}
        )
    return out


def view(state: CheckState, now: datetime) -> StoreCheck:
    """The wire form, `stale` computed now."""
    return StoreCheck(
        state=state.shown(now),
        check_id=state.check_id,
        checked=state.checked,
        total=max(state.total, state.checked),
        missing_at_store=state.missing_at_store,
        started_at=state.started_at,
        finished_at=state.finished_at,
        usable_until=state.usable_until(),
        error=state.error,
    )


# ======================================================================================
# The slices
# ======================================================================================


class _Stop(Exception):
    """The slice ends: its time is out, the store limited the rate, failed to answer the
    token or a listing, or refused the credential or every meeting, or the lane's
    credential waits already (`why`)."""

    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


TIME, RATE, REFUSED, NOTHING, UNKNOWN = "time", "rate", "refused", "nothing", "unknown"
WAIT = "wait"


@dataclass(slots=True)
class _Series:
    """Which meetings the store shows to the credential: the configured ones, read when a
    slice opens, and any other a stored transcript names, read when first asked about."""

    ids: tuple[str, ...]  # the configured meeting ids
    visible: dict[str, bool]  # a meeting id → shown (200) or not (404, 403)
    by_uuid: dict[str, str]  # an instance uuid from the listings → its meeting id

    def meeting_of(self, t: Transcript) -> str:
        """A stored transcript's meeting id: from its metadata or listing title, else the
        listings, else the one configured id; '' when none says."""
        found = domain.meeting_id_of({"source_meeting_id": t.meeting_id}, t.title)
        return found or self.by_uuid.get(t.uuid) or (self.ids[0] if len(self.ids) == 1 else "")

    def every_configured_shown(self) -> bool:
        return all(self.visible[i] for i in self.ids)


async def _listing(lane: Lane, token: str, mid: str, until: float) -> list[dict[str, Any]] | None:
    """The instances of meeting `mid` the store lists to the credential; None when it does
    not show the meeting (404, or a 403 for that meeting). _Stop when the slice ends
    first, the store limited the rate, refused the credential, or did not answer: with no
    answer about the series no recording answer is evidence."""
    if pass_context.stop_requested() or not await lane.pacer.wait(until):
        raise _Stop(TIME)
    try:
        return await recording.zoom_instances(token, mid)
    except recording.NotFound:
        return None
    except recording.RateLimited:
        raise _Stop(RATE) from None
    except recording.CredentialRefused as e:
        if e.status != 403:
            raise _Stop(REFUSED) from None
        return None
    except recording.VendorError:
        raise _Stop(UNKNOWN) from None


async def _token(credential: str, lane: Lane, until: float) -> str:
    if lane.token:
        return lane.token
    if not await lane.pacer.wait(until):
        raise _Stop(TIME)
    try:
        session = await recording.zoom_token(credential)
    except recording.RateLimited:
        raise _Stop(RATE) from None
    except recording.CredentialRefused:
        raise _Stop(REFUSED) from None
    except recording.VendorError:
        raise _Stop(UNKNOWN) from None
    lane.token = session.token
    return lane.token


async def _series(src: KnowledgeSource, lane: Lane, token: str, until: float) -> _Series:
    """One instance listing per configured id; every id answered not shown → NOTHING."""
    ids = tuple(str(i) for i in src.config.get("ids") or [])
    visible: dict[str, bool] = {}
    by_uuid: dict[str, str] = {}
    for mid in ids:
        instances = await _listing(lane, token, mid, until)
        visible[mid] = instances is not None
        for m in instances or ():
            if isinstance(uuid := m.get("uuid"), str) and uuid:
                by_uuid.setdefault(uuid, mid)
    if not any(visible.values()):
        raise _Stop(NOTHING)
    return _Series(ids, visible, by_uuid)


RETRY = "retry"  # a server error: asked again once at the end of the check


@dataclass(slots=True)
class _Run:
    """One slice: its lane and session, the state as it moves, what it found."""

    src: KnowledgeSource
    credential: str  # the source's, as the slice opened it
    lane: Lane
    until: float
    mode: str  # check | follow
    change_id: str  # the candidates' change id: the check id, or follow_change_id
    state: CheckState
    tally: Tally = field(default_factory=Tally)
    missing: list[str] = field(default_factory=list)  # addresses, candidates not written yet
    token: str = ""
    series: _Series | None = None

    async def open(self) -> None:
        if self.lane.waits_until is not None:
            raise _Stop(WAIT)
        self.token = await _token(self.credential, self.lane, self.until)
        self.series = await _series(self.src, self.lane, self.token, self.until)

    async def shows(self, t: Transcript) -> bool:
        """Whether the store still shows the meeting of a stored transcript. A meeting the
        source no longer configures is listed once a slice; with no meeting id, shown only
        while every configured one is."""
        assert self.series is not None  # opened
        mid = self.series.meeting_of(t)
        if not mid:
            return self.series.every_configured_shown()
        if mid not in self.series.visible:
            listed = await _listing(self.lane, self.token, mid, self.until)
            self.series.visible[mid] = listed is not None
        return self.series.visible[mid]

    async def ask(self, t: Transcript) -> str:
        """present, missing, unknown, or RETRY; _Stop when the slice ends first."""
        assert self.series is not None  # opened
        if not recording.valid_uuid(t.uuid):
            return "unknown"  # no instance to ask about: no evidence
        if pass_context.stop_requested() or not await self.lane.pacer.wait(self.until):
            raise _Stop(TIME)
        try:
            answer = await recording.recording_state(self.token, t.uuid)
        except recording.RateLimited:
            raise _Stop(RATE) from None
        except recording.CredentialRefused as e:
            if e.status != 403:
                raise _Stop(REFUSED) from None
            return "unknown"  # this recording is not the credential's to read
        except recording.VendorError:
            return RETRY
        # Only an absence needs the series: a meeting outside the configured ones is listed
        # for it alone.
        shown = answer in check.ABSENT and await self.shows(t)
        return check.verdict(answer, series_visible=shown)

    def note(self, verdict: str, uri: str) -> None:
        metrics.record_store_check(mode=self.mode, verdict=verdict)
        self.tally.checked += 1
        if verdict == "missing":
            self.tally.missing += 1
            self.missing.append(uri)

    async def flush(self) -> None:
        """A candidate record for each missing transcript found since the last flush."""
        if not self.missing:
            return
        await document_removals.record_candidates(
            self.src.org,
            self.src.namespace,
            self.missing,
            cause="store_deleted",
            source=self.src,
            change_id=self.change_id,
            deletes_at=None,
            # The store answered each transcript missing when asked for it.
            decided=document_removals.decided_for(self.src, "lookup"),
        )
        if self.mode == "check":
            self.state = replace(
                self.state, missing_at_store=self.state.missing_at_store + len(self.missing)
            )
        self.missing = []

    def stop_slice(self, why: str) -> None:
        """The state after a slice the store or the clock ended."""
        now = utc_now()
        if why in (RATE, UNKNOWN, WAIT):
            self.lane.waits_until = self.lane.waits_until or now + STORE_WAIT
            self.state = replace(self.state, next_attempt_at=self.lane.waits_until)
        elif why in (REFUSED, NOTHING) and self.mode == "follow":
            self.state = replace(self.state, next_attempt_at=now + FOLLOW_WAIT)
        elif why in (REFUSED, NOTHING):
            error = check.CREDENTIAL_REFUSED if why == REFUSED else check.NOTHING_VISIBLE
            self.fail(error)

    def fail(self, error: str) -> None:
        self.state = replace(
            self.state, state="failed", error=error, finished_at=utc_now(), retry=()
        )
        self.tally.failed += 1


async def check_slice(
    src: KnowledgeSource, state: CheckState, lane: Lane, until: float
) -> tuple[CheckState, Tally]:
    """The check's stored transcripts after its cursor until `until`: a missing one gets a
    candidate record under the check id. At the end the retry list is asked once, then
    the check is done. Its first slice cancels the open candidates of the check it
    replaced, which would hide their addresses from its records."""
    if state.replaces:
        await document_removals.cancel_candidates(src.org, src.namespace, state.replaces)
        state = replace(state, replaces="")
    if state.waits(utc_now()):
        return state, Tally()
    credential = source_ops.credential_of(src, warn=False)
    run = _Run(src, credential, lane, until, "check", state.check_id, state)
    if not credential:
        run.fail(NO_CREDENTIAL)
        return run.state, run.tally
    tag = domain.source_tag(src.name)
    try:
        await run.open()
        while not run.state.swept:
            page = await check_store.stored_transcripts(
                src.org, src.namespace, tag, after=run.state.cursor, recent_after=None
            )
            try:
                for t in page:
                    verdict = await run.ask(t)
                    retry = run.state.retry
                    if verdict == RETRY and len(retry) < RETRY_RECORDED:
                        retry = (*retry, t.uri)
                    else:
                        run.note("unknown" if verdict == RETRY else verdict, t.uri)
                    run.state = replace(
                        run.state, cursor=t.uri, checked=run.state.checked + 1, retry=retry
                    )
            finally:
                await run.flush()
            if len(page) < check_store.PAGE:
                run.state = replace(run.state, swept=True)
        left = list(run.state.retry)
        try:
            for t in await check_store.transcripts_at(src.org, src.namespace, tag, left):
                verdict = await run.ask(t)
                run.note("unknown" if verdict == RETRY else verdict, t.uri)
                left.remove(t.uri)
                run.state = replace(run.state, retry=tuple(left))
        finally:
            await run.flush()
        run.state = replace(run.state, state="done", finished_at=utc_now(), cursor="", retry=())
    except _Stop as stop:
        run.stop_slice(stop.why)
    return run.state, run.tally


def _swept(state: CheckState, which: str, sweep: Sweep) -> CheckState:
    return replace(state, recent=sweep) if which == "recent" else replace(state, all=sweep)


async def follow_slice(
    src: KnowledgeSource, state: CheckState, lane: Lane, until: float
) -> tuple[CheckState, Tally]:
    """A following source's sweeps until `until`: the recent one (transcripts of the last
    FOLLOW_RECENT) when unfinished or started FOLLOW_RECENT_EVERY ago, then the one over
    every transcript with FOLLOW_ALL_EVERY. A missing transcript gets a candidate record
    under `follow_change_id`, which governance removes at its next pass."""
    now = utc_now()
    if state.waits(now) or not _sweep_due(state, now):
        return state, Tally()
    credential = source_ops.credential_of(src, warn=False)
    run = _Run(src, credential, lane, until, "follow", check.follow_change_id(src.source_id), state)
    if not credential:
        run.stop_slice(REFUSED)
        return run.state, run.tally
    tag = domain.source_tag(src.name)
    sweeps = (
        ("recent", FOLLOW_RECENT_EVERY, now - FOLLOW_RECENT),
        ("all", FOLLOW_ALL_EVERY, None),
    )
    try:
        await run.open()
        for which, every, recent_after in sweeps:
            sweep: Sweep = getattr(run.state, which)
            if not sweep.due(now, every):
                continue
            # A new round's start is written with its first answer, so a round the slice
            # ends before any stays due.
            started = sweep.started_at if sweep.cursor else now
            cursor = sweep.cursor
            while True:
                page = await check_store.stored_transcripts(
                    src.org, src.namespace, tag, after=cursor, recent_after=recent_after
                )
                try:
                    for t in page:
                        verdict = await run.ask(t)
                        run.note("unknown" if verdict == RETRY else verdict, t.uri)
                        cursor = t.uri
                        run.state = _swept(run.state, which, Sweep(cursor, started))
                finally:
                    await run.flush()
                if len(page) < check_store.PAGE:
                    run.state = _swept(run.state, which, Sweep("", started))
                    break
    except _Stop as stop:
        run.stop_slice(stop.why)
    return run.state, run.tally
