"""loom.memory_served_daily: how often an agent read returned a memory.

One row per key an agent read op returned, on the newest live row of the key inside
the reader's scope (`usage.newest_key_ids`); the SummingMergeTree folds them into one
row per (memory, agent, day). Apart from `loom.memory_usage_events`, whose recall credits
rank: no retrieval ranks on this table and the usage fold never reads it. The namespace
worklist orders the rows that wait for a decision by it (`BY_KEY_SQL`).
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from server.core.ch_writes import async_insert_settings
from server.core.datetimes import naive_utc_now
from server.core.repo_base import _CHClient
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, scope_and
from server.memory.store.usage import newest_key_ids

TABLE = "loom.memory_served_daily"


async def record_served(
    org: str,
    ns_keys: dict[str, list[str]],
    *,
    agent: str,
    scope: ReadFilters = WHOLE_NAMESPACE,
    ch: _CHClient | None = None,
) -> int:
    """One served row per (namespace, memory_key) that resolves to a live row inside
    `scope`; a tombstoned or unknown key is skipped. Returns the rows written."""
    from server.core.repo_base import _default_client

    ch = ch or _default_client()
    rows = await newest_key_ids(org, ns_keys, scope=scope, ch=ch)
    if not rows:
        return 0
    now = naive_utc_now().replace(microsecond=0)
    await ch.insert(
        TABLE,
        [
            {
                "org": org,
                "namespace": str(r["namespace"]),
                "memory_id": str(r["memory_id"]),
                "agent": agent,
                "day": now.date(),
                "served": 1,
                "last_at": now,
            }
            for r in rows
        ],
        settings=async_insert_settings(background=True),
    )
    return len(rows)


# A key's served rows per agent, over its live rows inside the reader's scope (an event
# lands on the newest copy inside the scope of the read that served it). Keyed on
# (org, namespace, memory_id) for the few ids of the key.
_BY_AGENT_SQL = """
    SELECT agent,
           sum(served) AS n,
           sumIf(served, day > {since:Date}) AS n_30d,
           max(last_at) AS last_at
    FROM loom.memory_served_daily
    WHERE org = {org:String}
      AND namespace = {ns:String}
      AND memory_id IN (
          SELECT memory_id FROM loom.memory FINAL
          WHERE org = {org:String} AND namespace = {ns:String}
            AND memory_key = {key:String} AND tombstoned_at IS NULL{scope}
      )
    GROUP BY agent
"""


async def served_by_agent(
    org: str,
    namespace: str,
    memory_key: str,
    *,
    scope: ReadFilters = WHOLE_NAMESPACE,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Agent reads that returned a key, one row per agent: `n` all time, `n_30d`,
    `last_at`, over the key's live rows inside `scope` (the reader's)."""
    from server.core.repo_base import _default_client

    ch = ch or _default_client()
    # `day` is the UTC date record_served wrote; the 30-day cutoff is bound in it too.
    since = naive_utc_now().date() - timedelta(days=30)
    params: dict[str, Any] = {"org": org, "ns": namespace, "key": memory_key, "since": since}
    sql = _BY_AGENT_SQL.replace("{scope}", scope_and(scope, params))
    return await ch.query_all(sql, params=params)


# Served reads per key on the days after `since`: `served`, the distinct `agents` among
# them and the newest read's `last_at`, over every live copy of the key inside `{scope}`
# (a read lands on one copy only, the newest inside its reader's scope). The inner id list
# keeps the FINAL read to the rows served in the window.
BY_KEY_SQL = """
    SELECT c.memory_key AS memory_key, sum(d.served) AS served,
           uniqExact(d.agent) AS agents, CAST(max(d.last_at) AS DateTime) AS last_at
    FROM loom.memory_served_daily AS d
    INNER JOIN (
        SELECT memory_id, memory_key FROM loom.memory FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL{scope}
          AND memory_id IN (
              SELECT memory_id FROM loom.memory_served_daily
              WHERE org = {org:String} AND namespace = {ns:String} AND day > {since:Date}
          )
    ) AS c ON c.memory_id = d.memory_id
    WHERE d.org = {org:String} AND d.namespace = {ns:String} AND d.day > {since:Date}
    GROUP BY c.memory_key
"""


async def served_sum(org: str, namespace: str, since: date, *, ch: _CHClient | None = None) -> int:
    """The served rows the namespace recorded on the days after `since`: one for each
    memory an agent's read returned. A sum over the SummingMergeTree is the same before
    and after a merge, so the read takes no FINAL. The table has no user or session
    column, so the answer is the namespace's under any read scope."""
    from server.core.repo_base import _default_client

    row = await (ch or _default_client()).query_one(
        """
        SELECT sum(served) AS served
        FROM loom.memory_served_daily
        WHERE org = {org:String} AND namespace = {ns:String} AND day > {since:Date}
        SETTINGS max_execution_time = 2
        """,
        params={"org": org, "ns": namespace, "since": since},
    )
    return int((row or {}).get("served") or 0)


async def served_sums(
    org: str, namespaces: list[str], since: date, *, ch: _CHClient | None = None
) -> dict[str, int]:
    """`served_sum` for each of `namespaces` in one read. A namespace with no served row
    in the window is absent; an empty list is no statement."""
    from server.core.repo_base import _default_client

    if not namespaces:
        return {}
    rows = await (ch or _default_client()).query_all(
        """
        SELECT namespace, sum(served) AS served
        FROM loom.memory_served_daily
        WHERE org = {org:String} AND namespace IN {names:Array(String)} AND day > {since:Date}
        GROUP BY namespace
        SETTINGS max_execution_time = 2
        """,
        params={"org": org, "names": namespaces, "since": since},
    )
    return {str(r["namespace"]): int(r["served"]) for r in rows}
