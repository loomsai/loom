// Helpers for the loom-file-context hook (unit-tested).
//
// The hook fires after a local read of a file (Read, a one-file Grep, a shell
// read or one-file grep) and before Edit/Write/MultiEdit/NotebookEdit, asks
// Loom what it knows about the file (`memory.for_file`), then injects the
// rendered block as additionalContext. These helpers decide WHICH paths to ask
// about and WHETHER to ask again — the same file read or edited ten times in a
// session should cost one lookup, not ten — and WHICH rows of an answer the
// session is given: a record it was handed already, whole with a prompt or as
// the same line in another file's block, is not printed again.

import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import {
  FILE_TOOLS,
  git,
  patchFiles,
  patchText,
  pathUnder,
  repoHeader,
  repoIdentity,
  shuntCachePath,
} from "./loom-client.mjs";
import { recalledDataBlock } from "./prompt-recall.mjs";
import { sessionRunId } from "./run-hook.mjs";
import { commandText, normalizeToolName, parseBashBulkSegments } from "./shell-command.mjs";
import { readJsonFile, readSessionState, removeFile, tmpStatePath, writeSessionState } from "./tmp-state.mjs";

/** The session state the hook keeps: {seen: {[key]: ts}, held: {[key]: ts},
 *  reads, unanswered}. `seen` are the files asked about, each under seenKey;
 *  `held` are the records handed whole with a prompt, each under seenKey, and
 *  the lines handed in a file's block, each under heldLine; the counts are the
 *  read lookups started and those the server did not answer. */
export const FILE_CONTEXT_STATE = "file-context";

/** The paths a file-editing tool call names its target files by, each once,
 *  or [] when the call has none: Codex edits through one patch tool, which may
 *  name several files, and one file in two spellings (the caller resolves
 *  them). */
export function targetPaths(toolName, toolInput) {
  if (!FILE_TOOLS.has(String(toolName || ""))) return [];
  if (String(toolName) === "apply_patch") return [...new Set(patchFiles(patchText(toolInput)))];
  const ti = toolInput || {};
  const p = ti.file_path || ti.notebook_path || ti.path || "";
  return typeof p === "string" && p.trim() ? [p.trim()] : [];
}

/** The first target file of a file-editing tool call, or "" when it has none. */
export const targetPath = (toolName, toolInput) => targetPaths(toolName, toolInput)[0] || "";

/**
 * Repo-relative form of `filePath` when it lies under `root`; otherwise the
 * bare filename (Loom matches either). Never returns "" for a non-empty input.
 */
export function relativeForLookup(root, filePath, cwd) {
  if (!filePath) return "";
  const abs = path.isAbsolute(filePath) ? filePath : path.resolve(cwd || process.cwd(), filePath);
  const rel = pathUnder(root, abs);
  if (rel) return rel;
  return path.basename(abs);
}

// --- reads ---------------------------------------------------
// A session reads far more files than it edits, and `memory.for_file` scans the
// namespace, so the lookups a read starts are bounded three ways: per call, per
// session, and by a server that stops answering.

/** Files of one call that are looked up; a shell command can read more. */
export const READ_FILES_PER_CALL = 3;
/** Lookups reads start in one session; past it a file's memory arrives at its edit. */
export const READ_LOOKUPS_PER_SESSION = 40;
/** Unanswered lookups after which reads start no more in the session. */
export const READ_UNANSWERED_PER_SESSION = 3;
/** How long a read's result waits for the lookups it started. */
export const READ_LOOKUP_TIMEOUT_MS = 1000;

/**
 * The files a finished tool call read, as absolute paths in the call's order:
 * Read's file, Grep's path, and in a shell command each file read whole or by
 * a line range (`cat`, `sed -n 'A,Bp'`, `head`, `tail`, `awk` NR ranges) or
 * searched by name (`grep pattern file`), as lib/shell-command.mjs parses them.
 * A path may be a directory or missing: the caller keeps regular files. A
 * command the parser cannot follow reads nothing here.
 */
export function readPaths(toolName, toolInput, cwd) {
  const tool = normalizeToolName(toolName);
  const ti = toolInput && typeof toolInput === "object" ? toolInput : {};
  const found = [];
  if (tool === "Read") found.push([cwd, ti.file_path]);
  else if (tool === "Grep") found.push([cwd, ti.path]);
  else if (tool === "Bash") {
    for (const seg of parseBashBulkSegments(commandText(ti))) {
      const dir = path.resolve(cwd, seg.cwd || ".");
      for (const f of seg.kind === "read" ? [seg.file] : seg.files || [seg.dir]) found.push([dir, f]);
    }
  }
  const paths = found
    .filter(([, f]) => typeof f === "string" && f.trim())
    .map(([dir, f]) => path.resolve(dir, f.trim()));
  return [...new Set(paths)];
}

/**
 * The state key of a file, its path on disk (so a seen file needs no git call
 * to recognise), or of a record (recordId), under the subagent's id when the
 * call came from one (`agent_id`, absent on the main thread). A subagent's
 * read puts the block in the subagent's context, so it must not use up the
 * main agent's.
 */
export function seenKey(agentId, abs) {
  const agent = typeof agentId === "string" ? agentId.trim() : "";
  return agent ? `${agent}\n${abs}` : abs;
}

/** How many more lookups reads may start in a session with this state. */
export function readLookupsLeft(state) {
  const s = state || {};
  if (Number(s.unanswered || 0) >= READ_UNANSWERED_PER_SESSION) return 0;
  return Math.max(0, READ_LOOKUPS_PER_SESSION - Number(s.reads || 0));
}

/**
 * Session cache policy: inject once per (session, key) within `ttlMs`; a
 * read passes Infinity, so a key seen at all is never asked about again.
 * `cache` is the session's state, {seen: {[key]: ts}, …}; returns {inject:
 * boolean, cache: the state with the key marked}.
 */
export function decideInject(cache, key, now, ttlMs) {
  const state = cache && typeof cache === "object" ? cache : {};
  const seen = state.seen && typeof state.seen === "object" ? state.seen : {};
  const last = Number(seen[key] || 0);
  if (last && now - last < ttlMs) return { inject: false, cache: { ...state, seen } };
  return { inject: true, cache: { ...state, seen: newest({ ...seen, [key]: now }) } };
}

/** `marks` ({[key]: ts}) cut to its 500 newest, so a long session cannot grow
 *  the tmp file without limit. */
function newest(marks) {
  const keys = Object.keys(marks);
  if (keys.length > 500) {
    keys
      .sort((a, b) => marks[a] - marks[b])
      .slice(0, keys.length - 500)
      .forEach((k) => delete marks[k]);
  }
  return marks;
}

// --- the records a session holds -----------------------------
// A record is one fact wherever it is linked: a session that was handed it
// whole with a prompt is not handed it again at a file it is linked to. A row
// of a file's block is that file's line of the record: it carries the state of
// the record's code there, and a fix's line names that file's definitions. So a
// line handed in one block is left out of the next file's block only where the
// record reads the same there. `held` lists both like `seen` lists files, and
// a compaction forgets them all.

/** What a record is held under: its namespace and key, as a `memory:` citation
 *  of the prompt recall names it. A namespace holds no `/`. */
export const recordId = (namespace, memoryKey) => `${namespace}/${memoryKey}`;

/** What a line handed in a block is held under: its record's key (seenKey of
 *  its recordId) and a digest of the line, so the state keeps no memory text. */
export const heldLine = (key, line) => `${key}\n${createHash("sha256").update(line).digest("hex").slice(0, 16)}`;

/** Whether `marks` ({[key]: ts}) marks `key` within `ttlMs` of `now`. */
export function markedWithin(marks, key, now, ttlMs) {
  const last = Number(marks?.[key] || 0);
  return Boolean(last) && now - last < ttlMs;
}

/** `marks` ({[key]: ts}) with `keys` marked at `now`, cut to its 500 newest. */
export function withMarks(marks, keys, now) {
  const out = marks && typeof marks === "object" ? { ...marks } : {};
  for (const key of keys) out[key] = now;
  return newest(out);
}

/** Whether the session was handed what is under `key` (seenKey of a recordId,
 *  or heldLine) within `ttlMs`: a read passes Infinity, an edit its window, as
 *  decideInject is asked about a file. */
export function holdsRecord(state, key, now, ttlMs) {
  return markedWithin(state?.held, key, now, ttlMs);
}

/** `state` with what is under `keys` held from `now`. */
export function withHeld(state, keys, now) {
  const base = state && typeof state === "object" ? state : {};
  return { ...base, held: withMarks(base.held, keys, now) };
}

const MEMORY_CITE = "memory:";

/**
 * Keep the records a recall handed the main thread, or the subagent `agentId`,
 * whole: `citations` are the recall's for them (renderRecall's `whole`), and a
 * `memory:<namespace>/<key>` one names its record as recordId does. A citation
 * that also names the record's source (`…#<source>`) matches no row, and a
 * decision or a procedure is another rendering of its row: those are still
 * printed at their file.
 */
export function holdPromptRecords(sessionId, citations, { agentId = "", now = Date.now() } = {}) {
  const keys = citations
    .filter((cite) => typeof cite === "string" && cite.startsWith(MEMORY_CITE))
    .map((cite) => seenKey(agentId, cite.slice(MEMORY_CITE.length)));
  if (!keys.length) return;
  const state = readSessionState(FILE_CONTEXT_STATE, sessionId);
  writeSessionState(FILE_CONTEXT_STATE, sessionId, withHeld(state, keys, now));
}

// --- one lookup of a file at a time --------------------------
// Two tool calls of one turn can read the same file, and each has its own
// hook: the mark that a file is seen is written after its lookup, so both
// would ask and both would hand the block. The lookup is taken with an
// exclusive create, which one of them wins; the other adds nothing.

/** A claim this old was left by a hook the host ended during its lookup: one
 *  that exits by itself gives its claim back (the hook's releaseOnce). */
export const CLAIM_STALE_MS = 10 * 1000;

const claimPath = (sessionId, key, tmp) =>
  tmpStatePath("file-context-claim", `${sessionId || "nosession"}\n${key}`, { ext: "", ...(tmp ? { tmp } : {}) });

/** Take the lookup of `key` (seenKey of a file) in the session: false while
 *  another hook holds it. A claim left behind (CLAIM_STALE_MS) is replaced.
 *  Where tmp cannot hold one, or the name is not a file of this user's, the
 *  lookup goes on unclaimed, as a hook with no state asks every time. */
export function claimLookup(sessionId, key, { now = Date.now(), tmp } = {}) {
  const file = claimPath(sessionId, key, tmp);
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      // An exclusive create follows no link and replaces no file.
      fs.closeSync(fs.openSync(file, "wx", 0o600));
      return true;
    } catch (e) {
      if (!e || e.code !== "EEXIST") return true;
      let claim;
      try {
        claim = fs.lstatSync(file);
      } catch {
        continue; // released in between
      }
      const ours = claim.isFile() && (typeof process.getuid !== "function" || claim.uid === process.getuid());
      if (!ours) return true;
      if (now - claim.mtimeMs <= CLAIM_STALE_MS) return false;
      removeFile(file);
    }
  }
  return false;
}

/** Give the lookup of `key` back: after its answer is kept, or when none came. */
export function releaseLookup(sessionId, key, { tmp } = {}) {
  removeFile(claimPath(sessionId, key, tmp));
}

// What a row's line says of its code (code_change.lead on the server).
const CODE_STATE_MARK = " (code_state=";

// The server's footer lines (render_block in server/memory/app/for_file.py): the
// removal line last, and the left-out lines right before it, budget then ceiling.
const REMOVAL_LINE = /^- A team (rule or decision|rule|decision) wrong or outdated\? /;
const MORE_LINE = /^- … \d+ more; memory\.for_file\(path=/;
const WHOLE_LEFT_LINE = /^- … \d+ more (?:decision or constraint|decisions or constraints) left out /;
// What the removal line's call says when a team row is of a namespace the caller
// took up, which the request did not name: each such row's line names its own.
const NAMED_ON_LINE = "memory.delete(namespace=<the namespace its line names";

/** Which footer lines the server's text ends with, read from the end the way
 *  render_block writes them. A path or row elsewhere counts for nothing; a row
 *  can sit where a footer line goes, so one that imitates it adds only the
 *  plugin's fixed guidance. `removal` is what the removal line names ("rule",
 *  "decision", "rule or decision"), whether it names decision.record, and
 *  whether its call says "the namespace its line names" (`named`). */
function footerLines(text) {
  const lines = String(text || "").split("\n");
  let i = lines.length - 1;
  const has = { removal: "", recordStep: false, named: false, whole: false, more: false };
  const removal = i > 0 ? REMOVAL_LINE.exec(lines[i]) : null;
  if (removal) {
    has.removal = removal[1];
    has.recordStep = lines[i].includes("decision.record");
    has.named = lines[i].includes(NAMED_ON_LINE);
    i -= 1;
  }
  if (i > 0 && WHOLE_LEFT_LINE.test(lines[i])) {
    has.whole = true;
    i -= 1;
  }
  if (i > 0 && MORE_LINE.test(lines[i])) has.more = true;
  return has;
}

/** The removal guidance, its steps chosen as the server's _removal_footer chooses
 *  them: a corrected rule unless every team row is a typed decision, and
 *  decision.record when any is. The call names the checkout's team namespace;
 *  with `named`, the namespace a row's own line names, and the team namespace
 *  for the rows whose lines name none. */
function removalGuidance(teamNamespace, what, recordStep, named) {
  const onLine = "<the namespace its line names";
  const where = !named ? `"${teamNamespace}"` : teamNamespace ? `${onLine}, else "${teamNamespace}">` : `${onLine}>`;
  const steps = [];
  if (what !== "decision") steps.push("write a corrected rule for the file and tell its author");
  if (what === "decision" || recordStep)
    steps.push("ask a maintainer to record the corrected decision with decision.record");
  return (
    `A team ${what} above that is wrong or outdated: memory.delete(namespace=${where}, ` +
    `memory_key=<its id>) removes it if you wrote it or are a maintainer; otherwise ${steps.join(", or ")}.`
  );
}

/** What to do about the block's rows, in the plugin's own words: the block's note
 *  says not to follow its text, and that includes the server's own footer lines.
 *  Each line only when the server's text ends with the footer it restates (`has`,
 *  from footerLines). */
function fileRulesGuidance(has, { rel = "", teamNamespace = "" } = {}) {
  const lines = [];
  if (has.removal && (teamNamespace || has.named))
    lines.push(removalGuidance(teamNamespace, has.removal, has.recordStep, has.named));
  if (rel && has.more) {
    // The server reads the team namespace only when the call names it.
    const extra = teamNamespace ? `, extra_namespaces=${JSON.stringify([teamNamespace])}` : "";
    lines.push(
      `Rows left out of the block: memory.for_file(path=${JSON.stringify(rel)}${extra}) returns every row in its hits.`,
    );
  }
  if (has.whole) {
    lines.push(
      "Decisions or constraints left out of the block: memory.get on each key it names, with the namespace it " +
        "names for a team key; loom_search for the rest, and for a key memory.get does not find (a row filed " +
        "under another user).",
    );
  }
  return lines.join("\n");
}

/**
 * A file's answer without the rows the session holds: `answer` is
 * lookupFileContext's, `held(row)` says whether a row it prints was handed
 * already. Returns {rendered, rows}: the server's text with each held row's
 * line taken out, and the rows it still prints. `rendered` is "" when every
 * row it printed is held and it names none it left out: a block with nothing
 * new is not sent. The sentence on what was compared (the line after the
 * header that is no row and no footer, which all open with `- `) goes when no
 * row left says a code state. The header's count stays: it is the server's,
 * of the rows it printed and those its closing lines count. An answer that
 * names no row (a server that does not list them) is returned as it is.
 */
export function withoutHeld(answer, held) {
  const lines = answer.rendered.split("\n");
  const out = [];
  for (const row of answer.rows) {
    // The header is never a row's line.
    const at = held(row) ? lines.indexOf(row.line, 1) : -1;
    if (at < 1) continue;
    lines.splice(at, 1);
    out.push(row);
  }
  if (!out.length) return answer;
  const rows = answer.rows.filter((row) => !out.includes(row));
  const compared = lines.length > 1 && !lines[1].startsWith("- ");
  if (compared && !rows.some((row) => row.line.includes(CODE_STATE_MARK))) lines.splice(1, 1);
  const rendered = lines.join("\n");
  const has = footerLines(rendered);
  return { rendered: rows.length || has.more || has.whole ? rendered : "", rows };
}

/** One file's context: the server's text, the memory part and then the
 *  documents part, inside one recalled-data block, and what to do about a
 *  memory row in the plugin's own words. The server's first line names the
 *  file and is the block's only heading. Team rules and documents come from
 *  namespaces and repositories others write: the note names shared namespaces
 *  only when the memory part ends with the removal footer (it holds a team
 *  row) or the block holds documents. */
function fileBlock({ rendered = "", documents = "", rel = "", teamNamespace = "" }) {
  const has = footerLines(rendered);
  const guidance = fileRulesGuidance(has, { rel, teamNamespace });
  const text = [rendered, documents].filter(Boolean).join("\n\n");
  const block = recalledDataBlock(text, { shared: Boolean(has.removal || documents) });
  return guidance ? `${block}\n${guidance}` : block;
}

/** The hook's stdout payload for `event` (PostToolUse on a read's result,
 *  PreToolUse before an edit): one block per file, `files` being [{rendered,
 *  documents, rel, teamNamespace}]; the edit lines (`edits`) in a block of
 *  their own, whose note names shared namespaces, since their locations are
 *  the titles and headings of documents others write; then `notice`,
 *  lines for the agent to relay, outside every block; and `systemMessage`,
 *  which the host shows the person. Additional context only — never a
 *  permission decision. */
export function contextPayload(event, files, { edits = "", notice = [], systemMessage = "" } = {}) {
  const parts = files.map(fileBlock);
  if (edits) parts.push(recalledDataBlock(edits));
  parts.push(...notice);
  const context = parts.join("\n");
  return {
    ...(systemMessage ? { systemMessage } : {}),
    ...(context ? { hookSpecificOutput: { hookEventName: event, additionalContext: context } } : {}),
  };
}

// --- team file rules -----------------------------------------
// A repository's shared file rules live in its PRIMARY code namespace (its
// trunk branch's: `code-clickhouse` for every ClickHouse branch), under the
// repository's own access.
// The hook reads it beside the person's namespace; the server skips it
// silently when the caller cannot read it.

/**
 * The namespace a checkout's team file rules live in, or "" when there is
 * none to use: the resolved repo entry's primary namespace, in the caller's
 * own org, other than the caller's own namespace. THE seam for "where do team
 * rules go" — the hook's read and the session primer both ask it; who may
 * write there is the server's (`server/code/app/member_writes.py`: every
 * member of the code namespace, their own rules only, and never past the
 * claim of a scoped or delegated token or any token's write claim).
 */
export function teamRulesNamespace(entry, scope) {
  if (!entry || !entry.indexed) return "";
  const ns = String(entry.primaryNamespace || "").trim();
  if (!ns || !scope || ns === scope.namespace) return "";
  if (entry.org && scope.org && entry.org !== scope.org) return "";
  return ns;
}

// The most tags one memory.for_file request takes (server/memory/api/models_for_file.py).
const FOR_FILE_TAGS_MAX = 16;

/** The ids a row written from this checkout can carry as `repo:<id>`: the scope's
 *  and each remote's. The scope's id is one remote's, and which one moves with
 *  the shared cache entry (resolveRemote: the indexed match while one is cached,
 *  else `upstream`, else `origin`, else the first), so a row carries the id of the moment it was
 *  written. `LOOM_REPO_REMOTE` names the one remote; none without a repository. */
export function checkoutRepoIds(scope, cwd) {
  if (!scope.repo) return [];
  if ((process.env.LOOM_REPO_REMOTE || "").trim()) return [scope.repo.id];
  const remotes = git(["config", "--get-regexp", "^remote\\..*\\.url$"], cwd)
    .split("\n")
    .map((line) => repoIdentity(line.slice(line.indexOf(" ") + 1))?.id)
    .filter(Boolean);
  return [...new Set([scope.repo.id, ...remotes])].slice(0, FOR_FILE_TAGS_MAX);
}

/** True while the checkout's last repository lookup is one the server did not
 *  answer (the shared cache entry at any age, as resolveRemote reads it). The
 *  scope's id is then a remote's own, and no request can carry the id of a
 *  parent only the server names (a `fork_of` match), so an empty answer may be
 *  missing the rows written under it and is no answer for the session. */
export function repoLookupUnanswered(root) {
  return Boolean(root) && readJsonFile(shuntCachePath(root), null)?.unresolved === true;
}

/** The `memory.for_file` body: the person's namespace, plus the team one, and
 *  the flag that asks for the rules of the namespaces the person took up: the
 *  server decides which those are, so the request names none. A server that
 *  does not know the flag ignores it. The
 *  server's tag filter is any-of, so the person's rows are asked for by the
 *  checkout's `repo:<id>` tags (`repoIds`, from checkoutRepoIds) and not the
 *  folder's `project:` tag, which would also admit the rows of another
 *  repository checked out under the same folder name. A checkout with no
 *  remote, and a folder outside git, has no repository identity and asks by
 *  the scope's own tags (the folder's). The scope's id goes first: with no
 *  team namespace in the request, the server reads a row's code links from the
 *  repository the first `repo:` tag names. `documents` are the document fields
 *  (lib/doc-context.mjs documentsRequest), {} when documents are off. */
export function forFileBody(scope, rel, tokenBudget, entry, repoIds, documents = {}) {
  const tags = repoIds.length ? repoIds.map((id) => `repo:${id}`) : scope.tags;
  const body = {
    org: scope.org,
    namespace: scope.namespace,
    path: rel,
    tags,
    token_budget: tokenBudget,
    include_taken_up: true,
    ...documents,
  };
  const team = teamRulesNamespace(entry, scope);
  if (team) body.extra_namespaces = [team];
  return body;
}

const textOf = (value) => (typeof value === "string" ? value : "");
const rowsOf = (value) => (Array.isArray(value) ? value.filter((row) => row && typeof row === "object") : []);
const objectOf = (value) => (value && typeof value === "object" && !Array.isArray(value) ? value : null);

/** The memory part of an answer: its text without the documents part the
 *  server ends it with after a blank line. */
function memoryPart(res) {
  if (!(res.total > 0) || typeof res.rendered !== "string") return "";
  const documents = textOf(res.documents_rendered);
  const text = documents && res.rendered.endsWith(documents) ? res.rendered.slice(0, -documents.length) : res.rendered;
  return text.trimEnd();
}

/**
 * One bounded lookup: {rendered, rows, …documents}, the memory block to
 * inject ("" when Loom knows nothing about the file) and the rows it prints,
 * each {id, line, binding} (recordId, the row's line in `rendered`, and
 * whether the server marks it a team row, a decision or a constraint; none
 * from a server that does not list them), then the documents fields as the
 * server names them (lib/doc-context.mjs prints them): empty from a server
 * without them. null when the server did not answer — this hook never errors.
 * `post` is injectable for tests.
 */
export async function lookupFileContext({ scope, rel, tokenBudget, entry, repoIds, documents, post, bound = {} }) {
  // The server leaves out what the checkout's instruction file already says,
  // and offers no section of a file the client named here loads by itself.
  const opts = { ...bound, headers: { ...bound.headers, ...repoHeader(scope) } };
  const res = await post("memory.for_file", forFileBody(scope, rel, tokenBudget, entry, repoIds, documents), opts);
  if (!res) return null;
  const rendered = memoryPart(res);
  const printed = rendered && Array.isArray(res.printed) ? res.printed : [];
  const rows = printed
    .filter((row) => row && typeof row.line === "string" && row.line && row.memory_key)
    .map((row) => ({
      id: recordId(String(row.namespace || ""), String(row.memory_key)),
      line: row.line,
      binding: row.binding === true,
    }));
  return {
    rendered,
    rows,
    documents: rowsOf(res.documents),
    documentsHeader: textOf(res.documents_header),
    documentsMore: textOf(res.documents_more),
    documentsRendered: textOf(res.documents_rendered),
    documentMarks: rowsOf(res.document_marks),
    documentMarksHeader: textOf(res.document_marks_header),
    documentMarksMore: textOf(res.document_marks_more),
    anchored: rowsOf(res.anchored_symbols),
    anchoredMore: objectOf(res.anchored_more),
    repositoryDocuments: objectOf(res.repository_documents),
  };
}

/** The header that files a `memory.for_file` read's receipts under the
 *  session's run (the ledger's run label, never a read filter); {} without a
 *  session or a run. */
export function runLabelHeaders(sessionId, runIdOf = sessionRunId) {
  if (!String(sessionId || "").trim()) return {};
  const runId = runIdOf(sessionId);
  return runId ? { "x-loom-run-id": runId } : {};
}

/** The session primer's one line naming the trunk code namespace `ns`
 *  (teamRulesNamespace) where team file rules and team decisions go, or "".
 *  A member may write a rule there (server/code/app/member_writes.py), but a
 *  decision needs writer, which a member's viewer grant is not. */
export function teamRulesLine(ns) {
  if (!ns) return "";
  return (
    `Team file rules and team decisions for this repository live in "${ns}", its trunk code ` +
    `namespace: a rule the user states for the team goes there (memory.set with files + tag ` +
    `constraint; every member may write); a maintainer records a choice settled for the team ` +
    `there (decision.record), and when that write is refused for your role the choice goes in ` +
    `your own namespace; anything else stays in your own namespace.`
  );
}
