"""memory.health's `store_writes`: where the coding agents of a namespace saved.

The totals of the store-write counts the coding plugins' runs carry (`server.memory.
store.store_writes`), and the share of the agent's saves that went to the client's
native memory rather than to Loom, over the sessions that measured both.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from server.memory.api.models_admin import MemoryHealthStoreWrites
from server.memory.store.store_writes import store_write_totals
from server.observability import degradations

log = logging.getLogger(__name__)


def _count(value: Any) -> int | None:
    return None if value is None else int(value)


async def store_write_health(
    org: str, namespace: str, since: datetime
) -> MemoryHealthStoreWrites | None:
    """The totals over the runs of `(org, namespace)` closed since `since`; None with no
    such run carrying counts, and when they cannot be read (noted as
    `store_writes_unread`)."""
    try:
        totals = await store_write_totals(org, namespace, since)
    except Exception as e:  # noqa: BLE001 — the store-write totals are one part of the report
        degradations.partial("memory.health", "store_writes_unread", e)
        log.debug("store-write totals unread: %s", e)
        return None
    sessions = int(totals["sessions"])
    if not sessions:
        return None
    loom_paired = _count(totals["loom_paired"]) or 0
    native_paired = _count(totals["native_paired"]) or 0
    paired = loom_paired + native_paired
    return MemoryHealthStoreWrites(
        sessions=sessions,
        loom=_count(totals["loom"]),
        native=_count(totals["native"]),
        harness=_count(totals["harness"]),
        native_share=round(native_paired / paired, 4) if paired else None,
    )
