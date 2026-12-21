"""One turn of one document source: claim it, compare the upstream's listing with what
the source holds, upload what changed, report what the upstream no longer serves, and
commit.

The engine is the only caller of a reader and of the Loom client. It sends one op at a
time, holds one document in memory, writes no file, keeps no sync state between turns
and logs no claim, title or text. The server's state row is the truth: a turn that
stops anywhere is resumed by the next claim from the last committed checkpoint.

A claim names the documents on the source's exclusion list. The turn drops them from
each page of the listing before anything else, so one costs no fetch and no upload and
is in no count and no observation. The list is that claim's: the next turn reads its own.
A listed document that moved to an excluded id is not uploaded either, and its listed
copy is retired as for any move.

A document a reader fetched with its upstream's access list reaches only a server that
stores lists, one whose claim answer lists `access_lists` among its `server_features`.
Any other server would keep the copy for every reader of the namespace, so the document
is not uploaded and counts `withheld_n1`. On a mirrored source (the turn's `access`)
each put carries the document's list, and one without a list is answered
`access_missing`; a namespace source's puts carry none, as its namespace admin chose
every reader of the namespace. A mirrored turn sends a document again when the list its
copy holds was read more than half the turn's `permission_lag_bound_s` ago, so the list
is read again before readers stop trusting it, and a put answered `unchanged` spends
none of the turn's uploads.

A put carries a document's `created_at` and `source_author` only to a server that stores
them, one whose claim answer lists `put_dates`. An older server would drop both, and the
document is put again only at its next revision, so it would keep neither until then.

Each call of the reader (a page of the listing, a fetch, a removal or move check) is a
step the turn's share of its source's upstream budget allows first (`budget.Pacer`). The
share counts a step once: a step that sends the upstream more than one request sends the
rest at the reader's own pace. The exchanges with the server renew the share when it is
due, and `renew` does when none is; a server that answers no share leaves the steps
unpaced. A renewal the server does not answer, from a build without the op or over its
rate limit, is a wait and never ends the turn.

A claim whose turn names `qualify`, from a server that lists `contract_v2` among its
`server_features`, has the conformance harness qualify the source's spec before the
listing (`conformance.harness.qualify`): its recorded fixtures, then live checks against
the upstream, within QUALIFY_BUDGET_S. Each call a live check makes of the reader is a
step of the turn's share. What ends the turn at a step (an upstream rate limit, a stop,
a lost claim) ends it once the report is made, and no live check after it calls the
upstream. The turn's last commit carries the report as `qualification`. A harness that
fails costs the turn nothing: the report says so.

A reader with a field profile (`sync_types.Profiled`) reads each record through it. A
document it built through another profile, or none, is not uploaded, and neither is one
whose record the profile could not be applied to: each counts `profile_refused`. Every
revision is compared and put with the profile folded in (`field_profile.revision`), so a
changed profile sends each document again at the next pass that lists it. Each commit
of such a turn carries what the profile dropped and redacted.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import gzip
import hashlib
import json
import logging
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar, Literal, NamedTuple

from . import field_profile
from .budget import Pacer, Step
from .conformance import harness
from .loom_client import ClaimLost, LoomError, LoomOps, OpsUnavailable, RateLimited
from .sync_binding import SyncBackend, SyncBinding
from .sync_types import (
    FollowsMoves,
    Listed,
    Page,
    Profiled,
    ReaderError,
    ReportsOptions,
    SourceReader,
    SyncDocument,
)

if TYPE_CHECKING:
    from .conformance.fake_upstream import Faults, Recorded

log = logging.getLogger(__name__)

# The turn stops reading this long before its claim ends, so its last commit lands.
COMMIT_RESERVE_S = 30
# How long a caller waits before the next claim when the server gave no hint.
POLL_INTERVAL_S = 300
# Observations one commit carries at most: the commit op's bound.
OBSERVATIONS_PER_COMMIT = 40
# Document ids one `stored` call names at most, and the longest id it takes, in
# characters: the stored op's bounds.
STORED_IDS_PER_CALL = 500
_ID_CHARS = 2048
# A text over this many bytes is sent as one gzip member.
GZIP_ABOVE_BYTES = 64 * 1024
# The put op's bounds on a title and a link, in characters, on a time and on an author.
_TITLE_CHARS, _LINK_CHARS, _TIME_CHARS, _AUTHOR_CHARS = 4096, 2048, 40, 512
# How often a line about a claim that got no turn is logged again.
_CLAIM_LOG_EVERY_S = 86_400
# The word of a claim answer's `server_features` that says a put takes `access` and
# stores it.
ACCESS_LISTS = "access_lists"
# The word that says the server stores a qualification report a last commit carries.
CONTRACT_V2 = "contract_v2"
# The word that says a put takes `created_at` and `source_author` and stores them.
PUT_DATES = "put_dates"

_COUNTS = (
    "listed",
    "uploaded",
    "unchanged",
    "too_large",
    "failed",
    "over_cap",
    # Those of `over_cap` that moved and hold a copy the limit left as it was made: at
    # the id listed, when the limit kept out the id they moved to, or at the id they
    # moved to, when the id listed holds none.
    "over_cap_moved",
    "over_budget",
    # The copies a full listing that completed no longer names, all of them: the server
    # measures that total against the share of a source one turn may retire.
    "absent",
    # Uploads of a mirrored source the server did not store: they had no usable list.
    "access_missing",
    # Documents with an access list that were not sent to a server that stores none.
    "withheld_n1",
)
# What a put may answer besides `stored`; each is a count of the same name.
_PUT_COUNTED = frozenset({"unchanged", "too_large", "over_cap", "over_budget", "access_missing"})
# What a put answers when the source holds the document at its revision afterwards.
_PUT_HELD = frozenset({"stored", "unchanged"})
# A reader's codes that concern one document: it is counted and the turn goes on.
_ONE_DOCUMENT = frozenset({"protocol", "too_large", "denied", "profile_refused"})
# The codes a commit's `error` may name.
_TURN_ERRORS = frozenset(
    {
        "reconnect_required",
        "access_revoked",
        "mapping_changed",
        "tool_not_allowed",
        "server_off",
        "rate_limited",
        "upstream_unavailable",
        "timeout",
        "protocol",
        "internal",
    }
)
# A put the server refused for the one document it carries: the address is taken, the
# document is invalid or its source's secret policy refuses a value in it, or a required
# regression suite holds its text until results for it are recorded. The document is
# counted failed, the turn goes on, and it is sent again when a listing names it: the next
# full listing at the latest.
_ONE_PUT = frozenset({"CHECKS_REQUIRED", "SOURCE_ADDRESS_TAKEN", "VALIDATION_FAILED"})
# A put longer than the server, or a limiter in front of it, takes in one request.
_PUT_TOO_LARGE = "PAYLOAD_TOO_LARGE"

# When the line about a server without the turn ops was last logged, on `now`'s clock.
_unavailable_logged_at: float | None = None
# When the line about a claim that failed was last logged, by the failure's code.
_claim_failed_logged_at: dict[str, float] = {}


@dataclass(frozen=True)
class SyncLimits:
    """`documents_per_turn`: uploads one turn sends at most. `max_put_bytes`: the
    longest put the backend's channel carries, as the JSON of its arguments; None for a
    channel with no cap."""

    documents_per_turn: int = 40
    max_put_bytes: int | None = None


@dataclass(frozen=True)
class TurnReport:
    """What one call did. `outcome` is `none` (no source was due), `unavailable` (the
    server does not serve the turn ops), `done` (the turn's last commit landed), `lost`
    (the claim was lost, and no further op was sent) or `stopped` (the server refused an
    op, and the turn is left to end by its age)."""

    outcome: str
    # Seconds until the next claim is worth sending; 0 after a turn, unless the server
    # paced it.
    retry_after_s: int = 0
    # With `none`: the caller's sources that wait for a person, as the claim named them.
    attention: list[dict[str, str]] = field(default_factory=list)
    # With `done`: the last commit's `listing` and `error`.
    listing: str = ""
    error: str = ""
    counts: dict[str, int] = field(default_factory=dict)
    # Copies the turn's commits retired.
    retired: int = 0
    # The reader's own counts for the turn, from a reader that reports them.
    reader_stats: dict[str, int] = field(default_factory=dict)


class _Spent(Exception):
    """The turn reached its document or time bound."""


class _Live:
    """The calls a turn's qualification makes of the upstream itself, each a step of the
    turn's share as a call of the turn's own reader is. What ends the turn at a step (the
    upstream's rate limit, a stop, a lost claim, a renewal that failed) is held in
    `ended`: every later call raises it again and sends nothing, and the turn raises it
    once the report is made."""

    def __init__(self, step: Callable[[], Awaitable[None]]) -> None:
        self._step = step
        self.ended: Exception | None = None

    def subject(self, subject: harness.Subject) -> harness.Subject:
        """`subject` with each reader of the upstream itself, and each run of a live
        operation there, read through this."""

        async def make_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
            reader = await subject.make_reader(upstream, faults)
            return reader if upstream is not None else _LiveReader(reader, self)

        live_ops = tuple(_LiveOperation(op, self) for op in subject.live_ops)
        return dataclasses.replace(subject, make_reader=make_reader, live_ops=live_ops)

    async def call[T](self, send: Callable[[], Awaitable[T]]) -> T:
        """`send`'s answer, sent once the share allows the step. The turn's deadline
        raises TimeoutError, which the harness reads as its own."""
        if self.ended is not None:
            raise self.ended
        try:
            await self._step()
        except _Spent:
            raise TimeoutError from None
        except Exception as e:  # a stop, a lost claim or a renewal that failed
            self.ended = e
            raise
        try:
            return await send()
        except ReaderError as e:
            if e.code == "rate_limited":
                self.ended = e
            raise


class _LiveReader:
    """A reader of the upstream itself whose every call, each page of a listing
    included, is one of `live`'s."""

    # Read by no one: the turn paces to its share by the reader `bind` answered.
    budgeted: ClassVar[bool] = True

    def __init__(self, reader: SourceReader, live: _Live) -> None:
        self._reader, self._live = reader, live

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        pages = self._reader.list_since(checkpoint, full=full, deadline=deadline)
        try:
            while (page := await self._live.call(lambda: anext(pages, None))) is not None:
                yield page
        finally:
            close = getattr(pages, "aclose", None)
            if close is not None:
                await close()

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        return await self._live.call(lambda: self._reader.fetch(document_id, deadline=deadline))

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        return await self._live.call(lambda: self._reader.removed(document_id, deadline=deadline))


@dataclass(frozen=True, slots=True)
class _LiveOperation:
    """`op`, whose run against the upstream itself is one of `live`'s calls."""

    op: harness.LiveOperation
    live: _Live

    @property
    def name(self) -> str:
        return self.op.name

    @property
    def deadline_s(self) -> float:
        return self.op.deadline_s

    @property
    def golden(self) -> Mapping[str, Any]:
        return self.op.golden

    @property
    def result_schema(self) -> Mapping[str, Any] | None:
        return self.op.result_schema

    def binding_read_only(self) -> bool:
        return self.op.binding_read_only()

    async def run(
        self, params: Mapping[str, Any], *, upstream: Recorded | None, deadline: float
    ) -> Any:
        def send() -> Awaitable[Any]:
            return self.op.run(params, upstream=upstream, deadline=deadline)

        return await (send() if upstream is not None else self.live.call(send))


class _Copy(NamedTuple):
    """One copy the source holds: the revision it was uploaded at, whether it can be
    searched, and when its access list was read upstream ('' for none)."""

    revision: str
    searchable: bool
    access_checked_at: str


def _read(answer: dict[str, Any], key: str, kind: type) -> Any:
    """`answer[key]`, which the op's output declares as `kind`. The generic op tool
    leaves an empty string or list out of an answer, so a missing one reads as empty."""
    value = answer.get(key)
    if value is None and kind in (str, list):
        return kind()
    if type(value) is not kind:
        raise LoomError("UNREADABLE")
    return value


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _epoch(text: str) -> float | None:
    """`text`, an ISO 8601 time with an offset, in seconds since the epoch; None for
    any other text."""
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        return None
    return at.timestamp() if at.tzinfo is not None else None


async def run_turn(
    loom: LoomOps,
    backend: SyncBackend,
    *,
    readers: list[str],
    digests: list[str],
    limits: SyncLimits,
    now: Callable[[], float],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    rand: random.Random | None = None,
    wall: Callable[[], float] = time.time,
) -> TurnReport:
    """Claim one source and run its turn. `readers` and `digests` are what this worker
    runs and holds; `now` reads the clock a reader's deadline is measured on, and
    `sleep` waits on it for the turn's upstream share, renewed at points `rand` draws.
    `wall` reads seconds since the epoch, which a stored list's age is measured on."""
    global _unavailable_logged_at
    try:
        claimed = await loom.claim(readers, digests)
    except OpsUnavailable:
        at = now()
        if _unavailable_logged_at is None or at - _unavailable_logged_at >= _CLAIM_LOG_EVERY_S:
            _unavailable_logged_at = at
            log.info("the server does not serve the source turn ops; nothing is synced")
        return TurnReport("unavailable", retry_after_s=POLL_INTERVAL_S)
    except LoomError as e:
        # A worker whose claims all fail syncs nothing, and no status in Loom says so.
        # The code is the client's or the server's fixed one: no server text.
        at, logged_at = now(), _claim_failed_logged_at.get(e.code)
        if logged_at is None or at - logged_at >= _CLAIM_LOG_EVERY_S:
            _claim_failed_logged_at[e.code] = at
            log.warning("source claim failed: code=%s", e.code)
        return TurnReport("none", retry_after_s=POLL_INTERVAL_S)
    if claimed.get("status") != "claimed":
        retry, attention = claimed.get("retry_after_s"), claimed.get("attention")
        return TurnReport(
            "none",
            retry_after_s=retry if type(retry) is int and retry > 0 else POLL_INTERVAL_S,
            attention=[
                {key: value for key, value in waiting.items() if isinstance(value, str)}
                for waiting in (attention if isinstance(attention, list) else [])
                if isinstance(waiting, dict)
            ],
        )
    try:
        pacer = Pacer(now=now, sleep=sleep, rand=rand)
        turn = _Turn(loom, backend, claimed, limits, now, pacer, wall=wall)
    except LoomError:
        return TurnReport("stopped")
    report = await turn.run()
    log.info(
        "source turn: source=%r outcome=%s listing=%s error=%s counts=%s retired=%d "
        "reader_stats=%s",
        turn.source,
        report.outcome,
        report.listing,
        report.error,
        report.counts,
        report.retired,
        report.reader_stats,
    )
    pacer = turn.pacer
    if pacer.active:  # a share paced the reader: no line for a turn nothing paced
        log.info(
            "budget: rps=%g renewals=%d paused=%.0fs", pacer.rps, pacer.renewals, pacer.paused_s
        )
    return report


class _Turn:
    """One claimed turn: the claim, the source it binds and what was done so far."""

    def __init__(
        self,
        loom: LoomOps,
        backend: SyncBackend,
        claimed: dict[str, Any],
        limits: SyncLimits,
        now: Callable[[], float],
        pacer: Pacer,
        *,
        wall: Callable[[], float],
    ) -> None:
        source = _read(claimed, "source", dict)
        items = _read(source, "items", list)
        self._loom, self._backend, self._limits, self._now = loom, backend, limits, now
        self._wall = wall
        self._claim: str = _read(claimed, "claim", str)
        self._binding = SyncBinding(
            org=loom.org,
            namespace=_read(source, "namespace", str),
            name=_read(source, "name", str),
            source_id=_read(source, "source_id", str),
            reader=_read(source, "reader", str),
            profile_digest=_read(source, "profile_digest", str),
            ref=_read(source, "ref", str),
            generation=_read(source, "generation", int),
            selection=_read(source, "selection", str),
            changed_since=_read(source, "changed_since", bool),
            items=tuple(_read(item, "id", str) for item in items if isinstance(item, dict)),
        )
        # The source as a log line names it: its namespace and name, never an item.
        self.source = f"{self._binding.namespace}/{self._binding.name}"
        self._full: bool = _read(source, "full", bool)
        # The cursor the server holds: the claim's, then that of each commit that landed.
        self._checkpoint: str = _read(source, "checkpoint", str)
        # The upstream ids on the source's exclusion list. A server that names none
        # excludes nothing here: its answer to an upload is what keeps a document out.
        self._excluded = frozenset(
            one for one in _read(source, "excluded", list) if isinstance(one, str)
        )
        self._deadline = now() + _read(claimed, "turn_ends_in_s", int) - COMMIT_RESERVE_S
        self._seq = 0
        self._counts = dict.fromkeys(_COUNTS, 0)
        self._puts = 0
        self._retired = 0
        # After the first `over_cap` no new address is sent; after the first
        # `over_budget`, no put.
        self._at_cap = self._over_budget = False
        # Whether the server holds the turn's `absent` observations: it retires none of
        # them, so no further one is sent.
        self._absent_held = False
        # Whether the turn's deadline cut the absence check of a listing that completed:
        # the last commit says so, and the server reads that listing as no evidence
        # about the copies it did not name.
        self._absence_cut = False
        # Whether the absence check of a listing that completed ran to its end: the last
        # commit says so, and only such a listing clears a held retirement or the mark
        # of a changed field profile. One resumed from a checkpoint runs none.
        self._absence_checked = False
        # Every copy the source holds, once the turn has read them all.
        self._whole: dict[str, _Copy] | None = None
        # The bound reader, when it reports its options and counts.
        self._reports: ReportsOptions | None = None
        # The bound reader, when it reads each record through a field profile, and the
        # documents of the turn that did not pass it.
        self._profiled: Profiled | None = None
        self._profile_refused = 0
        # The digest of the field profile the bound reader reads through, '' for none;
        # None until a reader is bound, so a turn that bound none names no profile.
        self._fields_digest: str | None = None
        # The bound reader, when it may fetch a listed document under another id.
        self._mover: FollowsMoves | None = None
        # The listed documents of a mover that hold no copy and got no put, in listing
        # order, each with the count that stopped its put (`_count_unsent`): where each
        # lives is asked only when a full listing needs it.
        self._unlocated: list[tuple[str, str]] = []
        # What the server serves of the turn protocol: the claim answer's one list,
        # which an older server leaves out.
        answered = claimed.get("server_features")
        features = frozenset(
            one for one in (answered if isinstance(answered, list) else []) if isinstance(one, str)
        )
        # Whether the server stores a put's access list, and whether this source's copies
        # are read by their lists (an older server names no `access`).
        self._lists = ACCESS_LISTS in features
        # Whether the server stores a put's creation time and author.
        self._dates = PUT_DATES in features
        # Only a server that advertises the contract stores a report: an older one is
        # never sent one.
        self._qualify = isinstance(source.get("qualify"), dict) and CONTRACT_V2 in features
        # The report the turn's last commit carries.
        self._qualification: dict[str, Any] | None = None
        self._mirrored = _read(source, "access", str) == "mirrored"
        # A mirrored copy's list is read again once it is older than half the bound the
        # server trusts it for; an older server names no bound.
        bound = source.get("permission_lag_bound_s")
        self._refresh_after_s = bound // 2 if type(bound) is int and bound > 0 else 0
        # The turn's share of the upstream budget, from a server that answers one.
        self.pacer = pacer
        pacer.take(claimed, features=features)

    def _counted(self) -> dict[str, int]:
        """The turn's counts, with what a reader's field profile did."""
        counts = dict(self._counts)
        if self._profiled is not None:
            done = self._profiled.field_counts
            counts.update(
                fields_dropped=done.fields_dropped,
                redactions_domain=done.redactions["domain"],
                redactions_mask=done.redactions["mask"],
                redactions_drop=done.redactions["drop"],
                profile_refused=self._profile_refused,
            )
        return counts

    def _revision(self, revision: str) -> str:
        """`revision` as the source holds a document read through the reader's profile."""
        digest = self._profiled.fields_digest if self._profiled is not None else ""
        return field_profile.revision(revision, digest)

    def _report(
        self, outcome: str, listing: str = "", error: str = "", retry_after_s: int = 0
    ) -> TurnReport:
        return TurnReport(
            outcome,
            retry_after_s=retry_after_s,
            listing=listing,
            error=error,
            counts=self._counted(),
            retired=self._retired,
            reader_stats=self._reports.counters() if self._reports is not None else {},
        )

    async def run(self) -> TurnReport:
        listing, error, paced = "partial", "", 0
        try:
            reader = await self._backend.bind(self._binding)
            if not reader.budgeted and not self.pacer.declared:
                # An upstream that answers no rate limit is paced to a declared rate alone.
                self.pacer.off()
            self._reports = reader if isinstance(reader, ReportsOptions) else None
            if isinstance(reader, Profiled) and reader.fields_digest:
                self._profiled = reader
            self._fields_digest = self._profiled.fields_digest if self._profiled else ""
            if isinstance(reader, FollowsMoves) and reader.follows_moves():
                self._mover = reader
            if self._qualify:
                await self._qualify_spec()
            listing = await self._sync(reader)
        except ClaimLost:
            return self._report("lost")
        except OpsUnavailable:
            # A build without the op answered it, as one may while builds are replaced:
            # that is no failure of the source, so the last commit is not sent.
            return self._report("stopped")
        except RateLimited as e:
            # The server paces the source: the next turn goes on from the checkpoint,
            # after the wait the answer asked.
            paced = e.retry_after_s or POLL_INTERVAL_S
        except ReaderError as e:
            error = e.code if e.code in _TURN_ERRORS else "protocol"
            if e.observation is not None:
                # The upstream's rate limit: the last commit reports it before the share
                # is released.
                self.pacer.report(e.observation)
        except LoomError:
            error = "internal"
        try:
            await self._commit(done=True, listing=listing, error=error)
        except ClaimLost:
            return self._report("lost")
        except LoomError:
            return self._report("stopped")
        return self._report("done", listing, error, paced)

    async def _qualify_spec(self) -> None:
        """Qualify the spec the turn binds, within the turn's deadline and
        QUALIFY_BUDGET_S, for the turn's last commit to carry the report; a spec that
        claims no word gets none. A harness that cannot run fails every claimed word
        `harness_error`. What ended the turn at a live check's step, an upstream rate
        limit included, is raised once the report is made, and ends the turn as at any
        step."""
        live = _Live(self._step)
        subject = None
        try:
            subject = self._backend.qualification_plan(self._binding)
            if subject is None:
                return
            deadline = min(self._deadline, self._now() + harness.QUALIFY_BUDGET_S)
            result = await harness.qualify(
                live.subject(subject), stage="live", deadline=deadline, now=_utc_now
            )
        except Exception as e:  # noqa: BLE001 — a failing harness must not cost the source its sync; the report says so
            log.warning("source qualification failed: %s", type(e).__name__)
            if subject is None:
                return
            result = harness.failed(subject, "harness_error", stage="live", now=_utc_now)
        self._qualification = result.wire()
        if live.ended is not None:
            raise live.ended

    def _scope(self) -> dict[str, Any]:
        binding = self._binding
        return {"namespace": binding.namespace, "name": binding.name, "claim": self._claim}

    async def _exchange(
        self,
        send: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        arguments: dict[str, Any],
        *,
        renewal: bool = True,
        answers: bool = False,
    ) -> dict[str, Any]:
        """Send one op with the budget's fields: the renewal when one is due and
        `renewal` allows it, and with `answers` the rate-limit answers queued, which
        `commit`, `put` and `renew` take. A put carries none: its arguments were measured
        against the channel's bound without them, and the only answer a turn queues, the
        rate limit that ends it, rides on the last commit. An op that is not answered
        queues its answers again; the share an answer carries is taken."""
        pacer = self.pacer
        fields = pacer.fields(renewal=renewal and pacer.renewal_due(), answers=answers)
        try:
            answer = await send({**arguments, **fields})
        except LoomError:
            pacer.unsent(fields)
            raise
        pacer.take(answer)
        return answer

    async def _step(self) -> None:
        """Wait until the turn's share allows one more reader step, renewing it as it
        asks; `_Spent` at the turn's deadline."""
        while True:
            match await self.pacer.step(self._deadline):
                case Step.GO:
                    return
                case Step.SPENT:
                    raise _Spent
                case Step.RENEW:
                    await self._renew()

    async def _renew(self) -> None:
        """Renew the share through `renew`. A build without the op, and a rate limit of
        the server's, answer no share: the pacer holds for one share's length, or for
        the wait asked, and renews again. The answers it carried are queued again."""
        pacer = self.pacer
        fields = pacer.fields(renewal=True)
        try:
            answer = await self._loom.renew({**self._scope(), **fields})
        except (OpsUnavailable, RateLimited) as e:
            pacer.unsent(fields)
            wait = e.retry_after_s if isinstance(e, RateLimited) else 0
            pacer.hold(wait or pacer.lease_s)
            return
        except LoomError:
            pacer.unsent(fields)
            raise
        if not pacer.take(answer):
            pacer.hold(pacer.lease_s)

    async def _commit(
        self,
        *,
        done: bool = False,
        listing: str = "partial",
        error: str = "",
        observations: list[tuple[str, str]] | None = None,
        checkpoint: str | None = None,
    ) -> None:
        """Send one commit. `checkpoint` is the cursor it moves to; None keeps the
        cursor. The turn takes the cursor only when the commit landed, so a later commit
        never carries one that a failed commit asked for. The last commit carries the
        reader's options and counts, from a reader that reports them, `absence_cut` when
        the deadline cut the absence check, and `absence_checked` when that check ran to
        its end. Each commit once the reader is bound names the digest of its field
        profile, '' for none (`fields_digest`). A server that does not read these names
        them ignored and records the rest."""
        if checkpoint is None:
            checkpoint = self._checkpoint
        self._seq += 1
        arguments: dict[str, Any] = {
            **self._scope(),
            "seq": self._seq,
            "checkpoint": checkpoint,
            "counts": self._counted(),
            "done": done,
            "listing": listing,
            "error": error,
            "observations": [
                {"document_id": document_id, "kind": kind}
                for document_id, kind in observations or []
            ],
        }
        if done and self._reports is not None:
            arguments["reader_options"] = self._reports.options()
            arguments["reader_stats"] = self._reports.counters()
        if done and self._absence_cut:
            arguments["absence_cut"] = True
        if done and self._absence_checked:
            arguments["absence_checked"] = True
        if done and self._qualification is not None:
            arguments["qualification"] = self._qualification
        if self._fields_digest is not None:
            arguments["fields_digest"] = self._fields_digest
        # The last commit releases the share: it asks for none.
        answer = await self._exchange(self._loom.commit, arguments, renewal=not done, answers=True)
        if answer.get("status") != "ok":
            raise LoomError("UNREADABLE")
        if "qualification" in arguments:
            # An older server drops the report and names it ignored: it answers no status.
            status = answer.get("qualification")
            log.info(
                "source qualification: source=%r status=%s",
                self.source,
                status if isinstance(status, str) and status else "ignored",
            )
        self._checkpoint = checkpoint
        retired = answer.get("retired")
        if type(retired) is int:
            self._retired += retired
        held = answer.get("absent_held")
        self._absent_held = self._absent_held or (type(held) is int and held > 0)

    async def _page(self, observations: list[tuple[str, str]], checkpoint: str) -> None:
        """Commit `observations`, OBSERVATIONS_PER_COMMIT a commit, and `checkpoint` with
        the last of them: the cursor never passes a removal that was not reported."""
        while len(observations) > OBSERVATIONS_PER_COMMIT:
            await self._commit(observations=observations[:OBSERVATIONS_PER_COMMIT])
            observations = observations[OBSERVATIONS_PER_COMMIT:]
        await self._commit(observations=observations, checkpoint=checkpoint)

    async def _stored(self, ids: list[str] | None = None) -> dict[str, _Copy]:
        """The source's copies by document id: those of the documents `ids`, at most
        STORED_IDS_PER_CALL, or every copy for None. The answer may hold more than was
        asked for. A server that does not read `document_ids` answers a page of every
        copy: at the first copy of a document the call did not name, every copy is
        read, and kept for the rest of the turn. The read of every copy raises `_Spent`
        at the turn's deadline: its length follows what the source holds, and a claim
        that ended inside it would refuse the turn's last commit."""
        if self._whole is not None:
            return self._whole
        named = {} if ids is None else {"document_ids": ids}
        asked = set(ids or ())
        copies: dict[str, _Copy] = {}
        after = ""
        while True:
            if ids is None and self._now() >= self._deadline:
                raise _Spent
            page = await self._exchange(
                self._loom.stored, {**self._scope(), "after": after, **named}
            )
            for item in _read(page, "items", list):
                if not isinstance(item, dict):
                    raise LoomError("UNREADABLE")
                copies[_read(item, "document_id", str)] = _Copy(
                    _read(item, "revision", str),
                    _read(item, "searchable", bool),
                    _read(item, "access_checked_at", str),
                )
            if ids is not None and not copies.keys() <= asked:
                return await self._stored()
            following = _read(page, "next", str)
            if not following:
                break
            if following == after:
                raise LoomError("UNREADABLE")
            after = following
        if ids is None:
            self._whole = copies
        return copies

    def _kept(self, page: Page) -> Page:
        """`page` without the documents on the source's exclusion list, listed or
        reported removed."""
        if not self._excluded:
            return page
        return dataclasses.replace(
            page,
            items=[item for item in page.items if item.id not in self._excluded],
            gone=[gone for gone in page.gone if gone not in self._excluded],
        )

    async def _held(self, page: Page) -> dict[str, _Copy]:
        """The source's copies of the documents `page` names, by document id. An id
        the ops refuse has no copy and is not asked for."""
        ids = [
            one
            for one in dict.fromkeys([*(item.id for item in page.items), *page.gone])
            if 0 < len(one) <= _ID_CHARS
        ]
        held: dict[str, _Copy] = {}
        for start in range(0, len(ids), STORED_IDS_PER_CALL):
            held.update(await self._stored(ids[start : start + STORED_IDS_PER_CALL]))
        return held

    async def _sync(self, reader: SourceReader) -> str:
        """List the source, upload what changed and report removals, a commit a page.
        Each page asks for the copies of the documents it names, so a turn's reads
        follow what it lists and not what the source holds. The answer is the last
        commit's `listing`: `complete` when the listing reached its end, `partial` when
        the turn or the reader stopped before it."""
        seen: set[str] = set()
        observed: list[tuple[str, str]] = []
        complete = more = False
        pages = reader.list_since(
            self._checkpoint or None, full=self._full, deadline=self._deadline
        )
        try:
            with self._bound():
                # A page is a step: the first, and each after a page with more.
                asks = True
                while True:
                    if asks:
                        await self._step()
                    try:
                        listed = await anext(pages)
                    except StopAsyncIteration:
                        break
                    page = self._kept(listed)
                    self._counts["listed"] += len(page.items)
                    complete, more = page.complete, page.more
                    stored = await self._held(page)
                    observed = [(gone, "gone") for gone in page.gone if gone in stored]
                    for item in page.items:
                        seen.add(item.id)
                        kind, moved = await self._document(reader, item, stored.get(item.id))
                        if moved:
                            # The document lives at the id it moved to: the absence
                            # check must not report a copy there.
                            seen.add(moved)
                        if kind:
                            observed.append((item.id, kind))
                    await self._page(observed, page.checkpoint)
                    observed = []
                    # Past the last page the deadline cuts only the absence check.
                    if more and self._now() >= self._deadline:
                        raise _Spent
                    asks = more
        except _Spent:
            # The page that was cut is listed again by the next turn: its checkpoint is
            # not committed, what its documents showed is.
            if observed:
                await self._page(observed, self._checkpoint)
            return "partial"
        finally:
            close = getattr(pages, "aclose", None)
            if close is not None:
                await close()
        if more:
            # The reader stopped at its own bound: the next turn goes on from the cursor.
            return "partial"
        # Absence is evidence only after a full listing that the reader read whole, and
        # that named every document of the scope and at least one. Finding it reads
        # every copy the source holds, once, and asks a mover where the documents it
        # stored nothing for live.
        if self._full and complete and self._binding.selection == "listed" and seen:
            try:
                copies = await self._stored()
                # An excluded document was dropped from the listing, so the listing is
                # no evidence about it.
                unnamed = {
                    held for held in copies if held not in seen and held not in self._excluded
                }
                await self._locate(unnamed)
                if unnamed and self._now() >= self._deadline:
                    raise _Spent  # no time is left to report them
            except _Spent:
                # The listing named every document: end `complete` and wait the interval, as
                # a turn due at once would be cut at the same place; a held retirement stays.
                self._absence_cut = True
                return "complete"
            absent = [(held, "absent") for held in sorted(unnamed)]
            # Declared on every commit from here on, the last one included: one commit
            # carries OBSERVATIONS_PER_COMMIT at most and cannot show the turn's size.
            self._counts["absent"] = len(absent)
            for start in range(0, len(absent), OBSERVATIONS_PER_COMMIT):
                if self._absent_held:
                    break  # the server retires none of them until a person accepts
                if self._now() >= self._deadline:
                    return "partial"
                await self._commit(
                    listing="complete", observations=absent[start : start + OBSERVATIONS_PER_COMMIT]
                )
            # Each copy the listing did not name is reported, or its retirement held.
            self._absence_checked = True
        return "complete"

    async def _locate(self, unnamed: set[str]) -> None:
        """Drop from `unnamed` each id that a listed document without a put lives at,
        asking the mover about one document at a time until no id is left. A document
        the limit kept out that lives at such an id counts `over_cap_moved`: the copy
        there stays as it was made. Raises `_Spent` at the turn's deadline: each question
        is a request to the upstream, and their number follows the listing, not what the
        turn stores."""
        mover = self._mover
        if mover is None:
            return
        for listed, unsent in self._unlocated:
            if not unnamed:
                return
            if self._now() >= self._deadline:
                raise _Spent
            await self._step()
            with self._bound():
                try:
                    moved = await mover.locate(listed, deadline=self._deadline)
                except ReaderError as e:
                    if e.code not in _ONE_DOCUMENT:
                        raise
                    moved = mover.moved_to(listed)
            if moved in unnamed:
                unnamed.discard(moved)
                if unsent == "over_cap":
                    self._counts["over_cap_moved"] += 1

    @contextlib.contextmanager
    def _bound(self) -> Iterator[None]:
        """Raise `_Spent` for a reader's `timeout` at or past the turn's deadline once a
        commit of the turn landed: the deadline lands in the request in flight, and that
        is the turn's own time bound. A turn that committed nothing keeps the `timeout`,
        so a request that never answers fails the turn and its source backs off, rather
        than being due again at once to be cut at the same request."""
        try:
            yield
        except ReaderError as e:
            # A commit that failed ended the turn, so each one counted has landed.
            if e.code == "timeout" and self._seq and self._now() >= self._deadline:
                raise _Spent from e
            raise

    def _current(self, held: _Copy | None, revision: str) -> bool:
        """Whether the copy `held` is the document at `revision` and can be searched,
        with an access list read recently enough on a mirrored turn: the document is not
        sent again."""
        return bool(
            held
            and held.searchable
            and revision
            and held.revision == revision
            and not self._list_due(held)
        )

    def _list_due(self, held: _Copy) -> bool:
        """Whether a mirrored turn reads the list of the copy `held` again: it is older
        than half the turn's bound, by the wall clock, or has no time it was read."""
        if not self._mirrored or not self._refresh_after_s:
            return False
        at = _epoch(held.access_checked_at)
        return at is None or self._wall() - at >= self._refresh_after_s

    def _count_unsent(self, held: _Copy | None) -> str:
        """Count a document whose stored copy is `held` when the turn sends it no put:
        none after `over_budget`, and none to a new address after `over_cap`. It is
        counted under the answer that stopped it, which is the answer; '' when the turn
        sends the put."""
        if self._over_budget:
            unsent = "over_budget"
        elif held is None and self._at_cap:
            unsent = "over_cap"
        else:
            return ""
        self._counts[unsent] += 1
        return unsent

    async def _document(
        self, reader: SourceReader, item: Listed, held: _Copy | None
    ) -> tuple[str, str]:
        """Sync one listed document, whose stored copy is `held`. The answer is the
        observation the copy earned (`gone`, `denied` or '' for none) and the id the
        reader found the document moved to, else ''."""
        counts = self._counts
        if self._current(held, self._revision(item.revision)):
            counts["unchanged"] += 1
            return "", ""
        if held is None and (unsent := self._count_unsent(None)):
            # Nothing to compare or retire, and its put would not be sent. A mover's
            # document may live at another id, which a full listing asks for if a copy
            # there is unnamed.
            if self._mover is not None:
                self._unlocated.append((item.id, unsent))
            return "", ""
        if self._puts >= self._limits.documents_per_turn or self._now() >= self._deadline:
            raise _Spent
        await self._step()
        try:
            document = await reader.fetch(item.id, deadline=self._deadline)
        except ReaderError as e:
            if e.code not in _ONE_DOCUMENT:
                raise
            # A fetch that failed after the document moved still names where it lives
            # now, so the absence check keeps a copy there.
            moved = (self._mover.moved_to(item.id) if self._mover is not None else None) or ""
            if e.code == "too_large":
                counts["too_large"] += 1
                return "", moved
            if e.code == "profile_refused":
                # Nothing of the record leaves: the copy it holds stays as it is.
                self._profile_refused += 1
                return "", moved
            if held and e.code == "protocol":
                # A fetch that found nothing fails as any unreadable answer does; only
                # the reader's own removal check says the document is gone.
                await self._step()
                if await reader.removed(item.id, deadline=self._deadline) == "gone":
                    return "gone", moved
            counts["failed"] += 1
            return ("denied" if held and e.code == "denied" else ""), moved
        if self._profiled is not None:
            if document.fields_digest != self._profiled.fields_digest:
                self._profile_refused += 1
                return "", ""
            document = dataclasses.replace(document, revision=self._revision(document.revision))
        if document.id == item.id:
            await self._put(document, held)
            return "", ""
        # The upstream moved the document to another id. Its upload is compared with the
        # copy at that id, never the one at the listed id, so an unchanged page is not
        # sent again each turn. Once the moved one is held the listed copy is retired:
        # the upstream's own answer is that the document lives elsewhere. When a person
        # excluded the id it moved to, nothing is uploaded and the listed copy is
        # retired at once: the document stays out where it lives now.
        if document.id in self._excluded:
            return ("gone" if held else ""), document.id
        at_moved = None
        if 0 < len(document.id) <= _ID_CHARS:
            at_moved = (await self._stored([document.id])).get(document.id)
        capped = counts["over_cap"]
        stored = await self._put(document, at_moved)
        if held and counts["over_cap"] > capped:
            # The limit kept the move out: the copy at the listed id stays as it was made.
            counts["over_cap_moved"] += 1
        return ("gone" if held and stored else ""), document.id

    async def _put(self, document: SyncDocument, held: _Copy | None) -> bool:
        """Upload `document`, whose stored copy is `held`, unless that copy is current
        or the turn sends no such put. The answer says whether the source holds the
        document at its revision now."""
        counts = self._counts
        if self._current(held, document.revision):
            counts["unchanged"] += 1
            return True
        if document.access is not None and not self._lists:
            counts["withheld_n1"] += 1
            return False
        if self._count_unsent(held):
            return False
        try:
            arguments = {
                **self._scope(),
                **upload(
                    document, with_access=self._mirrored and self._lists, with_dates=self._dates
                ),
            }
        except UnicodeError:  # text that is not UTF-8 is no document
            counts["failed"] += 1
            return False
        most = self._limits.max_put_bytes
        if most is not None and len(json.dumps(arguments)) > most:
            counts["too_large"] += 1
            return False
        if not await self._backend.still_bound(self._binding):
            raise ReaderError("reconnect_required")
        self._puts += 1
        try:
            # The bound above measured the document alone: the put carries no
            # rate-limit answer (`_exchange`).
            answer = await self._exchange(self._loom.put, arguments)
        except LoomError as e:
            if e.code == _PUT_TOO_LARGE:
                counts["too_large"] += 1
                return False
            if e.code not in _ONE_PUT:
                raise
            counts["failed"] += 1
            return False
        status = answer.get("status")
        if status == "stored":
            counts["uploaded"] += 1
        elif status in _PUT_COUNTED:
            counts[status] += 1
            self._at_cap = self._at_cap or status == "over_cap"
            self._over_budget = self._over_budget or status == "over_budget"
        else:
            raise LoomError("UNREADABLE")
        if status == "unchanged" and self._mirrored:
            # A mirrored turn sends each document whose list is due: the turn's deadline
            # bounds those, and its uploads count only what changed.
            self._puts -= 1
        return status in _PUT_HELD


def upload(document: SyncDocument, *, with_access: bool, with_dates: bool) -> dict[str, Any]:
    """The put op's arguments for `document`, less the turn's own; with `with_access`,
    its access list when it has one, and with `with_dates` its creation time and author
    when it has them."""
    text = document.text.encode()
    payload, encoding = document.text, "identity"
    if len(text) > GZIP_ABOVE_BYTES:
        payload = base64.b64encode(gzip.compress(text, mtime=0)).decode("ascii")
        encoding = "gzip"
    arguments: dict[str, Any] = {
        "document_id": document.id,
        "revision": document.revision,
        "text_sha256": hashlib.sha256(text).hexdigest(),
        "title": document.title[:_TITLE_CHARS],
        # A value over the op's bound is left out: the op would refuse the document.
        "source_link": document.link if len(document.link) <= _LINK_CHARS else "",
        "mime_type": document.mime_type,
        "modified_at": document.modified_at if len(document.modified_at) <= _TIME_CHARS else "",
        "tags": list(document.tags),
        "payload": payload,
        "payload_encoding": encoding,
    }
    if with_dates and document.created_at and len(document.created_at) <= _TIME_CHARS:
        arguments["created_at"] = document.created_at
    if with_dates and document.author:
        arguments["source_author"] = document.author[:_AUTHOR_CHARS]
    access = document.access
    if with_access and access is not None:
        arguments["access"] = {
            "emails": list(access.emails),
            "groups": list(access.groups),
            "domains": list(access.domains),
            "anyone": access.anyone,
            "checked_at": access.checked_at,
        }
    return arguments
