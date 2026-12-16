"""loom.session_briefs / loom.session_brief_revisions / loom.session_brief_marks.

`build_brief_row` is the single source of truth for the column set: every
write — a new revision, a model-written overlay, a tombstone — goes through
it, so a version row never zeros a column under FINAL
(`docs/architecture/clickhouse.md`). The revisions table is filled by
`session_brief_revisions_mv` from the same INSERT; nothing writes it
directly. Marks (a person's close or reopen of a workstream brief) are their own
table, so no brief save of any build rewrites them.

Point reads (`current`) are FINAL on the full sort key. The listing reads in
phases: `listing` takes the newest version per brief with `LIMIT 1 BY brief_key`
over narrow columns and filters afterwards, since a filter on a non-key column
(project, tombstoned_at) must see the newest version of a brief, never an older one
that still matches; `sections_for`, `branch_rows` and `marks_for` then read by key for
the page alone.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Any, Literal

from server.core.ch import own_write_reads
from server.core.ch_writes import (
    batched_insert_settings,
    committed_insert_settings,
    mirrored_insert_settings,
)
from server.core.datetimes import naive_utc_now as now
from server.identity.domain.read_scope import ReadFilters, scope_and, scope_where
from server.memory.store.rows import next_version, version_over

TABLE = "loom.session_briefs"
REVISIONS = "loom.session_brief_revisions"
MARKS = "loom.session_brief_marks"
# Every column of loom.session_brief_marks: a mark is written whole, and
# tests/unit/test_repository_column_sets_match_schema.py holds this to the table.
MARK_COLUMNS: tuple[str, ...] = (
    "org",
    "namespace",
    "brief_key",
    "state",
    "actor",
    "agent",
    "user_id",
    "session_id",
    "at",
    "version",
)

# Every persisted column of loom.session_briefs except `version`, which the
# builder stamps. A unit test holds this tuple to the migration's DDL.
COLUMNS: tuple[str, ...] = (
    "org",
    "namespace",
    "brief_key",
    "agent",
    "user_id",
    "session_id",
    "source_sessions",
    "project",
    "repo",
    "branch",
    "head_sha",
    "revision",
    "trigger",
    "author",
    "goal",
    "sections",
    "rendered",
    "event_cursor",
    "events_total",
    "source_chars",
    "brief_chars",
    "dropped_ungrounded",
    "prompt_version",
    "llm_model",
    "tokens_in",
    "tokens_out",
    "actor",
    "source_class",
    "created_at",
    "updated_at",
    "tombstoned_at",
)

_DEFAULTS: dict[str, Any] = {
    "agent": "-",
    "user_id": "-",
    "session_id": "-",
    "source_sessions": [],
    "project": "",
    "repo": "",
    "branch": "",
    "head_sha": "",
    "revision": 1,
    "trigger": "",
    "author": "",
    "goal": "",
    "sections": "{}",
    "rendered": "",
    "event_cursor": "",
    "events_total": 0,
    "source_chars": 0,
    "brief_chars": 0,
    "dropped_ungrounded": 0,
    "prompt_version": "",
    "llm_model": "",
    "tokens_in": 0,
    "tokens_out": 0,
    "actor": "",
    "source_class": "derived",
    "tombstoned_at": None,
}

_SELECT = ", ".join(COLUMNS) + ", version"


def build_brief_row(
    prev: dict[str, Any] | None, *, version_after: int = 0, **changes: Any
) -> dict[str, Any]:
    """Merge the row's columns and stamp it above the observed head."""
    unknown = set(changes) - set(COLUMNS)
    if unknown:
        raise KeyError(f"not a loom.session_briefs column: {sorted(unknown)}")
    base: dict[str, Any] = {c: _DEFAULTS.get(c) for c in COLUMNS}
    if prev:
        base.update({c: prev[c] for c in COLUMNS if c in prev})
    base.update(changes)
    stamp = now()
    base["created_at"] = base.get("created_at") or stamp
    base["updated_at"] = changes.get("updated_at") or stamp
    for c in ("org", "namespace", "brief_key"):
        if not base.get(c):
            raise ValueError(f"session brief row needs {c}")
    base["version"] = version_over(max(version_after, int((prev or {}).get("version") or 0)))
    return base


async def insert(ch: Any, row: dict[str, Any]) -> None:
    """A deletion's tombstone, batched."""
    await ch.insert(TABLE, [row], settings=batched_insert_settings())


async def insert_committed(ch: Any, row: dict[str, Any]) -> None:
    """A save under its claim, committed so the next holder's head read sees it; mirrored,
    since `session_brief_revisions_mv` reads the insert."""
    await ch.insert(TABLE, [row], settings=mirrored_insert_settings())


async def current(
    ch: Any, org: str, namespace: str, brief_key: str, *, scope: ReadFilters
) -> dict[str, Any] | None:
    """The newest version of one brief, tombstoned or not (a save after a
    delete continues the revision count), inside the read `scope`. Read with
    sequential consistency: the previous save is often seconds old
    (PreCompact, then SessionEnd)."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "key": brief_key}
    with own_write_reads():
        row = await ch.query_one(
            f"""
            SELECT {_SELECT}
            FROM {TABLE} FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND brief_key = {{key:String}}{scope_and(scope, params)}
            LIMIT 1
            """,
            params=params,
        )
    return dict(row) if row else None


def snapshot_id(row: dict[str, Any]) -> str:
    """Pin the commit and brief content even if two writes share a version."""
    digest = sha256()
    for name in ("head_sha", "rendered", "sections"):
        data = row[name].encode("utf-8")
        digest.update(f"{len(data)}:".encode())
        digest.update(data)
    return f"{row['version']}.{digest.hexdigest()}"


async def by_revision(
    ch: Any,
    org: str,
    namespace: str,
    brief_key: str,
    revision: int,
    *,
    scope: ReadFilters,
    snapshot: tuple[int, str] | None = None,
) -> dict[str, Any] | None:
    """Read a revision written after the last delete. Version orders writes
    even when concurrent saves reuse or move the revision number backwards.
    """
    params: dict[str, Any] = {"org": org, "ns": namespace, "key": brief_key, "rev": int(revision)}
    snapshot_clause = ""
    if snapshot is not None:
        params["snapshot"], params["digest"] = snapshot
        # Match the UTF-8 byte framing in snapshot_id.
        snapshot_clause = (
            " AND version = {snapshot:UInt64}"
            " AND SHA256(concat(toString(length(head_sha)), ':', head_sha, "
            "toString(length(rendered)), ':', rendered, "
            "toString(length(sections)), ':', sections)) = unhex({digest:String})"
        )
    with own_write_reads():
        row = await ch.query_one(
            f"""
            SELECT brief_key, revision, agent, user_id, session_id, head_sha, trigger,
                   author, sections, rendered, events_total, source_chars, brief_chars,
                   actor, updated_at, tombstoned_at, version
            FROM {REVISIONS}
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND brief_key = {{key:String}} AND revision = {{rev:UInt32}}{snapshot_clause}
              AND version > (
                  SELECT max(version) FROM {REVISIONS}
                  WHERE org = {{org:String}} AND namespace = {{ns:String}}
                    AND brief_key = {{key:String}} AND tombstoned_at IS NOT NULL
              )
              {scope_and(scope, params)}
            ORDER BY version DESC
            LIMIT 1
            """,
            params=params,
        )
    return dict(row) if row else None


async def revision_count(ch: Any, org: str, namespace: str, brief_key: str) -> int:
    row = await ch.query_one(
        f"""
        SELECT uniqExact(revision) AS n
        FROM {REVISIONS}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND brief_key = {{key:String}}
        """,
        params={"org": org, "ns": namespace, "key": brief_key},
    )
    return int((row or {}).get("n") or 0)


async def branch_rows(
    ch: Any, org: str, namespace: str, since: Mapping[str, datetime]
) -> list[dict[str, Any]]:
    """(brief_key, repo, branch, first_at) per branch each key's revisions name since its
    head's `created_at` (`since`: key to that time), each key's first reached first. A
    deleted and re-created name starts fresh, and the LIMIT counts only its current life.
    A tombstone always ends an earlier life, so it is left out even when the re-create
    shares its millisecond; an earlier life's save in that millisecond still counts.
    A detached checkout's `HEAD` and a revision saved before the columns existed name none."""
    keys = list(since)
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "keys": keys,
        "since": [since[k] for k in keys],
        "lim": min(64 * len(keys), 3200),
    }
    with own_write_reads():
        rows = await ch.query_all(
            f"""
            SELECT brief_key, repo, branch, min(updated_at) AS first_at
            FROM {REVISIONS}
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND brief_key IN {{keys:Array(String)}}
              AND updated_at
                  >= {{since:Array(DateTime64(3))}}[indexOf({{keys:Array(String)}}, brief_key)]
              AND tombstoned_at IS NULL
              AND branch NOT IN ('', 'HEAD')
            GROUP BY brief_key, repo, branch
            ORDER BY brief_key, first_at
            LIMIT {{lim:UInt32}}
            """,
            params=params,
        )
    return [dict(r) for r in rows or []]


async def insert_mark(ch: Any, row: dict[str, Any]) -> None:
    """Write a close or reopen whole, versioned by the writing replica's wall clock
    (`next_version`), committed: the next read sees it."""
    mark = {**row, "version": next_version()}
    await ch.insert(
        MARKS, [{c: mark[c] for c in MARK_COLUMNS}], settings=committed_insert_settings()
    )


async def marks_for(
    ch: Any, org: str, namespace: str, brief_keys: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """The newest mark of each key that has one; no statement for no keys."""
    if not brief_keys:
        return {}
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "keys": list(brief_keys),
        "lim": len(brief_keys),
    }
    with own_write_reads():
        rows = await ch.query_all(
            f"""
            SELECT brief_key, state, actor, at, version
            FROM {MARKS} FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND brief_key IN {{keys:Array(String)}}
            LIMIT {{lim:UInt32}}
            """,
            params=params,
        )
    return {str(r["brief_key"]): dict(r) for r in rows or []}


@dataclass(frozen=True)
class ListFilters:
    """What a listing selects on. Each requested key prefix is stored behind the
    caller's owner prefix, so a token bound to one user lists only its own briefs."""

    owner_prefix: str  # the caller's owner prefix; "" for a namespace-wide token
    key_prefixes: tuple[str, ...] = ()
    project: str = ""
    agent: str = ""
    from_session: str = ""
    repo: str = ""  # with `branch`, the repository of that branch's revision
    branch: str = ""
    saved_within_days: int = 0
    state: Literal["any", "open", "closed"] = "any"


def _prefix_ranges(f: ListFilters, params: dict[str, Any]) -> str:
    """`AND (startsWith(brief_key, p0) OR …)`: one primary-key range per stored prefix."""
    prefixes = [f.owner_prefix + p for p in f.key_prefixes] or [f.owner_prefix]
    prefixes = [p for p in prefixes if p]
    if not prefixes:
        return ""
    params.update({f"p{i}": p for i, p in enumerate(prefixes)})
    ranges = " OR ".join(f"startsWith(brief_key, {{p{i}:String}})" for i in range(len(prefixes)))
    return f"AND ({ranges})"


_SINCE = "now64(3) - toIntervalDay({days:UInt32})"


def _head_where(f: ListFilters, scope: ReadFilters, params: dict[str, Any]) -> list[str]:
    """The predicates on each brief's newest version `h`; with `branch`, `repo` and the
    age bound go to the branch's revision instead (`_branch_join`)."""
    where = ["h.tombstoned_at IS NULL", *scope_where(scope, params, "h")]
    if f.owner_prefix:
        # An own_user prefix must not match that user's own_session briefs.
        where.append("position(h.brief_key, '~', {own_len:UInt32} + 1) = 0")
        params["own_len"] = len(f.owner_prefix)  # ASCII: owner_key_prefix escapes the ids
    if f.project:
        where.append("h.project = {project:String}")
        params["project"] = f.project
    if f.agent and f.agent not in ("*", "-"):
        where.append("h.agent = {agent:String}")
        params["agent"] = f.agent
    if f.from_session:
        where.append("has(h.source_sessions, {sid:String})")
        params["sid"] = f.from_session
    if f.repo and not f.branch:
        where.append("h.repo = {repo:String}")
        params["repo"] = f.repo
    if f.saved_within_days and not f.branch:
        where.append(f"h.updated_at >= {_SINCE}")
        params["days"] = f.saved_within_days
    return where


def _branch_join(f: ListFilters, ranges: str, params: dict[str, Any]) -> tuple[str, list[str]]:
    """The join to each brief's newest revision from `f.branch` (and `f.repo`) and its
    predicates: that revision is no older than the head's `created_at`, so a name deleted
    and re-created never matches on its earlier life, and within `f.saved_within_days`.
    It reads revisions alone and matches `HEAD`, unlike `branch_history`, as the `branch`
    input field states."""
    params["branch"] = f.branch
    preds = ["b.branch_at >= h.created_at"]
    if f.saved_within_days:
        preds.append(f"b.branch_at >= {_SINCE}")
        params["days"] = f.saved_within_days
    repo = ""
    if f.repo:
        repo = " AND repo = {repo:String}"
        params["repo"] = f.repo
    return (
        f"""
        INNER JOIN (
            SELECT brief_key, max(updated_at) AS branch_at
            FROM {REVISIONS}
            WHERE org = {{org:String}} AND namespace = {{ns:String}} {ranges}
              AND branch = {{branch:String}}{repo} AND tombstoned_at IS NULL
            GROUP BY brief_key
        ) AS b ON b.brief_key = h.brief_key""",
        preds,
    )


def _state_join(f: ListFilters, ranges: str, params: dict[str, Any]) -> tuple[str, list[str]]:
    """The join to each brief's newest mark and its predicate: a mark closes the brief only
    when no older than the head's `created_at`. With no mark the join's defaults ('' and
    1970) read open, so `join_use_nulls` stays off."""
    params["closed"] = int(f.state == "closed")
    return (
        f"""
        LEFT JOIN (
            SELECT brief_key, argMax(state, version) AS last_state, argMax(at, version) AS last_at
            FROM {MARKS}
            WHERE org = {{org:String}} AND namespace = {{ns:String}} {ranges}
            GROUP BY brief_key
        ) AS m ON m.brief_key = h.brief_key""",
        ["((m.last_state = 'closed' AND m.last_at >= h.created_at) = {closed:UInt8})"],
    )


def _listing_sql(f: ListFilters, scope: ReadFilters, params: dict[str, Any]) -> str:
    """Phase 1 of the list: the newest version of each brief, small columns only."""
    ranges = _prefix_ranges(f, params)
    where = _head_where(f, scope, params)
    branch_col = ", b.branch_at AS branch_saved_at" if f.branch else ""
    joined = [_branch_join(f, ranges, params)] if f.branch else []
    if f.state != "any":
        joined.append(_state_join(f, ranges, params))
    joins = "".join(sql for sql, _ in joined)
    where += [p for _, preds in joined for p in preds]
    sessions = ", source_sessions" if f.from_session else ""
    return f"""
        /* session_brief_list:1 */
        SELECT h.brief_key AS brief_key, h.revision AS revision, h.project AS project,
               h.repo AS repo, h.branch AS branch, h.agent AS agent, h.user_id AS user_id,
               h.session_id AS session_id, h.goal AS goal, h.author AS author,
               h.actor AS actor, h.brief_chars AS brief_chars, h.created_at AS created_at,
               h.updated_at AS updated_at{branch_col}
        FROM (
            SELECT brief_key, revision, project, repo, branch, agent, user_id, session_id,
                   goal, author, actor, brief_chars, created_at, updated_at,
                   tombstoned_at{sessions}
            FROM {TABLE}
            WHERE org = {{org:String}} AND namespace = {{ns:String}} {ranges}
            ORDER BY brief_key, version DESC
            LIMIT 1 BY brief_key
        ) AS h{joins}
        WHERE {" AND ".join(where)}
        ORDER BY h.updated_at DESC
        LIMIT {{lim:UInt32}}
    """


async def listing(
    ch: Any, org: str, namespace: str, *, filters: ListFilters, limit: int, scope: ReadFilters
) -> list[dict[str, Any]]:
    """Live briefs of a namespace inside the read `scope` that pass `filters`, most
    recently saved first: each one's newest version, without `sections` or `rendered`.
    With `filters.branch` each row carries `branch_saved_at`."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "lim": int(limit)}
    sql = _listing_sql(filters, scope, params)
    with own_write_reads():
        rows = await ch.query_all(sql, params=params)
    return [dict(r) for r in rows or []]


async def sections_for(
    ch: Any, org: str, namespace: str, brief_keys: Sequence[str]
) -> dict[str, str]:
    """Phase 2 of the list: the stored `sections` of each key, by primary key."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "keys": list(brief_keys),
        "lim": len(brief_keys),
    }
    with own_write_reads():
        rows = await ch.query_all(
            f"""
            /* session_brief_list:2 */
            SELECT brief_key, sections
            FROM {TABLE} FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND brief_key IN {{keys:Array(String)}}
            LIMIT {{lim:UInt32}}
            """,
            params=params,
        )
    return {str(r["brief_key"]): str(r["sections"]) for r in rows or []}
