import type {
  AgentSessionRow,
  AgentUseNote,
  AgentUseRow,
  CodeAgentSessions,
  CodeAgentUse,
  CodeSessionTimeline,
  TimelineStep,
} from "../api/agentUse";

/** One `code.agent_use` row with every count 0 and savings measured at 0; `over` sets the rest. */
export function reportRow(over: Partial<AgentUseRow> = {}): AgentUseRow {
  return {
    repo: "acme/app",
    namespaces: ["code-app"],
    client: "claude-code",
    week: "2026-11-30",
    checked: 0,
    eligible: 0,
    answered: 0,
    ran_locally: 0,
    no_full_answer: 0,
    observed: 0,
    ran_locally_reasons: [],
    no_full_answer_reasons: [],
    outcomes: { followed: 0, re_ran: 0, worked_around: 0, none: 0 },
    answered_of_eligible: { num: 0, den: 0 },
    answered_of_checked: { num: 0, den: 0 },
    re_ran_or_worked_around: { num: 0, den: 0 },
    tokens_saved_net: 0,
    sessions: 0,
    mcp: { calls: 0, sessions: 0, abstained: 0, followed: 0, fell_back: 0, unattributed_calls: 0 },
    new_ops: { "code.rename_plan": 0, "code.diagram": 0, "code.read:prefix": 0 },
    ...over,
  };
}

/** A note as the report words it. */
export const reportNote = (
  code: string,
  text: string,
  client = "",
  detail: Record<string, string> = {},
): AgentUseNote => ({
  code,
  client,
  text,
  detail,
});

/** A one-repository `code.agent_use` answer: `rows` and `totals` as given, nothing else. */
export function report(over: Partial<CodeAgentUse> = {}): CodeAgentUse {
  return {
    summary: "",
    scope: "repository",
    since: "2026-11-15",
    first_event: null,
    rows: [],
    totals: [],
    top_paths: [],
    sessions_visible: "all",
    empty_reason: "",
    notes: [],
    method: "Est. tokens saved (net): for each answer, the local result it replaced.",
    ...over,
  };
}

/** One `code.agent_sessions` row: a Claude Code session of someone else's with nothing counted;
 *  `over` sets the rest. */
export function sessionRow(over: Partial<AgentSessionRow> = {}): AgentSessionRow {
  return {
    session_id: "sess-0001-aaaa-bbbb",
    client: "claude-code",
    actor: "dana@acme.dev",
    own: false,
    first_ts: "2026-12-10T10:00:00Z",
    last_ts: "2026-12-10T11:00:00Z",
    namespaces: ["code-app"],
    checked: 0,
    answered: 0,
    re_ran: 0,
    worked_around: 0,
    mcp_calls: 0,
    ...over,
  };
}

/** A `code.agent_sessions` page of `sessions`, everyone's visible, the last page. */
export function sessionsPage(sessions: AgentSessionRow[], over: Partial<CodeAgentSessions> = {}): CodeAgentSessions {
  return { sessions, next_cursor: "", visible: "all", empty_reason: "", ...over };
}

/** One timeline step: a local read of `src/app.py` the hook let run; `over` sets the rest. */
export function timelineStep(over: Partial<TimelineStep> = {}): TimelineStep {
  return {
    kind: "local",
    ts: "2026-12-10T10:00:00Z",
    namespace: "code-app",
    repo: "acme/app",
    op: "",
    query: "",
    query_hidden: false,
    route: "",
    returned_paths: [],
    returned_ids: [],
    result_count: 0,
    abstain: false,
    origin: "",
    trace_run_id: "",
    tool: "Read",
    path: "src/app.py",
    start_line: 0,
    end_line: 0,
    decision: "ran_locally",
    reason: "modified",
    follow: "",
    event_id: "",
    follows: "",
    outcome: "",
    only_here: false,
    redacted: false,
    ...over,
  };
}

/** A `code.session_timeline` answer with `steps` on one page and nothing else. */
export function timeline(steps: TimelineStep[], over: Partial<CodeSessionTimeline> = {}): CodeSessionTimeline {
  return {
    session_id: "sess-0001-aaaa-bbbb",
    client: "claude-code",
    actor: "dana@acme.dev",
    own: false,
    first_ts: steps[0]?.ts ?? null,
    last_ts: steps.at(-1)?.ts ?? null,
    steps,
    next_cursor: "",
    total_steps: steps.length,
    truncated: false,
    unattributed: [],
    compare: null,
    empty_reason: steps.length === 0 ? "no_such_session" : "",
    ...over,
  };
}
