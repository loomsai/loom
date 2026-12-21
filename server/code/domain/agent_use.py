"""The adoption report of `code.agent_use`: how coding agents used the code index, per
repository, client and week. Pure: the store's statements aggregate the hook events and
code traces, and this module folds their rows into the report, its outcomes, its net
token savings, its notes and its words. No outcome is stored, so a change to a rule here
needs no backfill. The session list (`code.agent_sessions`) shares the report's scope,
its window and its empty reasons.

The report's value types live here, not in the wire module, so the fold can build them;
`server.code.api.models_agent_use` wraps them in the op's input and output."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from server.code.domain.clients import (
    ALLOW_UNVERIFIED,
    CLIENT_IDS,
    CLIENT_LABELS,
    HOOK_CLIENTS,
    PLUGIN_HOOK_CLIENTS,
    listed,
)
from server.code.domain.hook_events import FOLLOWS
from server.code.domain.units import TOKENIZER_NOTE
from server.core.content_tag import CONTENT

NOTE_CODES: tuple[str, ...] = (
    "no_hook_events",
    "trace_log_off",
    "no_own_sessions",
    "mcp_without_hook",
    "client_unknown_events",
    "data_starts",
    "client_experimental",
    "savings_not_measured",
    "follow_by_tool_unmeasured",
    "repositories_truncated",
)
EMPTY_REASONS: tuple[str, ...] = (
    "no_hook_events",
    "trace_log_off",
    "no_own_sessions",
    "no_readable_repositories",
    "no_such_session",
)
# The ops the report counts on their own, each a trace op, and a code.read bundle by route.
NEW_OP_KEYS: tuple[str, ...] = ("code.rename_plan", "code.diagram", "code.read:prefix")

# The hook stamps a follow-up within the same 10 minutes.
# not a setting: the server's named-tool follow must not reach further than the hook's
OUTCOME_WINDOW_S = 600
# The repositories one report holds; a report is not paged.
# not a setting: the bound of the report's answer, which its readers do not page
MAX_REPOSITORIES = 50
# Keeps each namespace list bound to a statement under the 64 KiB field bound of a query
# parameter (server/core/ch_params.py), at up to 60 bytes a name.
# not a setting: derived from the parameter bound
MAX_SCOPE_NAMESPACES = 1000
# The events and traces in scope a report reads inside the op's 3 s budget; past it the
# report keeps fewer repositories. Measured with the statements running at once: 10 M
# rows report in about 2 s, 15 M reach 3 s.
# not a setting: derived from the op's budget
AGENT_USE_MAX_SCAN_ROWS = 10_000_000

# Every judged or observed tool name of HOOK_CLIENTS is in exactly one of these three; a
# shell tool's events name their program, as `Bash:cat` or `Shell:rg`.
READ_TOOLS: frozenset[str] = frozenset({"Read", "read_file", "view", "read"})
SEARCH_TOOLS: frozenset[str] = frozenset(
    {"Grep", "grep_search", "search_file_content", "grep", "rg"}
)
SHELL_TOOLS: frozenset[str] = frozenset({"Bash", "Shell", "bash", "run_shell_command", "shell"})
SEARCH_PROGRAMS: frozenset[str] = frozenset(
    {"grep", "rg", "git-grep", "ag", "ack", "egrep", "fgrep"}
)

METHOD_TEXT = (
    "Est. tokens saved (net): for each answer, the local result it replaced (capped at what "
    "the client shows for one call) minus the answer's size minus follow-up reads of that "
    "path within 10 minutes, floored at 0; an answer the agent re-ran or worked around "
    "counts minus its size; grep answers count 0; a total can therefore be negative. These "
    "numbers describe how agents use the index, not whether their tasks succeeded."
)
METHOD = f"{METHOD_TEXT} {TOKENIZER_NOTE}"


class Ratio(BaseModel):
    num: int
    den: int = Field(description="0 when there is no rate.")


class ReasonCount(BaseModel):
    reason: str
    count: int
    tokens: int = Field(0, description="Estimated tokens of the local results.")


class Outcomes(BaseModel):
    """Answers by what the agent did next: the highest follow-up of each."""

    followed: int = 0
    re_ran: int = 0
    worked_around: int = 0
    none: int = 0


class McpUse(BaseModel):
    """The code ops the agent called itself (not through its hook)."""

    calls: int = 0
    sessions: int = 0
    abstained: int = 0
    followed: int = Field(0, description="Answers a local read of a returned path followed.")
    fell_back: int = Field(0, description="Answers a grep followed after the index abstained.")
    unattributed_calls: int = Field(0, description="Calls that named no session.")


class AgentUseRow(BaseModel):
    repo: str = Field(description="The repository's label; '' on a totals row.")
    namespaces: list[str] = Field(description="The branch namespaces the row covers.")
    client: str
    week: date = Field(description="The ISO week's Monday, UTC; `since` on a totals row.")
    checked: int = Field(description="Local reads and searches a code hook checked.")
    eligible: int = Field(description="answered + no_full_answer.")
    answered: int
    ran_locally: int
    no_full_answer: int
    observed: int = Field(description="Calls recorded and never judged.")
    ran_locally_reasons: list[ReasonCount]
    no_full_answer_reasons: list[ReasonCount]
    outcomes: Outcomes
    answered_of_eligible: Ratio
    answered_of_checked: Ratio
    re_ran_or_worked_around: Ratio
    tokens_saved_net: int | None = Field(description="null: not measured for this client.")
    sessions: int
    mcp: McpUse
    new_ops: dict[str, int] = Field(
        description="Direct calls of code.rename_plan, code.diagram and code.read with prefix."
    )


class TopPath(BaseModel):
    """An answered path agents re-ran or worked around; never a restricted namespace's."""

    namespace: str
    path: Annotated[str, CONTENT]
    answers: int
    re_ran: int
    worked_around: int


class AgentUseNote(BaseModel):
    code: str = Field(description="One of NOTE_CODES.")
    client: str = ""
    text: str
    detail: dict[str, str] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Window:
    """A read's time range: `since` to `until` (exclusive), UTC; whole minutes for the
    report and the session list, whole seconds for a session timeline."""

    since: datetime
    until: datetime


def report_window(now: datetime, since_days: int) -> Window:
    """The last `since_days` days up to `now` truncated to the minute, so one minute's
    calls share their statements' bounds and their cache entry."""
    until = now.replace(second=0, microsecond=0)
    return Window(since=until - timedelta(days=since_days), until=until)


@dataclass(frozen=True, slots=True)
class ReportQuery:
    """What every report statement binds: the namespaces, each namespace's repository
    label in the same order, the clients counted, and the window."""

    org: str
    namespaces: tuple[str, ...]
    repos: tuple[str, ...]
    clients: tuple[str, ...]
    window: Window


# The statements' rows, one type per statement; `repo` is '' on a totals row.
@dataclass(frozen=True, slots=True)
class FunnelRow:
    repo: str
    client: str
    week: date
    decision: str
    reason: str
    events: int
    tokens: int
    first_ts: datetime


@dataclass(frozen=True, slots=True)
class AnswerGroup:
    """Hook answers that share a tool and an outcome level (an index of FOLLOWS)."""

    repo: str
    client: str
    week: date
    tool: str
    outcome_level: int
    answers: int
    answer_tokens: int
    # Σ max(0, replaced − answer − follow-up reads), floored per answer
    floored_gain: int


@dataclass(frozen=True, slots=True)
class DirectCalls:
    repo: str
    client: str
    week: date
    calls: int
    abstained: int
    unattributed: int
    sessions: int
    new_ops: tuple[int, ...]  # in NEW_OP_KEYS order


@dataclass(frozen=True, slots=True)
class McpFollows:
    repo: str
    client: str
    week: date
    followed: int
    fell_back: int


@dataclass(frozen=True, slots=True)
class SessionCount:
    repo: str
    client: str
    week: date
    sessions: int


@dataclass(frozen=True, slots=True)
class SessionActivity:
    """One session's hook events and the agent's own code calls in a scope
    (`code.agent_sessions`); the client and actor of its latest row."""

    session_id: str
    client: str
    actor: str
    first_ts: datetime
    last_ts: datetime
    namespaces: list[str]  # the first 16 by name
    checked: int
    answered: int
    re_ran: int  # follow-up events: an answer's call run again
    worked_around: int  # follow-up events: an answer's path read another way
    mcp_calls: int


def is_checked(decision: str, reason: str) -> bool:
    """Every decision counts as a checked call but a tool follow: a call of the Loom tool
    an answer named, which feeds outcomes and is no read the hook checked."""
    return not (decision == "observed" and reason == "tool_follow")


def tool_kind(tool: str) -> Literal["read", "search", "shell_read", "shell_search"]:
    prefix, _, program = tool.partition(":")
    if prefix in ("Bash", "Shell") and program:
        return "shell_search" if program in SEARCH_PROGRAMS else "shell_read"
    return "search" if tool in SEARCH_TOOLS else "read"


def net_saved_group(*, outcome_level: int, tool: str, answer_tokens: int, floored_gain: int) -> int:
    """The net tokens saved by answers that share a tool and an outcome: an answer the
    agent re-ran or worked around brought the whole result in anyway, so it cost its own
    size; a grep's local output size is unknown, so it counts 0; any other answer saved
    what it replaced less its size and the follow-up reads, floored at 0 per answer."""
    if FOLLOWS[outcome_level] in ("re_ran", "worked_around"):
        return -answer_tokens
    if tool_kind(tool) in ("search", "shell_search"):
        return 0
    return floored_gain


def client_net(client: str, groups: Iterable[AnswerGroup]) -> int | None:
    """The net tokens a client's answers saved; None (not measured) for a client whose
    refusals are not proven to reach the model."""
    hook = HOOK_CLIENTS.get(client)
    if hook is None or not hook.refusal_verified:
        return None
    return sum(
        net_saved_group(
            outcome_level=g.outcome_level,
            tool=g.tool,
            answer_tokens=g.answer_tokens,
            floored_gain=g.floored_gain,
        )
        for g in groups
    )


def repository_labels(entries: Iterable[tuple[str, str, str]]) -> dict[str, list[str]]:
    """The scope's namespaces grouped into repositories: `(namespace, git_dir, repo)` per
    namespace, the branches of one repository sharing a mirror. The label is the `repo`
    (owner/name) of the group's first namespace in name order, else that namespace; two
    repositories with one label are told apart by their first namespace."""
    by_dir: dict[str, list[tuple[str, str]]] = {}
    for ns, git_dir, repo in sorted(entries):
        by_dir.setdefault(git_dir or ns, []).append((ns, repo))
    named = [
        (members[0][1] or members[0][0], [ns for ns, _ in members]) for members in by_dir.values()
    ]
    taken = Counter(label for label, _ in named)
    return {(f"{label} ({nss[0]})" if taken[label] > 1 else label): nss for label, nss in named}


def keep_active(
    repos: Mapping[str, Sequence[str]],
    activity: Mapping[str, tuple[int, int]],
    *,
    max_repositories: int | None = MAX_REPOSITORIES,
) -> tuple[dict[str, list[str]], list[str], bool]:
    """(kept, left_out, capped): the repositories with activity, most active first (events,
    then calls, then label), each with its namespaces that had any. They are kept in that
    order until `max_repositories` are (None: no such bound), or the next would take the
    rows scanned past AGENT_USE_MAX_SCAN_ROWS or the namespaces past MAX_SCOPE_NAMESPACES;
    the first is always kept, with its MAX_SCOPE_NAMESPACES most active namespaces
    (`capped` when that left any out). `left_out` names the active repositories not kept."""
    ranked = []
    for label, nss in repos.items():
        live = [ns for ns in nss if sum(activity.get(ns, (0, 0)))]
        if live:
            events = sum(activity[ns][0] for ns in live)
            calls = sum(activity[ns][1] for ns in live)
            ranked.append((events, calls, label, live))
    ranked.sort(key=lambda r: (-r[0], -r[1], r[2]))
    kept: dict[str, list[str]] = {}
    scanned = held = 0
    capped = False
    for events, calls, label, live in ranked:
        rows = events + calls
        if kept and (
            len(kept) == max_repositories
            or scanned + rows > AGENT_USE_MAX_SCAN_ROWS
            or held + len(live) > MAX_SCOPE_NAMESPACES
        ):
            break
        if len(live) > MAX_SCOPE_NAMESPACES:
            busiest = sorted(live, key=lambda ns: -sum(activity[ns]))[:MAX_SCOPE_NAMESPACES]
            live, capped = sorted(busiest), True
        kept[label] = live
        scanned += rows
        held += len(live)
    return kept, [label for _, _, label, _ in ranked if label not in kept], capped


class _Tally:
    """One report row's counts, added up from the statements' rows."""

    __slots__ = ("decisions", "groups", "mcp", "new_ops", "outcomes", "reasons", "sessions")

    def __init__(self) -> None:
        self.decisions: Counter[str] = Counter()
        # (decision, reason) -> [events, tokens], for ran_locally and no_full_answer
        self.reasons: defaultdict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
        self.outcomes: Counter[str] = Counter()
        self.groups: list[AnswerGroup] = []
        self.sessions = 0
        self.mcp: Counter[str] = Counter()
        self.new_ops: Counter[str] = Counter()

    def funnel(self, r: FunnelRow) -> None:
        if not is_checked(r.decision, r.reason):
            return
        self.decisions[r.decision] += r.events
        if r.decision in ("ran_locally", "no_full_answer"):
            counts = self.reasons[(r.decision, r.reason)]
            counts[0] += r.events
            counts[1] += r.tokens

    def answers(self, g: AnswerGroup) -> None:
        self.outcomes[FOLLOWS[g.outcome_level]] += g.answers
        self.groups.append(g)

    def direct(self, d: DirectCalls) -> None:
        self.mcp.update(
            calls=d.calls,
            abstained=d.abstained,
            unattributed_calls=d.unattributed,
            sessions=d.sessions,
        )
        self.new_ops.update(dict(zip(NEW_OP_KEYS, d.new_ops, strict=True)))

    def follows(self, f: McpFollows) -> None:
        self.mcp.update(followed=f.followed, fell_back=f.fell_back)

    def reason_counts(self, decision: str) -> list[ReasonCount]:
        counts = [
            ReasonCount(reason=reason, count=n, tokens=tokens)
            for (d, reason), (n, tokens) in self.reasons.items()
            if d == decision
        ]
        return sorted(counts, key=lambda c: (-c.count, c.reason))

    def row(self, repo: str, namespaces: list[str], client: str, week: date) -> AgentUseRow:
        d = self.decisions
        answered, checked = d["answered"], d.total()
        eligible = answered + d["no_full_answer"]
        outcomes = Outcomes(**{k: self.outcomes[k] for k in Outcomes.model_fields})
        return AgentUseRow(
            repo=repo,
            namespaces=namespaces,
            client=client,
            week=week,
            checked=checked,
            eligible=eligible,
            answered=answered,
            ran_locally=d["ran_locally"],
            no_full_answer=d["no_full_answer"],
            observed=d["observed"],
            ran_locally_reasons=self.reason_counts("ran_locally"),
            no_full_answer_reasons=self.reason_counts("no_full_answer"),
            outcomes=outcomes,
            answered_of_eligible=Ratio(num=answered, den=eligible),
            answered_of_checked=Ratio(num=answered, den=checked),
            re_ran_or_worked_around=Ratio(
                num=outcomes.re_ran + outcomes.worked_around, den=answered
            ),
            tokens_saved_net=client_net(client, self.groups),
            sessions=self.sessions,
            mcp=McpUse(**{k: self.mcp[k] for k in McpUse.model_fields}),
            new_ops={k: self.new_ops[k] for k in NEW_OP_KEYS},
        )


_CLIENT_ORDER = {c: i for i, c in enumerate(CLIENT_IDS)}


def fold(
    repos: Mapping[str, list[str]],
    since: date,
    *,
    funnel: Iterable[FunnelRow],
    answers: Iterable[AnswerGroup],
    direct: Iterable[DirectCalls],
    follows: Iterable[McpFollows],
    sessions: Iterable[SessionCount],
) -> tuple[list[AgentUseRow], list[AgentUseRow]]:
    """(rows, totals). A row per (repository, client, week) any statement holds, ordered
    by the repository's checked calls (then its label), then client in CLIENT_IDS order,
    then week; a totals row per client, its additive counts summed over that client's
    rows and its distinct session counts from the statements' per-client totals."""
    keyed: defaultdict[tuple[str, str, date], _Tally] = defaultdict(_Tally)
    totals: defaultdict[str, _Tally] = defaultdict(_Tally)
    for r in funnel:
        keyed[(r.repo, r.client, r.week)].funnel(r)
        totals[r.client].funnel(r)
    for g in answers:
        keyed[(g.repo, g.client, g.week)].answers(g)
        totals[g.client].answers(g)
    for f in follows:
        keyed[(f.repo, f.client, f.week)].follows(f)
        totals[f.client].follows(f)
    for c in direct:
        (keyed[(c.repo, c.client, c.week)] if c.repo else totals[c.client]).direct(c)
    for s in sessions:
        tally = keyed[(s.repo, s.client, s.week)] if s.repo else totals[s.client]
        tally.sessions += s.sessions
    checked: Counter[str] = Counter()
    for (repo, _, _), tally in keyed.items():
        checked[repo] += tally.decisions.total()
    order = sorted(keyed, key=lambda k: (-checked[k[0]], k[0], _CLIENT_ORDER[k[1]], k[2]))
    rows = [keyed[k].row(k[0], list(repos.get(k[0], ())), k[1], k[2]) for k in order]
    clients = sorted(totals, key=_CLIENT_ORDER.__getitem__)
    return rows, [totals[c].row("", [], c, since) for c in clients]


def empty_reason(
    rows: Sequence[object], *, log_on: bool, reachable: bool, maintains: bool = True
) -> str:
    """Why a report or a session list has no rows, the first that holds; '' when it has
    some. `maintains`: the caller is admin on a namespace of the scope, so a session list
    shows everyone's sessions there, not only the caller's own (decided by the role,
    never by the rows)."""
    if rows:
        return ""
    if not log_on:
        return "trace_log_off"
    if not reachable:
        return "no_readable_repositories"
    return "no_hook_events" if maintains else "no_own_sessions"


def _no_hook_events_text() -> str:
    hooks = HOOK_CLIENTS.values()
    plugin = [c.label for c in hooks if c.id in PLUGIN_HOOK_CLIENTS]
    install = [c for c in hooks if c.id not in PLUGIN_HOOK_CLIENTS and c.allow_verified]
    waiting = [c.label for c in hooks if not c.allow_verified]
    text = (
        f"No code hook events in this window. {listed(plugin)}: install or enable the Loom "
        f"plugin; {listed([c.label for c in install])}: loom install --client "
        + "|".join(c.id for c in install)
    )
    return f"{text}; {listed(waiting)}: {ALLOW_UNVERIFIED}." if waiting else f"{text}."


@dataclass(frozen=True, slots=True)
class NoteFacts:
    """What the notes are decided on besides the rows."""

    log_on: bool
    reachable: bool
    since: date
    first_event: date | None
    rows_before: int  # events in scope before `since` (0 or 1)
    legacy_decisions: int  # decisions in N-1 plugins' shunt outcome rows
    sessions_visible: Literal["all", "own"]
    own_rows: int | None  # the caller's own rows in scope (0, 1 or 2); None when not read
    shown: int  # repositories in the report
    left_out: int  # active repositories not in it
    members_left_out: int | None  # group members among them; None outside a group scope


def build_notes(
    rows: Sequence[AgentUseRow], totals: Sequence[AgentUseRow], facts: NoteFacts
) -> list[AgentUseNote]:
    """The report's notes, in NOTE_CODES' table order, a client's notes in CLIENT_IDS
    order. Each says what it saw and the next step; none names a person."""
    by_client = {t.client: t for t in totals}
    row_clients = {r.client for r in rows}
    present = [t for t in totals if t.client in row_clients]
    notes: list[AgentUseNote] = []

    def add(code: str, text: str, client: str = "", **detail: str) -> None:
        notes.append(AgentUseNote(code=code, client=client, text=text, detail=detail))

    if not facts.log_on:
        add(
            "trace_log_off",
            "Code lookups and hook events are not being recorded: "
            "LOOM_CODE_TRACE_LOG_ENABLED is false. A deployment operator can turn it on.",
        )
    elif facts.reachable and sum(t.checked for t in totals) == 0:
        add("no_hook_events", _no_hook_events_text())
    for t in totals:
        hook = HOOK_CLIENTS.get(t.client)
        if hook is not None and t.mcp.calls and not t.checked:
            add(
                "mcp_without_hook",
                f"{hook.label} calls the index over MCP, but no code hook reported: "
                f"{hook.install_hint}.",
                t.client,
                calls=str(t.mcp.calls),
            )
    unknown = by_client["unknown"].checked if "unknown" in by_client else 0
    if unknown or facts.legacy_decisions:
        add(
            "client_unknown_events",
            "Some events come from a plugin too old to name its client; they are counted "
            "under 'Older plugin'.",
            "unknown",
            events=str(unknown),
            legacy_decisions=str(facts.legacy_decisions),
        )
    if facts.first_event and facts.first_event > facts.since and not facts.rows_before:
        start = facts.first_event.isoformat()
        add(
            "data_starts",
            f"Data starts at {start}; nothing in this scope was recorded before it.",
            first_event=start,
        )
    for t in present:
        hook = HOOK_CLIENTS.get(t.client)
        if hook is not None and hook.experimental:
            versions = ", ".join(hook.checked_versions)
            noun = "version" if len(hook.checked_versions) == 1 else "versions"
            add(
                "client_experimental",
                f"{hook.label} support is experimental; checked with {noun} {versions}.",
                t.client,
                checked_versions=versions,
            )
    for t in present:
        if t.answered and t.tokens_saved_net is None:
            add(
                "savings_not_measured",
                f"Est. tokens saved is not measured for {CLIENT_LABELS[t.client]}: Loom has "
                "not verified that its refusals reach the model.",
                t.client,
            )
    for t in present:
        hook = HOOK_CLIENTS.get(t.client)
        if t.answered and (hook is None or not hook.tool_follow_verified):
            add(
                "follow_by_tool_unmeasured",
                f"Calls of the tool an answer named are not seen for {CLIENT_LABELS[t.client]}; "
                "'followed' is a lower bound.",
                t.client,
            )
    if facts.sessions_visible == "own" and facts.own_rows == 0 and rows:
        add(
            "no_own_sessions",
            "None of your sessions are in this window. Maintainers of these repositories see "
            "everyone's sessions.",
        )
    if facts.left_out:
        active = facts.shown + facts.left_out
        detail = {"shown": str(facts.shown), "active": str(active)}
        if facts.members_left_out is not None:
            detail["members_truncated"] = str(facts.members_left_out)
        add(
            "repositories_truncated",
            f"Showing the {facts.shown} most active repositories of {active}; totals cover "
            "those shown.",
            **detail,
        )
    return notes


def _days(n: int) -> str:
    return "1 day" if n == 1 else f"{n} days"


_EMPTY_WORDS = {
    "trace_log_off": (
        "Code lookups and hook events are not recorded on this deployment "
        "(LOOM_CODE_TRACE_LOG_ENABLED is false)."
    ),
    "no_readable_repositories": (
        "No code repository you can read is in this scope; code.repos lists the ones you can."
    ),
}


def summary(
    repos: Mapping[str, Sequence[str]],
    since_days: int,
    totals: Sequence[AgentUseRow],
    empty: str,
) -> str:
    """One sentence on the report: its scope and window, then what code hooks checked and
    answered and what the agents did with the answers, or why there is nothing."""
    if empty in _EMPTY_WORDS:
        return _EMPTY_WORDS[empty]
    window = _days(since_days)
    if empty:
        return f"No code hook events or code calls in the last {window}."
    if len(repos) == 1:
        [(label, nss)] = repos.items()
        head = f"{label} ({len(nss)} branches)" if len(nss) > 1 else label
    else:
        head = f"{len(repos)} repositories"
    checked = sum(t.checked for t in totals)
    if not checked:
        calls = sum(t.mcp.calls for t in totals)
        return (
            f"{head}, {window}: no reads or searches checked by a code hook; "
            f"{calls:,} direct code calls."
        )
    answered = sum(t.answered for t in totals)
    eligible = sum(t.eligible for t in totals)
    undone = sum(t.outcomes.re_ran + t.outcomes.worked_around for t in totals)
    return (
        f"{head}, {window}: {checked:,} reads and searches checked; {answered:,} answered from "
        f"the index ({answered:,} of {eligible:,} eligible; {answered:,} of {checked:,} "
        f"checked); {undone:,} re-ran or worked around ({undone:,} of {answered:,} answers)."
    )
