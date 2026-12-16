"""code.agent_use: how coding agents used the code index, per repository, client and week,
for one repository, a repository group or every repository the caller reads; and
code.agent_sessions: the sessions of such a scope the caller may see.

Any reader of the scope's namespaces sees its aggregates; no session id or actor is in
the report. The session list holds every session on a namespace the caller maintains and
the caller's own elsewhere, by a predicate in its statement. The statements run inside
what is left of the op's latency budget, and a scope too big for it answers 422
SCOPE_TOO_LARGE naming how to narrow it, never a partial answer. A report is cached for
60 s per caller, scope and minute; the session list is read on every page."""

from __future__ import annotations

import hashlib
import math
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Sequence
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from typing import Any, Literal

from server.code.api.models_agent_use import (
    CodeAgentSessionsInput,
    CodeAgentSessionsOutput,
    CodeAgentUseInput,
    CodeAgentUseOutput,
    SessionRow,
)
from server.code.app import groups
from server.code.app.blame import repo_siblings
from server.code.app.call_identity import own_actor_spellings
from server.code.app.common import require_code_intel
from server.code.app.reach import CodeReach, code_reach
from server.code.app.spans import set_code_span_attributes
from server.code.domain import agent_use as report
from server.code.domain.agent_use_cursor import Keyset, decode_keyset, encode_keyset
from server.code.domain.clients import REPORT_CLIENTS
from server.code.domain.index.repos import RepoConfig, configured_repos
from server.code.store.index import CodeRepo
from server.code.store.index.agent_use import ROW_CAP
from server.core.background import gather_or_cancel
from server.core.ch import statement_timeout, stops_when_cut
from server.core.ch_errors import TIMEOUT_EXCEEDED_CODE, error_code
from server.core.datetimes import utc_now
from server.core.errors import BackendTimeoutError, ScopeTooLargeError, ValidationError
from server.core.ttl_cache import TtlCache
from server.memory.app.provenance import label_actor
from server.observability import degradations
from server.observability.budgets import request_time_left_s
from server.settings import settings

OP = "code.agent_use"
SESSIONS_OP = "code.agent_sessions"
# not a setting: the least a statement is given when the budget is nearly spent
_MIN_STATEMENT_S = 0.5

# The output's JSON per caller, scope and minute: a dashboard reload reads no table.
_REPORT_CACHE: TtlCache[tuple[Any, ...], str] = TtlCache(
    60.0, name="code.agent_use", maxsize=128, weigh=len, maxweight=16 << 20
)


def _too_big(op: str) -> ScopeTooLargeError:
    return ScopeTooLargeError(
        f"{op}: too many events to report within the op's latency budget; "
        "ask for fewer days (since_days), one branch or one client"
    )


async def report_reads[T](op: str, reads: Callable[[], Awaitable[T]]) -> T:
    """The report's statements inside what is left of `op`'s latency budget, at least
    `_MIN_STATEMENT_S`; unbounded with no request bound. A statement past it is the scope's
    size, which a resend of the same scope meets again: a 422 that names how to narrow it,
    never the 504 or 500 the timeout would answer."""
    left_s = request_time_left_s(op)
    bound = (
        nullcontext() if math.isinf(left_s) else statement_timeout(max(_MIN_STATEMENT_S, left_s))
    )
    try:
        with bound, stops_when_cut():
            return await reads()
    except BackendTimeoutError as e:  # the client's deadline fired first
        raise _too_big(op) from e
    except Exception as e:  # only TIMEOUT_EXCEEDED becomes the 422; any other re-raises
        if error_code(e) == TIMEOUT_EXCEEDED_CODE:  # ClickHouse cancelled the statement
            raise _too_big(op) from e
        raise


ScopeKind = Literal["repository", "repo_group", "readable"]
# The inputs that name a scope: namespace, branch and repo_group.
ScopeInput = CodeAgentUseInput | CodeAgentSessionsInput


@dataclass(frozen=True, slots=True)
class Scope:
    """The repositories a report covers: label -> the namespaces with activity, most
    active repository first."""

    kind: ScopeKind
    candidates: tuple[str, ...]  # every readable namespace of the scope
    listed: tuple[str, ...]  # the active namespaces code.agent_sessions lists
    repos: dict[str, list[str]]
    left_out: int  # active repositories not kept
    members_left_out: int | None  # group members among them; None outside a group scope
    capped: bool  # the first repository's namespaces were cut to MAX_SCOPE_NAMESPACES

    @property
    def namespaces(self) -> list[str]:
        return [ns for nss in self.repos.values() for ns in nss]

    @property
    def seen(self) -> Sequence[str]:
        """The namespaces whose roles decide what the caller sees, the same for both ops:
        the active ones the session list covers, past the report's MAX_REPOSITORIES too,
        else every readable one of the scope."""
        return self.listed or self.candidates


def check_scope(inp: ScopeInput, op: str) -> None:
    """The scope's rules: one repository or a group, and a branch of a named repository."""
    if inp.named_namespace and inp.repo_group.strip():
        raise ValidationError(
            f"{op}: give namespace or repo_group, not both (an SDK Agent sends its own "
            "namespace: pass namespace='' with repo_group)"
        )
    if inp.branch.strip() and not inp.named_namespace:
        raise ValidationError(f"{op}: branch needs namespace: the repository it is a branch of")


def _branches(org: str, ns: str, readable: frozenset[str]) -> list[RepoConfig]:
    """The readable branches of the repository `ns` is a branch of; none when `ns` is not
    a code namespace the caller reads, which answers as missing, never 403."""
    mine, siblings = repo_siblings(org, ns)
    if mine is None or ns not in readable:
        return []
    return [c for c in siblings if c.namespace in readable]


async def _candidates(
    inp: ScopeInput, org: str, reach: CodeReach, *, op: str
) -> tuple[ScopeKind, list[RepoConfig], list[str]]:
    """(kind, the readable repository configs in scope, the group's members)."""
    if ns := inp.named_namespace:
        cfgs = _branches(org, ns, reach.readable)
        if branch := inp.branch.strip():
            cfgs = [c for c in cfgs if c.namespace == branch]
        return "repository", cfgs, []
    if inp.repo_group.strip():
        members = await groups.authorize(org, inp.repo_group, op=op)
        return (
            "repo_group",
            [c for m in members for c in _branches(org, m, reach.readable)],
            members,
        )
    cfgs = [c for c in configured_repos() if c.org == org and c.namespace in reach.readable]
    return "readable", cfgs, []


async def resolve_scope(
    inp: ScopeInput,
    *,
    op: str,
    org: str,
    reach: CodeReach,
    window: report.Window,
    clients: tuple[str, ...],
    max_repositories: int | None = report.MAX_REPOSITORIES,
) -> Scope:
    """The repositories of the request's scope with activity in the window, grouped by
    their mirror and ranked by it (`report.keep_active`, up to `max_repositories`).
    Raises for a repository group the caller may not read (`groups.authorize`), and as
    `report_reads` does when the activity read runs past the budget or fails."""
    kind, cfgs, members = await _candidates(inp, org, reach, op=op)
    entries = {c.namespace: (c.namespace, c.git_dir, c.repo) for c in cfgs}
    cands = sorted(entries)
    repos = report.repository_labels(entries.values())
    activity: dict[str, tuple[int, int]] = {}
    if cands:
        # Org-wide when the list would not fit a parameter; the ranking reads the scope's.
        named = None if kind == "readable" or len(cands) > report.MAX_SCOPE_NAMESPACES else cands
        activity = await report_reads(
            op, lambda: CodeRepo().scope_activity(org, window, clients, namespaces=named)
        )
    kept, left_out, capped = report.keep_active(repos, activity, max_repositories=max_repositories)
    listed = (
        kept
        if max_repositories is None
        else report.keep_active(repos, activity, max_repositories=None)[0]
    )
    members_left_out = None
    if kind == "repo_group":
        dropped = {ns for label in left_out for ns in repos[label]}
        members_left_out = sum(1 for m in members if m in dropped)
    return Scope(
        kind=kind,
        candidates=tuple(cands),
        listed=tuple(ns for nss in listed.values() for ns in nss),
        repos=kept,
        left_out=len(left_out),
        members_left_out=members_left_out,
        capped=capped,
    )


def visible_sessions(scope: Scope, reach: CodeReach) -> Literal["all", "own"]:
    """Whose sessions the scope shows the caller: everyone's to a maintainer of every
    namespace in it (`Scope.seen`), else its own and everyone's on the namespaces it
    maintains."""
    return "all" if scope.seen and reach.admin.issuperset(scope.seen) else "own"


def names_digest(names: Iterable[str]) -> str:
    """A cache key's stand-in for a set of names: a revoked grant changes it."""
    return hashlib.sha256("\x1f".join(sorted(names)).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class _Read:
    funnel: list[report.FunnelRow]
    answers: list[report.AnswerGroup]
    paths: list[report.TopPath]
    direct: list[report.DirectCalls]
    follows: list[report.McpFollows]
    sessions: list[report.SessionCount]
    legacy: int
    before: int
    own: int


async def _zero() -> int:
    return 0


async def _read(q: report.ReportQuery, own: list[str] | None) -> _Read:
    """Every statement of the report at once; the older plugins' decisions only when the
    report counts their `unknown` client, and the caller's own rows only when `own` names
    spellings to look for. A failed statement stops the others before its own error is
    raised, the one `report_reads` reads."""
    repo = CodeRepo()
    statements: tuple[Coroutine[Any, Any, Any], ...] = (  # in `_Read`'s field order
        repo.funnel_rows(q),
        repo.answer_outcome_rows(q),
        repo.top_answer_paths(q),
        repo.direct_call_rows(q),
        repo.mcp_follow_rows(q),
        repo.session_counts(q),
        repo.legacy_shunt_count(q) if "unknown" in q.clients else _zero(),
        repo.has_rows_before(q),
        repo.has_own_rows(q, own) if own else _zero(),
    )
    return _Read(*await gather_or_cancel(*statements))


_EMPTY_READ = _Read([], [], [], [], [], [], 0, 0, 0)


async def _own_spellings(org: str) -> list[str] | None:
    """The caller's actor spellings; None when they could not be read."""
    try:
        return await own_actor_spellings(org)
    except Exception as e:  # noqa: BLE001 — fail closed: aggregates only, no own sessions
        degradations.partial("identity", "own_actor_spellings_unread", e)
        return None


async def handle_code_agent_use(input: CodeAgentUseInput) -> CodeAgentUseOutput:
    started = time.monotonic()
    require_code_intel()
    check_scope(input, OP)
    org = groups.org_of(input.org)
    window = report.report_window(utc_now(), input.since_days)
    clients = (input.client,) if input.client else REPORT_CLIENTS
    log_on = settings.code_trace_log_enabled
    with degradations.unit():
        reach = await code_reach(org)
        key = (
            org,
            label_actor(),
            names_digest(reach.readable),
            names_digest(reach.admin),
            input.named_namespace,
            input.branch.strip(),
            input.repo_group.strip(),
            input.since_days,
            input.client,
            window.until,
            log_on,
        )
        if (hit := _REPORT_CACHE.get(key)) is not None:
            return CodeAgentUseOutput.model_validate_json(hit)
        out = await _report(input, org, reach, window, clients, log_on)
        if degradations.keepable():
            _REPORT_CACHE.put(key, out.model_dump_json(), started=started)
    return out


async def _report(
    input: CodeAgentUseInput,
    org: str,
    reach: CodeReach,
    window: report.Window,
    clients: tuple[str, ...],
    log_on: bool,
) -> CodeAgentUseOutput:
    scope = await resolve_scope(input, op=OP, org=org, reach=reach, window=window, clients=clients)
    namespaces = scope.namespaces
    q = report.ReportQuery(
        org=org,
        namespaces=tuple(namespaces),
        repos=tuple(label for label, nss in scope.repos.items() for _ in nss),
        clients=clients,
        window=window,
    )
    # Whose sessions code.agent_sessions shows for this scope. The caller's own rows (and
    # the note when there are none) matter only when it does not maintain every namespace
    # the report shows: past the 50 shown, the list can say `own` to a maintainer of all.
    visible = visible_sessions(scope, reach)
    own = (
        await _own_spellings(org) if namespaces and not reach.admin.issuperset(namespaces) else None
    )
    read = await report_reads(OP, lambda: _read(q, own)) if namespaces else _EMPTY_READ
    if scope.capped or any(
        len(rows) >= ROW_CAP
        for rows in (read.funnel, read.answers, read.direct, read.follows, read.sessions)
    ):
        degradations.partial("code_index", "agent_use_rows_capped")
    since = window.since.date()
    rows, totals = report.fold(
        scope.repos,
        since,
        funnel=read.funnel,
        answers=read.answers,
        direct=read.direct,
        follows=read.follows,
        sessions=read.sessions,
    )
    first_event = min((r.first_ts for r in read.funnel), default=None)
    facts = report.NoteFacts(
        log_on=log_on,
        reachable=bool(scope.candidates),
        since=since,
        first_event=first_event.date() if first_event else None,
        rows_before=read.before,
        legacy_decisions=read.legacy,
        sessions_visible=visible,
        own_rows=None if own is None else read.own,
        shown=len(scope.repos),
        left_out=scope.left_out,
        members_left_out=scope.members_left_out,
    )
    empty = report.empty_reason(rows, log_on=log_on, reachable=facts.reachable)
    set_code_span_attributes(kind="agent_use", results=len(rows), truncated=scope.left_out)
    return CodeAgentUseOutput(
        summary=report.summary(scope.repos, input.since_days, totals, empty),
        scope=scope.kind,
        since=since,
        first_event=facts.first_event,
        rows=rows,
        totals=totals,
        top_paths=read.paths,
        sessions_visible=visible,
        empty_reason=empty,
        notes=report.build_notes(rows, totals, facts),
        method=report.METHOD,
    )


async def handle_code_agent_sessions(input: CodeAgentSessionsInput) -> CodeAgentSessionsOutput:
    require_code_intel()
    check_scope(input, SESSIONS_OP)
    org = groups.org_of(input.org)
    # What a cursor is bound to; `limit` may change from page to page.
    filters = {
        "org": org,
        "namespace": input.named_namespace,
        "branch": input.branch.strip(),
        "repo_group": input.repo_group.strip(),
        "since_days": input.since_days,
        "client": input.client,
    }
    after = decode_keyset(input.cursor, filters) if input.cursor else None
    # Every page reads the window page 1 read.
    window = report.report_window(after.until if after else utc_now(), input.since_days)
    clients = (input.client,) if input.client else REPORT_CLIENTS
    reach = await code_reach(org)
    scope = await resolve_scope(
        input,
        op=SESSIONS_OP,
        org=org,
        reach=reach,
        window=window,
        clients=clients,
        max_repositories=None,
    )
    if scope.left_out or scope.capped:
        degradations.partial("code_index", "agent_use_rows_capped")
    namespaces = scope.namespaces
    admin_ns = sorted(reach.admin.intersection(namespaces))
    # Not caught: a failed alias read already narrows to the subject, so a raise is a fault.
    own = await own_actor_spellings(org) if namespaces else []
    rows: list[report.SessionActivity] = []
    if admin_ns or own:
        rows = await report_reads(
            SESSIONS_OP,
            lambda: CodeRepo().session_list(
                org,
                window,
                clients,
                namespaces=namespaces,
                admin_ns=admin_ns,
                own=own,
                after=(after.at, after.sid) if after else None,
                limit=input.limit + 1,
            ),
        )
    page = rows[: input.limit]
    next_cursor = ""
    if len(rows) > input.limit:
        last = Keyset(at=page[-1].last_ts, sid=page[-1].session_id, until=window.until)
        next_cursor = encode_keyset(last, filters)
    empty = (
        ""
        if after
        else report.empty_reason(
            page,
            log_on=settings.code_trace_log_enabled,
            reachable=bool(scope.candidates),
            maintains=not reach.admin.isdisjoint(scope.seen),
        )
    )
    mine = set(own)
    set_code_span_attributes(kind="agent_sessions", results=len(page), truncated=scope.left_out)
    return CodeAgentSessionsOutput(
        sessions=[SessionRow(**asdict(s), own=s.actor in mine) for s in page],
        next_cursor=next_cursor,
        visible=visible_sessions(scope, reach),
        empty_reason=empty,
    )
