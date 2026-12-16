"""Repository for `loom.namespace_finding_counts` (migration 159): the finding counts
the curator's scheduled pass stores, one row per (org, namespace, UTC day). The newest
pass of a day is the day's row. One statement reads a namespace's stored days, each
compared with the stored day before it."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any

from server.core.ch import get_client
from server.memory.domain.finding_counts import Counts

COLUMNS = (
    "org",
    "namespace",
    "day",
    "computed_at",
    "counts",
    "severity",
    "rule_versions",
    "rules_run",
    "rules_skipped",
    "complete",
    "version",
)


def row(
    org: str, namespace: str, started_s: int, computed_at: datetime, counts: Counts
) -> dict[str, Any]:
    """The row of the pass that started at `started_s`. Its day is the UTC date of that
    second and its version the second itself, which rises with every pass of a
    namespace: a later pass of the day replaces the row whatever a replica's clock
    reads."""
    return {
        "org": org,
        "namespace": namespace,
        "day": datetime.fromtimestamp(started_s, UTC).date(),
        "computed_at": computed_at,
        "counts": counts.counts,
        "severity": counts.severity,
        "rule_versions": counts.rule_versions,
        "rules_run": counts.rules_run,
        "rules_skipped": counts.rules_skipped,
        "complete": int(counts.complete),
        "version": started_s,
    }


async def store(
    org: str, namespace: str, started_s: int, computed_at: datetime, counts: Counts
) -> None:
    """Write the pass's row."""
    await get_client().insert(
        "loom.namespace_finding_counts", [row(org, namespace, started_s, computed_at, counts)]
    )


# The table's TTL in days: a row leaves that long after its day.
# not a setting: the migration holds the TTL; the newest row is looked for this far back
RETENTION_DAYS = 400

# A key is hidden from a narrowed read when it is a worklist kind's and the read does not
# list it; the hidden keys leave every map and list before a day is compared. A key rose
# when both days counted it under one rule version and the later count is higher; its
# rule changed when both counted it under different versions. A key a map lacks reads as
# version 0. `not_run` holds the keys an answered day counted that this day did not. A
# day whose every skipped rule is hidden is complete for the read: an incomplete day
# that names no rule would tell the caller a hidden kind was skipped. The day before
# `since` is read as the oldest answered day's comparison base and is not answered. The
# (org, namespace) prefix of the sort key with a day bound: one row a day.
_STORED_DAYS_SQL = """
    SELECT day, computed_at, complete, counts, ran, severity, rule_versions, rules_skipped,
           rose, rule_changed, not_run, not_shown
    FROM (
        SELECT day, computed_at, whole AS complete, seen_skipped AS rules_skipped,
               mapFilter((k, n) -> n > 0, seen) AS counts,
               arraySort(mapKeys(seen)) AS ran,
               seen_severity AS severity, seen_versions AS rule_versions,
               lagInFrame(seen, 1) OVER older AS before,
               lagInFrame(seen_versions, 1) OVER older AS versions_before,
               arraySort(mapKeys(mapFilter(
                   (k, n) -> mapContains(before, k)
                       AND seen_versions[k] = versions_before[k] AND n > before[k],
                   seen))) AS rose,
               arraySort(mapKeys(mapFilter(
                   (k, n) -> mapContains(before, k) AND seen_versions[k] != versions_before[k],
                   seen))) AS rule_changed,
               arraySort(arrayFilter(
                   k -> NOT mapContains(seen, k),
                   groupUniqArrayArrayIf(mapKeys(seen), day >= {since:Date}) OVER ()
               )) AS not_run,
               arraySort(groupUniqArrayArray(withheld) OVER ()) AS not_shown
        FROM (
            WITH k -> ({narrow:Bool} AND startsWith(k, 'worklist.')
                       AND NOT has({shown:Array(String)}, k)) AS hidden
            SELECT day, computed_at,
                   mapFilter((k, n) -> NOT hidden(k), counts) AS seen,
                   mapFilter((k, v) -> NOT hidden(k), severity) AS seen_severity,
                   mapFilter((k, v) -> NOT hidden(k), rule_versions) AS seen_versions,
                   arrayFilter(k -> NOT hidden(k), rules_skipped) AS seen_skipped,
                   complete OR (notEmpty(rules_skipped) AND empty(seen_skipped)) AS whole,
                   arrayFilter(
                       k -> hidden(k),
                       arrayDistinct(arrayConcat(mapKeys(counts), rules_run, rules_skipped))
                   ) AS withheld
            FROM loom.namespace_finding_counts FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND day >= {since:Date} - 1
        )
        WINDOW older AS (ORDER BY day ASC ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)
    )
    WHERE day >= {since:Date}
    ORDER BY day DESC
    LIMIT {lim:UInt32}
"""


async def stored_days(
    org: str,
    namespace: str,
    *,
    since: date,
    limit: int,
    shown_worklist: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's stored days from `since` on, newest first. Each
    holds its `day`, `computed_at` and `complete`; `counts`, the keys counted above zero;
    `ran`, every key counted, zero included; the `severity` and `rule_versions` of those
    keys; `rules_skipped`; and against the stored day before it, whatever the gap,
    `rose` and `rule_changed`. `not_run` are the keys another answered day counted and
    this one did not. With `shown_worklist`, a worklist kind's key outside it is in no
    map or list, a day that skipped only such keys is `complete`, and `not_shown` names
    every such key the days read held; with None every key is shown."""
    return await get_client().query_all(
        _STORED_DAYS_SQL,
        params={
            "org": org,
            "ns": namespace,
            "since": since,
            "lim": limit,
            "narrow": shown_worklist is not None,
            "shown": list(shown_worklist or ()),
        },
    )
