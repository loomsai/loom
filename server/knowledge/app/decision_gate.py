"""Whether every replica reads the decision cause and the rests_on kind
(`decision_links.DECISION_LINKS_MIGRATION`): the writers of `decisions` pairs and new
rests_on edges wait for it."""

from __future__ import annotations

from server.auth.machines import fleet_at_cached
from server.knowledge.domain.decision_links import DECISION_LINKS_MIGRATION


async def links_open() -> bool:
    """True once every live replica runs the migration, read at most once per
    `machines.FLEET_CACHE_S` per process; False on any read error (`fleet_at` fails
    closed)."""
    return await fleet_at_cached(DECISION_LINKS_MIGRATION)
