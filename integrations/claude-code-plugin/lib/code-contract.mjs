// The code hook's closed sets and limits. Constants only, with no imports, so
// an adapter, the entry and the OpenCode plugin read them without loading the
// policy. lib/code-policy.mjs re-exports them. Each but LOCAL_DIFF_CAP and
// HOOK_DEADLINE_MS, the hook's own, equals the server's
// (server/code/domain/clients.py, server/code/domain/hook_events.py,
// server/code/api/models_hooks.py and server/code/api/models_rename.py),
// which drops an event whose decision, reason or follow it does not hold, or
// whose path, pattern or tokens exceed what it takes, and refuses a longer
// list of changed paths; tests/unit/test_code_hook_contract.py checks that
// they agree.

/** Every client a code call can come from. */
export const CLIENT_IDS = Object.freeze([
  "claude-code",
  "codex",
  "cursor",
  "copilot",
  "gemini",
  "opencode",
  "mcp",
  "sdk",
  "dashboard",
  "unknown",
]);

/** What the hook did with a read or search it judged. */
export const DECISIONS = Object.freeze(["answered", "ran_locally", "no_full_answer", "observed"]);

/** Why a judged call ran locally: a closed set, never a path or free text. */
export const RAN_LOCALLY_REASONS = Object.freeze([
  "modified", // tracked file differs from HEAD: the index cannot describe it
  "untracked", // file git does not know: never indexed, cannot be shunted
  "targeted_span", // Read with offset/limit: the model already knows where to look
  "under_max_lines", // small file: cheaper to read than to redirect
  "not_indexed", // path outside the indexed prefixes
  "binary", // no symbols to offer
  "single_file_grep", // grep inside one file is targeted
  "file_grep_lines", // one-file grep asking for line numbers or context, run as content
  "tree_content_grep", // tree-wide grep for matching lines: cheaper than its redirect
  "file_list_grep", // tree-wide grep that lists files or counts matches: no matching lines to flood
  "cap_spent", // ranged read over the read-window cap, but this file's denial budget is spent
  "symbol_grep_spent", // single-file grep for a symbol, but this symbol's denial budget is spent
  "budget_unrecorded", // a denial whose budget spend could not be written: passed rather than lock the agent out
  "compound_command", // a Bash command of several parts: a refusal would withhold every part
  "changed_since_index", // a commit since the base changed the file: it differs from the indexed commit
  "index_base_unknown", // no base commit both the checkout and the server hold: nothing in the checkout is answered
  "base_diff_capped", // too many files differ from the indexed commit to list: nothing in the checkout is answered
  "repeat_allowed", // the call repeats one the hook answered, or works around that answer: it runs
  "shunt_off", // LOOM_CODE_SHUNT, local-first or `git config loom.codeShunt` turned the hook off
]);

/** Why the index gave no full answer to refuse with: no reply in time, no
 *  declaration or definition, a cut outline, several definitions, an error. */
export const NO_FULL_ANSWER_REASONS = Object.freeze([
  "index_timeout",
  "index_empty",
  "index_partial",
  "index_ambiguous",
  "index_error",
]);

/** Why a call was recorded and not judged: a refusal the client may not show
 *  the model, or a call of the Loom tool an answer named (never refused). */
export const OBSERVED_REASONS = Object.freeze(["refusal_unverified", "tool_follow"]);

/** What the agent did after an answer, in the enum's order: for a hook answer
 *  re_ran > worked_around > followed > none; fell_back follows an MCP answer
 *  only. */
export const FOLLOWS = Object.freeze(["none", "followed", "worked_around", "re_ran", "fell_back"]);

/** A judged call's tool: the client's own name, or a shell's prefix and program. */
export const TOOL_RE =
  /^(Read|Grep|Bash:[a-z][a-z0-9-]{0,23}|Shell:[a-z][a-z0-9-]{0,23}|read_file|grep_search|[A-Za-z_]{1,32})$/;

/** The tools each hook client's hook judges, and those it only observes. */
export const HOOK_TOOLS = Object.freeze({
  "claude-code": { judged: ["Read", "Grep", "Bash"], observed: [] },
  codex: { judged: ["Bash"], observed: [] },
  cursor: { judged: ["Shell", "Grep"], observed: ["Read"] },
  copilot: { judged: ["bash"], observed: ["view", "grep", "rg"] },
  gemini: { judged: ["read_file", "grep_search", "search_file_content", "run_shell_command"], observed: [] },
  opencode: { judged: ["read", "grep", "shell"], observed: [] },
});

/** The ops an answer may name as the next call (`answer_tool`): the agent-use
 *  report counts the answer followed when the session calls one of them. */
export const ANSWER_TOOLS = Object.freeze([
  "code.symbol",
  "code.read",
  "code.outline",
  "code.grep",
  "code.search",
  "code.callers",
]);

/** A session, call or prompt id the server stores. */
export const ID_RE = /^[A-Za-z0-9_.:-]{1,128}$/;

/** The longest path and search pattern an event may carry, and its most tokens. */
export const PATH_MAX = 1024;
export const PATTERN_MAX = 256;
export const TOKENS_MAX = 50_000_000;

/** The most paths code.changed_paths lists; a longer diff answers `capped`. */
export const CHANGED_PATHS_CAP = 5000;

/** The most paths code.rename_plan takes as `changed_paths`. */
export const RENAME_CHANGED_PATHS_MAX = 5000;

/** More files than this between the base and HEAD and asOf: nothing in the
 *  checkout is answered (base_diff_capped). */
export const LOCAL_DIFF_CAP = 20_000;

/** How long the hook holds one call, network included: the entry
 *  (hooks/loom-code-shunt.mjs) ends within it, under the 5 s timeout
 *  hooks.json gives each handler, and the OpenCode plugin (opencode/plugin.mjs)
 *  waits no longer. A repository lookup the cache cannot answer can hold about
 *  3 s of it (code.repos gets LOOKUP_BOUND_MS, 2 s, lib/code-policy.mjs), an
 *  answer what is left. Past it the call runs unjudged. */
export const HOOK_DEADLINE_MS = 4000;
