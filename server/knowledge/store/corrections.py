"""Every statement over loom.corrections.

A ReplacingMergeTree(version) sorted by (org, namespace, correction_id): the open writes
version 1 and each change the next version of the whole row, so a read takes the latest
with FINAL. Every read names the (org, namespace) prefix: a get and an open add a key or
a key range that holds at most the attempts of one id base, and a listing reads one page
of the namespace's range.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.corrections import RESUMED_PLAN_STATES

TABLE = "loom.corrections"

COLUMNS: tuple[str, ...] = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "correction_id",
    "version",
    "attempt",
    "opened_by",
    "people",
    "report_ids",
    "run_id",
    "inputs",
    "limits",
    "max_idle_s",
    "state",
    "result",
    "reason",
    "stages",
    "cost_usd",
    "plan",
    "plan_sha256",
    "plan_state",
    "plan_items",
    "applied_items",
    "outcomes",
    "decided_by",
    "decision_reason",
    "actor",
    "source_class",
    "opened_at",
    "updated_at",
)
_SELECT = ", ".join(f"`{c}`" for c in COLUMNS)
# A change reads the head another replica just wrote: a stale head would open a second
# attempt beside an open one, or write a second version with the same number.
_SEQUENTIAL = " SETTINGS select_sequential_consistency = 1"


async def insert_version(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    """One version of a correction, every column the table declares, inserted
    synchronously so it is written before the call answers; a sequential read on any
    replica then sees it."""
    await (ch or _default_client()).insert(
        TABLE,
        [{c: row[c] for c in COLUMNS}],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def latest(
    org: str, namespace: str, correction_id: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The latest version of one correction, or None when it does not exist: a point read
    on the full sort key, with sequential consistency."""
    row = await (ch or _default_client()).query_one(
        f"SELECT {_SELECT} FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND correction_id = {id:String}"
        " LIMIT 1" + _SEQUENTIAL,
        params={"org": org, "ns": namespace, "id": correction_id},
    )
    return dict(row) if row else None


async def newest_attempt(
    org: str, namespace: str, base: str, base_end: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The latest version of the newest attempt whose id is in [`base`, `base_end`), or
    None when the range holds none: a prefix of the sort key that holds at most 20 rows,
    read with sequential consistency."""
    row = await (ch or _default_client()).query_one(
        f"SELECT {_SELECT} FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND correction_id >= {base:String} AND correction_id < {base_end:String}"
        " ORDER BY correction_id DESC LIMIT 1" + _SEQUENTIAL,
        params={"org": org, "ns": namespace, "base": base, "base_end": base_end},
    )
    return dict(row) if row else None


# What a listing reads of a correction: no JSON column (`inputs`, `limits`, `stages`,
# `plan`, `outcomes`), so a page costs the same whatever its corrections hold.
LIST_COLUMNS: tuple[str, ...] = (
    "correction_id",
    "version",
    "state",
    "result",
    "plan_state",
    "plan_items",
    "applied_items",
    "opened_by",
    "report_ids",
    "attempt",
    "cost_usd",
    "max_idle_s",
    "opened_at",
    "updated_at",
)
# `domain.corrections.interrupted` on the store's clock: open, and the last write older
# than the row's own bound. tests/unit/test_corrections_list_sql.py ties the two.
INTERRUPTED = "(state = 'open' AND updated_at < now64(3) - toIntervalSecond(max_idle_s))"


async def list_corrections(
    org: str,
    namespace: str,
    *,
    limit: int,
    opener: str | None = None,
    states: Sequence[str] | None = None,
    plan_states: Sequence[str] | None = None,
    interrupted: bool | None = None,
    report_id: str = "",
    after: tuple[datetime, str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """At most `limit` of the namespace's corrections at their latest version, newest
    change first, each with `interrupted`. Every filter is in the statement, so a page is
    short only when nothing more matches: `opener` keeps one opener's corrections,
    `states` and `plan_states` the ones in those states, `interrupted` the ones that are
    or are not, `report_id` the ones opened on that report, and `after` the ones below
    that `(updated_at, correction_id)`. One statement over the namespace's key range."""
    where = ["org = {org:String}", "namespace = {ns:String}"]
    params: dict[str, Any] = {"org": org, "ns": namespace, "n": int(limit)}
    if opener is not None:
        where.append("opened_by = {actor:String}")
        params["actor"] = opener
    if states is not None:
        where.append("state IN {states:Array(String)}")
        params["states"] = list(states)
    if plan_states is not None:
        where.append("plan_state IN {plan_states:Array(String)}")
        params["plan_states"] = list(plan_states)
    if interrupted is not None:
        where.append(f"{INTERRUPTED} = {{flag:Bool}}")
        params["flag"] = interrupted
    if report_id:
        where.append("has(report_ids, {report:String})")
        params["report"] = report_id
    if after is not None:
        where.append("(updated_at, correction_id) < ({at:DateTime64(3)}, {id:String})")
        params["at"], params["id"] = after
    rows = await (ch or _default_client()).query_all(
        f"SELECT {', '.join(LIST_COLUMNS)}, {INTERRUPTED} AS interrupted"
        f" FROM {TABLE} FINAL WHERE {' AND '.join(where)}"
        " ORDER BY updated_at DESC, correction_id DESC LIMIT {n:UInt32}" + _SEQUENTIAL,
        params=params,
    )
    return [dict(r) for r in rows]


async def waiting_corrections(
    org: str,
    namespace: str,
    *,
    opened_by: str | None,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """At most `limit` of the namespace's corrections that wait for a person, the oldest
    change first, then the id: the ones that are interrupted, and the ones whose plan is
    in one of `RESUMED_PLAN_STATES`. Each row holds `interrupted` and `total`, the count
    of every correction that waits, so one row answers the count. `opened_by` keeps one
    opener's corrections. One statement over the namespace's key range, with no JSON
    column and no scan cap."""
    where = ["org = {org:String}", "namespace = {ns:String}"]
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "waiting": sorted(RESUMED_PLAN_STATES),
        "n": int(limit),
    }
    if opened_by is not None:
        where.append("opened_by = {actor:String}")
        params["actor"] = opened_by
    where.append(f"({INTERRUPTED} OR plan_state IN {{waiting:Array(String)}})")
    rows = await (ch or _default_client()).query_all(
        "SELECT correction_id, plan_state, plan_items, applied_items, updated_at,"
        f" {INTERRUPTED} AS interrupted, count() OVER () AS total"
        f" FROM {TABLE} FINAL WHERE {' AND '.join(where)}"
        " ORDER BY updated_at ASC, correction_id ASC LIMIT {n:UInt32}" + _SEQUENTIAL,
        params=params,
    )
    return [dict(r) for r in rows]


async def newest_by_reports(
    org: str, namespace: str, report_ids: Sequence[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """For each of `report_ids` a correction of the namespace names, the correction that
    changed last, then the higher id: one row a report, with the report's id, the
    correction's id, where it stands and who opened it. One statement over the
    namespace's key range, with no JSON column and with sequential consistency, so a
    replica behind a decision does not answer with the state before it; no statement
    for an empty list."""
    if not report_ids:
        return []
    rows = await (ch or _default_client()).query_all(
        "SELECT arrayJoin(arrayIntersect(report_ids, {ids:Array(String)})) AS report_id,"
        " correction_id, state, result, plan_state, opened_by, updated_at"
        f" FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND hasAny(report_ids, {ids:Array(String)})"
        " ORDER BY updated_at DESC, correction_id DESC"
        " LIMIT 1 BY report_id" + _SEQUENTIAL,
        params={"org": org, "ns": namespace, "ids": list(report_ids)},
    )
    return [dict(r) for r in rows]
