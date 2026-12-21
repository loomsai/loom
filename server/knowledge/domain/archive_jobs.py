"""A chat source's archive import jobs (`loom.knowledge_source_archive_imports`,
docs/architecture/document-sources.md#archive-import): the job and decision rows, and the
one rule that reads a job's state from them. Pure: no I/O.

A job row is written by the dry run and then by the sync worker alone; each decision a
person makes (`DECISION_KINDS`) is a row of its own, so neither writer replaces the
other's row. The stored state is what the worker last wrote; `effective_state` folds in
the decisions it has not acted on yet and the stall rule. A state this build does not know
(a later build's) counts as active, open and holding its parts until it stalls, so the
caps and the part hold fail closed while builds of two versions serve.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from server.knowledge.domain.source_controls import utc_instant
from server.knowledge.domain.sources import json_object

# The migration that creates the table; tests/unit/test_archive_jobs.py ties it to the
# file. The op and the sync leg write nothing until every live process runs it.
ARCHIVE_IMPORT_MIGRATION: Final = 280
ROW_KINDS: Final = ("job", "preview", "confirm", "cancel", "undo_preview", "undo", "index")
DECISION_KINDS: Final = ("preview", "confirm", "cancel", "undo_preview", "undo")
# 'index' is the cross-day thread index of the channel an import reads, written by the
# sync worker: neither the job row nor a decision, and no JobView holds it.
JOB_STATES: Final = (
    "previewing",
    "previewed",
    "refused",
    "running",
    "done",
    "failed",
    "cancelled",
    "undoing",
    "undone",
)
# The stored states an import ends in, which an undo can follow.
ENDED: Final = frozenset({"done", "cancelled", "failed", "undone"})
JOB_STALL: Final = timedelta(days=7)  # not a setting: an open job unchanged this long ends
# Not a setting: how long a previewed import takes a confirm, from the preview's end. A
# large preview takes many turns and its confirm often comes hours later; the job holds its
# parts meanwhile, and the run reports the channels that changed since the preview.
ARCHIVE_PREVIEW_TTL: Final = timedelta(hours=24)
# Counted toward the org's job cap (`is_active`).
ACTIVE: Final = frozenset({"previewing", "queued", "running", "undo_queued", "undoing"})
# A source holds at most one job in these (`is_open`).
OPEN: Final = ACTIVE | {"cancelling"}
# The states whose upload parts the blob sweep keeps.
HOLDING: Final = frozenset({"previewing", "previewed", "queued", "running", "cancelling"})
# The states that read `stalled` once the job is unchanged for JOB_STALL.
STALLS: Final = frozenset(
    {"previewing", "queued", "running", "cancelling", "undo_queued", "undoing"}
)
KNOWN: Final = frozenset(
    {*JOB_STATES, "queued", "expired", "superseded", "cancelling", "undo_queued", "stalled"}
)
JOB_ID: Final = re.compile(r"ai_[0-9a-f]{24}")
# The cancel a source's removal writes: no turn of a removed source runs again.
SOURCE_REMOVED: Final = "source_removed"

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class JobRow:
    """A job row; every time is aware UTC at millisecond precision."""

    org: str
    namespace: str
    source_name: str
    source_id: str
    job_id: str
    state: str
    created_at: datetime
    changed_at: datetime
    error: str = ""
    paused_reason: str = ""
    upload_ids: tuple[str, ...] = ()
    part_sha256: tuple[str, ...] = ()
    archive_bytes: int = 0
    channels: tuple[str, ...] = ()
    since: datetime | None = None
    until: datetime | None = None
    team_id: str = ""
    preview: str = "{}"
    preview_sha256: str = ""
    expires_at: datetime | None = None
    counts: str = "{}"
    checkpoint: str = "{}"
    started_at: datetime | None = None
    ended_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class DecisionRow:
    """A decision row. `decided_by` is the deciding token's principal; `created_at` is set
    by the deciding call, and a user erasure's blank of `decided_by` keeps it."""

    org: str
    namespace: str
    source_name: str
    source_id: str
    job_id: str
    row_kind: str  # one of DECISION_KINDS
    decided_by: str
    created_at: datetime
    decided_sha256: str = ""
    reason: str = ""
    # undo_preview rows: the counts, their hash and the hash's expiry
    preview: str = "{}"
    preview_sha256: str = ""
    expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class JobView:
    """A job row and its decisions by row kind."""

    job: JobRow
    decisions: Mapping[str, DecisionRow]


def new_job_id() -> str:
    return "ai_" + uuid.uuid4().hex[:24]


def last_change(view: JobView) -> datetime:
    """When the job last moved: its row, or a confirm or an undo. An undo dry run, a
    cancel and a user erasure's blank of a decision never make a stalled job live again."""
    moved = [view.decisions[k].created_at for k in ("confirm", "undo") if k in view.decisions]
    return max([view.job.changed_at, *moved])


def undo_pending(view: JobView) -> bool:
    """An undo row newer than the undo the worker last took up (`checkpoint["undo_of"]`,
    absent before the first). By `created_at`, never by version: a user erasure rewrites
    the row at a new version, which must not revive a finished undo."""
    undo = view.decisions.get("undo")
    if undo is None:
        return False
    taken = json_object(view.job.checkpoint).get("undo_of")
    try:
        since = utc_instant(datetime.fromisoformat(taken)) if isinstance(taken, str) else _EPOCH
    except ValueError:
        since = _EPOCH
    return undo.created_at > since


def live_state(view: JobView, now: datetime) -> str:
    """The job's state before the stall rule, which the worker reads to tell how a stalled
    job stalled; every other reader takes `effective_state`."""
    s, d = view.job.state, view.decisions
    if s == "refused":
        return s
    cancel = d.get("cancel")
    removed = cancel is not None and cancel.reason == SOURCE_REMOVED
    if s in ENDED:
        return "undo_queued" if undo_pending(view) and not removed else s
    if s == "previewed":
        if cancel is not None:
            return "superseded" if cancel.reason == "superseded" else "cancelled"
        if "confirm" not in d:
            expires = view.job.expires_at
            return "previewed" if expires is not None and expires > now else "expired"
        return "queued"
    if s in ("previewing", "running"):
        if removed:
            return "cancelled"
        return "cancelling" if cancel is not None else s
    if s == "undoing" and removed:  # the ended state the undo started from
        before = json_object(view.job.checkpoint).get("undo_from")
        return before if isinstance(before, str) and before in ENDED else "cancelled"
    return s  # undoing, or a state a later build writes


def effective_state(view: JobView, now: datetime) -> str:
    """The job's state: `live_state`, read `stalled` once a state that waits on the worker
    has not moved for JOB_STALL."""
    s = live_state(view, now)
    stalls = s in STALLS or s not in KNOWN
    return "stalled" if stalls and now - last_change(view) >= JOB_STALL else s


def is_active(state: str) -> bool:
    """Whether a job in `state` (an effective state) counts toward the org's job cap: one
    of ACTIVE, or a state this build does not know."""
    return state in ACTIVE or state not in KNOWN


def is_open(state: str) -> bool:
    """Whether a job in `state` (an effective state) keeps its source from taking another
    dry run, confirm or undo: one of OPEN, or a state this build does not know."""
    return state in OPEN or state not in KNOWN


def holds_parts(state: str) -> bool:
    """Whether a job in `state` (an effective state) keeps its upload parts from the sweep:
    one of HOLDING, or a state this build does not know."""
    return state in HOLDING or state not in KNOWN
