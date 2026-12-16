"""The newest unattended run of each copy rule (`loom.memory_copy_rule_runs`): one row
a rule id, inserted when a run ends and replaced by the rule's next run.

A row holds what the run did in the destination: the revision that ran, what triggered
it, its times, an outcome with a reason code, and three counts. It holds no memory
value, key or id, no principal and no count over the source. Deleting a rule deletes
no row: a row leaves with the erasure of the namespace that stores the rule or of the
one the rule reads.

Both reads are `FINAL` on a prefix of the sort key with sequential consistency.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.core.ch import sequential_reads
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.copy_rules import MAX_RULES, RUN_REASONS, RUN_TRIGGERS

TABLE = "loom.memory_copy_rule_runs"
_COLUMNS = (
    "org, namespace, rule_id, from_namespace, revision, trigger, started_at, finished_at, "
    "outcome, reason, applied, failed, pending, version"
)
_AT = "org = {org:String} AND namespace = {ns:String}"


def run_row(
    *,
    org: str,
    namespace: str,
    rule_id: str,
    from_namespace: str,
    revision: int,
    trigger: str,
    started_at: datetime,
    finished_at: datetime,
    outcome: str,
    reason: str,
    applied: int,
    failed: int,
    pending: int,
    version: int,
) -> dict[str, Any]:
    """A whole row: under FINAL the newest row of a rule is served as it is, so a row
    that left a column out would store that column's default. `trigger` is one of
    `RUN_TRIGGERS` and `reason` one of the codes `RUN_REASONS` gives `outcome`."""
    if trigger not in RUN_TRIGGERS:
        raise ValueError(f"a run's trigger is one of {RUN_TRIGGERS}, not {trigger!r}")
    if reason not in RUN_REASONS.get(outcome, ()):
        raise ValueError(f"no run has the outcome {outcome!r} with the reason {reason!r}")
    return {
        "org": org,
        "namespace": namespace,
        "rule_id": rule_id,
        "from_namespace": from_namespace,
        "revision": revision,
        "trigger": trigger,
        "started_at": started_at,
        "finished_at": finished_at,
        "outcome": outcome,
        "reason": reason,
        "applied": applied,
        "failed": failed,
        "pending": pending,
        "version": version,
    }


async def insert(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    await (ch or _default_client()).insert(
        TABLE,
        [{column: row[column] for column in _COLUMNS.split(", ")}],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def next_run_version(org: str, namespace: str, rule_id: str) -> int:
    from server.core.versions import next_version

    return await next_version(
        _default_client(), TABLE, {"org": org, "namespace": namespace, "rule_id": rule_id}
    )


async def find(
    org: str, namespace: str, rule_id: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The stored run of `rule_id`: its newest, whichever rule held the id then."""
    with sequential_reads():
        return await (ch or _default_client()).query_one(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
            f"WHERE {_AT} AND rule_id = {{rule_id:String}} LIMIT 1",
            params={"org": org, "ns": namespace, "rule_id": rule_id},
        )


async def for_namespace(
    org: str, namespace: str, rule_ids: Sequence[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The stored runs of `rule_ids`, the rules of `namespace` one list answers, at
    most `MAX_RULES`: one row an id that ran. The read is cut by the ids, not by the
    namespace, which also holds the rows of deleted rules."""
    if len(rule_ids) > MAX_RULES:
        raise ValueError(f"one read takes at most {MAX_RULES} rule ids")
    with sequential_reads():
        return await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
            f"WHERE {_AT} AND rule_id IN {{ids:Array(String)}} LIMIT {{lim:UInt32}}",
            params={"org": org, "ns": namespace, "ids": list(rule_ids), "lim": MAX_RULES + 1},
        )
