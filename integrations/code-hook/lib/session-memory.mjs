// Helpers for the loom-session-memory hook (unit-tested; `changedFiles`,
// `changeCommit`, `gitBeside` and `gitExitBeside` ask git and the file system, the rest do no I/O).
//
// A Claude Code session ends and nothing had asked loom to remember it: the
// conversation hook appends turns to the conversation plane, which a
// namespace records only when its owner turned recording on (fail-closed),
// and the run ledger says the session ended, not what it learned. This hook hands the
// transcript's real turns to memory.set_from_messages(defer=true) in windows,
// each the turns since the one before: before a compaction, at a Stop that
// `stopHandsOff` takes, and at SessionEnd. The server extracts the facts,
// writes the session summary, judges the outcome and, later, distils the
// reflections. The turns it sends are kept as the facts' source evidence,
// whether or not recording is on.

const MAX_TURNS = 200; // last N real turns of a window
// Turns before a window that ride as `last_messages`: what the server takes.
const MAX_CONTEXT_TURNS = 20;
const MAX_MESSAGE_CHARS = 6000; // per turn
const MAX_TOTAL_CHARS = 120000; // the whole payload's message text
const MIN_TURNS = 2; // one prompt and one reply, or nothing to remember
// The longest msg_id the server takes on a message (`_Message.msg_id`): a longer one would
// refuse the whole capture, so it is left off and the turn's evidence links its session only.
const MSG_ID_MAX = 200;
// A session with less user and assistant text than this is not sent: the
// extraction call's fixed prompt outweighs what it can yield. UTF-8 bytes, not
// string units, so Japanese or Chinese text is not counted at a third of its size.
const MIN_TEXT_BYTES = 40;
// What the session's own Loom tool calls said and heard.
const ECHO_MAX_VALUES = 80; // strings handed to the extractor
const ECHO_MAX_CHARS = 8000; // per string (a context pack's procedures sit past 4K)
const ECHO_MAX_TOTAL = 80000; // all of them together
const ECHO_MIN_CHARS = 8; // shorter args ("alice", "5") say nothing
const LOOM_TOOL_RE = /(?:^|__)loom_[a-z_]+$/;
// What the session ASKED is not something a tool persisted or served: a
// search query, a question, a grep pattern stay the user's own words (a fact
// restating one is judged by the narration rules, not as an echo).
const ASK_FIELDS = new Set([
  "query",
  "question",
  "pattern",
  "situation",
  "name",
  "symbol",
  "path",
  "paths",
  "locations",
  "text",
]);

/** Real {role, content, timestamp} turns from transcript JSONL objects:
 *  user prompts (string content, or an array when an image was pasted — it
 *  becomes a "[image: …]" placeholder), each read without the client blocks
 *  that open it, such as an IDE's open-file block (`userRowText`); tool
 *  results are skipped unless a tool returned an image, which leaves one
 *  `tool` placeholder turn; a row whose text still starts with "<" is the
 *  client's and skipped. Assistant text blocks joined. Sidechains skipped, and
 *  a hook's feedback (a row the client wrote itself, `isMeta`, that starts
 *  "<event> hook feedback:"), which the user did not say. Another `isMeta` row
 *  is kept: the body of a slash command or a skill the user invoked is one,
 *  and can be the session's only prompt. */
import { execFile } from "node:child_process";
import { existsSync, statSync } from "node:fs";
import { join, resolve } from "node:path";

import { hookClient } from "./hook-client.mjs";
import {
  DIFF_ARGS,
  contentText,
  git,
  gitToplevel,
  hookLine,
  pathUnder,
  redactHead,
  redactSecrets,
  resolveToken,
  toolImageTurn,
  userRowText,
} from "./loom-client.mjs";
import { lineTags } from "./line-of-work.mjs";
import { sessionRunId } from "./run-hook.mjs";

const MAX_CHANGED_FILES = 50; // a session that changed more reports none
// Per changed file, and of each name: what the server takes and a fix record states.
const MAX_DEFINITIONS = 4;
const MAX_DEFINITION_CHARS = 120;
const HOOK_FEEDBACK_RE = /^[\w:]+ hook feedback:/;
// A line that opens a definition, and its name: the keyword after any modifiers, a
// Go receiver, the name, then what a definition goes on with: nothing, a bracket,
// `:`, `=` or a word such as `extends` (`class Request:`, `export async function
// load(`, `func (s *Server) Handle(`, `pub(crate) fn parse(`, `type Row struct {`).
// A line without such a keyword names none (an import list, an assignment, a C
// function), and neither does a sentence that starts with one ("class of 2020").
// It is read only in a file of a language those keywords are of (DEFINITION_FILE_RE):
// a line of a document or of configuration can have the same shape ("type error:
// the value is null" in a README). The list errs short: a code file left out is
// listed without its definitions.
const DEFINITION_FILE_RE =
  /\.(?:py|pyi|pyw|js|jsx|mjs|cjs|ts|tsx|mts|cts|go|rs|java|kt|kts|scala|swift|rb|php|cs|c|cc|cpp|cxx|h|hh|hpp|hxx)$/i;
const DEFINITION_RE =
  /^\s*(?:(?:export|default|public|private|protected|internal|static|final|abstract|async|unsafe|const|inline|virtual|override|open|sealed|partial|data|pub(?:\([^)]*\))?)\s+)*(?:class|def|function\*?|func|fun|fn|interface|struct|trait|impl|enum|module|object|type|namespace)\s+(?:\([^)]*\)\s*)?(?:self\.)?([A-Za-z_$][\w$]*)\s*(?:$|[(:{<=[]|(?:extends|implements|where|for|struct|interface)\b)/;

/** The definitions a unified diff shows changed, a Map by path as the diff names
 *  it (`+++ b/<path>`; a Map, because a path can be `constructor`): for each hunk
 *  the definition git prints after its second `@@`, and each definition line among
 *  the hunk's added lines. Only a file DEFINITION_FILE_RE names has any. A removed
 *  definition line names nothing: the definition is gone. A hunk whose first
 *  changed line opens a definition is not inside the one above it, so that one
 *  is left out. Git prints the nearest line above the change that starts in the
 *  first column, so a change inside a method is named by its class, and a change
 *  to module-level code below a function by that function. Names only, at most
 *  MAX_DEFINITIONS per file. Exported for tests. */
export function changedDefinitions(diff) {
  const out = new Map();
  let names = null;
  let header = true; // between `diff --git` and the file's first hunk
  let pending = "";
  const add = (line) => {
    const found = DEFINITION_RE.exec(line);
    if (found && names && names.size < MAX_DEFINITIONS) names.add(found[1].slice(0, MAX_DEFINITION_CHARS));
    return Boolean(found);
  };
  for (const line of String(diff || "").split("\n")) {
    if (line.startsWith("diff --git ")) {
      header = true;
      names = null;
      continue;
    }
    if (header) {
      // The file as it is now. A deleted one (`+++ /dev/null`), a path git quotes
      // and a file that is not code name nothing.
      if (line.startsWith("+++ b/") && DEFINITION_FILE_RE.test(line)) {
        names = new Set();
        out.set(line.slice(6), names);
      }
      if (!line.startsWith("@@ ")) continue;
      header = false;
    }
    const hunk = /^@@ [^@]*@@ ?(.*)$/.exec(line);
    if (hunk) {
      pending = hunk[1];
    } else if (/^[+-]/.test(line)) {
      // The first changed line of the hunk settles whether the one above holds it.
      const opens = line[0] === "+" ? add(line.slice(1)) : DEFINITION_RE.test(line.slice(1));
      if (!opens && pending) add(pending);
      pending = "";
    }
  }
  return new Map([...out].map(([path, set]) => [path, [...set]]));
}

/** The files of the checkout at `cwd` that differ from their state when the
 *  session began (`since`, epoch ms), each with the time it was last written:
 *  what git names changed against the newest commit made before the session
 *  (so what the session committed counts too) and the untracked files git
 *  does not ignore, without the ones last written before the session (a tree
 *  left dirty before it); a file a pull or a branch switch rewrote during
 *  the session is among them. Paths and times, never content: the server reads
 *  from them which files a session changed, whatever tool wrote them, and
 *  whether its tests ran after the last write. null when that is not known:
 *  no start time, no checkout, no commit older than the session, a git call
 *  that failed or ran out of time, a changed file with no time (a deleted
 *  one), more than MAX_CHANGED_FILES of them, a changed entry that is a
 *  folder (another repository inside the checkout, which git names and does
 *  not look into), or an edit-tool call of the session (`edited`) on a file
 *  this list would leave out: one outside the checkout, one git ignores, one
 *  of another repository inside it. The server then reads the session's
 *  edit-tool calls instead. */
export function changedFiles(cwd, since, edited = []) {
  const root = since ? gitToplevel(cwd) : "";
  const wrote = root ? edited.map((p) => pathUnder(root, resolve(String(cwd), String(p)))) : [null];
  if (wrote.includes(null)) return null;
  const ask = (args) => git(args, root, { timeoutMs: 1000, raw: true, fallback: null });
  // The edit tool's files that are still there are each a file git lists here,
  // tracked or untracked: an ignored one and one in a nested repository are not.
  const kept = wrote.filter((rel) => existsSync(join(root, rel)));
  const known = kept.length
    ? ask(["--literal-pathspecs", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", ...kept])
    : "";
  if (known === null || kept.some((rel) => !known.split("\0").includes(rel))) return null;
  const base = (ask(["rev-list", "-1", `--before=${Math.floor(since / 1000)}`, "HEAD"]) || "").trim();
  // The untracked files are asked for only once the changed ones are known.
  const tracked = base ? ask(["diff", "--name-only", "-z", base]) : null;
  const untracked = tracked === null ? null : ask(["ls-files", "-z", "--others", "--exclude-standard"]);
  if (untracked === null) return null;
  // Where the change is, when git can say: a diff that fails or runs out of time
  // leaves the files named without their definitions. The diff is against that
  // commit, not the tree as the session found it, which nothing kept: a file left
  // dirty before the session that the session wrote again names the definitions
  // of both changes.
  // DIFF_ARGS: the user's diff settings change neither the `+++ b/<path>` lines the
  // names are read under nor the hunks, and no program of theirs is run.
  const named = changedDefinitions(tracked ? ask(["diff", "-U0", ...DIFF_ARGS, base]) : "");
  const token = resolveToken();
  const out = [];
  for (const rel of new Set(`${tracked}\0${untracked}`.split("\0").filter(Boolean))) {
    let file;
    try {
      file = statSync(join(root, rel));
    } catch {
      return null;
    }
    if (file.mtimeMs < since) continue;
    if (file.isDirectory() || out.length >= MAX_CHANGED_FILES) return null;
    const definitions = (named.get(rel) ?? []).map((name) => redactHead(name, MAX_DEFINITION_CHARS, token));
    out.push({
      path: redactHead(rel, 1024, token),
      modified_at: new Date(file.mtimeMs).toISOString(),
      ...(definitions.length ? { definitions } : {}),
    });
  }
  return out;
}

/** One git call's stdout, asked without holding the process: the event's
 *  other scripts run in it, and one of them closes the run within a second.
 *  null when git fails, does not answer within `timeoutMs` or writes more
 *  than `maxBuffer` bytes. */
export const gitBeside = (args, cwd, { timeoutMs = 1000, maxBuffer = 1024 * 1024 } = {}) =>
  new Promise((done) => {
    const opts = { cwd, encoding: "utf8", timeout: timeoutMs, maxBuffer, windowsHide: true };
    execFile("git", args, opts, (failed, stdout) => done(failed ? null : stdout));
  });

/** One git call's exit code and stdout, asked as gitBeside asks: {code: 0,
 *  stdout} when it succeeds, the exit code and "" when git exits non-zero,
 *  and code null when it does not start, does not finish within `timeoutMs`
 *  or writes more than `maxBuffer` bytes. */
export const gitExitBeside = (args, cwd, { timeoutMs = 1000, maxBuffer = 1024 * 1024 } = {}) =>
  new Promise((done) => {
    const opts = { cwd, encoding: "utf8", timeout: timeoutMs, maxBuffer, windowsHide: true };
    execFile("git", args, opts, (failed, stdout) => {
      if (!failed) return done({ code: 0, stdout });
      const exited = typeof failed.code === "number" && !failed.killed;
      done({ code: exited ? failed.code : null, stdout: "" });
    });
  });

/** The commit that holds what the session changed, when the checkout at `cwd`
 *  shows that one does: HEAD, when its history holds a commit made since the
 *  session began (`since`, epoch ms) that touches every file the session's
 *  edit tool wrote (`edited`, as the tool was given them), and nothing in the
 *  checkout is modified or untracked (untracked files are asked for whatever
 *  `status.showUntrackedFiles` says). A clean checkout and a new HEAD alone
 *  do not show it: a session that commits on one branch and then checks out
 *  a newer one ends on a commit that lacks its change. "" otherwise: no
 *  edit-tool call, one on a file outside the checkout, a change spread over
 *  commits of which none touches every file, and when git does not answer in
 *  time. The capture carries the commit as a `change:<commit>` tag, and a
 *  later session in a checkout that holds it is not told, as a present fact,
 *  what the code was before it. */
export async function changeCommit(cwd, since, edited = []) {
  const root = since ? gitToplevel(cwd) : "";
  const wrote = root ? edited.map((p) => pathUnder(root, resolve(String(cwd), String(p)))) : [];
  if (!wrote.length || wrote.includes(null)) return "";
  const began = `--since=${Math.floor(since / 1000)}`;
  const [status, head, log] = await Promise.all([
    gitBeside(["status", "--porcelain", "-z", "--untracked-files=normal"], root),
    gitBeside(["rev-parse", "--verify", "HEAD"], root),
    // One \x01 for each commit, then the files of `wrote` it touches.
    gitBeside(
      ["--literal-pathspecs", "log", began, "--format=%x01", "--name-only", "-z", "HEAD", "--", ...wrote],
      root,
    ),
  ]);
  if (status !== "" || !/^[0-9a-f]{40}(?:[0-9a-f]{24})?\n$/.test(head || "")) return "";
  const holds = (log || "").split("\x01").some((commit) => {
    const touched = new Set(commit.split("\0").map((name) => name.replace(/^\n+/, "")));
    return wrote.every((rel) => touched.has(rel));
  });
  return holds ? head.trim() : "";
}

/** Whether `objs` hold a row of the shape `transcriptTurns` reads, whatever
 *  it says: a transcript in a client's own shape holds none, and that
 *  session's turns are read from the turn journal. */
export function readsAsTranscript(objs) {
  return (objs || []).some((o) => o && (o.type === "user" || o.type === "assistant") && o.message);
}

export function transcriptTurns(objs) {
  const out = [];
  for (const o of objs || []) {
    if (!o || o.isSidechain) continue;
    const msg = o.message;
    if (!msg) continue;
    const ts = typeof o.timestamp === "string" ? o.timestamp : "";
    // The row's uuid is the turn's msg_id in Conversations (loom-conversation.mjs), so the
    // evidence row of a captured turn opens that turn.
    const id = typeof o.uuid === "string" && o.uuid ? { msg_id: o.uuid } : {};
    if (o.type === "user") {
      if (Array.isArray(msg.content) && msg.content.some((b) => b && b.type === "tool_result")) {
        const img = toolImageTurn(msg.content);
        if (img) out.push({ ...img, timestamp: ts, ...id });
        continue;
      }
      const content = userRowText(o);
      if (!content || content.startsWith("<")) continue;
      if (o.isMeta && HOOK_FEEDBACK_RE.test(content)) continue;
      out.push({ role: "user", content, timestamp: ts, ...id });
      continue;
    }
    if (o.type === "assistant" && Array.isArray(msg.content)) {
      const text = contentText(msg.content).trim();
      if (text) out.push({ role: "assistant", content: text, timestamp: ts, ...id });
    }
  }
  return out;
}

/** A result's structuredContent as parseable JSON strings,
 *  each under ECHO_MAX_CHARS — the whole object when it fits, else one piece
 *  per row of each top-level list (a cut JSON string parses to nothing on
 *  the server, and its rows would never be compared). [] when absent. */
export function structuredPieces(sc) {
  if (!sc || typeof sc !== "object") return [];
  const whole = JSON.stringify(sc);
  if (whole.length <= ECHO_MAX_CHARS) return [whole];
  const out = [];
  const rest = {};
  for (const [k, v] of Object.entries(sc)) {
    if (Array.isArray(v)) for (const row of v) out.push(JSON.stringify({ [k]: [row] }));
    else rest[k] = v;
  }
  const r = JSON.stringify(rest);
  if (r !== "{}") out.push(r);
  return out.filter((x) => x.length <= ECHO_MAX_CHARS);
}

/** The text the session's own Loom tool calls carried — every
 *  string argument of a `loom_*` tool_use (the value it wrote, the query it
 *  asked, the title it saved) and every result it got back. The extractor
 *  drops a fact that restates any of
 *  them: the tool already persisted or served that truth, and a re-extracted
 *  copy can only duplicate it or, after a later update in the same session,
 *  contradict it ("I prefer squash merges" written back after the key moved
 *  to rebase). Claude Code transcript shape; anything else yields nothing. */
export function sessionToolEchoes(objs) {
  const values = [];
  const loomIds = new Set();
  // Redact before the cut, so a clipped secret cannot slip past its pattern.
  const token = resolveToken();
  const push = (text) => {
    const t = redactHead(text, ECHO_MAX_CHARS, token).trim();
    if (t.length >= ECHO_MIN_CHARS) values.push(t.slice(0, ECHO_MAX_CHARS));
  };
  const walkArgs = (v, depth = 0) => {
    if (depth > 4 || v == null) return;
    if (typeof v === "string") return push(v);
    if (Array.isArray(v)) return v.forEach((x) => walkArgs(x, depth + 1));
    if (typeof v === "object") {
      for (const [k, x] of Object.entries(v)) {
        if (depth === 0 && ASK_FIELDS.has(k)) continue;
        walkArgs(x, depth + 1);
      }
    }
  };
  for (const o of objs || []) {
    // A Codex rollout records each MCP call as one
    // `item_completed` event (`McpToolCall`: tool, arguments, result) — the
    // Claude Code tool_use/tool_result pair below never matches it.
    const item =
      o && o.type === "event_msg" && o.payload && o.payload.type === "item_completed" ? o.payload.item : null;
    if (item && item.type === "McpToolCall" && (item.server === "loom" || LOOM_TOOL_RE.test(String(item.tool || "")))) {
      walkArgs(item.arguments);
      const r = item.result;
      // A Codex result's text block can be a pointer
      // ("Result in structuredContent.") and the answer rides structuredContent
      // alone — read that, or the echo check compares facts against the pointer.
      const pieces = structuredPieces(r && typeof r === "object" ? r.structuredContent : null);
      const text = pieces.length
        ? pieces.join("\n")
        : typeof r === "string"
          ? r
          : r && Array.isArray(r.content)
            ? contentText(r.content)
            : "";
      if (pieces.length) pieces.forEach(push);
      else push(text);
      continue;
    }
    const content = o && o.message && Array.isArray(o.message.content) ? o.message.content : [];
    for (const b of content) {
      if (!b || typeof b !== "object") continue;
      if (b.type === "tool_use" && LOOM_TOOL_RE.test(String(b.name || ""))) {
        loomIds.add(b.id);
        walkArgs(b.input);
      } else if (b.type === "tool_result" && loomIds.has(b.tool_use_id)) {
        const text = typeof b.content === "string" ? b.content : contentText(b.content);
        push(text);
      }
    }
  }
  const out = [];
  let total = 0;
  for (const v of [...new Set(values)]) {
    if (out.length >= ECHO_MAX_VALUES || total + v.length > ECHO_MAX_TOTAL) break;
    out.push(v);
    total += v.length;
  }
  return { values: out };
}

function clip(text, max) {
  const s = String(text || "");
  return s.length <= max ? s : s.slice(0, max - 14).trimEnd() + "\n…[truncated]";
}

/** UTF-8 bytes of the text in a turn. A line that is an image placeholder
 *  (blockText) is a pointer, not text, so it is not counted. */
function textBytes(content) {
  const lines = String(content || "").split("\n");
  return Buffer.byteLength(lines.filter((l) => !/^\[image: .*\]$/.test(l)).join("\n"));
}

/** Whether a Stop hands the turns after the cursor to extraction: `everyTurns`
 *  or more user and assistant turns follow it, or at least MIN_TURNS do and the
 *  last hand-off (`since`, epoch ms) is `idleMinutes` or more old. A rule set
 *  to 0 is off, and the time rule is too when `since` is not known. */
export function stopHandsOff(turns, { everyTurns, idleMinutes, since, now = Date.now() }) {
  const said = (turns || []).filter((t) => t.role === "user" || t.role === "assistant").length;
  if (everyTurns > 0 && said >= everyTurns) return true;
  return idleMinutes > 0 && said >= MIN_TURNS && Number.isFinite(since) && now - since >= idleMinutes * 60000;
}

/** The tags a capture of this session carries: its client's, its scope's and
 *  its line of work's (`line`, else the hook's: lib/line-of-work.mjs), so a
 *  fact the user tied to this branch or session is stored with the branch and
 *  lineage it applies to. A line value a redaction would change is left out. */
export function captureTags(scope, payload, { line = hookLine(payload), token = resolveToken() } = {}) {
  return [`source:${hookClient()}`, ...(scope.tags || []), ...lineTags(line, (v) => redactSecrets(v, token))];
}

/** Body for memory.set_from_messages for one window of a session (`turns`),
 *  or null when the window holds fewer than MIN_TURNS real turns, no user
 *  prompt, or under MIN_TEXT_BYTES of user and assistant text. The tail of
 *  the window is kept (the latest turns carry the outcome), each turn and the
 *  whole payload bounded. The last MAX_CONTEXT_TURNS turns before the window
 *  (`opts.before`) ride as `last_messages`: read, not extracted again, so a
 *  reference to an earlier turn resolves. `defer: true` so the hook returns as
 *  soon as the request is queued; the extraction worker does the model work.
 *  The tags are `captureTags`, with `opts.line` for the line. `opts.review` holds
 *  capture review's fields (`captureFields` in lib/capture-review.mjs), sent
 *  as they are. `opts.declaration` (`captureDeclaration`) asks the server to
 *  count the user's corrections, and only with it go `opts.servedKeys`, the
 *  keys the session was served. */
export function sessionMemoryBody(scope, payload, turns, opts = {}) {
  const maxTurns = opts.maxTurns || MAX_TURNS;
  const maxTotal = opts.maxTotalChars || MAX_TOTAL_CHARS;
  const sessionId = String(payload.session_id || "").trim();
  if (!sessionId) return null;
  let tail = (turns || []).slice(-maxTurns);
  if (!tail.some((t) => t.role === "user") || tail.length < MIN_TURNS) return null;
  const said = tail.filter((t) => t.role === "user" || t.role === "assistant");
  if (said.reduce((n, t) => n + textBytes(t.content), 0) < MIN_TEXT_BYTES) return null;
  // Bound the total from the newest turn backwards: drop the oldest turns
  // until the payload fits, never the latest.
  // Redact each captured turn (transcript or journal) before it is clipped and sent.
  const maxChars = opts.maxMessageChars || MAX_MESSAGE_CHARS;
  const token = resolveToken();
  const bounded = (t) => ({ ...t, content: clip(redactHead(t.content, maxChars, token), maxChars) });
  const clipped = tail.map(bounded);
  let total = clipped.reduce((n, t) => n + t.content.length, 0);
  let start = 0;
  while (total > maxTotal && clipped.length - start > MIN_TURNS) {
    total -= clipped[start].content.length;
    start += 1;
  }
  tail = clipped.slice(start);
  if (!tail.some((t) => t.role === "user")) return null;
  const message = (t) => {
    const m = { role: t.role, content: t.content };
    if (t.timestamp) m.timestamp = t.timestamp;
    if (t.msg_id && t.msg_id.length <= MSG_ID_MAX) m.msg_id = t.msg_id;
    return m;
  };
  const messages = tail.map(message);
  const context = (opts.before || []).slice(-MAX_CONTEXT_TURNS).map(bounded).map(message);
  const endedAt = payload.ended_at || opts.now || new Date().toISOString();
  return {
    org: scope.org,
    namespace: scope.namespace,
    agent: scope.agent,
    session_id: sessionId,
    run_id: sessionRunId(sessionId),
    messages,
    ...(context.length ? { last_messages: context } : {}),
    extra_tags: captureTags(scope, payload, { line: opts.line, token }),
    observation_date: String(endedAt).slice(0, 10),
    defer: true,
    // The text this session's Loom calls carried: restating it is an echo.
    ...(opts.echoes && opts.echoes.values && opts.echoes.values.length ? { session_values: opts.echoes.values } : {}),
    ...opts.review,
    // `count_user_corrections` (lib/user-corrections.mjs), and with it the keys
    // the session was served, first served first: what a correction may name.
    ...declared(opts),
  };
}

const MAX_SERVED_KEYS = 200;
const MAX_KEY_CHARS = 200;

/** The capture's declaration with the served keys it reads; {} for none. */
function declared({ declaration, servedKeys } = {}) {
  if (!declaration || declaration.count_user_corrections !== true) return {};
  const keys = (servedKeys || []).map(String).filter((k) => k && k.length <= MAX_KEY_CHARS);
  return { ...declaration, ...(keys.length ? { served_keys: keys.slice(0, MAX_SERVED_KEYS) } : {}) };
}
