"""What every count of served reads over `loom.read_receipts` shares.

A receipt is written for every caller of a receipted op, a person looking at an item in
the dashboard included. A count of what an item was served to leaves those looks out
through these fragments, so every such count agrees on who read and which reads count.
`revision_pairs` and `revision_counts` are the two reads of one item's served receipts,
and `run_tally` joins the run labels of those receipts to the run rows of the namespaces
it is given, as `run_comparison` does for two revisions, by the set of them each label
was served, and `runs_cost` joins the run rows of the two sides to the turns of their
sessions; `broad_readers` counts the readers of every memory key of a namespace. `readers_by_key`
names the readers of some memory keys at one content each for a copy rule's `served_to`
condition, which counts every reader, whichever client made the read. `runs_behind_keys`
counts the runs some memory keys were served to and the grades of the newest of them,
from the run rows of the keys' own namespace.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from server.core.ch import caller_shaped, statement_ceilings, statement_timeout
from server.core.ch_params import chunks_multi, rendered_width
from server.core.naming import ANONYMOUS_IDS, SENTINEL
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.memory.domain.copy_rules import MAX_SERVED_READERS
from server.memory.domain.read_receipts import (
    MEMORY,
    ComparedRuns,
    RevisionCounts,
    RunsCost,
    RunTally,
    ServedPair,
)
from server.observability.consumer import INSPECTOR_CONSUMERS
from server.tasks.domain.revision_comparison import COST_NARROW, TASK_SET_FIELDS
from server.tasks.domain.revision_outcomes import RUNS_NARROW
from server.tasks.domain.session_runs import SESSION_RUN_ID_SQL

# Who read, as one value: the user the read ran as, else the token's subject, compared
# in lower case.
READER = "lowerUTF8(if(user_id = '-', actor, user_id))"

# A read a served count takes: one made under no inspecting consumer. A row with no
# consumer counts: the request named none, or the row was stored without the column.
SERVED = "consumer NOT IN {inspectors:Array(String)}"

# One item's range of the primary key, pruned by the window and the monthly partition.
_ITEM = (
    "org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}"
    " AND item_key = {key:String}"
)
_WINDOW = "ts >= {since:DateTime} AND ts < {until:DateTime}"
# An item's receipts grow with every read of it and the window is the caller's, so both
# reads are the caller's to shape: a cap refuses them and says what narrows them.
_NARROW = "a shorter window"

# The receipts of an item's listed pairs that named a run, an MCP session's own run left
# out: the reads `run_tally` takes its labels from.
_RUN_LABELLED = (
    f"{_ITEM} AND {_WINDOW} AND {SERVED}"
    " AND (version, content_sha256) IN {pairs:Array(Tuple(UInt64, String))}"
    " AND run_id != '-' AND NOT match(run_id, {session_form:String})"
)
# Each listed revision's run labels joined to the run rows that hold them in the
# namespaces read. The labels bound the run rows read to the named namespaces' ranges of
# the ledger's key: no statement looks for a label in another namespace. A label no row
# holds joins to `held = 0`. The listed labels are sorted most recently served first.
_RUN_TALLY_SQL = """
    SELECT rev,
           count() AS runs,
           countIf(held = 1) AS readable,
           countIf(held = 0) AS elsewhere,
           countIf(held > 1) AS ambiguous,
           countIf(held = 1 AND grade = 'pass') AS passed,
           countIf(held = 1 AND grade = 'fail') AS failed,
           countIf(held = 1 AND grade NOT IN ('pass', 'fail')) AS ungraded,
           countIf(held = 1 AND run_ns = {ns:String} AND names_key) AS reported,
           countIf(held = 1 AND run_ns = {ns:String} AND NOT names_key) AS retrieved_only,
           countIf(held = 1 AND run_ns != {ns:String}) AS reliance_unknown,
           arrayMap(run -> run.2, groupArraySortedIf({listed:UInt32})(
               (-toInt64(toUnixTimestamp(last_served)), run_id), held = 1)) AS listed
    FROM (
        SELECT rev, run_id, max(ts) AS last_served
        FROM (
            SELECT ts, run_id,
                   {revs:Array(UInt16)}[indexOf({pairs:Array(Tuple(UInt64, String))},
                                                (version, content_sha256))] AS rev
            FROM loom.read_receipts
            WHERE {run_labelled}
        )
        GROUP BY rev, run_id
    ) AS served
    LEFT JOIN (
        SELECT run_id, count() AS held, any(namespace) AS run_ns, any(grade) AS grade,
               any(has(memories_used, {key:String})) AS names_key
        FROM loom.agent_runs FINAL
        WHERE org = {org:String} AND namespace IN {nss:Array(String)}
          AND run_id IN (SELECT run_id FROM loom.read_receipts WHERE {run_labelled})
        GROUP BY run_id
    ) AS stored USING (run_id)
    GROUP BY rev
""".replace("{run_labelled}", _RUN_LABELLED)


def _each_field(fragment: str, between: str) -> str:
    """`fragment` once for each run field a comparison reads, the field's name in place
    of `{f}`, joined by `between`."""
    return between.join(fragment.replace("{f}", field) for field in TASK_SET_FIELDS)


# The run labels of two revisions' receipts, each with the set of the two it was served:
# 1 the first alone, 2 the second alone, 3 both.
_SERVED_SETS = """
                SELECT run_id, groupBitOr(rev) AS served
                FROM (
                    SELECT run_id,
                           {revs:Array(UInt16)}[indexOf({pairs:Array(Tuple(UInt64, String))},
                                                        (version, content_sha256))] AS rev
                    FROM loom.read_receipts
                    WHERE {run_labelled}
                )
                GROUP BY run_id
"""
# Whether a run row is inside the task set, over the row's four fields by name.
_IN_TASK_SET = _each_field(
    "(empty({set_{f}:Array(String)}) OR has({set_{f}:Array(String)}, {f}))", " AND "
)

# The run labels of two revisions' receipts by the set of them each label was served,
# joined to the run rows that hold them in the namespaces read as `_RUN_TALLY_SQL` joins
# them. A side is the labels one row holds inside the task set: an empty list of a field
# takes every value, and an empty string in one takes the rows that hold none. Each
# field's values are counted whole, so the listed counts are exact and two sides' sets
# of values compare as sets. `runs_digest` is an XOR of a hash of each label of a side's
# runs, fixed in size and the same in any order: `_RUNS_COST_SQL` returns the same value
# when it held the same runs on the side.
_RUN_COMPARISON_SQL = (
    """
    SELECT served, labels, elsewhere, ambiguous, outside, runs, runs_digest, passed, failed,
           ungraded, reported, retrieved_only, reliance_unknown, untimed, durations,
           {listed_values}
    FROM (
        SELECT served,
               count() AS labels,
               countIf(held = 0) AS elsewhere,
               countIf(held > 1) AS ambiguous,
               countIf(held = 1 AND NOT in_task_set) AS outside,
               countIf(side) AS runs,
               groupBitXorIf(sipHash64(run_id), side) AS runs_digest,
               countIf(side AND grade = 'pass') AS passed,
               countIf(side AND grade = 'fail') AS failed,
               countIf(side AND grade NOT IN ('pass', 'fail')) AS ungraded,
               countIf(side AND run_ns = {ns:String} AND names_key) AS reported,
               countIf(side AND run_ns = {ns:String} AND NOT names_key) AS retrieved_only,
               countIf(side AND run_ns != {ns:String}) AS reliance_unknown,
               countIf(side AND duration_ms = 0) AS untimed,
               quantilesExactIf(0.5, 0.9)(duration_ms, side AND duration_ms > 0) AS durations,
               {value_counts}
        FROM (
            SELECT served, run_id, held, run_ns, grade, names_key, duration_ms, {fields},
                   {in_task_set} AS in_task_set,
                   held = 1 AND in_task_set AS side
            FROM ({served_sets}) AS labelled
            LEFT JOIN (
                SELECT run_id, count() AS held, any(namespace) AS run_ns, any(grade) AS grade,
                       any(has(memories_used, {key:String})) AS names_key,
                       any(duration_ms) AS duration_ms,
                       {stored_fields}
                FROM loom.agent_runs FINAL
                WHERE org = {org:String} AND namespace IN {nss:Array(String)}
                  AND run_id IN (SELECT run_id FROM loom.read_receipts WHERE {run_labelled})
                GROUP BY run_id
            ) AS stored USING (run_id)
        )
        GROUP BY served
    )
    """.replace(
        "{listed_values}",
        _each_field(
            "arraySlice(arraySort(v -> (-toInt64(v.2), v.1),"
            " arrayZip({f}_counts.1, {f}_counts.2)), 1, {listed:UInt32}) AS {f}_top,\n"
            "           runs - arraySum(v -> v.2, {f}_top) AS {f}_other,\n"
            "           anyIf({f}_counts.1, served = 1) OVER ()"
            " != anyIf({f}_counts.1, served = 2) OVER () AS {f}_differs",
            ",\n           ",
        ),
    )
    .replace(
        "{value_counts}",
        _each_field("sumMapIf([{f}], [toUInt64(1)], side) AS {f}_counts", ",\n               "),
    )
    .replace("{fields}", _each_field("{f}", ", "))
    .replace("{in_task_set}", _IN_TASK_SET)
    .replace("{stored_fields}", _each_field("any(toString({f})) AS {f}", ", "))
    .replace("{served_sets}", _SERVED_SETS)
    .replace("{run_labelled}", _RUN_LABELLED)
)

# The agent execution cost of the runs on the two sides of `_RUN_COMPARISON_SQL`, over
# the run rows it reads: for each side, the runs whose cost is known, with their turns
# and what those cost. A run's cost is the turns of its session, in its namespace, from
# its start to its end, both included. A run has no known cost, and is in no row here,
# when it names no session, has not ended, shares any part of its window with another
# run row read of its namespace and session (a row that has not ended lasts until
# `now`), has no turn in its window, or has a turn with no price. The runs left never
# share a window, so the last of them to start at or before a turn is the one run that
# can hold it: no turn is counted under two runs. The sessions are a prefix of the
# ledger's key, so the turns read are those sessions' alone, and `FINAL` counts a turn
# stored twice once. The read takes those sessions' turns of every month: `turn_at` is
# not in the key, so ClickHouse applies a bound on it after `FINAL`
# (`defer_partition_pruning_after_final`) and skips no part for it, and the span of the
# runs costs one more read of the run rows. `side_digest` is `runs_digest` of
# `_RUN_COMPARISON_SQL` over every run this statement holds on the side, with or without
# a known cost. It is taken through `run`, the reference to `costed` that decides which
# runs are costed: a named subquery is read again at each reference.
_RUNS_COST_SQL = (
    """
    WITH costed AS (
        SELECT served, run_ns, run_id, session_id, started_at,
               assumeNotNull(completed_at) AS ended_at, side_digest
        FROM (
            SELECT served, run_ns, run_id, session_id, started_at, completed_at,
                   held = 1 AND in_task_set AND served != 3 AS side,
                   groupBitXorIf(sipHash64(run_id), side) OVER (PARTITION BY served)
                       AS side_digest,
                   max(toNullable(open_until)) OVER earlier AS earlier_end,
                   min(toNullable(started_at)) OVER later AS later_start
            FROM (
                SELECT run_id, toString(namespace) AS run_ns, session_id, started_at,
                       completed_at,
                       ifNull(completed_at, {now:DateTime64(3)}) AS open_until,
                       count() OVER (PARTITION BY run_id) AS held,
                       {in_task_set} AS in_task_set
                FROM loom.agent_runs FINAL
                WHERE org = {org:String} AND namespace IN {nss:Array(String)}
                  AND run_id IN (SELECT run_id FROM loom.read_receipts WHERE {run_labelled})
            ) AS stored
            INNER JOIN ({served_sets}) AS labelled USING (run_id)
            WINDOW
                earlier AS (PARTITION BY run_ns, session_id ORDER BY started_at, run_id
                            ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING),
                later AS (PARTITION BY run_ns, session_id ORDER BY started_at, run_id
                          ROWS BETWEEN 1 FOLLOWING AND UNBOUNDED FOLLOWING)
        )
        WHERE side AND trimBoth(session_id) NOT IN {anonymous:Array(String)}
          AND completed_at IS NOT NULL
          AND NOT ifNull(earlier_end >= started_at, false)
          AND NOT ifNull(later_start <= completed_at, false)
    )
    SELECT served, count() AS runs, sum(turns) AS turns, sum(cost) AS cost,
           any(side_digest) AS side_digest
    FROM (
        SELECT run.served AS served, run.run_ns AS run_ns, run.run_id AS run_id,
               any(run.side_digest) AS side_digest,
               count() AS turns, countIf(NOT turn.priced) AS unpriced,
               sum(turn.cost_usd) AS cost
        FROM (
            SELECT toString(namespace) AS run_ns, session_id, turn_at, priced, cost_usd
            FROM loom.agent_turn_usage FINAL
            WHERE org = {org:String}
              AND (namespace, session_id) IN (SELECT run_ns, session_id FROM costed)
        ) AS turn
        ASOF INNER JOIN costed AS run
            ON turn.run_ns = run.run_ns AND turn.session_id = run.session_id
           AND turn.turn_at >= run.started_at
        WHERE turn.turn_at <= run.ended_at
        GROUP BY served, run_ns, run_id
    )
    WHERE unpriced = 0
    GROUP BY served
    """.replace("{in_task_set}", _IN_TASK_SET)
    .replace("{served_sets}", _SERVED_SETS)
    .replace("{run_labelled}", _RUN_LABELLED)
)

# The bounds of `broad_readers`, which reads every memory receipt a namespace wrote in
# the months of its window. A read past either is refused.
# not a setting: the op's p99 budget is 1,500 ms
BREADTH_MAX_ROWS = 4_000_000
# not a setting: the op's p99 budget is 1,500 ms, and this read is one part of the answer
BREADTH_MAX_SECONDS = 1

# What a cap says narrows a read made for a copy rule's `served_to` condition.
SERVED_TO_NARROW = "a shorter served_to window or a narrower rule"

# The readers some memory keys were served to since `since`, each key at one content: at
# most one more than a `served_to` condition can ask for, which is enough to decide that
# many readers other than the writer. Each key is a point in the sort key, and the pairs
# keep the answer to one row a pair asked for, whatever else a key was served with.
_READERS_BY_KEY_SQL = f"""
    SELECT item_key, content_sha256,
           groupUniqArray({MAX_SERVED_READERS + 1})({READER}) AS readers
    FROM loom.read_receipts
    WHERE org = {{org:String}} AND namespace = {{ns:String}} AND kind = 'memory'
      AND ts >= {{since:DateTime}} AND content_sha256 != ''
      AND item_key IN {{keys:Array(String)}}
      AND (item_key, content_sha256) IN {{pairs:Array(Tuple(String, String))}}
    GROUP BY item_key, content_sha256
"""

# The readers, the sessions and the days of each memory key's recall reads since `since`.
# The (org, namespace, kind) prefix of the sort key bounds the read to the namespace's
# memory receipts, and the monthly partitions to the months of the window. A session is
# one reader's: the same session id under two readers is two.
_BROAD_READERS_SQL = """
    SELECT item_key,
           uniqExact({reader}) AS readers,
           uniqExactIf(({reader}, session_id), session_id != '-') AS sessions,
           uniqExact(toDate(ts, 'UTC')) AS days
    FROM loom.read_receipts
    WHERE org = {org:String} AND namespace = {ns:String} AND kind = 'memory'
      AND ts >= {since:DateTime}
      AND operation IN {recall_ops:Array(String)}
      AND {served}
    GROUP BY item_key
    HAVING readers >= {min_readers:UInt32} OR days >= {min_days:UInt32}
    ORDER BY readers DESC, item_key
    LIMIT {lim:UInt32}
"""


# The bound of `runs_behind_keys`, which reads every receipt of the listed keys in the
# window. A statement past it is refused.
# not a setting: the op's p99 budget is 3,000 ms, and this read is one part of the answer
RUNS_MAX_SECONDS = 2

# The runs some memory keys were served to since `since`, and the grades of the newest
# of them. A run is a label a served receipt of the key carries: a read under no run and
# a read under an MCP session's own run are left out. The window function counts a key's
# runs after the grouping and before the cut, so `runs` is exact while the join looks
# for at most `examined` run rows a key, in the namespace alone: a run stored elsewhere
# joins to an empty `run_id` and takes no grade. Each key is one range of the sort key.
_RUNS_BEHIND_KEYS_SQL = """
    WITH served AS (
        SELECT item_key, run_id, max(ts) AS last_served,
               count() OVER (PARTITION BY item_key) AS runs
        FROM loom.read_receipts
        WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}
          AND item_key IN {keys:Array(String)}
          AND ts >= {since:DateTime}
          AND run_id != {no_run:String} AND NOT match(run_id, {session_form:String})
          AND {served}
        GROUP BY item_key, run_id
        ORDER BY last_served DESC, run_id
        LIMIT {examined:UInt32} BY item_key
    )
    SELECT s.item_key AS memory_key, any(s.runs) AS runs, count() AS runs_examined,
           countIf(r.run_id != '') AS runs_readable,
           countIf(r.grade = 'pass') AS passed, countIf(r.grade = 'fail') AS failed
    FROM served AS s
    LEFT JOIN (
        SELECT run_id, grade FROM loom.agent_runs FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND run_id IN (SELECT run_id FROM served)
    ) AS r ON r.run_id = s.run_id
    GROUP BY s.item_key
    SETTINGS join_use_nulls = 0
""".replace("{served}", SERVED)


def served_params() -> dict[str, Any]:
    """The parameters `SERVED` binds: the inspecting consumers, from their one list."""
    return {"inspectors": list(INSPECTOR_CONSUMERS)}


def _item_params(
    org: str, ns: str, kind: str, key: str, since: datetime, until: datetime
) -> dict[str, Any]:
    return {
        "org": org,
        "ns": ns,
        "kind": kind,
        "key": key,
        "since": since,
        "until": until,
        **served_params(),
    }


def _group_params(groups: Sequence[Sequence[tuple[int, str]]]) -> dict[str, Any]:
    """The parameters that number each pair by its group's place in `groups`, from 1,
    and tell an MCP session's own run from a run."""
    return {
        "pairs": [pair for group in groups for pair in group],
        "revs": [n for n, group in enumerate(groups, start=1) for _ in group],
        "session_form": SESSION_RUN_ID_SQL,
    }


async def revision_pairs(
    ch: Any,
    org: str,
    ns: str,
    kind: str,
    key: str,
    *,
    since: datetime,
    until: datetime,
    limit: int,
) -> list[ServedPair]:
    """The (version, content hash) pairs the item's served receipts hold in
    [`since`, `until`), most recently served first, at most `limit`."""
    with caller_shaped(_NARROW):
        rows = await ch.query_all(
            """
            SELECT version, content_sha256, count() AS receipts, max(ts) AS last_served
            FROM loom.read_receipts
            WHERE {item} AND {window} AND {served}
            GROUP BY version, content_sha256
            ORDER BY last_served DESC, version DESC, content_sha256
            LIMIT {lim:UInt32}
            """.replace("{item}", _ITEM)
            .replace("{window}", _WINDOW)
            .replace("{served}", SERVED),
            params={**_item_params(org, ns, kind, key, since, until), "lim": limit},
        )
    return [
        ServedPair(
            int(r["version"]), str(r["content_sha256"]), int(r["receipts"]), r["last_served"]
        )
        for r in rows
    ]


async def revision_counts(
    ch: Any,
    org: str,
    ns: str,
    kind: str,
    key: str,
    *,
    since: datetime,
    until: datetime,
    groups: Sequence[Sequence[tuple[int, str]]],
) -> list[RevisionCounts]:
    """The exact counts of the item's served receipts in [`since`, `until`) for each
    group of (version, content hash) pairs: `rev` is the group's place in `groups`, from
    1. A group with no receipt has no row, and a pair in no group is not counted."""
    with caller_shaped(_NARROW):
        rows = await ch.query_all(
            """
            SELECT rev, count() AS receipts, countIf(run_id = '-') AS unlabelled,
                   uniqExactIf(run_id, run_id != '-'
                               AND NOT match(run_id, {session_form:String})) AS runs,
                   uniqExactIf(run_id, match(run_id, {session_form:String})) AS session_runs,
                   uniqExact({reader}) AS readers,
                   min(ts) AS first_served, max(ts) AS last_served
            FROM (
                SELECT ts, run_id, user_id, actor,
                       {revs:Array(UInt16)}[indexOf({pairs:Array(Tuple(UInt64, String))},
                                                    (version, content_sha256))] AS rev
                FROM loom.read_receipts
                WHERE {item} AND {window} AND {served}
                  AND (version, content_sha256) IN {pairs:Array(Tuple(UInt64, String))}
            )
            GROUP BY rev
            """.replace("{item}", _ITEM)
            .replace("{window}", _WINDOW)
            .replace("{served}", SERVED)
            .replace("{reader}", READER),
            params={
                **_item_params(org, ns, kind, key, since, until),
                **_group_params(groups),
            },
        )
    return [
        RevisionCounts(
            int(r["rev"]),
            int(r["receipts"]),
            int(r["unlabelled"]),
            int(r["runs"]),
            int(r["session_runs"]),
            int(r["readers"]),
            r["first_served"],
            r["last_served"],
        )
        for r in rows
    ]


async def run_tally(
    ch: Any,
    org: str,
    ns: str,
    kind: str,
    key: str,
    *,
    since: datetime,
    until: datetime,
    groups: Sequence[Sequence[tuple[int, str]]],
    run_namespaces: Sequence[str],
    listed: int,
) -> list[RunTally]:
    """For each group of (version, content hash) pairs, the run labels the item's served
    receipts carried in [`since`, `until`) counted by the run rows `run_namespaces` hold
    for them, with the `listed` readable labels served most recently. `rev` is the
    group's place in `groups`, from 1; a group no run read has no row. The run rows are
    read in `run_namespaces` alone."""
    with caller_shaped(RUNS_NARROW):
        rows = await ch.query_all(
            _RUN_TALLY_SQL,
            params={
                **_item_params(org, ns, kind, key, since, until),
                **_group_params(groups),
                "nss": list(run_namespaces),
                "listed": listed,
            },
        )
    return [
        RunTally(
            int(r["rev"]),
            int(r["runs"]),
            int(r["readable"]),
            int(r["elsewhere"]),
            int(r["ambiguous"]),
            int(r["passed"]),
            int(r["failed"]),
            int(r["ungraded"]),
            int(r["reported"]),
            int(r["retrieved_only"]),
            int(r["reliance_unknown"]),
            tuple(str(run) for run in r["listed"]),
        )
        for r in rows
    ]


async def run_comparison(
    ch: Any,
    org: str,
    ns: str,
    kind: str,
    key: str,
    *,
    since: datetime,
    until: datetime,
    groups: Sequence[Sequence[tuple[int, str]]],
    run_namespaces: Sequence[str],
    task_set: Mapping[str, Sequence[str]],
    listed: int,
) -> list[ComparedRuns]:
    """The run labels the item's served receipts carried in [`since`, `until`) for the
    two `groups` of (version, content hash) pairs, by the set of the groups each label
    was served, counted by the run rows `run_namespaces` hold for them. A run is counted
    when one row holds its label and `task_set` takes the row: for each field of
    `TASK_SET_FIELDS` the values taken, an empty list taking any. `listed` is the number
    of values each field lists. A set no label was served has no row. The run rows are
    read in `run_namespaces` alone. Each row carries the digest of its runs' labels,
    which `runs_cost` returns too."""
    with caller_shaped(RUNS_NARROW):
        rows = await ch.query_all(
            _RUN_COMPARISON_SQL,
            params={
                **_item_params(org, ns, kind, key, since, until),
                **_group_params(groups),
                "nss": list(run_namespaces),
                "listed": listed,
                **{f"set_{field}": list(task_set[field]) for field in TASK_SET_FIELDS},
            },
        )
    return [
        ComparedRuns(
            int(r["served"]),
            int(r["labels"]),
            int(r["elsewhere"]),
            int(r["ambiguous"]),
            int(r["outside"]),
            int(r["runs"]),
            int(r["passed"]),
            int(r["failed"]),
            int(r["ungraded"]),
            int(r["reported"]),
            int(r["retrieved_only"]),
            int(r["reliance_unknown"]),
            int(r["untimed"]),
            duration_p50=int(r["durations"][0]),
            duration_p90=int(r["durations"][1]),
            runs_digest=int(r["runs_digest"]),
            top={
                field: tuple((str(value), int(runs)) for value, runs in r[f"{field}_top"])
                for field in TASK_SET_FIELDS
            },
            other={field: int(r[f"{field}_other"]) for field in TASK_SET_FIELDS},
            differing=tuple(field for field in TASK_SET_FIELDS if r[f"{field}_differs"]),
        )
        for r in rows
    ]


async def runs_cost(
    ch: Any,
    org: str,
    ns: str,
    kind: str,
    key: str,
    *,
    since: datetime,
    until: datetime,
    groups: Sequence[Sequence[tuple[int, str]]],
    run_namespaces: Sequence[str],
    task_set: Mapping[str, Sequence[str]],
    now: datetime,
) -> list[RunsCost]:
    """The agent execution cost of the runs `run_comparison` counts on each side, for
    the same item, window, `groups`, `run_namespaces` and `task_set`: for the runs
    served the first group alone (`served` 1) and the second alone (2), how many have a
    known cost, their turns and what those cost, with the digest of the labels of
    every run this read held on the side: it equals `run_comparison`'s when both reads
    held the same runs there. A side none of whose runs has a known cost has no row. A
    run row that has not ended lasts until `now` where it is compared with the other
    runs of its session."""
    with caller_shaped(COST_NARROW):
        rows = await ch.query_all(
            _RUNS_COST_SQL,
            params={
                **_item_params(org, ns, kind, key, since, until),
                **_group_params(groups),
                "nss": list(run_namespaces),
                "now": now,
                "anonymous": list(ANONYMOUS_IDS),
                **{f"set_{field}": list(task_set[field]) for field in TASK_SET_FIELDS},
            },
        )
    return [
        RunsCost(
            int(r["served"]),
            int(r["runs"]),
            int(r["turns"]),
            float(r["cost"]),
            int(r["side_digest"]),
        )
        for r in rows
    ]


async def broad_readers(
    org: str,
    namespace: str,
    *,
    since: datetime,
    recall_ops: Sequence[str],
    min_readers: int,
    min_days: int,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's memory keys that at least `min_readers` readers
    read since `since`, or that were read on at least `min_days` UTC dates since then,
    the key of the most readers first: each with its `item_key`, `readers`, `sessions`
    (the distinct pairs of reader and session among the reads that named a session) and
    `days`. A read counts when its operation is one of `recall_ops` and no inspecting
    consumer made it. The statement is refused past `BREADTH_MAX_ROWS` rows or
    `BREADTH_MAX_SECONDS` seconds."""
    with (
        statement_timeout(BREADTH_MAX_SECONDS),
        statement_ceilings(max_rows_to_read=BREADTH_MAX_ROWS),
    ):
        return await (ch or _default_client()).query_all(
            _BROAD_READERS_SQL.replace("{reader}", READER).replace("{served}", SERVED),
            params={
                "org": org,
                "ns": namespace,
                "since": since,
                "recall_ops": list(recall_ops),
                "min_readers": int(min_readers),
                "min_days": int(min_days),
                "lim": int(limit),
                **served_params(),
            },
        )


async def readers_by_key(
    org: str,
    namespace: str,
    pairs: Sequence[tuple[str, str]],
    *,
    since: datetime,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], frozenset[str]]:
    """For each of `pairs`, a memory key of the namespace and a content hash, the
    readers the receipts name (`READER`) as served that content of the key since
    `since`, at most `MAX_SERVED_READERS + 1` of them. A receipt that recorded no
    content hash is left out, and a pair with no receipt has no entry. No pairs: no
    statement. The pairs go a form field a statement, each under the caller-shaped
    ceilings: a pair is in one statement, so its readers are counted whole."""
    if not pairs:
        return {}
    client = ch or _default_client()
    readers: dict[tuple[str, str], frozenset[str]] = {}
    with caller_shaped(SERVED_TO_NARROW):
        for part in chunks_multi(
            [(str(key), str(sha)) for key, sha in pairs],
            widths=lambda pair: (rendered_width(pair[0]), rendered_width(pair)),
        ):
            rows = await client.query_all(
                _READERS_BY_KEY_SQL,
                params={
                    "org": org,
                    "ns": namespace,
                    "since": since,
                    "keys": sorted({key for key, _ in part}),
                    "pairs": part,
                },
            )
            for r in rows:
                pair = (str(r["item_key"]), str(r["content_sha256"]))
                readers[pair] = frozenset(str(n) for n in r["readers"])
    return readers


async def runs_behind_keys(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    since: datetime,
    examined: int,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, Any]]:
    """For each of `keys`, a memory key of the namespace, the runs its served receipts
    name since `since`: `runs` (every such run, exact), `runs_examined` (the newest of
    them whose run rows were looked for, at most `examined`), `runs_readable` (the
    examined runs with a run row in the namespace) and, of those, `passed` and `failed`.
    A key no run was served has no entry, and no keys send no statement. The keys go a
    slice a statement: a key is in one slice, which answers its whole count. A statement
    is refused past `RUNS_MAX_SECONDS` seconds."""
    with statement_timeout(RUNS_MAX_SECONDS):
        rows = await query_all_sliced(
            ch or _default_client(),
            _RUNS_BEHIND_KEYS_SQL,
            {
                "org": org,
                "ns": namespace,
                "kind": MEMORY,
                "keys": sorted(set(keys)),
                "since": since,
                "no_run": SENTINEL,
                "session_form": SESSION_RUN_ID_SQL,
                "examined": int(examined),
                **served_params(),
            },
            "keys",
        )
    return {str(r["memory_key"]): r for r in rows}
