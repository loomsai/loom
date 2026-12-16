"""SQL for `loom.run_checks`: one row per check a run reported, keyed by its check id.

ReplacingMergeTree(version) on (org, namespace, run_id, check_id), partitioned by the month
the check ran. A replay of a check writes its id again and reads once under FINAL. Every
read is per run, a prefix of the key: one run's rows, the count its limit reads, and the
per-name summaries every reader of several runs shares (`summaries`).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

from server.core.ch_writes import batched_insert_settings
from server.core.repo_base import query_all_sliced
from server.tasks.store.rows import RunCheckRow

# Every DDL column, in DDL order.
RUN_CHECK_COLUMNS: tuple[str, ...] = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "run_id",
    "check_id",
    "actor",
    "source_class",
    "name",
    "command",
    "result",
    "summary",
    "requirement",
    "source",
    "subagent",
    "ran_at",
    "duration_ms",
    "recorded_at",
    "version",
)
# The columns `recent` answers: a check as `run.get` lists it.
_RECENT = (
    "check_id, name, command, result, summary, requirement, source, subagent, ran_at, "
    "duration_ms, actor"
)
# The newest results of one check name the summaries read folds into its streaks.
SUMMARY_DEPTH = 50  # not a setting: the window every reader's streaks are computed over
# Rows a `summaries` slice can answer: one per run and check name. A name is a tool
# (`pytest`, `ruff`), so a run has a handful, and 2,000 checks a run bound it anyway.
SUMMARIES_LIMIT = 100_000  # not a setting: a slice holds at most about 5,400 runs


async def counts(ch: Any, org: str, ns: str, run_id: str, ids: Sequence[str]) -> tuple[int, int]:
    """The run's distinct check ids, and how many of `ids` are among them. No FINAL:
    `uniqExact` over the key column is exact across unmerged versions. `ids` is one
    call's checks, at most 50 ids of 64 characters: one bound field."""
    row = await ch.query_one(
        """
        SELECT uniqExact(check_id) AS n,
               uniqExactIf(check_id, check_id IN {ids:Array(String)}) AS present
        FROM loom.run_checks
        PREWHERE org = {org:String} AND namespace = {ns:String} AND run_id = {rid:String}
        """,
        params={"org": org, "ns": ns, "rid": run_id, "ids": list(ids)},
    )
    return (int(row["n"]), int(row["present"])) if row else (0, 0)


async def insert_checks(ch: Any, rows: Sequence[RunCheckRow]) -> None:
    """Write the checks, answered once they are readable."""
    if rows:
        await ch.insert(
            "loom.run_checks", [dict(r) for r in rows], settings=batched_insert_settings()
        )


async def recent(
    ch: Any, org: str, ns: str, run_id: str, *, limit: int = 200
) -> list[dict[str, Any]]:
    """The run's newest `limit` checks, newest first."""
    rows = await ch.query_all(
        f"""
        SELECT {_RECENT}
        FROM loom.run_checks FINAL
        PREWHERE org = {{org:String}} AND namespace = {{ns:String}} AND run_id = {{rid:String}}
        ORDER BY ran_at DESC, check_id
        LIMIT {{lim:UInt32}}
        """,
        params={"org": org, "ns": ns, "rid": run_id, "lim": limit},
    )
    return cast("list[dict[str, Any]]", rows)


async def summaries(
    ch: Any, org: str, pairs: Sequence[tuple[str, str]], *, concurrency: int = 1
) -> list[dict[str, Any]]:
    """One row per `(namespace, run_id)` pair and check name: the newest result, its
    streak and the failing streak over the name's `SUMMARY_DEPTH` newest results with
    `skipped` ones removed, all failures, the newest run and failure, and the newest pass
    of each requirement the name covers. The streaks are folded here, so no result array
    leaves ClickHouse. `maxIf` over no row answers the epoch, which `check_summaries` reads
    as none. The pairs are bound a slice at a time; each row depends on one pair."""
    return await query_all_sliced(
        ch,
        f"""
        SELECT namespace, run_id, name, last_ran_at, failures, last_fail, reqs, req_pass,
               if(empty(recent), 'skipped', recent[1].2) AS latest_result,
               arrayFirstIndex(x -> x.2 != latest_result, recent) AS first_other,
               if(first_other = 0, toInt64(length(recent)), first_other - 1) AS streak_n,
               arrayFirstIndex(x -> x.2 NOT IN ('fail', 'error'), recent) AS first_ok,
               if(first_ok = 0, toInt64(length(recent)), first_ok - 1) AS failing_n,
               if(failing_n = 0, toInt64(0), -recent[failing_n].1) AS failing_since_ms
        FROM (
            SELECT namespace, run_id, name,
                   max(ran_at) AS last_ran_at,
                   countIf(result IN ('fail', 'error')) AS failures,
                   maxIf(ran_at, result IN ('fail', 'error')) AS last_fail,
                   groupUniqArrayIf(requirement, requirement != '') AS reqs,
                   maxMapIf(
                       [requirement], [toUnixTimestamp64Milli(ran_at)],
                       result = 'pass' AND requirement != ''
                   ) AS req_pass,
                   arrayFilter(
                       x -> x.2 != 'skipped',
                       groupArraySorted({SUMMARY_DEPTH})((-toUnixTimestamp64Milli(ran_at), result))
                   ) AS recent
            FROM loom.run_checks FINAL
            PREWHERE org = {{org:String}}
                 AND (namespace, run_id) IN {{pairs:Array(Tuple(String, String))}}
            GROUP BY namespace, run_id, name
            LIMIT {SUMMARIES_LIMIT}
        )
        """,
        {"org": org, "pairs": list(pairs)},
        "pairs",
        concurrency=concurrency,
    )
