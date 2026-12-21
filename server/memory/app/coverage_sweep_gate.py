"""Per-namespace switch for the extraction coverage sweep.

The coverage sweep reads the turns no fact cited once more. It pays on
dense fact corpora and buys nothing on chatty conversation, and the corpus is
a property of the namespace, so the switch lives on `loom.namespaces`:

    namespace.coverage_sweep = true   -> sweep every ingest
    namespace.coverage_sweep = false  -> never sweep
    namespace.coverage_sweep = NULL   -> the ingest's own shape (a statement-dense turn)

Resolved once per ingest (not per segment) and TTL-cached like the capture
consent; fails OPEN to "inherit" — a lookup failure must not silently change
what an ingest extracts. Under the Postgres authority the switch is read from the
registry's head, and a registry notice drops the entry it names.
"""

from __future__ import annotations

import logging
from typing import Any

from server.core import pg, pg_registry
from server.core.registry_snapshots import NamedEntries
from server.core.ttl_cache import MISS, TtlCache
from server.settings import settings

log = logging.getLogger(__name__)

# (org, namespace) -> the override or None, kept the TTL from its read's start
_cache: NamedEntries[bool | None] = NamedEntries(
    TtlCache(
        lambda: settings.memory_coverage_sweep_gate_ttl_s,
        name="memory.coverage_sweep",
        maxsize=5000,
    )
)


def effective(
    override: bool | None, settings: Any, messages: list[dict[str, Any]] | None = None
) -> bool:
    """The switch an ingest runs with: the namespace's (or the caller's)
    answer, else the ingest's own shape — a statement-dense turn turns the
    sweep on for that ingest. An explicit `false` still wins over density."""
    if override is not None:
        return bool(override)
    return density_fires(messages, settings)


def density_fires(messages: list[dict[str, Any]] | None, settings: Any) -> bool:
    """The ingest holds a turn with at least
    `memory_extract_coverage_sweep_auto_min_statements` statements."""
    if not messages:
        return False
    n = int(settings.memory_extract_coverage_sweep_auto_min_statements)
    if n <= 0:
        return False
    from server.memory.app.extract import statement_dense_turns

    return statement_dense_turns(messages, min_statements=n) > 0


async def resolve(org: str, namespace: str) -> bool | None:
    """The namespace's stored override, or None to inherit. TTL-cached."""
    if not org or not namespace:
        return None
    key = (org, namespace)
    hit = _cache.get(key, MISS)
    if hit is not MISS:
        return hit
    before = _cache.before_read(org)
    override = await _load(org, namespace)
    _cache.put(key, override, before)
    return override


async def _load(org: str, namespace: str) -> bool | None:
    try:
        if pg.enabled():
            row = await pg_registry.row(org, namespace, ("coverage_sweep",))
        else:
            from server.core.ch import get_client, sequential_reads

            # Sequential: the read after a register may reach a replica its insert has not.
            with sequential_reads():
                row = await get_client().query_one(
                    """
                    SELECT coverage_sweep
                    FROM loom.namespaces FINAL
                    WHERE org = {org:String} AND namespace = {ns:String}
                    LIMIT 1
                    """,
                    params={"org": org, "ns": namespace},
                )
    except Exception as e:  # noqa: BLE001 — fail open to the density gate
        log.warning("coverage-sweep lookup failed for %s/%s (%s); inheriting", org, namespace, e)
        return None
    if not row:
        return None
    value = row.get("coverage_sweep")
    return None if value is None else bool(value)


def invalidate(org: str = "", namespace: str = "") -> None:
    """Drop the cached answer so a namespace write applies on the next ingest."""
    if org and namespace:
        _cache.pop((org, namespace))
    else:
        _cache.clear()
