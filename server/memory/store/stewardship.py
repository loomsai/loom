"""Repository for loom.stewardship_events: one appended row per assignment and per
review of a shared item.

A target is (target_kind, target_key, agent) inside (org, namespace), a prefix of the
sort key. The newest `assign` row of a target is its steward and interval; the newest
`review` row is its last review. No row is updated outside erasure, so no read uses
FINAL.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from server.core.repo_base import _CHClient, _default_client

TABLE = "loom.stewardship_events"


async def insert_event(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    """Append one row, committed before it returns: the next read must see it."""
    ch = ch or _default_client()
    await ch.insert(TABLE, [row], settings={"async_insert": 0, "wait_for_async_insert": 1})


# The newest assignment and the newest review of each target of the namespace, for the
# targets under stewardship and the namespace's own row (its fallback steward). Two
# calls at once can stamp one millisecond: the tie-break after `at` names every column
# an `assign` row holds and every column a `review` row holds, as `target_events`
# orders them, so such rows read the same on every call and in both statements.
_NAMESPACE_STATE = """
SELECT target_kind, target_key, agent,
       tupleElement(a, 1) AS steward,
       tupleElement(a, 2) AS review_every_days,
       tupleElement(a, 3) AS assigned_by,
       tupleElement(a, 4) AS assigned_at,
       tupleElement(r, 1) AS result,
       tupleElement(r, 2) AS sha256,
       tupleElement(r, 3) AS target_version,
       tupleElement(r, 4) AS reviewed_by,
       tupleElement(r, 5) AS reviewed_at,
       tupleElement(r, 6) AS target_revision
FROM (
    SELECT target_kind, target_key, agent,
           argMaxIf((steward, review_every_days, actor, at),
                    (at, steward, review_every_days, actor), event = 'assign') AS a,
           argMaxIf((toString(result), sha256, target_version, actor, at, target_revision),
                    (at, sha256, actor, toString(result), target_version, target_revision),
                    event = 'review') AS r
    FROM loom.stewardship_events
    WHERE org = {org:String} AND namespace = {ns:String}
    GROUP BY target_kind, target_key, agent
    HAVING target_kind = 'namespace' OR tupleElement(a, 2) > 0
    LIMIT {cap:UInt32}
)
"""


async def namespace_state(
    org: str, namespace: str, cap: int, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """One row per target of the namespace that is under stewardship, plus the
    namespace row: its newest assignment and newest review (`result` '' for none). At
    most `cap` rows; the caller treats a result that reaches the cap as a failure."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        _NAMESPACE_STATE, params={"org": org, "ns": namespace, "cap": cap}
    )
    return rows


async def target_events(
    org: str,
    namespace: str,
    target_kind: str,
    target_key: str,
    agent: str,
    per_event: int,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The newest `per_event` rows of each event of one target and of the namespace
    row (the fallback steward), newest first, each read by its whole key prefix. Rows
    of one millisecond are ordered by every other column they hold, `result` by its
    text as `namespace_state` orders it."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        """
        SELECT target_kind, event, at, steward, review_every_days,
               toString(result) AS result, sha256, target_version, actor, target_revision
        FROM loom.stewardship_events
        WHERE org = {org:String} AND namespace = {ns:String}
          AND ((target_kind = {kind:String} AND target_key = {key:String}
                AND agent = {agent:String})
               OR (target_kind = 'namespace' AND target_key = '' AND agent = '-'))
        ORDER BY at DESC, steward DESC, review_every_days DESC, sha256 DESC, actor DESC,
                 toString(result) DESC, target_version DESC, target_revision DESC
        LIMIT {n:UInt32} BY target_kind, event
        """,
        params={
            "org": org,
            "ns": namespace,
            "kind": target_kind,
            "key": target_key,
            "agent": agent,
            "n": per_event,
        },
    )
    return rows


def assign_row(
    org: str,
    namespace: str,
    target: tuple[str, str, str],
    *,
    at: datetime,
    steward: str,
    review_every_days: int,
    actor: str,
) -> dict[str, Any]:
    """An `assign` row of the target (target_kind, target_key, agent)."""
    target_kind, target_key, agent = target
    return {
        "org": org,
        "namespace": namespace,
        "target_kind": target_kind,
        "target_key": target_key,
        "agent": agent,
        "at": at,
        "event": "assign",
        "steward": steward,
        "review_every_days": review_every_days,
        "actor": actor,
    }


def review_row(
    org: str,
    namespace: str,
    target: tuple[str, str, str],
    *,
    at: datetime,
    result: str,
    sha256: str,
    target_version: int,
    target_revision: int,
    actor: str,
) -> dict[str, Any]:
    """A `review` row of the target (target_kind, target_key, agent): the verdict, and
    the content hash and version it was given on. `target_revision` is the revision of
    the document that held the text, -1 for a memory."""
    target_kind, target_key, agent = target
    return {
        "org": org,
        "namespace": namespace,
        "target_kind": target_kind,
        "target_key": target_key,
        "agent": agent,
        "at": at,
        "event": "review",
        "result": result,
        "sha256": sha256,
        "target_version": target_version,
        "target_revision": target_revision,
        "actor": actor,
    }
