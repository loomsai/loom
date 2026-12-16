"""The usage counters a read of `loom.memory` serves.

A `loom.memory` row's `evidence_count`, `recall_count` and `last_recalled_at` are what
its write left there: the defaults, what a revision carried from the row before it, or
what a bulk import seeded. The usage since lives in `loom.memory_usage_totals`, which the
usage events' materialized view sums per (org, namespace, memory_id); a memory keeps its
id across revisions, so the totals cover every version of it. Every read serves each
counter as the greater of the two, the rule the usage fold applies to Postgres's counter
rows: evidence counts the first write plus each evidence event, recall each recall
credit, and the last recall is the later time. Under the Postgres authority
`memory.get`, `memory.bulk_get` and `memory.list` by score serve those counter rows
instead, one fold pass behind. A statement takes the rule as SQL (`COUNTERS` with
`usage_join`), a read that has the rows already as Python (`raised` over
`TOTALS_BY_ID`).

`loom.memory_usage_totals` is keyed by memory_id, so one writer's memories spread over
every granule of the namespace's totals. A statement that orders or filters one writer's
rows by the counters (`memory.list` by score, the stack's recent section) joins
`folded_join` instead, the totals as the usage fold last copied them into
`loom.memory_reinforcement`, whose key leads with the writer, and raises the rows it
serves to the totals by id. Under the Postgres authority the score list serves its
heads' counter rows instead and orders its page by them.

The statement reads `loom.memory` without a table alias and joins `usage_join(...)`; the
expressions below name the row's own columns through the table (`memory.`), so a select
list that renames a column, such as `toString(memory_id) AS memory_id`, cannot capture
them.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from server.core.datetimes import to_naive_utc

_EPOCH = "toDateTime(0)"

# Each counter's expression, by column name.
COUNTER_COLUMNS = {
    "evidence_count": "greatest(memory.evidence_count, 1 + ifNull(usage_evidence, 0))",
    "recall_count": "greatest(memory.recall_count, ifNull(usage_recalls, 0))",
    # The totals hold the epoch for a memory never recalled; the column holds NULL.
    "last_recalled_at": (
        f"nullIf(greatest(ifNull(memory.last_recalled_at, {_EPOCH}), "
        f"ifNull(usage_last_recalled, {_EPOCH})), {_EPOCH})"
    ),
}
EVIDENCE_COUNT = COUNTER_COLUMNS["evidence_count"]
RECALL_COUNT = COUNTER_COLUMNS["recall_count"]
LAST_RECALLED_AT = COUNTER_COLUMNS["last_recalled_at"]
# The three under their column names, for a select list.
COUNTERS = ", ".join(f"{expr} AS {name}" for name, expr in COUNTER_COLUMNS.items())

# The totals a statement joins, by the parameters it already binds: `org` (and `ns`).
_SCOPES = {
    "namespace": "org = {org:String} AND namespace = {ns:String}",
    "org": "org = {org:String}",
    "all": "1",
}


def usage_join(scope: Literal["namespace", "org", "all"]) -> str:
    """LEFT JOIN each `loom.memory` row to its memory's summed usage, reading the totals
    of the statement's namespace, its org, or every org. The totals' columns come out as
    `usage_*`, so none shadows a `loom.memory` column."""
    where = _SCOPES[scope]
    return f"""
        LEFT JOIN (
            SELECT org AS usage_org, namespace AS usage_namespace, memory_id AS usage_mid,
                   sum(evidence_count) AS usage_evidence,
                   sum(recall_count) AS usage_recalls,
                   max(last_recalled_at) AS usage_last_recalled
            FROM loom.memory_usage_totals
            WHERE {where}
            GROUP BY org, namespace, memory_id
        ) AS usage
          ON usage.usage_org = memory.org AND usage.usage_namespace = memory.namespace
         AND usage.usage_mid = memory.memory_id"""


def folded_join(writer: str = "") -> str:
    """LEFT JOIN each `loom.memory` row of the statement's namespace to the usage totals
    the fold last copied for its memory into `loom.memory_reinforcement`, as the same
    `usage_*` columns `usage_join` gives. `writer`, a predicate over `agent` and
    `user_id` in the statement's own parameters, keeps the read to that writer's rows of
    the table, a prefix of its key.

    The values are the totals at the memory's last fold, so they lag usage since then.
    The table holds one row per (agent, user_id, memory_key): of a key the writer holds
    in two sessions, only the memory the fold wrote last takes its totals here. The
    other keeps its own row's counters, its write's values, so the stack's recent
    section leaves it out and the score list ranks it at its write's counts. A row an
    older build folded names no memory and keeps them too, as that build wrote them to
    `loom.memory`."""
    where = _SCOPES["namespace"] + (f" AND {writer}" if writer else "")
    return f"""
        LEFT JOIN (
            SELECT agent AS usage_agent, user_id AS usage_user, memory_key AS usage_key,
                   argMax(memory_id, version) AS usage_mid,
                   argMax(evidence_total, version) AS usage_evidence,
                   argMax(recall_total, version) AS usage_recalls,
                   argMax(last_recalled_at, version) AS usage_last_recalled
            FROM loom.memory_reinforcement
            WHERE {where}
            GROUP BY agent, user_id, memory_key
        ) AS usage
          ON usage.usage_agent = memory.agent AND usage.usage_user = memory.user_id
         AND usage.usage_key = memory.memory_key AND usage.usage_mid = memory.memory_id"""


# The summed usage of every memory of one namespace.
SCOPE_TOTALS = """
    SELECT memory_id,
           sum(evidence_count) AS evidence_count,
           sum(recall_count) AS recall_count,
           -- Events other than recalls carry the epoch here.
           nullIf(max(last_recalled_at), toDateTime(0)) AS last_recalled_at
    FROM loom.memory_usage_totals
    WHERE org = {org:String} AND namespace = {ns:String}
    GROUP BY memory_id
"""
# The same for some memories of the namespace, a primary-key read: what `raised` takes for
# rows read without the join.
TOTALS_BY_ID = """
    SELECT memory_id,
           sum(evidence_count) AS evidence_count,
           sum(recall_count) AS recall_count,
           nullIf(max(last_recalled_at), toDateTime(0)) AS last_recalled_at
    FROM loom.memory_usage_totals
    WHERE org = {org:String} AND namespace = {ns:String}
      AND memory_id IN {ids:Array(UUID)}
    GROUP BY memory_id
"""


def raised(row: Mapping[str, Any], totals: Mapping[str, Any] | None) -> dict[str, Any]:
    """`row`'s three counters as `COUNTERS` serves them, from its memory's `TOTALS_BY_ID`
    row (None when it has none)."""
    totals = totals or {}
    last = row.get("last_recalled_at")
    used = totals.get("last_recalled_at")
    if used is not None and (last is None or to_naive_utc(used) > to_naive_utc(last)):
        last = used
    return {
        "evidence_count": max(
            int(row.get("evidence_count") or 0), 1 + int(totals.get("evidence_count") or 0)
        ),
        "recall_count": max(
            int(row.get("recall_count") or 0), int(totals.get("recall_count") or 0)
        ),
        "last_recalled_at": last,
    }
