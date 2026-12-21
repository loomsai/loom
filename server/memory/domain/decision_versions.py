"""A decision key's versions: their order, which one is current, and which lineage edges
support each (docs/architecture/decision-lineage.md, Versions and their sources). Pure: no
I/O."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from server.memory.domain.lineage import LineageEdge


@dataclass(frozen=True, slots=True)
class VersionStamp:
    record_id: str
    said_at: datetime | None  # None when the record stores no said time
    ingested_at: datetime


def _order(stamp: VersionStamp) -> tuple[datetime, datetime]:
    return (stamp.said_at or stamp.ingested_at, stamp.ingested_at)


def oldest_first(stamps: Sequence[VersionStamp]) -> list[VersionStamp]:
    """`stamps` oldest first: by said time (its ingest time for a version that stores
    none), then by ingest time, the order the key's record history reads its records in."""
    return sorted(stamps, key=_order)


def current(stamps: Sequence[VersionStamp], *, active_id: str | None) -> str | None:
    """The record id of the version the key serves: its active record, as the record
    history answers it; else the version said latest, ingest time breaking ties; None for
    none."""
    if active_id is not None:
        return active_id
    placed = oldest_first(stamps)
    return placed[-1].record_id if placed else None


def supports(edge: LineageEdge, record_id: str, *, active_id: str | None) -> bool:
    """Whether `edge` supports the version `record_id`: it names it in its record ids or on
    a quote, or names none at all (an edge written before versions were tagged) and the
    version is the key's active one."""
    tagged = {*edge.record_ids, *(q.record_id for q in edge.quotes if q.record_id)}
    if tagged:
        return record_id in tagged
    return record_id == active_id
