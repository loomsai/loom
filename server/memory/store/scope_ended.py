"""The reads that tell when a memory kept for one session or one branch has ended: the
namespace's session and branch rows, the runs of their sessions, and the caller's own
session and branch rows. Each reads one (org, namespace) prefix of its table, is
bounded by its `LIMIT` and carries the request's read scope: under a narrowed one the
runs read counts only the runs of the scope's user, and under `own_session` only those
in its session. Whether a branch merged is read through the code plane
(`memory_links.branch_states`)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from typing import Any, Final

from server.core.datetimes import parse_iso_dt
from server.core.repo_base import _CHClient, _default_client
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.fact_scope import lineage_sql

# A live session or branch row of a namespace.
_LIVE_SCOPED = (
    "tombstoned_at IS NULL AND status NOT IN ('rejected', 'duplicate', 'superseded')"
    " AND hasAny(tags, ['scope:session', 'scope:branch'])"
)

# The lines one read of a namespace's scoped rows takes, its newest rows' first.
# not a setting: memory.list notes a full read as a partial answer (`ended_filter`)
SCOPED_LINES_LIMIT: Final = 1000

# `{scope}` is the request's read scope (`scope_and`); `session_id` is read as stored, as
# the runs read matches it.
_SCOPED_LINES_SQL = f"""
    SELECT {lineage_sql()} AS lineage, session_id,
           arrayFirst(t -> startsWith(t, 'repo:'), tags) AS repo_tag,
           arrayFirst(t -> startsWith(t, 'branch:'), tags) AS branch_tag,
           has(tags, 'scope:session') AS is_session
    FROM loom.memory FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {_LIVE_SCOPED}{{scope}}
    GROUP BY lineage, session_id, repo_tag, branch_tag, is_session
    ORDER BY max(created_at) DESC
    LIMIT {SCOPED_LINES_LIMIT}
"""

# The sessions one runs read asks for: one row each, so its `LIMIT` never cuts.
_SESSIONS_PER_READ = 1000
# `session_id_bloom_idx` skips the granules that hold none of the sessions, so they are
# matched as stored and grouped lowercased. The goal is cut here so a long one is not
# read whole; the caller cleans it for a label. `{scope}` is the request's read scope
# (`scope_and`): no text for a request that reads the whole namespace.
_SESSION_RUNS_SQL = f"""
    SELECT lower(session_id) AS sid, countIf(status = 'active') AS active,
           max(coalesce(completed_at, started_at)) AS last_at,
           argMax(substringUTF8(goal, 1, 120), started_at) AS goal,
           argMax(user_id, started_at) AS run_user,
           argMax(JSONExtractBool(metadata, 'off_record'), started_at) AS off_record
    FROM loom.agent_runs FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}}
      AND session_id IN {{sids:Array(String)}}{{scope}}
    GROUP BY sid
    LIMIT {_SESSIONS_PER_READ}
"""

# `{repo_tag}` is 'repo:' when the request named no repository: every repository's rows.
# `{scope}` is the request's read scope (`scope_and`).
_OWN_SCOPED_SQL = f"""
    SELECT memory_key, session_id, {lineage_sql()} AS lineage, tags, created_at
    FROM loom.memory FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}} AND actor IN {{actors:Array(String)}}
      AND {_LIVE_SCOPED}{{scope}}
      AND ({{repo_tag:String}} = 'repo:' OR has(tags, {{repo_tag:String}}))
    ORDER BY created_at DESC
    LIMIT 200
"""


def _at(value: Any) -> datetime:
    """A DateTime column's value as naive UTC: the client answers a datetime, a JSON
    reader (clickhouse-local) a string."""
    at = parse_iso_dt(value)
    if at is None:
        raise ValueError(f"not a time: {value!r}")
    return at


@dataclass(frozen=True, slots=True)
class ScopedLine:
    """One lineage or branch a namespace's session or branch rows are kept for."""

    lineage: str
    session: str  # as the rows store it
    repo_tag: str  # 'repo:<10 hex>', '' when the row has none
    branch_tag: str  # 'branch:<b>', '' when the row has none
    is_session: bool


@dataclass(frozen=True, slots=True)
class SessionRuns:
    """The runs of one session: how many are open, when the last one ended (or started,
    while open), and the newest one's goal, user and off-the-record mark."""

    active: int
    last_at: datetime
    goal: str
    run_user: str
    off_record: bool


@dataclass(frozen=True, slots=True)
class OwnScopedRow:
    memory_key: str
    session: str  # as stored
    lineage: str
    tags: list[str]
    created_at: datetime


async def scoped_lines(
    org: str, ns: str, scope: ReadFilters, *, ch: _CHClient | None = None
) -> list[ScopedLine]:
    """The lineages and branches of the namespace's live session and branch rows inside
    `scope`, those of its newest rows first, at most `SCOPED_LINES_LIMIT`."""
    params: dict[str, Any] = {"org": org, "ns": ns}
    sql = _SCOPED_LINES_SQL.replace("{scope}", scope_and(scope, params))
    rows = await (ch or _default_client()).query_all(sql, params=params)
    return [
        ScopedLine(
            lineage=str(r["lineage"]),
            session=str(r["session_id"]),
            repo_tag=str(r["repo_tag"]),
            branch_tag=str(r["branch_tag"]),
            is_session=bool(r["is_session"]),
        )
        for r in rows
    ]


async def session_runs(
    org: str,
    ns: str,
    sessions: Mapping[str, Iterable[str]],
    scope: ReadFilters,
    *,
    ch: _CHClient | None = None,
) -> dict[str, SessionRuns]:
    """The runs inside `scope` of each session of `sessions` (lowercased id -> the ids its
    rows store it under) that has any, by its lowercased id: those stored under one of
    those ids or the lowercased one. A thousand sessions a statement."""
    client = ch or _default_client()
    out: dict[str, SessionRuns] = {}
    for part in batched(sorted(sessions), _SESSIONS_PER_READ):
        ids = sorted({s for sid in part for s in (sid, *sessions[sid])})
        params: dict[str, Any] = {"org": org, "ns": ns, "sids": ids}
        sql = _SESSION_RUNS_SQL.replace("{scope}", scope_and(scope, params))
        rows = await client.query_all(sql, params=params)
        for r in rows:
            out[str(r["sid"])] = SessionRuns(
                active=int(r["active"]),
                last_at=_at(r["last_at"]),
                goal=str(r["goal"] or ""),
                run_user=str(r["run_user"] or ""),
                off_record=bool(r["off_record"]),
            )
    return out


async def own_scoped_rows(
    org: str,
    ns: str,
    actors: Sequence[str],
    repo: str,
    scope: ReadFilters,
    *,
    ch: _CHClient | None = None,
) -> list[OwnScopedRow]:
    """The newest 200 live session and branch rows `actors` wrote inside `scope`, of the
    repository `repo` (10 hex digits; '' = any)."""
    params: dict[str, Any] = {
        "org": org,
        "ns": ns,
        "actors": list(actors),
        "repo_tag": f"repo:{repo}",
    }
    sql = _OWN_SCOPED_SQL.replace("{scope}", scope_and(scope, params))
    rows = await (ch or _default_client()).query_all(sql, params=params)
    return [
        OwnScopedRow(
            memory_key=str(r["memory_key"]),
            session=str(r["session_id"]),
            lineage=str(r["lineage"]),
            tags=[str(t) for t in r["tags"]],
            created_at=_at(r["created_at"]),
        )
        for r in rows
    ]
