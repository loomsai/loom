"""The turn backfill (`discussion_turn_backfill`): gives each transcript an older build
wrote the turn map of its revision, never changing its text, title, metadata, chunks or
decisions (docs/architecture/discussion-contract.md, "Backfill").

A Zoom transcript is read again while the store has it and mapped only when its text
rendered again equals the stored text byte for byte, or, for one stored before every
transcript file was read, when its first file's render does: the map then describes the
stored text. One the store no longer has, or that renders other text now, reads
`section`; so does one whose read failed on MAX_ATTEMPTS passes. A Meet export is
mapped from its stored text: its time markers, or `section` when the text is not one
Loom recognizes. A map never names a person a speaker erasure kept out of the namespace
(`_suppressed_maps`).

Each source is handled under its sync turn's lease, so the sync and the backfill never
write one source at once, and its maps go in one insert. Its state (a cursor, the failed
passes of each revision, and the documents' highest version once nothing was left) is a
`loom.code_index_state` row: a settled source costs two keyed reads a pass. A pass whose
sources failed for most of the orgs it serves notes one failure, as the sync's does
(`source_sync.SourceTally`). A mirrored Drive source is handled inside its private
diagnostic scope with its maps and state under the mirror; a failure of it leaves only
the code `SYNC_FAILED`, in the pass's errors and, once the pass notes a failure, as its
private status, and the pass's counts hold no figure of it.
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum
from typing import Any

from server.clients import recording
from server.code.app.index.pass_budget import rotate_to
from server.core import leases, org_registry, upstream_budget
from server.core.ch import sequential_reads
from server.core.error_summary import error_summary
from server.knowledge.app import legal_holds, mirrors, private_sync, source_draw, suppression
from server.knowledge.app import source_sync_recording as zoom
from server.knowledge.app import sources as source_ops
from server.knowledge.app.source_sync import SourceTally
from server.knowledge.domain.discussion import DiscussionItem, ItemMeta, TurnMap, section_map
from server.knowledge.domain.sources import (
    TURN_LEASE_TTL_S,
    KnowledgeSource,
    backfill_state_at,
    home,
    json_object,
    mirror_synced,
    served,
    source_key,
    turn_lease_name,
    turn_mapped,
)
from server.knowledge.domain.transcripts import drive_export_turn_map, parse_time
from server.knowledge.store import discussion_turns
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import sources as source_store
from server.knowledge.store.discussion_turns import PendingDoc
from server.workers import pass_context
from server.workers.status import set_worker_identity

log = logging.getLogger("loom.knowledge.turn_backfill")

WORKER = "discussion_turn_backfill"
ZOOM_FETCHES_PER_SOURCE = 20  # not a setting: the store's request quota one source spends a pass
DRIVE_EXPORTS_PER_SOURCE = 200  # not a setting: stored texts one source maps a pass
TEXT_BATCH = 50  # not a setting: stored texts one read returns (about 2.5 MB)
MAX_ATTEMPTS = 5  # not a setting: passes a transcript may fail before it reads `section`
FAILURES_KEPT = 1_000  # not a setting: failure counts one source's state keeps (about 100 KB)
# The share of the pass deadline in which sources start; the rest is the margin for the
# source under way.
_BUDGET_SHARE = 0.8  # not a setting: the shape of every cursor-resumed worker


@dataclass
class Tally:
    """Maps written by precision, and transcripts left without one."""

    turn: int = 0
    marker: int = 0
    section: int = 0
    pending: int = 0

    def any(self) -> bool:
        return bool(self.turn or self.marker or self.section or self.pending)

    def count(self, maps: Sequence[tuple[PendingDoc, TurnMap]]) -> None:
        for _row, tm in maps:
            setattr(self, tm.time_precision, getattr(self, tm.time_precision) + 1)


@dataclass
class BackfillResult:
    """One pass. A mirrored source adds only to `sources`, `failed` and `errors`, as
    `SYNC_FAILED`."""

    private_work: bool = False  # a mirrored source was reached
    counted: Tally = field(default_factory=Tally)  # namespace-access sources only
    busy: int = 0  # namespace-access sources whose lease another holder kept
    rate_limited: int = 0  # recording sources the store's rate limit stopped
    refused: int = 0  # recording sources a refused read (403, 400, 422) stopped
    failed: int = 0
    errors: list[str] = field(default_factory=list)
    # Per org, the sources handled and those that failed, for the pass's failure note.
    sources: SourceTally = field(default_factory=SourceTally)


@dataclass
class BackfillState:
    """A source's backfill state, written only under its turn lease. A row written for
    another source id (an earlier source of the name) reads as empty."""

    source_id: str
    cursor: str = ""  # the last address handled; '' from the start
    # "<source_uri>@<revision>" -> passes it failed, read in address order. Past
    # FAILURES_KEPT the smallest address this pass has not tried yet is dropped (`_attempt`),
    # so while more keep failing the largest go on counting and reach `section`.
    failures: dict[str, int] = field(default_factory=dict)
    # The documents' highest version when nothing was left pending; 0 never.
    done_at: int = 0

    @classmethod
    def of(cls, detail: dict[str, Any], source_id: str) -> BackfillState:
        if detail.get("source_id") != source_id:
            return cls(source_id)
        failures = detail.get("failures")
        kept = failures if isinstance(failures, dict) else {}
        return cls(
            source_id,
            str(detail.get("cursor") or ""),
            {str(k): n for k, v in sorted(kept.items()) if (n := _int(v))},
            _int(detail.get("done_at")),
        )


def _int(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


class _Step(Enum):
    """What the walk of a Zoom source does after one transcript."""

    NEXT = "next"
    STOP_BEFORE = "stop_before"  # a rate limit, a 401 or no budget answer: read again
    STOP_AFTER = "stop_after"  # a refusal: the next pass starts after this transcript


@dataclass
class _Walk:
    """The maps one pass built for a source, the last address it handled and whether it
    stopped before its last pending transcript."""

    cursor: str
    maps: list[tuple[PendingDoc, TurnMap]] = field(default_factory=list)
    stopped: bool = False

    def add(self, row: PendingDoc, turn_map: TurnMap, state: BackfillState) -> None:
        self.maps.append((row, turn_map))
        state.failures.pop(_failure_key(row), None)


def _cursor_of(src: KnowledgeSource) -> str:
    return source_key(src.org, src.namespace, src.name)


def _backfilled(src: KnowledgeSource) -> bool:
    """Whether the backfill maps `src`: a source whose transcripts get turn maps
    (`turn_mapped`, the predicate inspect counts by) that this build serves or, for Drive,
    writes into its namespace's mirror. A Slack conversation gets its map only from the
    sync's write of it: one whose map write failed waits for its next write."""
    return src.kind != "slack" and turn_mapped(src) and (served(src) or mirror_synced(src))


async def run_backfill(*, deadline_s: float) -> BackfillResult:
    """One pass over the active sources the backfill maps, from where the last pass
    stopped; no source starts past `_BUDGET_SHARE` of `deadline_s`. The pass's counts
    are declared on every pass, outside every private scope, zeros included."""
    result = BackfillResult()
    started = time.monotonic()
    # No source starts past `stop_at`; one started waits for its upstream budget until `end`.
    stop_at, end = started + deadline_s * _BUDGET_SHARE, started + deadline_s
    try:
        refused = await org_registry.work_refused()
        found = [
            s
            for s in await source_store.all_active_sources()
            if _backfilled(s) and org_registry.takes_work(s.org, refused)
        ]
        inactive = await source_store.inactive_namespaces(
            sorted({(s.org, s.namespace) for s in found})
        )
        found = [s for s in found if (s.org, s.namespace) not in inactive]
        order = rotate_to(found, pass_context.resume_cursor(), key=_cursor_of)
        for i, src in enumerate(order):
            if time.monotonic() >= stop_at:
                pass_context.set_cursor(_cursor_of(src))
                break
            # A pass stopped inside this source resumes at the next one.
            pass_context.set_cursor(_cursor_of(order[(i + 1) % len(order)]))
            pass_context.check_stop()
            # A transcript read again draws from the source's budget, as its turns do.
            with source_draw.sync_scope(src, deadline=end, principal="backfill"):
                if mirror_synced(src):
                    result.private_work = True
                    with private_sync.scope():
                        await _mirrored_source(src, result)
                else:
                    await _served_source(src, result)
        result.sources.note("backfill", {s.org for s in order})
    finally:
        pass_context.public_counts(**dataclasses.asdict(result.counted))
    # A pass that reached a mirror is never idle: the schedule would carry a bit of it.
    if not (result.private_work or result.counted.any() or result.failed):
        pass_context.mark_idle()
    return result


async def _served_source(src: KnowledgeSource, result: BackfillResult) -> None:
    try:
        async with _source_lease(src):
            await _backfill_source(src, result, figures=result.counted)
    except (leases.LeaseBusy, leases.LeaseLost):
        result.busy += 1
    except Exception as e:  # noqa: BLE001 — one source's failure must not stop the others
        result.sources.handled(src, kind=type(e).__name__)
        result.failed += 1
        result.errors.append(f"{_cursor_of(src)}: {type(e).__name__}")
        log.warning("%s: %s failed: %s", WORKER, _cursor_of(src), error_summary(e))
    else:
        result.sources.handled(src)


async def _mirrored_source(src: KnowledgeSource, result: BackfillResult) -> None:
    """A mirrored source's exports, inside its private scope: the mirror is read under it,
    its figures go to a tally nobody reads, and any failure is one `SYNC_FAILED` with no
    log record."""
    try:
        if not src.mirror:
            mirror = await mirrors.live_mirror(src.org, src.namespace)
            if not mirror:
                return
            src = replace(src, mirror=mirror)
        async with _source_lease(src):
            await _backfill_source(src, result, figures=Tally())
    except (leases.LeaseBusy, leases.LeaseLost):
        return
    except Exception:  # noqa: BLE001 — one source's failure must not stop the others; a code only
        result.sources.handled(src, kind="SYNC_FAILED")
        result.failed += 1
        result.errors.append(f"{_cursor_of(src)}: SYNC_FAILED")
    else:
        result.sources.handled(src)


@contextlib.asynccontextmanager
async def _source_lease(src: KnowledgeSource) -> AsyncIterator[None]:
    """The lease every sync turn of `src` takes, and the registration's namespace (never
    its mirror) on the pass row and the queries."""
    pass_context.set_namespace(src.namespace)
    set_worker_identity(WORKER, org=src.org, namespace=src.namespace)
    async with leases.cluster_lease(
        turn_lease_name(src.org, src.namespace, src.name), ttl_s=TURN_LEASE_TTL_S
    ):
        yield


async def _backfill_source(src: KnowledgeSource, result: BackfillResult, *, figures: Tally) -> None:
    """Map up to a pass's share of the source's pending transcripts in one insert, then
    file its state, then count what is left pending. The caller holds the turn lease."""
    namespace, tag = home(src)
    at, key = backfill_state_at(src)
    with sequential_reads():
        stored = await source_store.read_backfill_state(src.org, at, key)
        top = await discussion_turns.source_max_version(src.org, namespace, tag)
    state = BackfillState.of(stored, src.source_id)
    if top == state.done_at:
        return  # nothing written, deleted or restored since nothing was left
    was = dataclasses.asdict(state)
    recording_source = src.kind == "recording"
    limit = ZOOM_FETCHES_PER_SOURCE if recording_source else DRIVE_EXPORTS_PER_SOURCE
    rows, whole = await _pending(src.org, namespace, tag, state.cursor, limit)
    if recording_source:
        walk = await _zoom_maps(src, rows, state, result)
    else:
        walk = await _drive_maps(src.org, namespace, rows, state)
    pass_context.check_stop()
    if walk.maps:
        kept = await _suppressed_maps(src, namespace, walk.maps)
        walk.maps = kept.maps
        # Under the turn lease, which the sync and the saga's wait for running turns take
        # too: an erasure registered since the read writes nothing this pass.
        if await suppression.entry_ids(src.org, src.namespace) != kept.applied:
            return
        for uri, r, hold_ids in kept.held:
            await suppression.record_held(
                src.org, namespace, uri, r, hold_ids=hold_ids, source_name=src.name
            )
    await discussion_turns.write_turn_maps(walk.maps)
    figures.count(walk.maps)
    left = len(rows) - len(walk.maps)
    if whole and not left:
        state.cursor, state.done_at = "", top
    else:
        # A lap read whole and walked to its end starts the next pass from the start.
        state.cursor = "" if whole and not walk.stopped else walk.cursor
    if dataclasses.asdict(state) != was:
        await source_store.write_backfill_state(src.org, at, key, dataclasses.asdict(state))
    if not whole:
        with sequential_reads():
            left = await discussion_turns.pending_count(src.org, namespace, tag)
    figures.pending += left


@dataclass
class _Suppressed:
    """A walk's maps after the speaker suppression of the source's namespace, the ids of
    the entries applied, and the documents a hold keeps the person's turns in."""

    maps: list[tuple[PendingDoc, TurnMap]]
    applied: frozenset[str]
    held: list[tuple[str, suppression.SuppressionResult, tuple[int, ...]]]


async def _suppressed_maps(
    src: KnowledgeSource, namespace: str, maps: list[tuple[PendingDoc, TurnMap]]
) -> _Suppressed:
    """`maps` after the speaker suppression of `src.namespace`
    (docs/architecture/speaker-erasure.md). The backfill never changes a stored text, so a
    map an entry changes is kept only when the text is the same without the person's turns
    (their participant entry dropped); else it reads `section` and names no one. A held
    document keeps its map as built, and a wait row has the release erase the turns. The
    holds are those of `namespace`, for a mirrored source its mirror, which reads its
    namespace's source targets. A document gone or written again since its map was built
    stays pending. SuppressionUnreadable, HoldsUnreadable: the source fails the pass and
    its maps stay pending."""
    # not served: the stored text is compared without the person's turns; the pass serves none
    suppress = await suppression.suppressor(src.org, src.namespace)
    out = _Suppressed(maps, suppression.applied_ids(suppress), [])
    if not suppress.entries:
        return out
    held = await legal_holds.held_set(src.org, namespace)
    out.maps = []
    for start in range(0, len(maps), TEXT_BATCH):
        pass_context.check_stop()
        part = maps[start : start + TEXT_BATCH]
        named = [row.source_uri for row, tm in part if tm.time_precision != "section"]
        stored = {
            d.source_uri: d
            for d in await documents_repo.get_many_by_uris(src.org, namespace, named)
        }
        for row, tm in part:
            if tm.time_precision == "section":  # names no one
                out.maps.append((row, tm))
                continue
            doc = stored.get(row.source_uri)
            if doc is None or doc.revision != row.revision:
                continue
            meta = ItemMeta(
                item_id=row.source_uri,
                address=row.source_uri,
                item_type=tm.item_type,
                item_time=tm.item_time,
                title=doc.title,
                topic=tm.topic,
            )
            item = DiscussionItem(meta, doc.title, doc.content, tm, {})
            result, hold_ids = await suppression.apply_held(
                suppress, item, org=src.org, namespace=namespace, held=held
            )
            if hold_ids:
                out.held.append((row.source_uri, result, hold_ids))
            if not result.entries or hold_ids:
                out.maps.append((row, tm))
            elif result.item.text == doc.content:
                out.maps.append((row, result.item.turn_map))
            else:
                out.maps.append((row, _section(row)))
    return out


async def _pending(
    org: str, namespace: str, tag: str, cursor: str, limit: int
) -> tuple[list[PendingDoc], bool]:
    """Up to `limit` pending transcripts past the cursor, then from the start up to it, so
    a transcript that keeps failing never holds the rest of the list back; and whether
    they are every pending one. Read with sequential consistency: on a lagging replica a
    map the sync just wrote would read as missing, and a second map would land at its
    key."""
    with sequential_reads():
        rows = await discussion_turns.pending_documents(
            org, namespace, tag, after=cursor, limit=limit
        )
        whole = len(rows) < limit
        if cursor and whole:
            room = limit - len(rows)
            more = await discussion_turns.pending_documents(
                org, namespace, tag, after="", limit=room
            )
            whole = len(more) < room
            rows += [r for r in more if r.source_uri <= cursor]
    return rows, whole


def _failure_key(row: PendingDoc) -> str:
    return f"{row.source_uri}@{row.revision}"


def _item_time(row: PendingDoc) -> datetime | None:
    """A transcript's item time: its source date, as its sync wrote it."""
    return parse_time(str(json_object(row.metadata).get("source_modified_at") or ""))


def _section(row: PendingDoc) -> TurnMap:
    """The map of a transcript whose turns cannot be placed."""
    return section_map(kind="meeting", item_type="meeting_transcript", item_time=_item_time(row))


def _attempt(state: BackfillState, row: PendingDoc) -> TurnMap | None:
    """One more failed pass of `row`: its `section` map at MAX_ATTEMPTS, else none (it
    stays pending)."""
    key = _failure_key(row)
    tries = state.failures.pop(key, 0) + 1
    if tries >= MAX_ATTEMPTS:
        return _section(row)
    state.failures[key] = tries
    while len(state.failures) > FAILURES_KEPT:
        # The first key is the smallest address this pass has not tried yet: the state is
        # read in address order, and a try moves its key to the end.
        del state.failures[next(iter(state.failures))]
    return None


async def _drive_maps(
    org: str, namespace: str, rows: list[PendingDoc], state: BackfillState
) -> _Walk:
    """Each export's map from its stored text, TEXT_BATCH texts a read: `marker` when Loom
    recognizes it, else `section`. A document gone or written again since is passed."""
    # not served: the stored text is mapped into turns; the pass serves none
    walk = _Walk(state.cursor)
    for start in range(0, len(rows), TEXT_BATCH):
        pass_context.check_stop()
        part = rows[start : start + TEXT_BATCH]
        stored = {
            d.source_uri: d
            for d in await documents_repo.get_many_by_uris(
                org, namespace, [r.source_uri for r in part]
            )
        }
        for row in part:
            doc = stored.get(row.source_uri)
            if doc is not None and doc.revision == row.revision:
                found = drive_export_turn_map(doc.content, item_time=_item_time(row))
                walk.add(row, found or _section(row), state)
            walk.cursor = row.source_uri
    return walk


async def _zoom_maps(
    src: KnowledgeSource, rows: list[PendingDoc], state: BackfillState, result: BackfillResult
) -> _Walk:
    """Each transcript read again from the store, in address order. A rate limit, a 401,
    a refused session or a budget store that does not answer stops the source with the
    cursor before the transcript; a refused read counts one failed pass and stops it with
    the cursor past the transcript."""
    walk = _Walk(state.cursor)
    if not rows:
        return walk
    session = await _zoom_session(src, result)
    if session is None:
        walk.stopped = True
        return walk
    source = zoom.ZoomDiscussionSource(src, session, recording_links=await _links(src))
    for row in rows:
        pass_context.check_stop()
        found, step = await _zoom_one(src, source, row, state, result)
        if step is _Step.STOP_BEFORE:
            walk.stopped = True
            break
        if found is not None:
            walk.add(row, found, state)
        walk.cursor = row.source_uri
        if step is _Step.STOP_AFTER:
            walk.stopped = True
            break
    return walk


async def _zoom_session(src: KnowledgeSource, result: BackfillResult) -> zoom.Session | None:
    """The store session of the source's credential; None, asking nothing more this pass,
    when the credential no longer opens, the store refuses it or limits its rate."""
    credential = source_ops.credential_of(src, warn=False)
    if not credential:
        return None
    try:
        return await zoom.open_session("zoom", credential)
    except recording.RateLimited:
        result.rate_limited += 1
        return None
    except recording.CredentialRefused:
        return None


async def _links(src: KnowledgeSource) -> bool:
    """Whether the maps carry the recording link: only once the source's sync state says
    links may be stored, so a turn with links off blanks them. A failed state read fails
    the source for the pass."""
    with sequential_reads():
        states = await source_store.read_states(src.org, src.namespace, {src.name: src.source_id})
    detail = json_object(states.get(src.name, {}).get("detail", ""))
    return await zoom.links_stored(src, detail)


async def _zoom_one(
    src: KnowledgeSource,
    source: zoom.ZoomDiscussionSource,
    row: PendingDoc,
    state: BackfillState,
    result: BackfillResult,
) -> tuple[TurnMap | None, _Step]:
    """One transcript's map, or none, and what the walk does next. Its title and metadata
    are never used: the map is what the stored text gets."""
    # not served: the stored text is mapped into turns; the pass serves none
    metadata = json_object(row.metadata)
    meta = zoom.listing_meta(
        {
            "id": str(metadata.get("ingested_from") or ""),
            "uri": row.source_uri,
            "modifiedTime": str(metadata.get("source_revision") or ""),
            "name": "",
            "meeting_id": str(metadata.get("source_meeting_id") or ""),
        }
    )
    try:
        described, rec = await source.describe(meta)
        texts = await source.download(rec)
        with sequential_reads():
            stored = await documents_repo.get_one(row.org, row.namespace, row.source_uri)
        if stored is None or stored.revision != row.revision:
            return None, _Step.NEXT  # gone or written again since: not this revision's map
        found = _rendered_map(source, described, rec, texts, stored.content)
        return found or _section(row), _Step.NEXT
    except recording.RateLimited:
        result.rate_limited += 1
        return None, _Step.STOP_BEFORE
    except upstream_budget.Unavailable:
        # Nothing was sent: the store's outage is no failed pass of this transcript.
        return None, _Step.STOP_BEFORE
    except (recording.NotFound, recording.TooLarge, zoom.TranscriptOffHost, zoom.NoTranscript):
        # The store no longer has the transcript, or Loom can never read it.
        return _section(row), _Step.NEXT
    except recording.VendorError as e:
        if e.status == 401:
            return None, _Step.STOP_BEFORE
        if e.refused:
            # 403, 400, 422: no evidence the store lost it, since a credential without the
            # recording scope is refused for every recording alike.
            result.refused += 1
            log.warning(
                "%s: %s: recording read refused: http_%d", WORKER, _cursor_of(src), e.status
            )
            return _attempt(state, row), _Step.STOP_AFTER
        return _attempt(state, row), _Step.NEXT
    except Exception:  # noqa: BLE001 — one transcript's backfill must not stop the source's others
        return _attempt(state, row), _Step.NEXT


def _rendered_map(
    source: zoom.ZoomDiscussionSource,
    described: ItemMeta,
    rec: zoom.ZoomRecording,
    texts: Sequence[str],
    content: str,
) -> TurnMap | None:
    """The map of the render whose text is the stored one: every file's, else the first
    file's alone (what a build that read one file wrote), with no second download. None
    when neither is: the transcript changed in the store since."""
    item = source.render(described, rec, texts, new=False)
    if item.text == content:
        return item.turn_map
    if len(rec.files) > 1:
        first = source.render(described, replace(rec, files=rec.files[:1]), texts[:1], new=False)
        if first.text == content:
            return first.turn_map
    return None


__all__ = [
    "DRIVE_EXPORTS_PER_SOURCE",
    "FAILURES_KEPT",
    "MAX_ATTEMPTS",
    "TEXT_BATCH",
    "WORKER",
    "ZOOM_FETCHES_PER_SOURCE",
    "BackfillResult",
    "BackfillState",
    "Tally",
    "run_backfill",
]
