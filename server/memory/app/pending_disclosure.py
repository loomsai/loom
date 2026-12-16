"""`pending_extraction` for memory.search / memory.ask.

A reader that finds nothing should be able to tell "not saved" from "saved,
not yet extracted". This counts the deferred set_from_messages batches still
pending or running in the searched scope. One indexed count per call,
cached for a few seconds per scope so a burst of searches pays it once;
fail-quiet to 0 (a ClickHouse blip must
never fail a search).
"""

from __future__ import annotations

import logging
import time
from typing import Any

from server.core.errors import caller_text
from server.core.ttl_cache import TtlCache
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# scope -> (count, the failed read's kind or ""), kept the TTL from its read's start
_cache: TtlCache[tuple[str, str, str, str], tuple[int, str]] = TtlCache(
    lambda: settings.memory_pending_disclosure_ttl_s, name="memory.pending_extraction", maxsize=4096
)


def reset_cache() -> None:
    _cache.clear()


async def pending_extraction(
    *,
    org: str,
    namespace: str,
    agent: str | None,
    user_id: str | None,
    ch: Any | None = None,
) -> int:
    """The scope's pending batches; 0 when the count cannot be read, which every answer
    served from that cached 0 names in `degraded`."""
    key = (org, namespace, agent or "*", user_id or "-")
    hit = _cache.get(key)
    if hit is None:
        started = time.monotonic()
        failure = ""
        try:
            from server.memory.app.extraction_queue import pending_count

            n = await pending_count(
                org=org, namespace=namespace, agent=agent, user_id=user_id, ch=ch
            )
        except Exception as e:  # noqa: BLE001 — a disclosure hint: fails quiet to 0
            log.debug("pending_extraction count failed (fail-quiet): %s", e)
            n, failure = 0, caller_text(e)
        hit = (n, failure)
        _cache.put(key, hit, started=started)
    if hit[1]:
        degradations.partial("memory", "pending_count_unread", hit[1])
    return hit[0]


__all__ = ["pending_extraction", "reset_cache"]
