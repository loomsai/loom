// Plain words for what the code hook decided, why, and what the agent did next, for the
// clients that report them, and for the tools and operations a session's steps name. The
// keys are the server's sets (server/code/domain/clients.py,
// server/code/domain/hook_events.py, server/code/domain/agent_use.py), held equal by
// tests/unit/test_agent_use_words.py: a code the server adds without words here fails there.
// OP_WORDS is held equal to nothing: an op it lacks reads "Code lookup". Each key starts its
// own line at two spaces ("key: …"), which that test reads; its value may wrap below it.
import type { BadgeState } from "@clickhouse/click-ui/Badge";

export const CLIENT_LABELS = {
  "claude-code": "Claude Code",
  codex: "Codex",
  cursor: "Cursor (Grok Build)",
  copilot: "GitHub Copilot CLI",
  gemini: "Gemini CLI",
  opencode: "OpenCode",
  mcp: "Other MCP client",
  sdk: "SDK or HTTP",
  dashboard: "Dashboard",
  unknown: "Older plugin (client unknown)",
} as const;
export type AgentClientId = keyof typeof CLIENT_LABELS;
export const CLIENT_ORDER = Object.keys(CLIENT_LABELS) as AgentClientId[];
/** The clients code.agent_use counts, in the server's order: every agent client, never people's dashboard calls
 *  (REPORT_CLIENTS in server/code/domain/clients.py; words test). */
export const REPORT_CLIENT_ORDER = CLIENT_ORDER.filter((c) => c !== "dashboard");
/** Whether `id` is a client this build has words for. */
export const isClientId = (id: string): id is AgentClientId => Object.hasOwn(CLIENT_LABELS, id);
/** A client's label; "" and a name this build does not know read as the older plugin's. */
export const clientLabel = (id: string): string => (isClientId(id) ? CLIENT_LABELS[id] : CLIENT_LABELS.unknown);

export const DECISION_WORDS = {
  answered: "answered from the index",
  ran_locally: "ran locally",
  no_full_answer: "index had no full answer",
  observed: "recorded only",
} as const;

export const DECISION_STATE: Record<keyof typeof DECISION_WORDS, BadgeState> = {
  answered: "info",
  ran_locally: "neutral",
  no_full_answer: "neutral",
  observed: "neutral",
};

/** reason → [the badge's words, the tooltip's sentence]. */
export const REASON_WORDS: Record<string, readonly [string, string]> = {
  modified: [
    "changed in the working tree",
    "The file has uncommitted changes in the checkout, so the index cannot describe it.",
  ],
  untracked: ["a file git does not track", "Git does not track the file (new or ignored), so the index never held it."],
  targeted_span: ["a read of chosen lines", "The read named a line range: the agent already knew where to look."],
  under_max_lines: ["a short file", "Reading a short file costs less than an answer about it."],
  not_indexed: ["a path the index does not cover", "The path is outside the paths this repository indexes."],
  binary: ["a binary file", "A binary file has no symbols to answer with."],
  single_file_grep: ["a search in one file", "A search inside one file is already targeted."],
  file_grep_lines: [
    "a one-file search for lines",
    "A search in one file that asks for matching lines or context runs as it is.",
  ],
  tree_content_grep: [
    "a search of the whole tree",
    "A search of every file for matching lines costs less than redirecting it.",
  ],
  file_list_grep: [
    "a search that lists files",
    "A search that lists files or counts matches returns no lines to replace.",
  ],
  compound_command: ["a command of several parts", "Refusing a command of several parts would hold back every part."],
  cap_spent: [
    "this file was answered already",
    "The index already answered reads of this file as often as it may in a session.",
  ],
  symbol_grep_spent: [
    "this symbol was answered already",
    "The index already answered a search for this symbol in this session.",
  ],
  budget_unrecorded: [
    "the hook could not keep count",
    "The hook could not record how many answers it gave, so it let the call run.",
  ],
  changed_since_index: [
    "changed since the indexed commit",
    "The file changed between the indexed commit and this checkout.",
  ],
  index_base_unknown: [
    "the server does not know this checkout's commit",
    "The server's copy does not hold this checkout's base commit; push or pull, then the index can answer.",
  ],
  base_diff_capped: [
    "too many changes since the indexed commit",
    "So many files changed since the indexed commit that the hook answers nothing in this checkout.",
  ],
  repeat_allowed: [
    "asked again after an answer",
    "The index answered this file or symbol within the last 10 minutes, so the hook lets a second request for it run.",
  ],
  shunt_off: ["the code hook is turned off", "The code hook is off for this client or repository, so every call runs."],
  index_timeout: ["the index took too long", "The index did not answer in time, so the call ran."],
  index_empty: ["the index found nothing", "The index had no answer for this call."],
  index_partial: ["the index answered in part", "The index's answer was not complete, so the call ran."],
  index_ambiguous: ["more than one match", "The name matched more than one definition, so the call ran."],
  index_error: ["the index failed", "The index answered with an error, so the call ran."],
  refusal_unverified: [
    "refusals not checked for this client",
    "This client's refusals are not checked yet, so the hook records its reads without refusing them.",
  ],
  tool_follow: ["called the tool the answer named", "The agent called the Loom tool an answer told it to call."],
};

export const FOLLOW_WORDS = {
  none: "nothing related",
  followed: "followed",
  worked_around: "worked around",
  re_ran: "re-ran",
  fell_back: "searched after a miss",
} as const;

export const FOLLOW_TIPS: Record<keyof typeof FOLLOW_WORDS, string> = {
  none: "Nothing related followed within 10 minutes.",
  followed: "The agent read inside a span the answer named, or called the tool it named.",
  worked_around: "The agent read the same unchanged file another way, or ran the same one-file search again.",
  re_ran: "The agent repeated the refused call, and the hook let it run.",
  fell_back: "The index had no answer, and the agent searched with grep instead.",
};

/** ran_locally reasons a person can fix: "Why calls ran locally" draws them first, in the warning state, under
 *  "Can be fixed:", with this fix in the tip. Keys are a subset of the ran_locally reasons (words test). */
export const SETUP_REASONS: Record<string, string> = {
  shunt_off: "A developer turned the hook off (LOOM_CODE_SHUNT, local_first or git config loom.codeShunt).",
  index_base_unknown: "Push or pull in that checkout, then the index can answer.",
  base_diff_capped: "The checkout is far from the indexed commit; pull, or index the branch it is on.",
  budget_unrecorded: "The hook could not write its session state; check that the temp directory is writable.",
};

/** empty_reason → [title, description] where a page has no words of its own. */
export const EMPTY_WORDS: Record<string, readonly [string, string]> = {
  no_hook_events: [
    "No agent activity recorded yet",
    "Nothing the code hook checked or the code tools answered is recorded in this window.",
  ],
  trace_log_off: [
    "Code lookups are not recorded here",
    "This deployment does not record code lookups. An operator of this deployment can turn that on.",
  ],
  no_own_sessions: [
    "None of your sessions",
    "None of your sessions in this window. A maintainer of the repository sees everyone's.",
  ],
  no_readable_repositories: ["Nothing to report", "You cannot read any repository's index."],
  no_such_session: [
    "No code lookups to show",
    "Nothing is recorded for this session in the repositories you can read.",
  ],
};

/** Where the Agent use tab draws a note; the words are always the server's `text`. */
export type NotePlacement = "alert-info" | "alert-warning" | "client-badge" | "tokens" | "header" | "sessions";
export const NOTE_PLACEMENT: Record<string, NotePlacement> = {
  no_hook_events: "alert-info",
  trace_log_off: "alert-warning",
  no_own_sessions: "sessions",
  mcp_without_hook: "alert-info",
  client_unknown_events: "alert-info",
  data_starts: "header",
  client_experimental: "client-badge",
  savings_not_measured: "tokens",
  follow_by_tool_unmeasured: "client-badge",
  repositories_truncated: "alert-info",
};

/** The badge a "client-badge" note puts beside its client; the note's text is its tip. Keys are the codes
 *  NOTE_PLACEMENT places there (words test). */
export const CLIENT_BADGE_WORDS: Record<string, string> = {
  client_experimental: "experimental",
  follow_by_tool_unmeasured: "followed is a lower bound",
};

/** new_ops keys → words; the op name goes in a tooltip at run time. */
export const NEW_OP_WORDS = {
  "code.rename_plan": "Rename plans",
  "code.diagram": "Diagrams",
  "code.read:prefix": "Scope reads",
} as const;

/** What a local step's tool did, for its words and icon. */
export type ToolKind = "read" | "search" | "shell-read" | "shell-search" | "tool" | "other";
/** The clients' own read and search tools and the shell's search programs, equal to READ_TOOLS, SEARCH_TOOLS
 *  and SEARCH_PROGRAMS in server/code/domain/agent_use.py (words test): any other program of a shell call
 *  reads, as the server counts it. */
export const READ_TOOL_NAMES = new Set(["Read", "read_file", "view", "read"]);
export const SEARCH_TOOL_NAMES = new Set(["Grep", "grep_search", "search_file_content", "grep", "rg"]);
export const SHELL_SEARCH_PROGRAMS = new Set(["grep", "rg", "git-grep", "ag", "ack", "egrep", "fgrep"]);

/** Code operations a timeline step names in words; the op itself shows in the step's details. */
export const OP_WORDS: Record<string, string> = {
  "code.search": "Code search",
  "code.symbol": "Symbol lookup",
  "code.callers": "Callers",
  "code.callees": "Callees",
  "code.impact": "Impact of a change",
  "code.read": "Read from the index",
  "code.outline": "File outline",
  "code.grep": "Search in the index",
  "code.files": "File list",
  "code.map": "Repository map",
  "code.diagram": "Diagram",
  "code.rename_plan": "Rename plan",
  "code.edit_context": "Edit context",
  "code.tests_for": "Tests for a symbol",
  "code.history": "History",
  "code.blame_range": "Who changed these lines",
  "code.enclosing": "Enclosing definition",
  "code.ask": "Question about the code",
};

/** A code operation in words; one this build has no words for is a code lookup. */
export const opWords = (op: string): string => OP_WORDS[op] ?? "Code lookup";

/** A hook event's tool (`Read`, `Bash:cat`, `Shell:rg`, `loom_code_symbol`) in words: "Read", "Search",
 *  "Shell read (cat)", "Shell search (rg)", or the operation a Loom tool call names. */
export function toolWords(tool: string): { words: string; kind: ToolKind } {
  if (READ_TOOL_NAMES.has(tool)) return { words: "Read", kind: "read" };
  if (SEARCH_TOOL_NAMES.has(tool)) return { words: "Search", kind: "search" };
  const shell = /^(?:Bash|Shell):([a-z][a-z0-9-]{0,23})$/.exec(tool);
  if (shell) {
    const program = shell[1];
    return SHELL_SEARCH_PROGRAMS.has(program)
      ? { words: `Shell search (${program})`, kind: "shell-search" }
      : { words: `Shell read (${program})`, kind: "shell-read" };
  }
  const op = /loom_code_([a-z_]+)$/.exec(tool);
  if (op) return { words: opWords(`code.${op[1]}`), kind: "tool" };
  return { words: tool, kind: "other" };
}
