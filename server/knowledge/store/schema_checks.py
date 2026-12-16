"""Repository for loom.knowledge_schema_checks: one appended row per definition, per
detach and per run of a schema check.

A target is (target_kind, target_key, agent) inside (org, namespace), a prefix of the
sort key. The newest `define` or `remove` row of a target says whether a check is
attached and what it declares, and its newest `result` row what the last run saw. No
row is updated outside erasure, so no read uses FINAL. A writer stamps each `define`
or `remove` row past the target's newest, and each `result` row past the target's
newest result; every statement breaks a tie in `at` by `event_id`, so they read one
order.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from server.core.repo_base import _CHClient, _default_client

TABLE = "loom.knowledge_schema_checks"
ZERO_UUID = str(uuid.UUID(int=0))


async def insert_event(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    """Append one row, committed before it returns: the next read must see it."""
    ch = ch or _default_client()
    await ch.insert(TABLE, [row], settings={"async_insert": 0, "wait_for_async_insert": 1})


async def newest_definition_event(
    org: str,
    namespace: str,
    target_kind: str,
    target_key: str,
    agent: str,
    *,
    ch: _CHClient | None = None,
) -> dict[str, Any] | None:
    """The target's newest `define` or `remove` row, read backwards over its whole key
    prefix; None for a target no check was ever attached to."""
    ch = ch or _default_client()
    row: dict[str, Any] | None = await ch.query_one(
        """
        SELECT event, event_id, definition_id, at, target_sha256, target_version,
               source_name, objects, actor
        FROM loom.knowledge_schema_checks
        WHERE org = {org:String} AND namespace = {ns:String}
          AND target_kind = {kind:String} AND target_key = {key:String}
          AND agent = {agent:String} AND event IN ('define', 'remove')
        ORDER BY at DESC, event_id DESC
        LIMIT 1
        """,
        params={
            "org": org,
            "ns": namespace,
            "kind": target_kind,
            "key": target_key,
            "agent": agent,
        },
    )
    return row


async def result_exists(
    org: str,
    namespace: str,
    target_kind: str,
    target_key: str,
    agent: str,
    result_id: str,
    *,
    ch: _CHClient | None = None,
) -> bool:
    """Whether the target holds a `result` row with that id, read over the target's
    key prefix. A result of another target or another namespace is not found."""
    ch = ch or _default_client()
    row: dict[str, Any] | None = await ch.query_one(
        """
        SELECT 1 AS found
        FROM loom.knowledge_schema_checks
        WHERE org = {org:String} AND namespace = {ns:String}
          AND target_kind = {kind:String} AND target_key = {key:String}
          AND agent = {agent:String} AND event = 'result' AND event_id = {id:UUID}
        LIMIT 1
        """,
        params={
            "org": org,
            "ns": namespace,
            "kind": target_kind,
            "key": target_key,
            "agent": agent,
            "id": result_id,
        },
    )
    return row is not None


async def results(
    org: str,
    namespace: str,
    target_kind: str,
    target_key: str,
    agent: str,
    *,
    before: datetime | None,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The target's `result` rows, newest first, read backwards over its whole key
    prefix: those stamped before `before`, or from the newest when it is None. Results
    of one target are stamped strictly rising, so `before` neither skips nor repeats
    one."""
    ch = ch or _default_client()
    older = "AND at < {before:DateTime64(3, 'UTC')}" if before is not None else ""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "kind": target_kind,
        "key": target_key,
        "agent": agent,
        "n": limit,
    }
    if before is not None:
        params["before"] = before
    rows: list[dict[str, Any]] = await ch.query_all(
        f"""
        SELECT event_id, at, definition_id, target_sha256, target_version, source_name,
               source_id, toString(outcome) AS outcome, toString(reason) AS reason,
               ok_count, evidence, actor
        FROM loom.knowledge_schema_checks
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND target_kind = {{kind:String}} AND target_key = {{key:String}}
          AND agent = {{agent:String}} AND event = 'result' {older}
        ORDER BY at DESC, event_id DESC
        LIMIT {{n:UInt32}}
        """,
        params=params,
    )
    return rows


async def attached(
    org: str, namespace: str, cap: int, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """One row per target of the namespace whose newest `define` or `remove` row is a
    `define`: that definition (`d`) and the target's newest result (`r`, whose id is
    the zero UUID for a target with no result), read over the (org, namespace) prefix
    without `objects` or `evidence`. At most `cap` rows; the caller treats a result
    that reaches the cap as a failure, never as the whole list.

    The result rows are most of the range, so the statement aggregates in the order of
    the sort key and picks the newest result by `at` alone: a target's results never
    share an `at`, because each run writes one past the newest."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        """
        SELECT target_kind, target_key, agent,
               argMaxIf((toString(event), event_id, at, target_sha256, target_version,
                         source_name),
                        (at, event_id), event IN ('define', 'remove')) AS d,
               argMaxIf((event_id, at, definition_id, target_sha256, outcome, reason),
                        at, event = 'result') AS r
        FROM loom.knowledge_schema_checks
        WHERE org = {org:String} AND namespace = {ns:String}
          AND event IN ('define', 'remove', 'result')
        GROUP BY target_kind, target_key, agent
        HAVING tupleElement(d, 1) = 'define'
        ORDER BY target_kind, target_key, agent
        LIMIT {cap:UInt32}
        SETTINGS optimize_aggregation_in_order = 1
        """,
        params={"org": org, "ns": namespace, "cap": cap},
    )
    return rows


def _row(
    org: str,
    namespace: str,
    target: tuple[str, str, str],
    *,
    at: datetime,
    event: str,
    event_id: str,
    definition_id: str,
    actor: str,
    source_class: str,
) -> dict[str, Any]:
    """The columns every row of a target holds. A target is content the namespace
    shares, so `user_id` and `session_id` are '-'."""
    target_kind, target_key, agent = target
    return {
        "org": org,
        "namespace": namespace,
        "agent": agent,
        "user_id": "-",
        "session_id": "-",
        "target_kind": target_kind,
        "target_key": target_key,
        "at": at,
        "event": event,
        "event_id": event_id,
        "definition_id": definition_id,
        "source_id": ZERO_UUID,
        "actor": actor,
        "source_class": source_class,
    }


def define_row(
    org: str,
    namespace: str,
    target: tuple[str, str, str],
    *,
    at: datetime,
    definition_id: str,
    target_sha256: str,
    target_version: int,
    source_name: str,
    objects: str,
    actor: str,
    source_class: str,
) -> dict[str, Any]:
    """A `define` row of the target (target_kind, target_key, agent): a new definition,
    which is its own event, bound to the content hash and version it was written for.
    It stores the registration's name and nothing else of the registration."""
    return {
        **_row(
            org,
            namespace,
            target,
            at=at,
            event="define",
            event_id=definition_id,
            definition_id=definition_id,
            actor=actor,
            source_class=source_class,
        ),
        "target_sha256": target_sha256,
        "target_version": target_version,
        "source_name": source_name,
        "objects": objects,
    }


def remove_row(
    org: str,
    namespace: str,
    target: tuple[str, str, str],
    *,
    at: datetime,
    definition_id: str,
    actor: str,
    source_class: str,
) -> dict[str, Any]:
    """A `remove` row of the target: it ends the definition it names, and holds no
    hash, version, source or objects."""
    return _row(
        org,
        namespace,
        target,
        at=at,
        event="remove",
        event_id=str(uuid.uuid4()),
        definition_id=definition_id,
        actor=actor,
        source_class=source_class,
    )


def result_row(
    org: str,
    namespace: str,
    target: tuple[str, str, str],
    *,
    at: datetime,
    result_id: str,
    definition_id: str,
    target_sha256: str,
    target_version: int,
    source_name: str,
    source_id: str,
    outcome: str,
    reason: str,
    ok_count: int,
    evidence: str,
    actor: str,
    source_class: str,
) -> dict[str, Any]:
    """A `result` row of the target: what one run of the definition saw of the content
    hash and version it read, through the registration `source_id` (the zero UUID when
    none was live). `evidence` is the JSON list of the findings that are not `ok`. The
    row holds no host, account or driver text."""
    return {
        **_row(
            org,
            namespace,
            target,
            at=at,
            event="result",
            event_id=result_id,
            definition_id=definition_id,
            actor=actor,
            source_class=source_class,
        ),
        "target_sha256": target_sha256,
        "target_version": target_version,
        "source_name": source_name,
        "source_id": source_id or ZERO_UUID,
        "outcome": outcome,
        "reason": reason,
        "ok_count": ok_count,
        "evidence": evidence,
    }
