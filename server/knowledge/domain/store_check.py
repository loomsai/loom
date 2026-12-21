"""A recording source's store check and follow-the-store sweeps
(docs/architecture/source-governance.md, "Follow-the-store"): the state row they keep,
the verdict on one store answer, and how a lane shares its time. Pure: no I/O.

Only positive evidence is a deletion: the store answering that it no longer has a
transcript while it still shows the meeting series to the source's credential. Absence
from a listing window, a refusal, a rate limit or a server error never is.

The state row is one `loom.code_index_state` row per source,
`knowledge_source_store_check:<name>`, its value the source id it was written for. The
check fields are written by `knowledge.source.set_retention` (a start) and the worker
(its progress); the sweep fields by the worker alone.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Literal, get_args

from server.knowledge.domain.source_controls import utc_instant
from server.knowledge.domain.sources import source_key

STATE_KEY_PREFIX = "knowledge_source_store_check:"
USABLE_FOR = timedelta(days=7)  # not a setting: the wire contract
# Two requests a second per credential, well under Zoom's LIGHT limit on Pro accounts (30/s)
# with the sync's own calls.
PACE_S = 0.5  # not a setting: the store's per-credential rate limit
LANES = 32  # not a setting: credentials served side by side in one pass
# The share of a lane's time follow-mode sources keep while a check runs on the same
# credential.
FOLLOW_FLOOR = 0.25  # not a setting: the follow sweeps' guaranteed share of a lane
RETRY_RECORDED = 200  # not a setting: bounds the state row
FOLLOW_RECENT = timedelta(days=30)  # the listing window (source_sync_recording.ZOOM_LISTING_DAYS)
FOLLOW_RECENT_EVERY = timedelta(days=1)  # not a setting: how often the recent sweep restarts
FOLLOW_ALL_EVERY = timedelta(days=7)  # not a setting: how often every transcript is asked again

StateName = Literal["none", "running", "done", "failed"]
ShownState = Literal["none", "running", "done", "failed", "stale"]  # the wire's
CHECK_STATES: tuple[StateName, ...] = get_args(StateName)
VERDICTS = ("present", "missing", "unknown")
ABSENT = ("no_transcript", "not_found")  # the store's answers that may be a deletion
UNREADABLE = "Loom couldn't read this check; check again."
CREDENTIAL_REFUSED = "Zoom refused the credential: rotate it."
NOTHING_VISIBLE = "Zoom no longer shows this source's meetings to its credential."


def follow_change_id(source_id: str) -> str:
    """The change id of a follow-mode source's candidate records: per source id, so two
    sources of a namespace never read or cancel each other's."""
    return f"follow_store:{source_id}"


def new_check_id() -> str:
    return "sc_" + uuid.uuid4().hex[:12]


def state_key(name: str) -> str:
    return STATE_KEY_PREFIX + name


def check_lease_name(org: str, namespace: str, name: str) -> str:
    """The lease one source's check or sweep slice holds, so two replicas never ask the
    store about one source at once."""
    return f"knowledge-store-check:{source_key(org, namespace, name)}"


@dataclass(frozen=True, slots=True)
class Sweep:
    """A follow-mode walk over a source's transcripts, in address order."""

    cursor: str = ""  # the last address asked; '' between rounds
    started_at: datetime | None = None  # when the round under way, or the last one, started

    def due(self, now: datetime, every: timedelta) -> bool:
        """Unfinished, or its last round started `every` ago or longer."""
        return bool(self.cursor) or self.started_at is None or now - self.started_at >= every


@dataclass(frozen=True, slots=True)
class CheckState:
    state: StateName = "none"
    check_id: str = ""
    checked: int = 0
    total: int = 0
    missing_at_store: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: str = ""
    cursor: str = ""  # the last address the check asked about; '' at its start
    swept: bool = False  # the walk reached the end: only the retry list is left
    retry: tuple[str, ...] = ()  # addresses with an unknown answer, at most RETRY_RECORDED
    next_attempt_at: datetime | None = None  # the store made the credential wait
    # The check this one replaced: its first slice cancels that check's open candidates,
    # which would hide their addresses from this check's records.
    replaces: str = ""
    recent: Sweep = field(default_factory=Sweep)  # follow mode: transcripts inside FOLLOW_RECENT
    all: Sweep = field(default_factory=Sweep)  # follow mode: every transcript

    def usable_until(self) -> datetime | None:
        """Until when a done check turns follow-the-store on."""
        if self.state != "done" or self.finished_at is None:
            return None
        return self.finished_at + USABLE_FOR

    def shown(self, now: datetime) -> ShownState:
        """`stale` for a done check past `usable_until`, else the state."""
        until = self.usable_until()
        return "stale" if until is not None and until <= now else self.state

    def waits(self, now: datetime) -> bool:
        """The store limited the credential's rate, failed to answer it or refused it, and
        its wait has not ended."""
        return self.next_attempt_at is not None and now < self.next_attempt_at


def started(stored: CheckState, check_id: str, total: int, now: datetime) -> CheckState:
    """A new check over `stored`: its sweeps and the store's wait kept, the check it
    replaces named."""
    return replace(
        stored,
        state="running",
        check_id=check_id,
        replaces=stored.check_id,
        checked=0,
        total=total,
        missing_at_store=0,
        started_at=utc_instant(now),
        finished_at=None,
        error="",
        cursor="",
        swept=False,
        retry=(),
    )


def merged(stored: CheckState, ran: CheckState, after: CheckState) -> CheckState:
    """What a slice that started from `ran` and ended at `after` writes over the row as it
    is now: the check's fields only while it is still the check the slice ran (an op may
    have started another meanwhile), the sweeps and the store's wait always."""
    if stored.check_id != ran.check_id or stored.started_at != ran.started_at:
        return replace(
            stored, recent=after.recent, all=after.all, next_attempt_at=after.next_attempt_at
        )
    return after


def verdict(answer: str, *, series_visible: bool) -> str:
    """present, missing or unknown, from the store's answer about one recording
    (`recording.recording_state`): no transcript or no recording is a deletion only while
    the store still shows the meeting series to the credential."""
    if answer == "present":
        return "present"
    if answer in ABSENT and series_visible:
        return "missing"
    return "unknown"


def share_until(now: float, end: float, left: int) -> float:
    """When a slice that starts at `now` ends: an equal share of the time to `end` among
    the `left` slices not started yet, so one that ends early hands its time on."""
    return now + max(0.0, end - now) / max(1, left)


def checks_end(start: float, stop_at: float, *, follow_due: bool) -> float:
    """Where a lane's running checks stop sharing its time: FOLLOW_FLOOR of it is left to
    the follow-mode sources while one of them has a sweep due."""
    floor = FOLLOW_FLOOR if follow_due else 0.0
    return start + (1.0 - floor) * max(0.0, stop_at - start)


# ---------------------------------------------------------------------------------------
# The state row
# ---------------------------------------------------------------------------------------


def _time(raw: Any) -> datetime | None:
    if raw in (None, ""):
        return None
    if not isinstance(raw, str):
        raise ValueError("a time is not text")
    return utc_instant(datetime.fromisoformat(raw))


def _text(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError("a text is not text")
    return raw


def _state(raw: Any) -> StateName:
    for state in CHECK_STATES:
        if raw == state:
            return state
    raise ValueError("an unknown state")


def _count(raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ValueError("a count is not a count")
    return raw


def _sweep(raw: Any) -> Sweep:
    if raw is None:
        return Sweep()
    if not isinstance(raw, dict):
        raise ValueError("a sweep is not an object")
    return Sweep(_text(raw.get("cursor", "")), _time(raw.get("started_at")))


def decode(state_value: str, detail: str, *, source_id: str) -> CheckState:
    """The source's state; `none` for no row or a row of another source id. A row that
    does not decode reads `failed`, never `done`: it turns nothing on."""
    if state_value != source_id or not detail:
        return CheckState()
    try:
        raw = json.loads(detail)
        if not isinstance(raw, dict):
            raise ValueError("not an object")
        retry = raw.get("retry", [])
        if not isinstance(retry, list):
            raise ValueError("a retry list is not a list")
        return CheckState(
            state=_state(raw.get("state", "none")),
            check_id=_text(raw.get("check_id", "")),
            checked=_count(raw.get("checked", 0)),
            total=_count(raw.get("total", 0)),
            missing_at_store=_count(raw.get("missing_at_store", 0)),
            started_at=_time(raw.get("started_at")),
            finished_at=_time(raw.get("finished_at")),
            error=_text(raw.get("error", "")),
            cursor=_text(raw.get("cursor", "")),
            swept=raw.get("swept", False) is True,
            retry=tuple(_text(r) for r in retry[:RETRY_RECORDED]),
            next_attempt_at=_time(raw.get("next_attempt_at")),
            replaces=_text(raw.get("replaces", "")),
            recent=_sweep(raw.get("recent")),
            all=_sweep(raw.get("all")),
        )
    except (TypeError, ValueError):
        return CheckState(state="failed", error=UNREADABLE)


def left_open(state_value: str, detail: str) -> list[str]:
    """The candidate ids a row written for source id `state_value` may hold open: that
    source's follow id, its check's and the one that check replaced. For a row no active
    source holds, these are cancelled before the row is emptied or written over."""
    if not state_value:
        return []
    ran = decode(state_value, detail, source_id=state_value)
    return [i for i in (follow_change_id(state_value), ran.check_id, ran.replaces) if i]


def _iso(at: datetime | None) -> str | None:
    return utc_instant(at).isoformat() if at is not None else None


def encode(state: CheckState) -> str:
    raw = asdict(state)
    for key in ("started_at", "finished_at", "next_attempt_at"):
        raw[key] = _iso(raw[key])
    for key in ("recent", "all"):
        raw[key]["started_at"] = _iso(raw[key]["started_at"])
    raw["retry"] = list(state.retry[:RETRY_RECORDED])
    return json.dumps({"v": 1, **raw}, sort_keys=True)
