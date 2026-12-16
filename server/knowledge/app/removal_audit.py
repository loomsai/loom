"""The audit rows of document removals: one per document removed for privacy, deferred
by a legal hold, or purged. A row names the document by the sha256 of its address, never
by its title, address or upstream id, so the trail outlives the document without
holding what was removed."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.observability import audit

PURGED = "knowledge.document.purged"
REMOVED = "knowledge.document.removed"
DEFERRED = "knowledge.document.deferred"


def address_sha256(source_uri: str) -> str:
    """sha256 of the UTF-8 address as stored: case-sensitive, never normalized here."""
    return hashlib.sha256(source_uri.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class RemovedRow:
    org: str
    namespace: str
    source_uri: str
    item_type: str
    item_time: datetime | None
    cause: str
    source_name: str


def _subject(row: RemovedRow, event_type: str, pass_id: str) -> dict[str, Any]:
    if event_type == PURGED:
        return {
            "address_sha256": address_sha256(row.source_uri),
            "purge_cause": row.cause,
            "pass_id": pass_id,
        }
    return {
        "address_sha256": address_sha256(row.source_uri),
        "item_time": row.item_time.isoformat() if row.item_time is not None else None,
        "item_type": row.item_type,
        "cause": row.cause,
        "pass_id": pass_id,
        "source": row.source_name,
    }


async def audit_removed(
    rows: Sequence[RemovedRow], *, event_type: str, pass_id: str, actor: str
) -> None:
    """One audit row per document, one insert per (org, namespace) (`audit.emit_many`),
    never a title or an upstream id. A failed write never raises; an event type other
    than the three does. `knowledge.document.purged` names the cause `purge_cause`, as
    `knowledge.restore` answers it."""
    if event_type not in (PURGED, REMOVED, DEFERRED):
        raise ValueError(f"not a document removal event: {event_type!r}")
    scoped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        scoped[(row.org, row.namespace)].append(_subject(row, event_type, pass_id))
    for (org, namespace), subjects in sorted(scoped.items()):
        await audit.emit_many(
            event_type, org=org, namespace=namespace, actor=actor, subjects=subjects
        )
