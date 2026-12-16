"""code.session_timeline: one coding-agent session's code calls and code hook decisions in
order, across every code namespace the caller reads, beside the calls of the session's
person that named no session and, on request, what a second session touched that this
one did not.

A session's rows are shown where the caller may see them: everyone's on a namespace it
maintains, its own elsewhere. Every statement that returns rows carries that predicate,
so a session the caller sees no row of answers as missing (`no_such_session`), as does a
run whose namespace it cannot read, never a 403 that confirms either exists. The whole
timeline is cached for 30 s per caller, reach, session and window, so a page read within
them runs none of the session's statements."""

from __future__ import annotations

import time
from collections.abc import Collection, Coroutine, Sequence
from datetime import datetime, timedelta
from typing import Any

from server.auth.authz import row_in_scope
from server.code.api.models_agent_use import (
    CodeSessionTimelineInput,
    CodeSessionTimelineOutput,
    TimelineStep,
)
from server.code.app import groups
from server.code.app.agent_use import names_digest
from server.code.app.call_identity import own_actor_spellings
from server.code.app.common import require_code_intel
from server.code.app.reach import CodeReach, code_reach
from server.code.app.spans import set_code_span_attributes
from server.code.domain import agent_use as report
from server.code.domain import session_timeline as timeline
from server.code.domain.agent_use_cursor import Offset, decode_offset, encode_offset
from server.code.domain.index.repos import configured_repos
from server.code.store.index import CodeRepo
from server.core.background import gather_or_cancel
from server.core.datetimes import utc_now
from server.core.errors import ValidationError
from server.core.ttl_cache import TtlCache
from server.memory.app.provenance import label_actor
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings
from server.tasks.app.run import run_sessions

# The whole timeline's JSON (every step, the lane and the compare) per caller, reach,
# session and window: page 2 is cut from it.
_TIMELINE_CACHE: TtlCache[tuple[Any, ...], str] = TtlCache(
    30.0, name="code.session_timeline", maxsize=64, weigh=len, maxweight=16 << 20
)


async def handle_code_session_timeline(
    input: CodeSessionTimelineInput,
) -> CodeSessionTimelineOutput:
    started = time.monotonic()
    require_code_intel()
    org = groups.org_of(input.org)
    if bool(input.session_id) == bool(input.run_id):
        # after the gate, so a refused principal never learns the shape
        raise ValidationError("give exactly one of session_id and run_id ('-' names neither)")
    # What a cursor is bound to; `limit` may change from page to page.
    filters = {
        "org": org,
        "session_id": input.session_id,
        "run_id": input.run_id,
        "client": input.client,
        "since_hours": input.since_hours,
        "compare_with": input.compare_with,
    }
    at = decode_offset(input.cursor, filters) if input.cursor else None
    now = utc_now()
    # Every page reads the window page 1 read.
    until = at.until if at else now.replace(microsecond=0)
    window = report.Window(since=until - timedelta(hours=input.since_hours), until=until)
    log_on = settings.code_trace_log_enabled
    with degradations.unit():
        reach = await code_reach(org)
        # Not caught: a failed alias read already narrows to the subject, so a raise is a fault.
        own = await own_actor_spellings(org)
        sid = input.session_id
        if input.run_id:
            sid, window = await _run_session(org, input.run_id, window, now)
        key = (
            org,
            label_actor(),
            names_digest(reach.readable),
            names_digest(reach.admin),
            sid,
            input.client,
            window.since,
            window.until,
            input.compare_with,
            log_on,
        )
        if (hit := _TIMELINE_CACHE.get(key)) is not None:
            whole = CodeSessionTimelineOutput.model_validate_json(hit)
        else:
            whole = await _timeline(input, org, sid, window, reach, own, log_on)
            if degradations.keepable():
                _TIMELINE_CACHE.put(key, whole.model_dump_json(), started=started)
    offset = at.offset if at else 0
    end = offset + input.limit
    page = whole.steps[offset:end]
    set_code_span_attributes(kind="session_timeline", results=len(page), truncated=whole.truncated)
    return whole.model_copy(
        update={
            # A session no row of which the caller sees is named only as the request named
            # it: a run's session stays unnamed.
            "session_id": input.session_id if whole.empty_reason else sid,
            "steps": page,
            "next_cursor": (
                encode_offset(Offset(offset=end, until=until), filters)
                if end < len(whole.steps)
                else ""
            ),
        }
    )


async def _run_session(
    org: str, run_id: str, window: report.Window, now: datetime
) -> tuple[str, report.Window]:
    """The session of the run's first row, in (namespace, session) order, that names one on
    a namespace the caller reads, and the window narrowed to the run's span; ('', window)
    when no row does, the same whether the run is missing or not the caller's to read."""
    for run in await run_sessions(org, run_id):
        if run.session_id not in ("", "-") and await row_in_scope(org, run.namespace, Role.VIEWER):
            narrowed = timeline.run_window(window, run.started_at, run.completed_at, now)
            return run.session_id, narrowed
    return "", window


def _labels(org: str, readable: Collection[str]) -> dict[str, str]:
    """Each readable namespace's repository label, as the report labels them."""
    entries = [
        (c.namespace, c.git_dir, c.repo)
        for c in configured_repos()
        if c.org == org and c.namespace in readable
    ]
    return {ns: label for label, nss in report.repository_labels(entries).items() for ns in nss}


def _bounded(names: frozenset[str], fallback: Sequence[str]) -> list[str]:
    """`names` sorted when one parameter holds them, else `fallback`, the session's own."""
    return sorted(names) if len(names) <= report.MAX_SCOPE_NAMESPACES else list(fallback)


async def _session(
    sid: str,
    window: report.Window,
    reach: CodeReach,
    own: list[str],
    *,
    org: str,
    client: str,
    repo_of: dict[str, str],
) -> tuple[timeline.Merged, timeline.SessionQuery] | None:
    """The session's steps the caller sees, and what its statements bound; None when it
    sees none. The namespaces it has rows on are found among those the caller reads; on
    one the caller neither maintains nor has rows of its own on, nothing is returned."""
    repo = CodeRepo()
    readable = sorted(reach.readable)
    bound = readable if len(readable) <= report.MAX_SCOPE_NAMESPACES else None
    found = await repo.session_namespaces(org, sid, window, readable=bound)
    ns = sorted(reach.readable.intersection(found))
    admin_ns = sorted(reach.admin.intersection(ns))
    if not ns or not (admin_ns or own):
        return None
    q = timeline.SessionQuery(
        org=org,
        session_id=sid,
        window=window,
        namespaces=tuple(ns),
        admin_ns=tuple(admin_ns),
        own=tuple(own),
        client=client,
    )
    reads: tuple[Coroutine[Any, Any, Any], ...] = (
        repo.session_events(q),
        repo.session_traces(q),
    )
    events, calls = await gather_or_cancel(*reads)
    if not events and not calls:
        return None
    return timeline.merge(events, calls, repo_of), q


async def _lane(
    merged: timeline.Merged,
    q: timeline.SessionQuery,
    reach: CodeReach,
    own: list[str],
    repo_of: dict[str, str],
    span: tuple[datetime, datetime],
) -> list[TimelineStep]:
    """The first LANE_CAP calls of the session's person that named no session, in its span:
    the caller's own calls on any namespace it reads for its own session, the session
    actor's on the namespaces the caller maintains for another person's."""
    admin_ns = _bounded(reach.admin, q.admin_ns)
    if merged.actor in own:
        actors, namespaces = own, _bounded(reach.readable, q.namespaces)
    else:
        actors, namespaces = [merged.actor], admin_ns
    rows = await CodeRepo().unattributed_calls(
        q.org,
        first=span[0],
        last=span[1],
        namespaces=namespaces,
        actors=actors,
        admin_ns=admin_ns,
        own=own,
    )
    return [timeline.call_step(r, repo_of.get(r.namespace, r.namespace)) for r in rows]


async def _none() -> None:
    return None


async def _timeline(
    input: CodeSessionTimelineInput,
    org: str,
    sid: str,
    window: report.Window,
    reach: CodeReach,
    own: list[str],
    log_on: bool,
) -> CodeSessionTimelineOutput:
    """Every step of the session the caller sees, its lane and its compare."""
    repo_of = _labels(org, reach.readable)
    mine = (
        await _session(sid, window, reach, own, org=org, client=input.client, repo_of=repo_of)
        if sid
        else None
    )
    if mine is None:
        return CodeSessionTimelineOutput(
            session_id="",
            client="",
            actor="",
            first_ts=None,
            last_ts=None,
            steps=[],
            total_steps=0,
            truncated=False,
            unattributed=[],
            empty_reason="no_such_session" if log_on else "trace_log_off",
        )
    merged, q = mine
    steps = merged.steps
    span = (min(s.ts for s in steps), max(s.ts for s in steps))
    # The compare marks steps without moving one, so the lane reads the same span beside it.
    reads: tuple[Coroutine[Any, Any, Any], ...] = (
        _session(
            input.compare_with, window, reach, own, org=org, client=input.client, repo_of=repo_of
        )
        if input.compare_with
        else _none(),
        _lane(merged, q, reach, own, repo_of, span),
    )
    theirs, lane = await gather_or_cancel(*reads)
    compare = None
    if theirs is not None:
        compare, steps = timeline.compare(steps, theirs[0].steps, input.compare_with)
    return CodeSessionTimelineOutput(
        session_id=sid,
        client=merged.client,
        actor=merged.actor,
        own=merged.actor in own,
        first_ts=span[0],
        last_ts=span[1],
        steps=steps,
        total_steps=len(steps),
        truncated=merged.truncated,
        unattributed=lane,
        compare=compare,
    )
