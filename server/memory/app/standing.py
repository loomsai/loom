"""The standing of the rows an automatic retirement would retire behind
(`server.memory.domain.standing`): each is read, a `derived` one with the classes of the
rows it was derived from. Fails closed: a row or a recorded source that cannot be read
counts lowest, so it retires nothing of a known class."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import server.memory.store as memory_repo
from server.core.error_summary import error_summary
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.domain import standing

log = logging.getLogger(__name__)

# The `derived_from` rows read for one derived row; one with more counts lowest.
_MAX_SOURCES = 64  # not a setting: the bound of one retirement's lineage read
# The derived rows followed for one retiring row (a summary of summaries).
_MAX_FOLLOWED = 8  # not a setting: past it a derived source counts lowest
# The successors `behind` reads concurrently, each with its lineage.
_READ_AT_ONCE = 16  # not a setting: the fan-out of one call


async def _source_classes(
    org: str, namespace: str, memory_id: str, memory_key: str, *, ch: Any, seen: set[str]
) -> list[str]:
    """The classes behind a derived row: those its own earlier versions held and those of
    its `derived_from` rows, a derived source's read the same way. '' stands for a source
    that cannot be told: too many, followed past the bound, or not in the history."""
    if memory_id in seen:
        return []  # read once already
    if len(seen) >= _MAX_FOLLOWED:
        return [""]
    seen.add(memory_id)
    sources = await memory_repo.derived_sources(
        org, namespace, memory_id, memory_key, limit=_MAX_SOURCES + 1, ch=ch
    )
    if len({s["memory_id"] for s in sources} - {memory_id}) > _MAX_SOURCES:
        return [""]
    out: list[str] = []
    for s in sources:
        if s["source_class"] != standing.DERIVED:
            out.append(s["source_class"])
        elif s["memory_id"] != memory_id:
            out += await _source_classes(
                org, namespace, s["memory_id"], s["memory_key"], ch=ch, seen=seen
            )
    return out


async def as_successor(row: Any, *, org: str, namespace: str, ch: Any = None) -> float:
    """The standing of `row` (a `MemoryRow` or a row dict, None when it could not be
    read) as the row another would retire behind. Never raises."""
    if row is None:
        return standing.LOWEST
    if str(standing.field(row, "source_class") or "") != standing.DERIVED:
        return standing.as_successor(row)
    memory_id, memory_key = (str(standing.field(row, f)) for f in ("memory_id", "memory_key"))
    try:
        classes = await _source_classes(org, namespace, memory_id, memory_key, ch=ch, seen=set())
    except Exception as e:  # noqa: BLE001 — fails closed: unread sources count lowest
        log.warning("standing: a derived row's sources were not read: %s", error_summary(e))
        classes = [""]
    return standing.as_successor(row, classes)


async def behind(
    org: str,
    namespace: str,
    victims: Sequence[Mapping[str, Any]],
    *,
    ch: Any = None,
    known: Iterable[Any] = (),
) -> dict[str, float]:
    """Victim id -> the standing of the row it would retire behind (its
    `superseded_by`). `known`: rows the caller holds as written (each with its
    `source_class`), used in place of a read; any other successor is read
    read-your-writes. A victim that names no successor, or one that cannot be read, maps
    to the lowest standing. Never raises."""
    held = {
        str(standing.field(row, "memory_id")): row
        for row in known
        if standing.field(row, "source_class") is not None and standing.field(row, "memory_id")
    }
    successors = sorted({str(v.get("superseded_by") or "") for v in victims} - {""})
    gate = asyncio.Semaphore(_READ_AT_ONCE)

    async def one(memory_id: str) -> float:
        async with gate:
            try:
                row = held.get(memory_id) or await memory_repo.get_by_id(
                    memory_id,
                    org=org,
                    namespace=namespace,
                    ch=ch,
                    scope=WHOLE_NAMESPACE,
                    fresh=True,
                    strong=True,
                )
            except Exception as e:  # noqa: BLE001 — fails closed: an unread row counts lowest
                log.warning("standing: a retiring row was not read: %s", error_summary(e))
                return standing.LOWEST
            return await as_successor(row, org=org, namespace=namespace, ch=ch)

    values = dict(zip(successors, await asyncio.gather(*map(one, successors)), strict=True))
    return {
        str(v["memory_id"]): values.get(str(v.get("superseded_by") or ""), standing.LOWEST)
        for v in victims
    }
