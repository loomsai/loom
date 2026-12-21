"""Full source-scoped membership replacement, written only under crawl publication guards."""

from __future__ import annotations

from datetime import datetime

from server.core import governance_journal
from server.core.ch import own_write_reads, query_tag
from server.core.repo_base import _CHClient, _default_client
from server.core.versions import next_version
from server.knowledge.domain.source_crawl import Expansion
from server.knowledge.domain.sources import KnowledgeSource

GROUPS = "loom.knowledge_group_members"


async def groups(
    source: KnowledgeSource,
    expansion: Expansion,
    started: datetime,
    *,
    maximum: int,
    ch: _CHClient | None = None,
) -> None:
    with query_tag("knowledge.crawl.groups"):
        if type(maximum) is not int or maximum <= 0 or not source.mirror:
            raise ValueError("crawl membership bounds refused")
        client = ch or _default_client()
        found = dict(expansion.groups)
        if len(found) > maximum:
            raise ValueError("crawl membership bound exceeded")
        params = {"org": source.org, "ns": source.mirror, "id": source.source_id}
        with own_write_reads():
            # Live groups this turn no longer reaches, at most `maximum` a turn, so the
            # bound on what a turn writes does not depend on what earlier turns stored.
            stale = await client.query_all(
                f"SELECT `group` FROM {GROUPS} FINAL WHERE org = {{org:String}} "
                "AND namespace = {ns:String} AND source_id = {id:String} AND NOT deleted "
                "AND `group` NOT IN {found:Array(String)} LIMIT {limit:UInt32}",
                params={**params, "found": sorted(found), "limit": maximum + 1},
            )
        gone = {str(row["group"]) for row in stale[:maximum]}
        names = set(found) | gone
        if not names:
            return
        # One version past every row of this source is past each group's own newest row.
        version = await next_version(
            client,
            GROUPS,
            {"org": source.org, "namespace": source.mirror, "source_id": source.source_id},
        )
        rows = [
            {
                "org": source.org,
                "namespace": source.mirror,
                "source_id": source.source_id,
                "group": group,
                "name": source.name,
                "members": list(found.get(group, ())),
                "read_at": started,
                "deleted": group not in found,
                "version": version,
            }
            for group in sorted(names)
        ]
        await governance_journal.governed_write(GROUPS, rows, lambda: client.insert(GROUPS, rows))
        if len(stale) > maximum:
            # The rest are tombstoned by the next turns; until then no listing completes.
            raise ValueError("crawl membership has stale groups left")
