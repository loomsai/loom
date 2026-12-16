"""Retracting usage credit: the net of each label a run or a principal posted, and
the compensating events that cancel it.

A label is a `used`, `evidence` or `harm` event that `run.complete`, `memory.outcome`
or `memory.outcome_run` wrote, stamped with its `run_id` and `actor`. A retraction
never deletes or rewrites one. It appends an event of the opposite count under the
same (run_id, memory_id, event_type, credited_at, actor, agent, consumer), so
`memory_usage_totals_mv` sums the pair to zero and the ledger keeps both rows.
`credited_at` is the time of the credit a row counts: a label's own `ts`, and for a
compensation the time of the label it cancels, so a window over `credited_at` holds a
credit and its cancellation together and a second retraction of it finds nothing. Under
retention_memory_usage_events_days a retraction finds only the labels credited inside
the usage window (`usage.USAGE_WINDOW`).
"""

from __future__ import annotations

import hashlib
import json
import logging
from contextlib import nullcontext
from datetime import datetime, timedelta
from typing import Any

from server.core.ch_names import split_table
from server.core.datetimes import to_naive_utc
from server.core.errors import BackendUnavailableError
from server.core.repo_base import _CHClient, _default_client
from server.memory.store.usage import LABEL_COLUMNS, LABEL_KEPT, USAGE_WINDOW, usage_window_params

log = logging.getLogger(__name__)

TABLE = "loom.memory_usage_events"
# The agent labels a retraction cancels. `recall`, `used_cited` (memory.ask's own
# credit), `acted` (the fold's observation) and the quarantine's `rejection` count
# are the server's, not a label the caller posted.
RETRACTABLE_EVENT_TYPES: tuple[str, ...] = ("used", "evidence", "harm")
# The columns that tie a compensation to the label it cancels, kept as a label's are.
COMPENSATION_COLUMNS = LABEL_COLUMNS | {"credited_at"}


def net_credit_sql(*, by_run: bool, by_actor: bool) -> str:
    """The non-zero net of each label in scope and inside the usage window: a run's
    (`by_run`), else the labels credited in [since, until). `by_actor` keeps only the
    caller's own labels. `ts >= ts_from` prunes months: a label and its compensations are
    written at or after the credit, and the caller passes a bound no later than that. A
    group whose label the read left out (`LABEL_KEPT`) is dropped: its compensations
    alone would net below zero and put the credit back."""
    where = [
        "org = {org:String}",
        "namespace = {ns:String}",
        "event_type IN {kinds:Array(String)}",
        "ts >= {ts_from:DateTime}",
    ]
    if by_run:
        where.append("run_id = {run_id:String}")
    else:
        where += ["credited_at >= {since:DateTime}", "credited_at < {until:DateTime}"]
    if by_actor:
        where.append("actor IN {actors:Array(String)}")
    return f"""
        SELECT run_id, toString(memory_id) AS mid, event_type, credited_at,
               actor, agent, consumer, sum(event_count) AS net, count() AS n
        FROM {TABLE}
        WHERE {" AND ".join(where)} AND {USAGE_WINDOW}
        GROUP BY run_id, memory_id, event_type, credited_at, actor, agent, consumer
        HAVING net != 0 AND {LABEL_KEPT}
        ORDER BY credited_at, mid, event_type, run_id, actor, agent, consumer
        LIMIT {{lim:UInt32}}
    """


async def net_credit(
    org: str,
    namespace: str,
    *,
    ts_from: datetime,
    run_id: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    actors: list[str] | None = None,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """`net_credit_sql`'s groups, at most `limit`; read sequentially consistent so a
    retry sees the compensations an earlier call committed on another replica. A
    window's read is the caller's to shape (how far back `since` is), so it runs under
    the caller-shaped ceilings."""
    from server.core.ch import caller_shaped, sequential_reads

    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "kinds": list(RETRACTABLE_EVENT_TYPES),
        "ts_from": ts_from,
        "lim": int(limit),
        **usage_window_params(),
    }
    if run_id is not None:
        params["run_id"] = run_id
    else:
        params["since"], params["until"] = since, until
    if actors is not None:
        params["actors"] = actors
    sql = net_credit_sql(by_run=run_id is not None, by_actor=actors is not None)
    shaped = (
        nullcontext() if run_id is not None else caller_shaped("a later since or a shorter window")
    )
    with sequential_reads(), shaped:
        return await (ch or _default_client()).query_all(sql, params=params)


async def run_has_labels(
    org: str, namespace: str, run_id: str, *, ch: _CHClient | None = None
) -> bool:
    """Whether a label of a kind a retraction cancels names `run_id` in the namespace,
    credited inside the usage window, netted to zero or not."""
    from server.core.ch import sequential_reads

    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"""
            SELECT 1 AS hit FROM {TABLE}
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND run_id = {{run_id:String}} AND event_type IN {{kinds:Array(String)}}
              AND {USAGE_WINDOW}
            LIMIT 1
            """,
            params={
                "org": org,
                "ns": namespace,
                "run_id": run_id,
                "kinds": list(RETRACTABLE_EVENT_TYPES),
                **usage_window_params(),
            },
        )
    return bool(rows)


def compensating_rows(
    org: str, namespace: str, groups: list[dict[str, Any]], *, now: datetime
) -> list[dict[str, Any]]:
    """One event of -net per group, under the group's own keys, at `ts` now. Its arrival
    moves the totals' `bumped_at`, so the usage fold re-folds the memory; the fold
    takes the memory's last activity from its credits' `credited_at`, never from a
    compensation, nor from the positive row that puts back an over-cancel. That put-back
    is stamped at least a second after its credit time, so only the label is a positive
    row at or before it (`LABEL_KEPT`), even from a replica whose clock runs behind."""
    rows = []
    for g in groups:
        credited_at = to_naive_utc(g["credited_at"])
        net = int(g["net"])
        rows.append(
            {
                "memory_id": str(g["mid"]),
                "org": org,
                "namespace": namespace,
                "event_type": str(g["event_type"]),
                "event_count": -net,
                "ts": now if net > 0 else max(now, credited_at + timedelta(seconds=1)),
                "agent": str(g["agent"]),
                "consumer": str(g["consumer"]),
                "run_id": str(g["run_id"]),
                "actor": str(g["actor"]),
                "credited_at": credited_at,
            }
        )
    return rows


def compensation_token(org: str, namespace: str, groups: list[dict[str, Any]]) -> str:
    """The insert's dedup token, from the namespace and the groups it cancels: their
    keys, net and row count. A retry of the same read lands once; a read taken after more
    rows landed in a group gets its own token, even when the net came back to the same
    value, and so does another namespace's (a restore keeps memory ids)."""
    keyed = sorted(json.dumps(g, default=str, sort_keys=True) for g in groups)
    body = "\n".join([json.dumps([org, namespace]), *keyed])
    return "usage.retract:" + hashlib.sha256(body.encode()).hexdigest()


# A mutation that rewrites or removes rows, as `system.mutations.command` spells it:
# `(UPDATE …)`, `(DELETE …)`, and a lightweight delete's `(UPDATE _row_exists = 0 …)`.
# An index or column rebuild (`MATERIALIZE INDEX`) changes no label.
_ROW_MUTATION = "match(command, '^[( ]*(UPDATE|DELETE) ')"


async def mutation_running(ch: _CHClient | None = None) -> bool:
    """Whether a mutation that rewrites or removes the usage events' rows is unfinished.
    BackendUnavailableError (Retry-After 5 s) when the queue cannot be read: a
    retraction that cannot tell refuses rather than read a half-rewritten label."""
    db, name = split_table(TABLE)
    try:
        row = await (ch or _default_client()).query_one(
            "SELECT count() AS n FROM system.mutations WHERE database = {db:String} "
            f"AND table = {{name:String}} AND NOT is_done AND {_ROW_MUTATION}",
            {"db": db, "name": name},
        )
    except Exception as e:  # any failure reading the queue refuses the retraction
        log.warning("usage credit: could not read the mutation queue of %s: %s", TABLE, e)
        raise BackendUnavailableError(
            "could not read the mutation queue; retry", retry_after_s=5
        ) from e
    return bool(row and int(row["n"]))


async def insert_compensation(
    rows: list[dict[str, Any]], *, token: str, ch: _CHClient | None = None
) -> None:
    """Committed before the answer (no async buffer), so a retry reads them back, with
    `COMPENSATION_COLUMNS` required and `token` (`compensation_token`) for dedup."""
    if not rows:
        return
    await (ch or _default_client()).insert(
        TABLE,
        rows,
        settings={
            "async_insert": 0,
            "wait_for_async_insert": 1,
            "insert_deduplication_token": token,
        },
        required_columns=COMPENSATION_COLUMNS,
    )


__all__ = [
    "COMPENSATION_COLUMNS",
    "RETRACTABLE_EVENT_TYPES",
    "compensating_rows",
    "compensation_token",
    "insert_compensation",
    "mutation_running",
    "net_credit",
    "net_credit_sql",
    "run_has_labels",
]
