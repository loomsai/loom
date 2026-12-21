"""The session timeline of `code.session_timeline`: one coding-agent session's code calls
and code hook decisions in one order, the outcome of each answer, and what a second
session touched that this one did not. Pure: the store reads the rows, and this module
merges, classifies and compares them.

A trace's `ts` holds whole seconds and a hook event's milliseconds, so the merge compares
both at the second: within one second the code calls come first, by trace id, then the
events by event id, whose first 12 hex digits are the event's milliseconds. The order is
the same for the same rows, so an offset into it pages a timeline rebuilt over the same
rows at the same steps; a hook event stored since, with a time inside the window, shifts
every step after it."""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from server.code.domain.agent_use import OUTCOME_WINDOW_S, Window
from server.code.domain.hook_events import FOLLOWS
from server.core.content_tag import CONTENT

# The steps one timeline holds; a session with more says `truncated`.
# not a setting: the bound of what one timeline reads, merges and caches
STEP_CAP = 5_000
# The unattributed calls shown beside a timeline.
# not a setting: the bound of a lane the reader scans by eye
LANE_CAP = 200
# The paths and the symbols each side of a compare lists.
# not a setting: the bound of a list the reader scans by eye
TOUCHED_CAP = 200
# A run's session is read from an hour before the run began to an hour after it ended.
# not a setting: a margin for the clocks of the run's client and of the code calls
RUN_MARGIN = timedelta(hours=1)
_FOLLOW_WINDOW = timedelta(seconds=OUTCOME_WINDOW_S)
_LEVEL = {follow: level for level, follow in enumerate(FOLLOWS)}
# The follow-ups each kind of answer reads: a hook answer's never reads fell_back, an
# MCP answer's only followed and fell_back.
_HOOK_FOLLOWS = frozenset({"followed", "worked_around", "re_ran"})
_MCP_FOLLOWS = frozenset({"followed", "fell_back"})
# Calls an agent did not make itself: a hook's lookups and the server's own workers.
_NOT_THE_AGENTS = frozenset({"hook", "worker"})


class TimelineStep(BaseModel):
    """A code call the session made (`code_call`) or a local read or search its code hook
    checked (`local`)."""

    kind: Literal["code_call", "local"] = Field(
        description="code_call: a code op the session called; local: a checked local step."
    )
    ts: datetime = Field(
        description="When: whole seconds on a code call, milliseconds on a local step."
    )
    namespace: str = Field(description="The code namespace of the step's row.")
    repo: str = Field(description="The repository label of the namespace.")
    op: str = Field(
        default="", description="The code op called, or the one that answered a local step."
    )
    query: Annotated[str, CONTENT] = Field(
        default="", description="The call's query text; '' when query_hidden."
    )
    query_hidden: bool = Field(
        default=False,
        description=(
            "The call has query text you may not read: only its author and the "
            "repository's maintainers read it."
        ),
    )
    route: str = Field(
        default="", description="The route the call took, as hybrid; validation_failed if refused."
    )
    returned_paths: Annotated[list[str], CONTENT] = Field(
        default_factory=list, description="The first 10 paths the call returned."
    )
    returned_ids: list[str] = Field(
        default_factory=list, description="The first 10 symbol ids the call returned."
    )
    result_count: int = Field(default=0, description="The results the call returned.")
    abstain: bool = Field(
        default=False, description="The server did not stand behind the call's results."
    )
    origin: str = Field(default="", description="Who made the call: tool, hook, worker or unknown.")
    trace_run_id: str = Field(default="", description="The call's trace id, or a local answer's.")
    tool: str = Field(default="", description="The agent's tool, as Read or Bash:cat.")
    path: Annotated[str, CONTENT] = Field(
        default="", description="Repository-relative path read or searched."
    )
    start_line: int = Field(default=0, description="First line of a ranged read; 0 for none.")
    end_line: int = Field(default=0, description="Last line of a ranged read; 0 for none.")
    decision: str = Field(
        default="",
        description="The hook's decision: answered, ran_locally, no_full_answer or observed.",
    )
    reason: str = Field(default="", description="Why the hook decided so; '' for none.")
    follow: str = Field(
        default="", description="What this local step did after the answer it follows."
    )
    event_id: str = Field(default="", description="A local step's hook event id.")
    follows: str = Field(
        default="", description="The event id or trace id of the answer this local step follows."
    )
    outcome: str = Field(
        default="",
        description=(
            "What the agent did after this answer, the strongest follow-up: none, followed, "
            "worked_around or re_ran for a hook answer, none, followed or fell_back for a "
            "code call; '' for any other step."
        ),
    )
    only_here: bool = Field(
        default=False, description="It touched a path or a symbol the compared session did not."
    )
    redacted: bool = Field(
        default=False, description="A restricted repository's step: path and query hold digests."
    )


class TouchedSet(BaseModel):
    paths: Annotated[list[str], CONTENT] = Field(
        default_factory=list, description="Up to 200, by name."
    )
    symbols: list[str] = Field(default_factory=list, description="Up to 200 symbol ids.")


class CompareBlock(BaseModel):
    session_id: str = Field(description="The compared session.")
    only_here: TouchedSet = Field(description="What this session touched and that one did not.")
    only_there: TouchedSet = Field(description="What that session touched and this one did not.")


@dataclass(frozen=True, slots=True)
class HookEventRow:
    """One hook event of the session as its statement reads it."""

    ts: datetime
    namespace: str
    client: str
    actor: str
    event_id: str
    tool: str
    path: str
    start_line: int
    end_line: int
    decision: str
    reason: str
    follow: str
    follows_event: str
    follows_trace: str
    answer_op: str
    answer_tool: str
    trace_run_id: str
    redacted: bool


@dataclass(frozen=True, slots=True)
class CodeCallRow:
    """One code call as its statement reads it: the query only where the caller may read
    it, `client` 'unknown' for a row that names none."""

    ts: datetime
    namespace: str
    client: str
    actor: str
    op: str
    query: str
    query_hidden: bool
    route: str
    returned_paths: tuple[str, ...]
    returned_ids: tuple[str, ...]
    result_count: int
    abstain: bool
    origin: str
    trace_run_id: str
    redacted: bool


@dataclass(frozen=True, slots=True)
class SessionQuery:
    """What a session's statements bind: the session, the window, its namespaces the
    caller reads and those it maintains, the caller's actor spellings, and the client
    asked for ('' for every client)."""

    org: str
    session_id: str
    window: Window
    namespaces: tuple[str, ...]
    admin_ns: tuple[str, ...]
    own: tuple[str, ...]
    client: str


@dataclass(frozen=True, slots=True)
class Merged:
    """A session's steps in timeline order, at most STEP_CAP, and the client and actor of
    its last one."""

    steps: list[TimelineStep]
    truncated: bool
    client: str
    actor: str


Row = HookEventRow | CodeCallRow


def _order(row: Row) -> tuple[datetime, int, str]:
    second = row.ts.replace(microsecond=0)
    if isinstance(row, CodeCallRow):
        return second, 0, row.trace_run_id
    return second, 1, row.event_id


def _followed_in_time(times: Sequence[datetime], answered: datetime) -> bool:
    """Whether a time of `times` (sorted) is within the outcome window of `answered`: from
    the answer's second, as a trace's time is cut to its second, to the window after it."""
    start = answered.replace(microsecond=0)
    i = bisect_left(times, start)
    return i < len(times) and times[i] <= start + _FOLLOW_WINDOW


def _outcomes(rows: Sequence[Row]) -> list[str]:
    """Each row's outcome. A hook answer's is the strongest follow-up event the hook
    stamped with its id, at least `followed` when the agent itself called the op the answer
    named within the outcome window; a code call's, not a hook's, the strongest follow-up
    that names its trace; any other row's ''."""
    hook_level: defaultdict[str, int] = defaultdict(int)
    call_level: defaultdict[str, int] = defaultdict(int)
    called: defaultdict[str, list[datetime]] = defaultdict(list)
    for r in rows:
        if isinstance(r, CodeCallRow):
            if r.origin not in _NOT_THE_AGENTS:
                called[r.op].append(r.ts)
        elif r.follows_event and r.follow in _HOOK_FOLLOWS:
            level = _LEVEL[r.follow]
            hook_level[r.follows_event] = max(hook_level[r.follows_event], level)
        elif r.follows_trace and r.follow in _MCP_FOLLOWS:
            level = _LEVEL[r.follow]
            call_level[r.follows_trace] = max(call_level[r.follows_trace], level)
    for times in called.values():
        times.sort()
    out = []
    for r in rows:
        if isinstance(r, CodeCallRow):
            out.append("" if r.origin == "hook" else FOLLOWS[call_level.get(r.trace_run_id, 0)])
        elif r.decision == "answered":
            level = hook_level.get(r.event_id, 0)
            if level == 0 and r.answer_tool and _followed_in_time(called[r.answer_tool], r.ts):
                level = _LEVEL["followed"]
            out.append(FOLLOWS[level])
        else:
            out.append("")
    return out


def call_step(r: CodeCallRow, repo: str, outcome: str = "") -> TimelineStep:
    return TimelineStep(
        kind="code_call",
        ts=r.ts,
        namespace=r.namespace,
        repo=repo,
        op=r.op,
        query=r.query,
        query_hidden=r.query_hidden,
        route=r.route,
        returned_paths=list(r.returned_paths),
        returned_ids=list(r.returned_ids),
        result_count=r.result_count,
        abstain=r.abstain,
        origin=r.origin,
        trace_run_id=r.trace_run_id,
        outcome=outcome,
        redacted=r.redacted,
    )


def _event_step(r: HookEventRow, repo: str, outcome: str) -> TimelineStep:
    return TimelineStep(
        kind="local",
        ts=r.ts,
        namespace=r.namespace,
        repo=repo,
        op=r.answer_op,
        trace_run_id=r.trace_run_id,
        tool=r.tool,
        path=r.path,
        start_line=r.start_line,
        end_line=r.end_line,
        decision=r.decision,
        reason=r.reason,
        follow=r.follow,
        event_id=r.event_id,
        follows=r.follows_event or r.follows_trace,
        outcome=outcome,
        redacted=r.redacted,
    )


def merge(
    events: Sequence[HookEventRow], calls: Sequence[CodeCallRow], repo_of: Mapping[str, str]
) -> Merged:
    """The session's rows as steps in timeline order, the first STEP_CAP, each labelled
    with its repository (`repo_of`, the namespace itself where it has none). Each list
    is in time order and read up to STEP_CAP + 1 rows, so the first STEP_CAP of the two
    are the session's first, and more than STEP_CAP says it has more (`truncated`)."""
    rows: list[Row] = sorted([*events, *calls], key=_order)
    kept = rows[:STEP_CAP]
    steps = [
        call_step(r, repo_of.get(r.namespace, r.namespace), outcome)
        if isinstance(r, CodeCallRow)
        else _event_step(r, repo_of.get(r.namespace, r.namespace), outcome)
        for r, outcome in zip(kept, _outcomes(kept), strict=True)
    ]
    last = kept[-1] if kept else None
    return Merged(
        steps=steps,
        truncated=len(rows) > STEP_CAP,
        client=(last.client or "unknown") if last else "",
        actor=last.actor if last else "",
    )


def _touched(steps: Iterable[TimelineStep]) -> tuple[set[str], set[str]]:
    """The paths (a local step's path and a call's returned paths) and the symbol ids
    (returned ids) the steps touched; a restricted repository's digests are none."""
    paths: set[str] = set()
    symbols: set[str] = set()
    for s in steps:
        if s.redacted:
            continue
        paths.update(p for p in (s.path, *s.returned_paths) if p)
        symbols.update(i for i in s.returned_ids if i)
    return paths, symbols


def _first(names: set[str]) -> list[str]:
    return sorted(names)[:TOUCHED_CAP]


def compare(
    steps: Sequence[TimelineStep], other: Sequence[TimelineStep], other_id: str
) -> tuple[CompareBlock, list[TimelineStep]]:
    """What `steps` touched that `other` did not and the reverse, each list the first
    TOUCHED_CAP by name, and `steps` with `only_here` set on each step that touched
    something the other session did not, whether or not the list holds it."""
    paths, symbols = _touched(steps)
    their_paths, their_symbols = _touched(other)
    here_paths, here_symbols = paths - their_paths, symbols - their_symbols
    block = CompareBlock(
        session_id=other_id,
        only_here=TouchedSet(paths=_first(here_paths), symbols=_first(here_symbols)),
        only_there=TouchedSet(
            paths=_first(their_paths - paths), symbols=_first(their_symbols - symbols)
        ),
    )
    marked = [
        s.model_copy(update={"only_here": True})
        if not s.redacted
        and (
            not here_paths.isdisjoint((s.path, *s.returned_paths))
            or not here_symbols.isdisjoint(s.returned_ids)
        )
        else s
        for s in steps
    ]
    return block, marked


def run_window(
    window: Window, started_at: datetime, completed_at: datetime | None, now: datetime
) -> Window:
    """The part of `window` from RUN_MARGIN before the run began to RUN_MARGIN after it
    ended (after `now` while it runs), in whole seconds; empty where they do not meet."""
    since = max(window.since, started_at - RUN_MARGIN).replace(microsecond=0)
    until = min(window.until, (completed_at or now) + RUN_MARGIN).replace(microsecond=0)
    return Window(since=since, until=max(since, until))
