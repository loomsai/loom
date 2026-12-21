"""Why a deleted document was deleted, as `knowledge.list deleted_only` names it
(docs/features/knowledge.md, "Restoring a deleted document"). Pure: no I/O.

Each reason comes from what the page reads: the address's move row, else its newest
delete row, the active sources and their exclusion lists as they stand, the restorable
record of the document's id, and the source retirement rows, which name a source and a
time but no address."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Final, Literal, cast, get_args

from server.knowledge.domain.removals import RESTORABLE_CAUSES, Removal

DeletedReason = Literal[
    "", "person", "moved", "excluded", "source_retired", "store_retired", "copy_expired"
]
DELETED_REASONS: Final[tuple[DeletedReason, ...]] = get_args(DeletedReason)
# not a setting: how far from a tombstone a removal's audit row still counts for it. A
# delete row counts from this long before the tombstone (`deletions.removal_events`; a move
# row has its own bounds there); a source retirement row matches a tombstone up to this
# long after it (`matched_retirement`), as retire_listed writes its row right after the
# page's tombstones.
RETIREMENT_MATCH: Final = timedelta(seconds=60)
# `subject.reason` of a source retirement's knowledge.delete row -> deleted_reason
# (server/knowledge/store/source_retirements.py REMOVED, ACCESS_CHANGED, EXPIRED, REVOKED,
# REPORTED, KEPT_OUT). `excluded` is not here: only the exclusion list as read now says
# `excluded`, so a copy let back in since reads by its other facts.
RETIREMENT_REASONS: Final[MappingProxyType[str, DeletedReason]] = MappingProxyType(
    {
        "removed": "source_retired",
        "access_changed": "source_retired",
        "expired": "copy_expired",
        "revoked": "copy_expired",
        "reported": "store_retired",
        "kept_out": "store_retired",
    }
)


@dataclass(frozen=True, slots=True)
class Retirement:
    """One retirement row of a source: its reason, who retired and when."""

    source_name: str
    reason: str
    actor: str
    ts: datetime


def matched_retirement(
    retirements: Sequence[Retirement], sources: Collection[str], deleted_at: datetime
) -> Retirement | None:
    """The earliest retirement of one of `sources` at or after `deleted_at` and at most
    RETIREMENT_MATCH after it; None when there is none."""
    return min(
        (
            r
            for r in retirements
            if r.source_name in sources and deleted_at <= r.ts <= deleted_at + RETIREMENT_MATCH
        ),
        key=lambda r: r.ts,
        default=None,
    )


def deleted_reason(
    *,
    sources: Sequence[str],
    active: Collection[str],
    listed_by: str,
    event_type: str,
    event_actor: str,
    sync_actor: str,
    record: Removal | None,
    retirement: Retirement | None,
) -> tuple[DeletedReason, str]:
    """(deleted_reason, deleted_source), first match:
    1. listed_by (the active source whose exclusion list names the address) -> excluded
    2. a knowledge.move row -> moved
    3. a knowledge.delete or knowledge.bulk_delete row by someone other than the sync
       -> person
    4. source tags, none of them active -> source_retired, the first
    5. a restorable record of this doc_id -> its cause, its source
    6. a retirement row whose reason RETIREMENT_REASONS maps -> that, its source
    7. a knowledge.delete row by the sync (gone from the listing, or re-addressed)
       -> store_retired, the first source
    8. ("", "")"""
    first = sources[0] if sources else ""
    deletes = ("knowledge.delete", "knowledge.bulk_delete")
    if listed_by:
        return "excluded", listed_by
    if event_type == "knowledge.move":
        return "moved", ""
    if event_type in deletes and event_actor != sync_actor:
        return "person", ""
    if sources and not any(s in active for s in sources):
        return "source_retired", first
    if record is not None and record.cause in RESTORABLE_CAUSES:
        return cast(DeletedReason, record.cause), record.source_name or first
    if retirement is not None and retirement.reason in RETIREMENT_REASONS:
        return RETIREMENT_REASONS[retirement.reason], retirement.source_name
    if event_type == "knowledge.delete":
        return "store_retired", first
    return "", ""


__all__ = [
    "DELETED_REASONS",
    "DeletedReason",
    "RETIREMENT_MATCH",
    "RETIREMENT_REASONS",
    "Retirement",
    "deleted_reason",
    "matched_retirement",
]
