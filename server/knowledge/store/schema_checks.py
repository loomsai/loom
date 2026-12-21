"""Repository for loom.knowledge_schema_checks: one appended row per definition, per
detach and per run of a schema check.

A target is (target_kind, target_key, agent) inside (org, namespace), a prefix of the
sort key. The newest `define` or `remove` row of a target says whether a check is
attached and what it declares, and its newest `result` row what the last run saw. No
row is updated outside erasure, so no read uses FINAL. A writer stamps each `define`
or `remove` row past the target's newest, and each `result` row past the target's
newest result; every statement breaks a tie in `at` by `event_id`, so they read one
order.

Under the Postgres authority an attached target's definition is a row of Postgres's
loom.knowledge_schema_checks (`pg_schema_checks`), which the definition reads below answer
from, and the `result` rows stay here. The ClickHouse `define` and `remove` rows the first
boot copied stay as they were (`definition_events`).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from server.core import pg
from server.core.ch import sequential_reads
from server.core.datetimes import to_naive_utc
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.store import pg_schema_checks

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
    prefix; None for a target no check was ever attached to. Under the Postgres
    authority, its Postgres row."""
    if pg.enabled():
        return await pg_schema_checks.newest(org, namespace, (target_kind, target_key, agent))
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
    share an `at`, because each run writes one past the newest. Under the Postgres
    authority the definitions are Postgres's and the results this table's
    (`_attached_in_postgres`)."""
    if pg.enabled():
        return await _attached_in_postgres(org, namespace, cap, ch=ch)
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


# What `attached` gives a target with no result: argMaxIf's defaults, the zero UUID first.
_NO_RESULT = (ZERO_UUID, datetime(1970, 1, 1), ZERO_UUID, "", "", "")


async def _attached_in_postgres(
    org: str, namespace: str, cap: int, *, ch: _CHClient | None
) -> list[dict[str, Any]]:
    """`attached`'s rows under the Postgres authority: the definitions from Postgres, then,
    for a namespace that holds one, each target's newest result from this table."""
    definitions = await pg_schema_checks.attached(org, namespace, cap)
    if not definitions:
        return []
    results = await newest_results(org, namespace, ch=ch)
    out = []
    for d in definitions:
        target = (d["target_kind"], d["target_key"], d["agent"])
        out.append(
            {
                "target_kind": d["target_kind"],
                "target_key": d["target_key"],
                "agent": d["agent"],
                # A `define` is its own event, so its event id is the definition's id.
                "d": (
                    "define",
                    d["definition_id"],
                    d["at"],
                    d["target_sha256"],
                    d["target_version"],
                    d["source_name"],
                ),
                "r": results.get(target, _NO_RESULT),
            }
        )
    return out


async def newest_results(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> dict[tuple[str, str, str], tuple[Any, ...]]:
    """Each target's newest `result` row of the namespace, by (target_kind, target_key,
    agent): (event_id, at, definition_id, target_sha256, outcome, reason). It reads the
    namespace's results in the order of the sort key, as `attached` does."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        """
        SELECT target_kind, target_key, agent,
               argMax((event_id, at, definition_id, target_sha256, outcome, reason), at) AS r
        FROM loom.knowledge_schema_checks
        WHERE org = {org:String} AND namespace = {ns:String} AND event = 'result'
        GROUP BY target_kind, target_key, agent
        SETTINGS optimize_aggregation_in_order = 1
        """,
        params={"org": org, "ns": namespace},
    )
    return {(r["target_kind"], str(r["target_key"]), str(r["agent"])): r["r"] for r in rows}


# The sort key and `event_id`, the order the boot's copy walks the definitions in, with
# each column's type.
_WALK = (
    ("org", "String"),
    ("namespace", "String"),
    ("target_kind", "String"),
    ("target_key", "String"),
    ("agent", "String"),
    ("at", "DateTime64(3, 'UTC')"),
    ("event_id", "UUID"),
)
# What the copy reads of a definition: every column a `define` or `remove` row holds.
_DEFINITION_COLUMNS = (
    "org, namespace, agent, user_id, session_id, target_kind, target_key, at, event, "
    "event_id, definition_id, target_sha256, target_version, source_name, objects, actor, "
    "source_class"
)


async def definition_events(
    after: str | None, limit: int, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The next `limit` `define` and `remove` rows past the walk key `after` (`walk_key`;
    from the first when None), in the order of the sort key and `event_id`, for the
    boot's copy. The table is read in that order and the LIMIT stops the read, so a page
    reads its own rows and the results between them, not the rest of the table.
    Sequentially consistent: the copy runs once."""
    ch = ch or _default_client()
    where = "event IN ('define', 'remove')"
    params: dict[str, Any] = {"n": limit}
    if after is not None:
        where += f" AND ({_past(_WALK)})"
        key = json.loads(after)
        params |= {
            f"k{i}": _bound(name, v)
            for i, ((name, _), v) in enumerate(zip(_WALK, key, strict=True))
        }
    order = ", ".join(name for name, _ in _WALK)
    with sequential_reads():
        rows: list[dict[str, Any]] = await ch.query_all(
            f"SELECT {_DEFINITION_COLUMNS} FROM loom.knowledge_schema_checks WHERE {where} "
            f"ORDER BY {order} LIMIT {{n:UInt32}} SETTINGS max_threads = 1",
            params=params,
        )
    return rows


def walk_key(row: Mapping[str, Any]) -> str:
    """`row`'s position in the copy's walk, `at` as ISO text and `event_id` as text, as one
    JSON string: its ASCII escapes let the step's jsonb cursor hold a NUL or a lone
    surrogate, which jsonb refuses inside a value."""
    return json.dumps(
        [
            *(str(row[name]) for name, _ in _WALK[:5]),
            to_naive_utc(row["at"]).isoformat(timespec="milliseconds"),
            str(row["event_id"]),
        ]
    )


def _past(key: tuple[tuple[str, str], ...]) -> str:
    """The rows past the key `{k0}, {k1}, ...`, spelled as the comparisons the primary
    key index reads: `a > k0 OR (a = k0 AND b > k1) OR ...`."""
    terms = []
    for i, (name, kind) in enumerate(key):
        same = [f"{n} = {{k{j}:{t}}}" for j, (n, t) in enumerate(key[:i])]
        terms.append("(" + " AND ".join([*same, f"{name} > {{k{i}:{kind}}}"]) + ")")
    return " OR ".join(terms)


def _bound(name: str, value: Any) -> Any:
    return datetime.fromisoformat(value) if name == "at" else value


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
