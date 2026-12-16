"""Whether every replica reads the decision cause and the rests_on kind
(`decision_links.DECISION_LINKS_MIGRATION`): the writers of `decisions` pairs and new
rests_on edges wait for it."""

from __future__ import annotations

from server.auth.machines import fleet_at
from server.core.ch import get_client
from server.core.ttl_cache import MISS, TtlCache
from server.knowledge.domain.decision_links import DECISION_LINKS_MIGRATION

# one fleet read per 30 s per process, as memory.app.extract.line_isolation does
_fleet: TtlCache[str, bool] = TtlCache(30, name="knowledge.decision_links_fleet", maxsize=1)


async def links_open() -> bool:
    """True once every live replica runs the migration; False on any read error
    (`fleet_at` fails closed)."""
    ready = _fleet.get("fleet", MISS)
    if ready is MISS:
        ready = await fleet_at(get_client(), DECISION_LINKS_MIGRATION)
        _fleet.put("fleet", ready)
    return bool(ready)
