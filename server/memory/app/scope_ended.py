"""When a memory kept for one session or one branch has ended.

A session row ends once its session lineage has had no run open for
`memory_session_scope_idle_seconds`: every run of the lineage's sessions that wrote one of
its rows is closed, and the last one ended that long ago. A run opened again in the
lineage serves its rows again. The runs that count are the ones inside the request's
read scope: for a request narrowed to one user that user's runs in the lineage, under
`own_session` that user's runs in the request's session alone, and a lineage with no run
inside the scope has not ended. A row written with no session (`-`) and no `lineage:` tag
names no lineage and never ends. A branch row ends when a pull request from its branch
merged at or after the row was written, as the code namespace's PR history records it
(only a PR whose head branch is in the repository itself), and only a code namespace the
caller may read is asked: a branch of any other reads as never merged. Ending changes how
a row is served and labelled, never its content or history.

`branch_merged_at` is the only read an automatic surface makes (through the request's
line, `serve_line.current_serve_line`). The explicit reads label what ended:
`mark_ended` for memory.search, memory.list and `loom_search` with `include_scoped`;
`ended_filter` for memory.list's `applies="ended"`; `scoped_ended` for the weekly count a
startup pack carries. A read that fails ends nothing and notes the answer as partial
(`fact_scope_unverified`): it never fails the request.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from server.code.app import memory_links
from server.code.domain.index.repos import derived_once
from server.core.datetimes import naive_utc_now, parse_iso_dt
from server.core.naming import ANONYMOUS_IDS
from server.core.ttl_cache import MISS, TtlCache
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import ReadFilters, row_in_read_scope
from server.memory.api.models_context import ScopedEnded
from server.memory.api.models_search import _MemorySearchHit
from server.memory.app.code_link_reads import code_namespace_for, readable_namespaces
from server.memory.app.provenance import session_owner, writer_actor
from server.memory.app.search_tag_filter import stored_row
from server.memory.domain import fact_scope, served_label
from server.memory.domain.fact_scope import ServeLine
from server.memory.domain.request_repo import current_request_repo
from server.memory.store import scope_ended as store
from server.memory.store.scope_ended import SessionRuns
from server.observability import degradations
from server.settings import settings

# The runs of a session and the merge of a branch, as last read: an ended label may lag a
# new run or a merge by this long. The runs are kept by (org, namespace, the user and the
# session the read scope binds, session): a request is handed only what its own scope
# read, and requests that read the whole namespace share one entry.
_runs: TtlCache[tuple[str, str, str, str, str], SessionRuns | None] = TtlCache(
    60, name="memory.scope_ended_runs", maxsize=4096
)
_merged: TtlCache[tuple[str, str, str], datetime | None] = TtlCache(
    60, name="memory.scope_merged", maxsize=4096
)
# The merge reads running now, by (org, code namespace, branches): the sections of one
# context.pack ask for the request's branch together, and share one read.
_reading: dict[tuple[str, str, tuple[str, ...]], asyncio.Task[dict[str, datetime | None]]] = {}
# How many distinct keys of ended rows the weekly count names.
_KEYS_SHOWN = 5


async def _session_runs(
    org: str, ns: str, scope: ReadFilters, sessions: Mapping[str, set[str]]
) -> dict[str, SessionRuns]:
    """The runs inside `scope` of each session of `sessions` (lowercased id -> the ids
    rows store it under) that has any, by its lowercased id, read once a minute per
    session and scope."""
    # What `scope_where` binds: a scope that reads the whole namespace binds neither.
    user = (scope.user_id or "") if scope.narrowed else ""
    session = (scope.session_id or "") if scope.scope == "own_session" else ""
    held = {sid: _runs.get((org, ns, user, session, sid), MISS) for sid in sessions}
    unread = {sid: sessions[sid] for sid, runs in held.items() if runs is MISS}
    if unread:
        read = await store.session_runs(org, ns, unread, scope)
        for sid in unread:
            held[sid] = read.get(sid)
            _runs.put((org, ns, user, session, sid), held[sid])
    return {sid: runs for sid, runs in held.items() if runs is not None}


async def _merged_in(org: str, cns: str, branches: Iterable[str]) -> dict[str, datetime]:
    """When each of `branches` (lowercased) merged in the code namespace `cns`, for the
    merged ones, read once a minute per branch; concurrent misses share one read."""
    held = {b: _merged.get((org, cns, b), MISS) for b in set(branches)}
    unread = tuple(sorted(b for b, at in held.items() if at is MISS))
    if unread:
        key = (org, cns, unread)
        if (task := _reading.get(key)) is None:
            task = _reading[key] = asyncio.ensure_future(_read_merges(org, cns, unread))
            task.add_done_callback(partial(_read_done, key))
        # Shielded: one caller cancelled must not cancel the read the others wait on.
        held.update(await asyncio.shield(task))
    return {b: at for b, at in held.items() if at is not None}


async def _read_merges(org: str, cns: str, branches: Sequence[str]) -> dict[str, datetime | None]:
    """One read of when `branches` merged, each remembered for a minute."""
    states = await memory_links.branch_states(org, cns, list(branches))
    read = {b: parse_iso_dt(states[b]["last_merged_at"]) if b in states else None for b in branches}
    for b, at in read.items():
        _merged.put((org, cns, b), at)
    return read


def _read_done(key: tuple[str, str, tuple[str, ...]], task: asyncio.Task[Any]) -> None:
    _reading.pop(key, None)
    if not task.cancelled():
        task.exception()  # retrieved: a read every caller left logs nothing


async def branch_merged_at(org: str, namespace: str, repo: str, branch: str) -> datetime | None:
    """When `branch` of the repository `repo` (10 hex digits) merged, as the PR history of
    its code namespace records it; None when it has not, when no code namespace the caller
    may read indexes the repository, or when the read failed (noted as partial)."""
    pair = (fact_scope.REPO_PREFIX + repo, fact_scope.BRANCH_PREFIX + branch)
    try:
        return (await _merges(org, namespace, [pair])).get(pair)
    except Exception as e:  # noqa: BLE001 — an unread merge keeps the branch's rows served
        degradations.partial("memory", "fact_scope_unverified", e)
        return None


async def _merges(
    org: str, namespace: str, pairs: Iterable[tuple[str, str]]
) -> dict[tuple[str, str], datetime]:
    """(repo tag, branch tag) -> when that branch merged, for the merged ones: one read
    per code namespace the caller may read. A repository whose code namespace it cannot
    read is never asked, so no label or count tells it a pull request merged there."""
    # A row with no repository or no branch tag names no branch to look up.
    named = {
        (r, b) for r, b in pairs if r != fact_scope.REPO_PREFIX and b != fact_scope.BRANCH_PREFIX
    }
    with derived_once():  # each repository is asked for its code namespace
        cns_of = {r: code_namespace_for(org, namespace, [r]) for r in {r for r, _ in named}}
    readable = await readable_namespaces(org, {cns for cns in cns_of.values() if cns})
    wanted: dict[str, set[str]] = {}
    for repo_tag, branch_tag in named:
        if cns_of[repo_tag] in readable:
            wanted.setdefault(cns_of[repo_tag], set()).add(_branch(branch_tag))
    merged = {cns: await _merged_in(org, cns, branches) for cns, branches in wanted.items()}
    return {
        (repo_tag, branch_tag): at
        for repo_tag, branch_tag in named
        if (at := merged.get(cns_of[repo_tag], {}).get(_branch(branch_tag)))
    }


def _branch(branch_tag: str) -> str:
    """The branch a `branch:` tag names, as the PR history matches it: lowercased."""
    return fact_scope.ascii_lower(branch_tag.removeprefix(fact_scope.BRANCH_PREFIX))


async def _lineage_runs(
    org: str, ns: str, sessions_by_lineage: Mapping[str, Iterable[str]]
) -> dict[str, list[tuple[str, SessionRuns]]]:
    """Each lineage's runs inside the request's read scope, by lowercased session: those
    of the lineage's own id and of every session in it that wrote a row read (as the row
    stores it). One read for all. `-` and "" name no session: the runs with none (every
    SDK call's) are never a lineage's."""
    scope = request_scope()  # first: a scope that does not resolve reads no run
    members: dict[str, set[str]] = {}
    stored: dict[str, set[str]] = {}  # lowercased session -> as rows store it
    for lineage, sessions in sessions_by_lineage.items():
        held = members[lineage] = set()
        for session in {lineage, *sessions}.difference(ANONYMOUS_IDS):
            sid = fact_scope.ascii_lower(session)
            held.add(sid)
            stored.setdefault(sid, set()).add(session)
    runs = await _session_runs(org, ns, scope, stored)
    return {
        lineage: [(sid, runs[sid]) for sid in sorted(sids) if sid in runs]
        for lineage, sids in members.items()
    }


def _ended_at(runs: Sequence[tuple[str, SessionRuns]], now: datetime) -> datetime | None:
    """When a lineage with `runs` ended, if it has: it has runs, none is open, and the
    last one ended `memory_session_scope_idle_seconds` ago or longer."""
    if not runs or any(r.active for _, r in runs):
        return None
    ended = max(r.last_at for _, r in runs) + timedelta(
        seconds=settings.memory_session_scope_idle_seconds
    )
    return ended if ended <= now else None


def _goal(runs: Sequence[tuple[str, SessionRuns]], session: str, lineage: str) -> str:
    """The goal a label may show for a row of `session` in `lineage`, which has `runs`:
    the newest run's of that session, else of the lineage's first session, when that run
    is on the record and its user is in the caller's read scope; "" otherwise. `runs` is
    keyed by lowercased session, and a `lineage:` tag keeps the case it was written in."""
    held = dict(runs)
    if fact_scope.ascii_lower(session) not in held:
        session = lineage
    run = held.get(fact_scope.ascii_lower(session))
    if run is None or run.off_record:
        return ""
    return run.goal if row_in_read_scope(request_scope(), run.run_user, session) else ""


async def mark_ended(
    org: str, namespace: str, items: Sequence[Any], line: ServeLine, *, op: str
) -> bool:
    """Set `fact_scope_ended` on each session or branch item (search hits of `namespace`
    unless they name their own, or entries of its list) that is off `line` and has
    ended, and on a search hit the label that says so: `(session ended)`, `(branch <b>
    merged)`, or for a session that has not ended its day and goal. Whether it set a
    label. Reads nothing when no such item is off the line; at most one runs read per
    namespace and one merge read per code namespace."""
    sessions: dict[str, dict[str, list[tuple[Any, str]]]] = {}  # ns -> lineage -> items
    branches: dict[str, list[tuple[Any, tuple[str, str], datetime | None]]] = {}  # ns -> items
    for item in items:
        if item.fact_scope not in ("session", "branch") or (stored := stored_row(item)) is None:
            continue
        tags, session, created_at = stored
        if tags is None or fact_scope.in_line(tags, session, line, created_at=created_at):
            continue
        ns = getattr(item, "namespace", "") or namespace
        if item.fact_scope == "session":
            lineage = fact_scope.lineage_of(tags, session)
            sessions.setdefault(ns, {}).setdefault(lineage, []).append((item, session))
        else:
            branches.setdefault(ns, []).append((item, _branch_pair(tags), created_at))
    labelled = False
    try:
        now = naive_utc_now()
        for ns, by_lineage in sessions.items():
            runs = await _lineage_runs(
                org, ns, {lin: {s for _, s in held} for lin, held in by_lineage.items()}
            )
            for lineage, held in by_lineage.items():
                ended = _ended_at(runs[lineage], now) is not None
                for item, session in held:
                    goal = _goal(runs[lineage], session, lineage)
                    labelled |= _mark_session(item, ended=ended, goal=goal)
        for ns, held_branches in branches.items():
            merges = await _merges(org, ns, {pair for _, pair, _ in held_branches})
            for item, pair, created_at in held_branches:
                merged = merges.get(pair)
                if merged and created_at and created_at <= merged:
                    item.fact_scope_ended = True
                    if isinstance(item, _MemorySearchHit):
                        item.fact_scope_label = served_label.scope_label(
                            "branch", here=False, branch=item.fact_branch, ended=True
                        )
                        labelled = True
    except Exception as e:  # noqa: BLE001 — an unread end leaves the rows labelled as not ended
        degradations.partial(op, "fact_scope_unverified", e)
    return labelled


def _mark_session(item: Any, *, ended: bool, goal: str) -> bool:
    """Mark a session item; whether that set its label."""
    item.fact_scope_ended = ended
    if not (isinstance(item, _MemorySearchHit) and (ended or goal)):
        return False
    item.fact_scope_label = served_label.scope_label(
        "session",
        here=False,
        ended=ended,
        written=served_label.written_day(parse_iso_dt(item.created_at)),
        goal=goal,
    )
    return True


async def ended_filter(
    org: str, namespace: str
) -> tuple[list[str], list[tuple[str, str, datetime]]]:
    """memory.list's `applies="ended"`, resolved before the list reads: the session
    lineages of the namespace's rows inside the request's read scope that ended, and their
    merged branches as (repo tag, branch tag, merged at). Both empty when nothing ended or
    the reads failed (noted as partial)."""
    try:
        lines = await store.scoped_lines(org, namespace, request_scope())
        if len(lines) >= store.SCOPED_LINES_LIMIT:
            # the newest rows' lines were read: an older ended row may be left out
            degradations.partial(
                "memory.list",
                "fact_scope_unverified",
                f"over {store.SCOPED_LINES_LIMIT} scoped lines",
            )
        sessions: dict[str, set[str]] = {}
        for ln in lines:
            if ln.is_session:
                sessions.setdefault(ln.lineage, set()).add(ln.session)
        runs = await _lineage_runs(org, namespace, sessions)
        now = naive_utc_now()
        ended = sorted(lin for lin, held in runs.items() if _ended_at(held, now) is not None)
        pairs = {
            (ln.repo_tag, ln.branch_tag)
            for ln in lines
            if not ln.is_session and ln.repo_tag and ln.branch_tag
        }
        merged = sorted((r, b, at) for (r, b), at in (await _merges(org, namespace, pairs)).items())
    except Exception as e:  # noqa: BLE001 — an unread end lists no row as ended
        degradations.partial("memory.list", "fact_scope_unverified", e)
        return [], []
    return ended, merged


async def scoped_ended(org: str, namespace: str, since: datetime) -> ScopedEnded | None:
    """How many of the caller's session and branch rows of the request's repository,
    inside its read scope, ended between `since` and now, newest first, with the first few
    distinct keys: each session writes a session key again, under its own row. Zero with
    no caller to name; None when a read failed (noted as partial), so the caller asks
    again."""
    try:
        actors = sorted({a for a in (session_owner(), writer_actor()) if a})
        if not actors:
            return ScopedEnded()
        rows = await store.own_scoped_rows(
            org, namespace, actors, current_request_repo(), request_scope()
        )
        lineages: dict[str, set[str]] = {}
        pairs: set[tuple[str, str]] = set()
        for r in rows:
            if fact_scope.fact_scope_of(r.tags) == "session":
                lineages.setdefault(r.lineage, set()).add(r.session)
            else:
                pairs.add(_branch_pair(r.tags))
        runs = await _lineage_runs(org, namespace, lineages)
        merges = await _merges(org, namespace, pairs)
    except Exception as e:  # noqa: BLE001 — an unread count leaves the startup pack whole
        degradations.partial("context.pack", "fact_scope_unverified", e)
        return None
    now = naive_utc_now()
    ends = {lin: _ended_at(held, now) for lin, held in runs.items()}
    ended = []
    for r in rows:
        if fact_scope.fact_scope_of(r.tags) == "session":
            at = ends[r.lineage]
            done = at is not None and since <= at
        else:
            at = merges.get(_branch_pair(r.tags))
            done = at is not None and since <= at and r.created_at <= at
        if done:
            ended.append(r.memory_key)
    return ScopedEnded(count=len(ended), keys=list(dict.fromkeys(ended))[:_KEYS_SHOWN])


def _branch_pair(tags: Sequence[str]) -> tuple[str, str]:
    """(repo tag, branch tag) of a branch row."""
    _, repo, branch = fact_scope.scope_key(tags, "")
    return fact_scope.REPO_PREFIX + repo, fact_scope.BRANCH_PREFIX + branch
