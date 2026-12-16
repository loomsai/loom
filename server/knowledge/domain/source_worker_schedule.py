"""When a source assigned to a worker subject is due, whether its turn lists everything,
and what a turn's outcome leaves in the source's sync state. Pure: no I/O.

A worker beside an account host asks for work (`knowledge.source.worker.claim`) and closes
each turn itself (`knowledge.source.worker.commit`). The state row those two ops read and
write is the source's sync state (`server/knowledge/store/sources.py`: a
`knowledge_source:<name>` row on ClickHouse, a `loom.cursors` row in Postgres mode), under
the keys of `TurnState`; a request (`knowledge.source.sync_now`) sets `requested_at` beside
them. Every key `TurnState` reads is in the row's `detail`, so the claims' offers read no
map entry.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from server.core.datetimes import as_aware_utc
from server.knowledge.domain import source_worker_held as holds
from server.knowledge.domain.mcp_worker_source import copied_at
from server.knowledge.domain.sources import CUT_RATE_LIMITED, CUT_READER_BOUND

OK = "ok"
IMPORTING = "importing"
NEEDS_RECONNECT = "needs_reconnect"
BLOCKED = "blocked"
FAILED = "failed"
REVOKED = "revoked"
# A status only a person ends: by changing the assignment, or for the first two by
# asking for a sync.
NEEDS_PERSON = frozenset({NEEDS_RECONNECT, BLOCKED, REVOKED})
# What a turn that ended without an error leaves.
HEALTHY = frozenset({OK, IMPORTING})

# What a turn's error code leaves: the status, and whether the code is its reason.
_ERRORS: dict[str, tuple[str, bool]] = {
    "reconnect_required": (NEEDS_RECONNECT, False),
    "tool_not_allowed": (BLOCKED, True),
    "server_off": (BLOCKED, True),
    "mapping_changed": (BLOCKED, True),
    "rate_limited": (FAILED, True),
    "upstream_unavailable": (FAILED, True),
    "timeout": (FAILED, True),
    "protocol": (FAILED, True),
    "internal": (FAILED, True),
    "access_revoked": (REVOKED, False),
}
ERROR_CODES = tuple(sorted(_ERRORS))
MAX_BACKOFF_SECONDS = 6 * 3600  # not a setting: the longest a failing source waits
MAX_CHECKPOINT_BYTES = 4096  # not a setting: the commit op's wire contract
SILENT_SECONDS = 86_400  # not a setting: a day, past which a healthy source counts as silent
EXPIRED_WEEK_SECONDS = 7 * 86_400  # not a setting: the week the source list counts expiries in


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _number(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _time(value: str) -> datetime | None:
    try:
        return as_aware_utc(datetime.fromisoformat(value)) if value else None
    except ValueError:
        return None


@dataclass(frozen=True)
class TurnState:
    """The part of a stored sync state the turn ops read; a key of another type reads
    as unset."""

    requested_at: str = ""
    # Whether the waiting request asked for a full listing.
    request_full: bool = False
    # Whether the waiting request accepts a retirement the share guard held: the stored
    # `accept_absent` is that request's own stamp, so one left by a request that ended,
    # or was stamped again, accepts nothing.
    request_accept_absent: bool = False
    # Whether a full request was made while a turn that started with the waiting one
    # ran: that turn's end makes it the waiting request.
    full_again: bool = False
    # The worker's own cursor, at most MAX_CHECKPOINT_BYTES; returned by claim only.
    checkpoint: str = ""
    # The turn whose commit wrote last (the row version it ran on and the digest of its
    # claim), and that turn's highest `seq`.
    turn: str = ""
    turn_seq: int = 0
    # Whether that turn's last commit landed: its retry is answered without its lease.
    turn_done: bool = False
    turn_ended_at: str = ""
    # The registry row's version the last ended turn ran on.
    turn_version: int = 0
    turn_partial: bool = False
    last_full_at: str = ""
    verified_at: str = ""
    # Whole seconds between the last two turns that ended without an error; 0 until the
    # first turn of the source's second pass.
    verified_gap_s: int = 0
    # When the source's copies were last queued for retirement because nobody had
    # verified it within the copy age bound.
    copies_expired_at: str = ""
    failures: int = 0
    not_before: str = ""
    status: str = ""
    reason: str = ""
    # The row version a status that needs a person was decided on.
    decided_version: int = 0
    counts: dict[str, int] = field(default_factory=dict)
    # Copies the commits of that turn retired; with revoked access, every copy the
    # source held when its retirement was queued.
    retired: int = 0
    # `absent` observations the commits of that turn carried, applied or held; 0 for a
    # count stored for another turn (`absent_turn`).
    absent_seen: int = 0
    # The absent total of the last turn that measured its share while its retirement is
    # held, 0 when it was applied; and the copies that share was measured against.
    absent_held: int = 0
    copies: int = 0


def turn_state(detail: dict[str, Any]) -> TurnState:
    counts = detail.get("counts")
    requested_at = _text(detail.get("requested_at"))
    turn = _text(detail.get("turn"))
    return TurnState(
        requested_at=requested_at,
        request_full=detail.get("full") is True,
        request_accept_absent=bool(requested_at) and detail.get("accept_absent") == requested_at,
        full_again=detail.get("full_again") is True,
        checkpoint=_text(detail.get("checkpoint")),
        turn=turn,
        turn_seq=_number(detail.get("turn_seq")),
        turn_done=detail.get("turn_done") is True,
        turn_ended_at=_text(detail.get("turn_ended_at")),
        turn_version=_number(detail.get("turn_version")),
        turn_partial=detail.get("turn_partial") is True,
        last_full_at=_text(detail.get("last_full_at")),
        verified_at=_text(detail.get("verified_at")),
        verified_gap_s=_number(detail.get("verified_gap_s")),
        copies_expired_at=_text(detail.get("copies_expired_at")),
        failures=_number(detail.get("failures")),
        not_before=_text(detail.get("not_before")),
        status=_text(detail.get("status")),
        reason=_text(detail.get("reason")),
        decided_version=_number(detail.get("decided_version")),
        counts={k: _number(v) for k, v in counts.items()} if isinstance(counts, dict) else {},
        retired=_number(detail.get("retired")),
        absent_seen=_number(detail.get("absent_seen")) if detail.get("absent_turn") == turn else 0,
        absent_held=_number(detail.get("absent_held")),
        copies=_number(detail.get("copies")),
    )


def interval_seconds(
    *, selection: str, changed_since: bool, sync_interval: int, full_interval: int
) -> int:
    """Seconds between a source's turns: the sync interval for named documents and for a
    container asked only for what changed, the full interval for a container listed
    whole each time."""
    return sync_interval if selection == "selected" or changed_since else full_interval


def gap_seconds(state: TurnState, *, interval: int) -> int:
    """Seconds between the source's verified turns: the gap its last two left, and
    until the first turn of its second pass `interval`, what its schedule gives
    (`interval_seconds`)."""
    return state.verified_gap_s if state.verified_gap_s > 0 else interval


def needs_person(state: TurnState, version: int) -> bool:
    """Whether no turn starts until a person acts: the status was decided on this row
    version and nothing has asked since. A request ends the wait of `needs_reconnect`
    and `blocked`; only a new row version ends `revoked`."""
    if state.status not in NEEDS_PERSON or state.decided_version != version:
        return False
    return state.status == REVOKED or not state.requested_at


def due_at(state: TurnState, *, version: int, interval: int, now: datetime) -> datetime:
    """When the source's next turn may start, `now` or earlier when it is due: at once
    for a request, after a partial turn and for a registration changed since the last
    turn, else an interval after that turn ended; and never before `not_before` unless a
    request is set."""
    if state.requested_at:
        return now
    ended = _time(state.turn_ended_at)
    at_once = state.turn_partial or ended is None or version != state.turn_version
    at = now if at_once or ended is None else ended + timedelta(seconds=interval)
    held = _time(state.not_before)
    return at if held is None else max(at, held)


def due(state: TurnState, *, version: int, interval: int, now: datetime) -> bool:
    return due_at(state, version=version, interval=interval, now=now) <= now


def full(state: TurnState, *, version: int, full_interval: int, now: datetime) -> bool:
    """Whether the turn lists everything: the request asks for it, no full listing has
    completed within the full interval, or the registration changed since the last
    turn."""
    listed = _time(state.last_full_at)
    return (
        (bool(state.requested_at) and state.request_full)
        or listed is None
        or now - listed >= timedelta(seconds=full_interval)
        or version != state.turn_version
    )


def verified_stamp(state: TurnState, *, created_at: datetime) -> datetime:
    """When the source's connection was last verified: when its worker last ended a turn
    without an error, or the source's creation when that never happened or its time does
    not parse. A paused source has the stamp any other has."""
    return _time(state.verified_at) or created_at


def unverified_seconds(state: TurnState, *, created_at: datetime, now: datetime) -> float:
    """Seconds since the source's connection was last verified (`verified_stamp`). The
    worker's own statement, which bounds how long a silent worker's copies are served;
    it is no evidence of a reader's permission."""
    return (now - verified_stamp(state, created_at=created_at)).total_seconds()


def silent(
    state: TurnState, *, created_at: datetime, paused: bool, now: datetime, max_age: int
) -> bool:
    """Whether the source is silent: it is not paused, its last turn ended ok or
    importing, and nobody has verified it for more than SILENT_SECONDS and at most
    `max_age`, the copy age bound, so its copies are still stored."""
    if paused or state.status not in HEALTHY:
        return False
    return SILENT_SECONDS < unverified_seconds(state, created_at=created_at, now=now) <= max_age


def source_freshness(
    detail: dict[str, Any] | None, *, worker_copy_digest: str | None, now: datetime
) -> str:
    """Whether the source of a worker's copy is syncing, from the source's sync state
    `detail` (None when it has no row or was not read): `unchanged`, `not_syncing` or
    `unknown`. An MCP worker source's copy (`worker_copy_digest`, the resource digest
    its address names) is judged by its own copied stamp alone: the state keeps one
    per resource. An assigned source's copy is `not_syncing` when the source needs a
    person, its last turn failed or nobody verified it for more than SILENT_SECONDS,
    and `unchanged` only when a verified turn was read and the status is in HEALTHY.
    A state with no stamp, or a status this build does not know, is `unknown`."""
    if detail is None:
        return "unknown"
    if worker_copy_digest is not None:
        status, stamp = OK, _time(copied_at(detail, worker_copy_digest))
    else:
        state = turn_state(detail)
        if state.status in NEEDS_PERSON or state.status == FAILED:
            return "not_syncing"
        status, stamp = state.status, _time(state.verified_at)
    if stamp is None:
        return "unknown"
    if (now - stamp).total_seconds() > SILENT_SECONDS:
        return "not_syncing"
    return "unchanged" if status in HEALTHY else "unknown"


def expired_within(copies_expired_at: str, *, now: datetime) -> bool:
    """Whether a source's copies were retired for their age (`copies_expired_at`, as the
    state holds it) within the last EXPIRED_WEEK_SECONDS; False for an empty or unreadable time."""
    at = _time(copies_expired_at)
    return at is not None and (now - at).total_seconds() <= EXPIRED_WEEK_SECONDS


def outcome(error: str, listing: str) -> tuple[str, str]:
    """(status, reason) a turn that ended with `error` leaves; KeyError for an error code
    the table does not hold."""
    if not error:
        return (OK if listing == "complete" else IMPORTING), ""
    status, named = _ERRORS[error]
    return status, error if named else ""


def backoff_seconds(interval: int, failures: int) -> int:
    """Seconds a source that failed `failures` turns in a row waits: the interval
    doubled for each, MAX_BACKOFF_SECONDS at most."""
    return int(min(interval * 2 ** min(failures, 32), MAX_BACKOFF_SECONDS))


def own_request(state: TurnState, claimed_at: datetime) -> bool:
    """Whether the waiting request is the one the turn claimed at `claimed_at` started
    with: it was set by then. A later one waits for the next turn."""
    asked = _time(state.requested_at)
    return asked is not None and asked <= claimed_at


def accepts_absent(state: TurnState, claimed_at: datetime) -> bool:
    """Whether the turn claimed at `claimed_at` started with a request that accepts the
    retirement the share guard holds: an acceptance asked after the claim is the next
    turn's."""
    return state.request_accept_absent and own_request(state, claimed_at)


def claimed_full(
    state: TurnState, *, version: int, full_interval: int, claimed_at: datetime
) -> bool:
    """Whether the turn claimed at `claimed_at` on row version `version` was answered
    `full`: `full` on the state as that claim saw it, where a request set since is not
    its own."""
    claimed = (
        state
        if own_request(state, claimed_at)
        else replace(state, requested_at="", request_full=False)
    )
    return full(claimed, version=version, full_interval=full_interval, now=claimed_at)


def ended(
    detail: dict[str, Any],
    *,
    version: int,
    listing: str,
    error: str,
    interval: int,
    full_interval: int,
    claimed_at: datetime,
    now: datetime,
) -> dict[str, Any]:
    """The sync state a turn's last commit leaves, from the state `detail` it read; the
    turn was claimed at `claimed_at` on row version `version`. A full listing that
    completes sweeps the record of the puts a required suite holds, and revoked access
    clears it (`source_worker_held`)."""
    state = turn_state(detail)
    own = own_request(state, claimed_at)
    was_full = claimed_full(
        state, version=version, full_interval=full_interval, claimed_at=claimed_at
    )
    status, reason = outcome(error, listing)
    stamp = now.replace(microsecond=0).isoformat()
    complete = listing == "complete" and not error
    after = dict(detail)
    after.update(
        turn_ended_at=stamp,
        turn_version=version,
        turn_partial=listing == "partial" and not error,
        status=status,
        reason=reason,
        failures=state.failures + 1 if error else 0,
    )
    after.pop("not_before", None)
    after.pop("decided_version", None)
    if status in NEEDS_PERSON:
        after["decided_version"] = version
    if status == FAILED:
        wait = timedelta(seconds=backoff_seconds(interval, after["failures"]))
        after["not_before"] = (now + wait).replace(microsecond=0).isoformat()
    if not error:
        # The gap is kept only between two stamps: a first verified turn writes no key,
        # and a stamp ahead of `now` keeps 0.
        verified = _time(state.verified_at)
        if verified is not None:
            gap = max(0, int((now.replace(microsecond=0) - verified).total_seconds()))
            # A turn that goes on with a partial listing is the same pass over the
            # source, due at once: it keeps the gap that pass began with when that is
            # the longer, and writes none when the pass is the source's first, so the
            # gap says how far apart the passes are.
            if not state.turn_partial:
                after["verified_gap_s"] = gap
            elif state.verified_gap_s:
                after["verified_gap_s"] = max(gap, state.verified_gap_s)
        after["verified_at"] = stamp
    if was_full:
        # A full listing that has not completed leaves none recorded, so every later
        # turn is full until one completes.
        after["last_full_at"] = stamp if complete else ""
        if complete:
            # The listing named every document: a held put it did not repeat is of a
            # document that left the source or whose text is the stored copy's again.
            after = holds.swept(after)
    if status == REVOKED:
        # The source reads no document and every copy goes: nothing it listed is held.
        after = holds.cleared(after)
    # A turn that ended answers the request it started with, unless its listing goes on:
    # after an error the back-off, or the person the status names, decides the next turn.
    if own and (complete or error):
        after.pop("requested_at", None)
        after.pop("full", None)
        # An acceptance is the request's: it goes with it, for one turn only.
        after.pop("accept_absent", None)
        # A full request made while the turn ran waits from here on, stamped after the
        # claim as any request made during a turn is: the next turn starts with it, and
        # after an error it starts that turn as a request made then would.
        after.pop("full_again", None)
        if state.full_again:
            after.update(requested_at=now.isoformat(timespec="microseconds"), full=True)
    return after


def cut_reason_of(state: TurnState) -> str:
    """Which bound cut an assigned source's ended turn short; '' when it ran to its end.
    A partial listing is the worker's or its reader's own bound: the commit says only
    that the listing goes on."""
    if state.turn_partial:
        return CUT_READER_BOUND
    if state.status == FAILED and state.reason == "rate_limited":
        return CUT_RATE_LIMITED
    return ""


def shown(detail: dict[str, Any], *, version: int, interval: int, now: datetime) -> dict[str, Any]:
    """What every reader of the namespace sees of an assigned source's sync: the waiting
    request, the last turn's end, status and reason, which bound cut that turn short,
    when the source was last verified, the seconds between its verified turns
    (`gap_seconds`) and when its next turn is due ('' while a person must act), when its
    copies were last retired for their age, when a full listing last completed, the
    retirement the share guard holds with the copies it was measured against (both 0
    when none is held), and the turn's counts and the copies it retired as the sync
    block names them."""
    state = turn_state(detail)
    counts = state.counts
    refused = {
        k: counts[k] for k in ("too_large", "failed", "over_cap", "over_budget") if counts.get(k)
    }
    waiting = needs_person(state, version)
    return {
        "requested_at": state.requested_at,
        "last_synced_at": state.turn_ended_at,
        "status": state.status,
        "reason": state.reason,
        "cut_reason": cut_reason_of(state),
        "verified_at": state.verified_at,
        "verified_gap_seconds": gap_seconds(state, interval=interval),
        "copies_expired_at": state.copies_expired_at,
        "last_full_at": state.last_full_at,
        "absent_held": state.absent_held,
        "copies": state.copies if state.absent_held else 0,
        "next_due_at": ""
        if waiting
        else due_at(state, version=version, interval=interval, now=now)
        .replace(microsecond=0)
        .isoformat(),
        "documents_seen": counts.get("listed", 0),
        "changed": counts.get("uploaded", 0),
        "removed": state.retired,
        "unconverted": sum(refused.values()),
        "unconverted_reasons": refused,
    }


__all__ = [
    "BLOCKED",
    "ERROR_CODES",
    "EXPIRED_WEEK_SECONDS",
    "FAILED",
    "HEALTHY",
    "IMPORTING",
    "MAX_BACKOFF_SECONDS",
    "MAX_CHECKPOINT_BYTES",
    "NEEDS_PERSON",
    "NEEDS_RECONNECT",
    "OK",
    "REVOKED",
    "SILENT_SECONDS",
    "TurnState",
    "accepts_absent",
    "backoff_seconds",
    "claimed_full",
    "cut_reason_of",
    "due",
    "due_at",
    "ended",
    "expired_within",
    "full",
    "gap_seconds",
    "interval_seconds",
    "needs_person",
    "outcome",
    "own_request",
    "shown",
    "silent",
    "source_freshness",
    "turn_state",
    "unverified_seconds",
    "verified_stamp",
]
