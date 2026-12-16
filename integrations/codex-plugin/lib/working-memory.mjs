// Pure helpers for the loom-working-memory hook (unit-tested; no I/O).
//
// Working memory is the quadrant nothing else writes: the server has
// `working_memory.*` and `context.pack` loads the blocks ahead of every
// durable section, but without this hook a coding session produces none.
//
// The hook writes ONE block per project at Stop, PreCompact and SessionEnd:
// what the session set out to do, which files it has touched, what the
// working tree looks like, the last check it ran and what the agent last
// said. A session that ends inside a turn (a turn limit, a signal) has no
// Stop for that turn, so SessionEnd writes the note when the session ended
// inside a turn just then (`endedInsideTurn`), and only then. It is the "where
// was I" note a person keeps on a sticky; `context.pack` puts it first in
// the primer that SessionStart injects, and Claude Code fires SessionStart
// again after a compaction, so the note survives the context drop it was
// written before.
// A new or cleared conversation on another branch than the note names is not
// handed it (lib/session-start.mjs).
//
// It is state, not knowledge: durable facts still go through memory.set,
// and this block is never embedded or ranked: working memory is not
// retrieval memory.

import { isAbsolute } from "node:path";
import { REDACT_MARGIN, pathUnder, redactHead, redactTail, resolveToken, userRowText } from "./loom-client.mjs";

export const BLOCK_CHAR_LIMIT = 3000;
const GOAL_MAX = 300;
const LAST_MAX = 500;
const FILES_MAX = 12;
const STATUS_MAX = 10;

/** Block key: one note per project, so two repos in one namespace never
 *  overwrite each other's state. */
export function blockKeyFor(project) {
  const p = String(project || "")
    .trim()
    .replace(/[^\w.-]/g, "_")
    .slice(0, 60);
  return `session:${p || "project"}`;
}

/** A row the client wrote for a local slash command, not a request: the
 *  command's echo when it ran with no arguments (`/clear`, `/model`) and its
 *  error output (its output and caveat are blocks `userRowText` strips). A
 *  command with arguments (`/<skill> <args>`) is a request. */
function isLocalCommandEcho(text) {
  if (text.startsWith("<local-command-stderr>")) return true;
  // The echo starts with either tag, depending on the client version.
  if (!/^<command-(?:name|message)>/.test(text)) return false;
  const args = /<command-args>([\s\S]*?)<\/command-args>/.exec(text);
  return !args || !args[1].trim();
}

/** First user prompt in transcript JSONL objects, read without the client
 *  blocks that open it (`userRowText`); sidechains, rows the client injected
 *  and local-command echoes are skipped. "" when there is none. */
export function firstUserPrompt(objs) {
  for (const o of objs || []) {
    // isMeta rows are text the client injected (the local-command caveat).
    if (!o || o.type !== "user" || o.isSidechain || o.isMeta) continue;
    const content = o.message && o.message.content;
    const text = userRowText(o);
    // Tool results also arrive as `user` rows; skip those and empty rows.
    if (!text || (Array.isArray(content) && content.some((b) => b && b.type === "tool_result"))) continue;
    if (isLocalCommandEcho(text)) continue;
    return text;
  }
  return "";
}

/** Whether a main-thread row is a prompt, a tool result or a reply: what a
 *  turn is made of. Rows of every other type are the client's bookkeeping. A
 *  user row is the client's own when it is flagged as injected or as a
 *  compaction's summary, when it holds nothing past the client blocks that
 *  open a prompt (`userRowText`: a local command's output, a shell line typed
 *  at the prompt), or when what is left opens with a tag (a local command's
 *  echo, with or without arguments); lib/session-brief.mjs passes these over
 *  too. A prompt typed after an IDE's open-file block is a prompt. An
 *  assistant row flagged `isApiErrorMessage` is the client's report of a
 *  request that failed, not a reply: no Stop follows it, and the row before
 *  it says where the turn stood. */
function isTurnRow(o) {
  if (!o || o.isSidechain || !o.message) return false;
  if (o.type === "assistant") return !o.isApiErrorMessage;
  if (o.type !== "user" || o.isMeta || o.isCompactSummary) return false;
  const content = o.message.content;
  if (Array.isArray(content) && content.some((b) => b && b.type === "tool_result")) return true;
  const text = userRowText(o);
  return !!text && !text.startsWith("<");
}

/** How long before a SessionEnd the last row of an open turn may have been
 *  written for the session to have ended inside that turn. A turn limit or a
 *  signal ends a session seconds after the row, or within the ten minutes a
 *  shell command or a model request may run by default (a call that ran
 *  longer, a subagent's, leaves no note); a session left open
 *  on an interrupted turn and closed later is past it, and by then a newer
 *  session may have written the project's note. */
export const OPEN_TURN_WINDOW_MS = 15 * 60 * 1000;

/** Whether the session of these Claude Code transcript objects ended inside
 *  a turn just before `now`: the last prompt, tool result or reply row of
 *  the main thread is not a finished reply, and its `timestamp` is within
 *  OPEN_TURN_WINDOW_MS (a row with none that parses is not). The client
 *  writes one assistant row per content block, each with its message's
 *  `stop_reason`. A reply is finished when its message stopped with
 *  `end_turn`, whatever the row holds, or when the row has text and no tool
 *  call and the message did not stop for one. Open, then: a tool call, the
 *  text before one (`tool_use`), a tool result (where a turn limit or a
 *  signal leaves the transcript), a prompt with no reply after it. False
 *  when there is no such row: no transcript, or one in another shape. */
export function endedInsideTurn(objs, now = Date.now()) {
  const last = (objs || []).findLast(isTurnRow);
  if (!last || !(now - Date.parse(last.timestamp) <= OPEN_TURN_WINDOW_MS)) return false;
  if (last.type === "user") return true;
  const { content, stop_reason: stop } = last.message;
  if (stop === "end_turn") return false;
  const blocks = Array.isArray(content) ? content : [{ type: "text", text: content }];
  if (stop === "tool_use" || blocks.some((b) => b && b.type === "tool_use")) return true;
  return !blocks.some((b) => b && b.type === "text" && String(b.text || "").trim());
}

const EDIT_TOOLS = new Set(["Edit", "Write", "MultiEdit", "NotebookEdit"]);

/** Files the session edited, in first-touch order, deduped. Read from the
 *  assistant tool_use blocks in the transcript (no server round-trip). */
export function editedFiles(objs) {
  const seen = new Set();
  const out = [];
  for (const o of objs || []) {
    if (!o || o.type !== "assistant" || o.isSidechain) continue;
    const content = o.message && o.message.content;
    if (!Array.isArray(content)) continue;
    for (const b of content) {
      if (!b || b.type !== "tool_use" || !EDIT_TOOLS.has(String(b.name || ""))) continue;
      const p = b.input && (b.input.file_path || b.input.notebook_path || b.input.path);
      if (typeof p !== "string" || !p || seen.has(p)) continue;
      seen.add(p);
      out.push(p);
    }
  }
  return out;
}

/** `git status --short` lines → { branch, changed: ["M a.py", ...] }. The
 *  caller passes the raw text of `git status --short --branch`. */
export function parseGitStatus(text) {
  const lines = String(text || "")
    .split("\n")
    .filter((l) => l.trim());
  let branch = "";
  const changed = [];
  for (const l of lines) {
    if (l.startsWith("## ")) {
      branch = l.slice(3).split("...")[0].trim();
      continue;
    }
    changed.push(l.trimEnd());
  }
  return { branch, changed };
}

/** An absolute `p` relative to `cwd` when it lies under it (either slash, any
 *  spelling of the directory); anything else as given. */
function short(p, cwd) {
  return (cwd && isAbsolute(String(p)) && pathUnder(String(cwd), p)) || p;
}

/** The line under the title: what this note is and is not. */
export const BOOKMARK_FRAME =
  "(a bookmark of where the previous session stopped — goal, branch, last check, last reply, tree, files. " +
  "Not a source of facts: answer what/where/who-do-I questions with loom_search, not from here.)";

/** The first `n` chars of `s`, and the last: a cut never leaves half of a
 *  surrogate pair. */
const cutEnd = (s, n) => s.slice(0, n).replace(/[\uD800-\uDBFF]$/, "");
const cutStart = (s, n) => s.slice(-n).replace(/^[\uDC00-\uDFFF]/, "");

/** `text` on one line within `max` chars, redacted before the cut: whole, or
 *  its start and its end around an ellipsis. A reply opens with what was done
 *  and closes with what is left, and the next session needs both. */
function headAndTail(text, max, token) {
  const raw = String(text ?? "");
  const flat = (s) => s.replace(/\s+/g, " ").trim();
  const head = flat(redactHead(raw, max, token));
  // A text no longer than a scan reaches comes back from it whole.
  const whole = raw.length <= max + REDACT_MARGIN;
  if (whole && head.length <= max) return head;
  const tail = whole ? head : flat(redactTail(raw, max, token));
  // A redaction can leave nothing of the end: the start alone, then.
  if (!tail) return `${cutEnd(head, max - 1)}…`;
  const half = Math.floor((max - 3) / 2);
  return `${cutEnd(head, half).trimEnd()} … ${cutStart(tail, half).trimStart()}`;
}

/** The block body. Deterministic for the same inputs (the hook dedupes on
 *  a hash of it), bounded to BLOCK_CHAR_LIMIT, plain text the model reads. */
export function buildSessionState({ goal, files, git, check, lastText, cwd, writtenAt, reason }) {
  const when = writtenAt || new Date().toISOString();
  // The note is a bookmark of where the previous session stopped, and the
  // next session's primer loads it first unless that session opens on another
  // branch. Without the frame a model may answer a fact question from the
  // previous turn's reply in this note, without a search, after the fact was
  // edited.
  const top = [`# Session state — written by the ${reason || "Stop"} hook at ${when}`, BOOKMARK_FRAME];
  const token = resolveToken();
  const g = redactHead(goal, GOAL_MAX, token).trim();
  if (g) top.push(`goal: ${g.length > GOAL_MAX ? g.slice(0, GOAL_MAX) + "…" : g}`);
  const st = git || { branch: "", changed: [] };
  const changed = st.changed || [];
  // The tree line stays under the goal: the session-start primer shows the
  // start of a block and reads the branch from this line, to leave the note
  // out of a conversation on another branch.
  if (st.branch || changed.length) {
    const head = st.branch ? `branch: ${st.branch}` : "branch: (unknown)";
    const n = changed.length;
    top.push(n ? `${head} — ${n} uncommitted change${n === 1 ? "" : "s"}` : `${head} — clean tree`);
  }
  const tree = (shown) => {
    if (!changed.length) return [];
    const lines = ["uncommitted:"];
    for (const c of changed.slice(0, shown)) lines.push(`  ${c}`);
    if (changed.length > shown) lines.push(`  … ${changed.length - shown} more`);
    return lines;
  };
  const fs = (files || []).map((p) => short(p, cwd));
  const edited = (shown) => {
    if (!fs.length) return [];
    const names = fs.slice(0, shown);
    if (fs.length > shown) names.push(`… ${fs.length - shown} more`);
    return [`edited this session: ${names.join(", ")}`];
  };
  // `check` comes clipped and redacted from lib/session-brief.mjs (lastCheck).
  if (check) top.push(`last check: ${check}`);
  const last = headAndTail(lastText, LAST_MAX, token);
  if (last) top.push(`last reply (the previous turn's words, not a fact): ${last}`);
  // The check and the reply come before the two lists: the primer cuts a
  // block after about 2,000 characters, and the tree can be read again where
  // the check's result and the reply's end cannot. Over the block's own limit
  // the lists give way a line or a name at a time.
  const render = (status, names) => [...top, ...tree(status), ...edited(names)].join("\n");
  let status = Math.min(changed.length, STATUS_MAX);
  let names = Math.min(fs.length, FILES_MAX);
  let out = render(status, names);
  while (out.length > BLOCK_CHAR_LIMIT && status + names > 0) {
    if (status) status--;
    else names--;
    out = render(status, names);
  }
  return out.length > BLOCK_CHAR_LIMIT ? out.slice(0, BLOCK_CHAR_LIMIT - 1) + "…" : out;
}

/** The branch a note's tree line names; "" when the note has no such line or
 *  the line names no branch a checkout can be compared with: git's words for a
 *  state without one hold a space, the writer's placeholder a bracket, and a
 *  name the server escaped holds an `&`, as does a branch with an `&` of its
 *  own. The tree line is the last line that starts like one and ends as the
 *  writer ends it: the goal above it keeps its line breaks, so a prompt that
 *  quotes a note puts such lines before it. */
export function noteBranch(note) {
  const tree = String(note || "")
    .split("\n")
    .findLast((line) => line.startsWith("branch: "));
  const m = /^branch: ([^\s&()]+) — (?:clean tree|\d+ uncommitted changes?)$/.exec(tree || "");
  return m ? m[1] : "";
}

/** Body for working_memory.set. Agent scope (session_id/run_id default to
 *  "-") so the SAME block is what context.pack loads at the next
 *  SessionStart — after a compaction, a resume, or a new session on the
 *  same project, unless its checkout is on another branch than the note names. */
export function setBody(scope, project, content) {
  return {
    org: scope.org,
    namespace: scope.namespace,
    agent: scope.agent,
    block_key: blockKeyFor(project),
    content: String(content || "").slice(0, BLOCK_CHAR_LIMIT),
    char_limit: BLOCK_CHAR_LIMIT,
  };
}

/** Skip the POST when the note has not changed since the last write (Stop
 *  fires after every assistant turn). The hook compares the hash of the body
 *  WITHOUT its timestamp line, so a turn that changed nothing writes nothing. */
export function stateFingerprint(content) {
  return String(content || "")
    .split("\n")
    .slice(1)
    .join("\n");
}

// --- run scratchpad (opt-in LOOM_PLUGIN_SCRATCHPAD=1) --------
// An agent that re-reads a per-task scratchpad on every step does measurably
// better than one without it. The session note above is the "where was I"
// for the NEXT session; the scratchpad is the running log of what THIS run
// concluded, turn by turn, appended at run scope (run_id = cc-<session_id>)
// so memory.search / memory.ask / context.pack calls that carry the run_id
// read it back. One working_memory.append per turn is the cost — hence opt-in.

export const SCRATCHPAD_BLOCK = "scratchpad";
export const SCRATCHPAD_LINE_MAX = 240;
export const SCRATCHPAD_CHAR_LIMIT = 4000;

/** The turn's one-line conclusion: the last assistant text collapsed to one
 *  line, cut at the first sentence end past 40 chars or at the cap. */
export function turnConclusion(lastText, max = SCRATCHPAD_LINE_MAX) {
  const t = String(lastText || "")
    .replace(/\s+/g, " ")
    .trim();
  if (!t) return "";
  const m = t.slice(40).match(/[.!?](\s|$)/);
  const cut = m ? 40 + m.index + 1 : t.length;
  const line = t.slice(0, Math.min(cut, max)).trim();
  return line.length < t.length && line.length >= max ? line.slice(0, max - 1) + "…" : line;
}

/** Body for working_memory.append at run scope: agent identity, run axis
 *  set, session/user left at "-" like the session note, so a context.pack or
 *  memory.ask that names only the run_id finds both. */
export function scratchpadAppendBody(scope, runId, line, writtenAt) {
  const when = (writtenAt || new Date().toISOString()).slice(11, 16);
  return {
    org: scope.org,
    namespace: scope.namespace,
    agent: scope.agent,
    run_id: String(runId || "-"),
    block_key: SCRATCHPAD_BLOCK,
    addition: `- ${when}Z ${redactHead(line, SCRATCHPAD_LINE_MAX).slice(0, SCRATCHPAD_LINE_MAX)}`,
    separator: "\n",
  };
}
