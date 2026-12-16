"""Every statement over loom.search_misses and loom.knowledge_gaps.

Both are plain MergeTrees sorted by (org, namespace, ...), and every read but the
worker's two scans (`namespaces_to_build`, `seconds_since_last_build`) filters on that
prefix. A gap read takes the namespace's latest finished build: the latest with its
marker row (empty `gap_id`, written last and never served). Older builds expire with the
table's TTL.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core import org_registry
from server.core.repo_base import _CHClient, _default_client

MISSES = "loom.search_misses"
GAPS = "loom.knowledge_gaps"
# Days of misses a pass groups, and days a build is served (migration 095's TTL on
# knowledge_gaps). Misses live 16 days, so a miss outlives every build that counted it.
MISS_DAYS = 7  # not a setting: tied to the tables' TTLs
BUILD_DAYS = 7  # not a setting: knowledge_gaps' TTL
# The `gap_id` of a row that records a turn a model-call hold kept from building. A real
# gap id is 32 hex characters, and the row's build is its own, so no reader of a build's
# rows takes it.
HELD = "held"


async def insert_miss(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    """One miss, returning once the row is visible, so the erasure fence read after it
    sees what an erasure's step would. Off the request's path."""
    await (ch or _default_client()).insert(
        MISSES, [row], settings={"async_insert": 1, "wait_for_async_insert": 1}
    )


async def delete_miss(
    org: str, namespace: str, miss_id: str, *, ch: _CHClient | None = None
) -> None:
    """Drop one miss an erasure fence caught (a lightweight delete). It waits for the
    delete, as `delete_build` does, so the erasure's verify census that may follow does
    not count the row."""
    await (ch or _default_client()).execute(
        f"DELETE FROM {MISSES} WHERE org = {{org:String}} AND namespace = {{ns:String}}"
        " AND miss_id = {id:String}",
        {"org": org, "ns": namespace, "id": miss_id},
    )


async def namespaces_to_build(
    days: int,
    limit: int,
    *,
    refused: Sequence[str],
    min_askers: int,
    last: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> tuple[list[tuple[str, str]], int]:
    """The (org, namespace) pairs with a miss in the last `days` days or whose latest
    finished build still holds a gap, at most `limit`, and how many in all have something
    to build: at least `min_askers` distinct askers in the window, or a live gap.

    The ones with something to build come first; the others can only build empty. Within
    each of the two, the namespaces of orgs not in `last` come before those of the `last`
    orgs, and within each of those the ones that never had a turn come first, the most
    asked of them first, then the ones whose latest turn (a build, or a model-call hold)
    is oldest, so when more than `limit` have something to build, each still gets a turn.
    A namespace whose misses left the window gets passes until an empty build replaces its
    gaps, and then drops out. The `refused` orgs' namespaces wait and take no slot."""
    params: dict[str, Any] = {"days": days, "lim": limit, "k": min_askers, "held": HELD}
    left_out = org_registry.ch_refused_sql("org", refused, params)
    # ifNull: with join_use_nulls a namespace that never had a turn reads NULL, which sorts
    # last.
    order = (
        "ifNull(latest.last_turn, 0), candidates.misses DESC, candidates.org, candidates.namespace"
    )
    if last:
        # True for an org not in `last`, so DESC puts those first.
        not_last = org_registry.ch_refused_sql("candidates.org", last, params, "last")
        order = f"({not_last.removeprefix(' AND ')}) DESC, {order}"
    # A live gap counts as work: its build replaces a gap whose misses left the window or
    # fell under the threshold. The misses arm holds at most k askers per namespace: that
    # answers ">= k" exactly, and the scan's memory does not grow with askers.
    rows = await (ch or _default_client()).query_all(
        f"""
        WITH latest AS (
            SELECT org, namespace, maxIf(build, gap_id = '') AS last_build,
                   max(build) AS last_turn
            FROM {GAPS} WHERE gap_id IN ('', {{held:String}})
            GROUP BY org, namespace
        )
        SELECT candidates.org AS org, candidates.namespace AS namespace,
               countIf(candidates.work) OVER () AS total
        FROM (
            SELECT org, namespace, sum(n) AS misses, max(work) AS work
            FROM (
                SELECT org, namespace, count() AS n,
                       length(groupUniqArray({{k:UInt32}})(asker)) >= {{k:UInt32}} AS work
                FROM {MISSES}
                WHERE ts > now() - toIntervalDay({{days:UInt32}}){left_out}
                GROUP BY org, namespace
                UNION ALL
                SELECT DISTINCT org, namespace, toUInt64(0) AS n, toUInt8(1) AS work FROM {GAPS}
                WHERE gap_id != ''{left_out}
                  AND (org, namespace, build) IN (SELECT org, namespace, last_build FROM latest)
            )
            GROUP BY org, namespace
        ) AS candidates
        LEFT JOIN latest
            ON candidates.org = latest.org AND candidates.namespace = latest.namespace
        ORDER BY candidates.work DESC, {order}
        LIMIT {{lim:UInt32}}
        """,
        params,
    )
    total = int(rows[0]["total"]) if rows else 0
    return [(str(r["org"]), str(r["namespace"])) for r in rows], total


async def seconds_since_last_build(*, ch: _CHClient | None = None) -> int | None:
    """Seconds since the newest finished build of any namespace; None when there is none."""
    row = await (ch or _default_client()).query_one(
        f"SELECT greatest(0, dateDiff('second', max(built_at), now())) AS age, count() AS n "
        f"FROM {GAPS} WHERE gap_id = ''"
    )
    return int(row["age"]) if row and int(row["n"]) else None


async def miss_groups(
    org: str,
    namespace: str,
    *,
    days: int,
    min_askers: int,
    limit: int,
    max_askers: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The namespace's misses of the last `days` days grouped by normalised query,
    keeping a group only when at least `min_askers` distinct askers asked it in that
    form; the `limit` with the most distinct askers, then asks, then the latest ask, each
    with its count, latest time and at most `max_askers` of its askers."""
    return await (ch or _default_client()).query_all(
        f"""
        SELECT normalized AS head,
               count() AS asks,
               toStartOfDay(max(ts)) AS last_at,
               groupUniqArray({{cap:UInt32}})(asker) AS askers
        FROM {MISSES}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND ts > now() - toIntervalDay({{days:UInt32}})
          AND normalized != ''
        GROUP BY normalized
        HAVING uniqExact(asker) >= {{k:UInt32}}
        ORDER BY uniqExact(asker) DESC, asks DESC, max(ts) DESC, head
        LIMIT {{lim:UInt32}}
        """,
        {
            "org": org,
            "ns": namespace,
            "days": days,
            "k": min_askers,
            "lim": limit,
            "cap": max_askers,
        },
    )


async def insert_build(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """One build of a namespace's gaps."""
    if rows:
        await (ch or _default_client()).insert(GAPS, rows)


async def insert_hold(org: str, namespace: str, build: int, *, ch: _CHClient | None = None) -> None:
    """Record a turn a model-call hold kept the namespace from building, so the next pass
    takes it behind the namespaces built before it. The row holds no query, asker or
    count; the other columns take their defaults, and the table's TTL drops it."""
    await (ch or _default_client()).insert(
        GAPS, [{"org": org, "namespace": namespace, "build": build, "gap_id": HELD}]
    )


async def latest_gaps(
    org: str, namespace: str, *, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The namespace's latest finished build: its marker row (empty `gap_id`) first, then
    at most `limit` gaps, most askers first. Empty when there is none."""
    return await (ch or _default_client()).query_all(
        f"""
        SELECT gap_id, head, samples, askers, asks, last_at, built_at
        FROM {GAPS}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND build = (
              SELECT max(build) FROM {GAPS}
              WHERE org = {{org:String}} AND namespace = {{ns:String}} AND gap_id = ''
                AND built_at > now() - toIntervalDay({{days:UInt32}})
          )
        ORDER BY gap_id != '', askers DESC, asks DESC, gap_id
        LIMIT {{lim:UInt32}} + 1
        """,
        {"org": org, "ns": namespace, "lim": limit, "days": BUILD_DAYS},
    )


async def delete_build(
    org: str, namespace: str, build: int, *, ch: _CHClient | None = None
) -> None:
    """Drop one build of the namespace's gaps (a lightweight delete): readers then take
    the build before it, or none. It waits for the delete, as `delete_miss` does: it
    drops a build an erasure raced, whose verify census may follow."""
    await (ch or _default_client()).execute(
        f"DELETE FROM {GAPS} WHERE org = {{org:String}} AND namespace = {{ns:String}} "
        "AND build = {build:UInt64}",
        {"org": org, "ns": namespace, "build": build},
    )


async def delete_misses(org: str, namespace: str, *, ch: _CHClient | None = None) -> None:
    """Drop the namespace's stored misses (a lightweight delete), for a namespace whose
    capture level is now `off`: a later consent must not count them again."""
    await (ch or _default_client()).execute(
        f"DELETE FROM {MISSES} WHERE org = {{org:String}} AND namespace = {{ns:String}}",
        {"org": org, "ns": namespace},
        settings={"lightweight_deletes_sync": 0},
    )


async def delete_builds(org: str, namespace: str, *, ch: _CHClient | None = None) -> None:
    """Drop every build of the namespace's gaps (a lightweight delete), with its misses
    for a namespace whose capture level is now `off`: a user erasure finds a namespace
    through the user's misses, so builds must not outlive them."""
    await (ch or _default_client()).execute(
        f"DELETE FROM {GAPS} WHERE org = {{org:String}} AND namespace = {{ns:String}}",
        {"org": org, "ns": namespace},
        settings={"lightweight_deletes_sync": 0},
    )


async def gap_for_draft(org: str, namespace: str, gap_id: str) -> dict[str, Any] | None:
    return await _default_client().query_one(
        f"SELECT head, samples FROM {GAPS} "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        f"AND gap_id = {{gap:String}} AND build = (SELECT max(build) FROM {GAPS} "
        "WHERE org = {org:String} AND namespace = {ns:String} AND gap_id = '' "
        "AND built_at > now() - toIntervalDay({days:UInt32})) LIMIT 1",
        params={"org": org, "ns": namespace, "gap": gap_id, "days": BUILD_DAYS},
    )


async def gap_heads(org: str, namespace: str, gap_ids: list[str]) -> dict[str, str]:
    """The question of each of `gap_ids` that the namespace's latest finished build
    holds; a gap that build does not hold is absent."""
    if not gap_ids:
        return {}
    rows = await _default_client().query_all(
        f"SELECT gap_id, head FROM {GAPS} "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        f"AND gap_id IN {{gaps:Array(String)}} AND build = (SELECT max(build) FROM {GAPS} "
        "WHERE org = {org:String} AND namespace = {ns:String} AND gap_id = '' "
        "AND built_at > now() - toIntervalDay({days:UInt32})) LIMIT {n:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "gaps": gap_ids,
            "days": BUILD_DAYS,
            "n": len(gap_ids),
        },
    )
    return {str(r["gap_id"]): str(r["head"]) for r in rows}


async def draft_queries(
    org: str, namespace: str, queries: list[str], min_askers: int
) -> list[tuple[str, int, int]]:
    """Each of `queries` that at least `min_askers` distinct people asked in the days a
    count reads, in question order: (the normalized question, its distinct askers, those
    of them with a miss recorded under the mirror rule)."""
    rows = await _default_client().query_all(
        "SELECT normalized, uniqExact(asker) AS askers, "
        "uniqExactIf(asker, recorded_rule = 1) AS marked_askers "
        f"FROM {MISSES} WHERE org = {{org:String}} AND namespace = {{ns:String}} "
        "AND normalized IN {queries:Array(String)} AND ts > now() - toIntervalDay({days:UInt32}) "
        "GROUP BY normalized HAVING askers >= {k:UInt32} ORDER BY normalized",
        params={
            "org": org,
            "ns": namespace,
            "queries": queries,
            "days": MISS_DAYS,
            "k": min_askers,
        },
    )
    return [(str(r["normalized"]), int(r["askers"]), int(r["marked_askers"])) for r in rows]
