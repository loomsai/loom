// The documents the file hook prints (unit-tested). lib/file-context.mjs asks
// `memory.for_file` for them with `include_documents`; this module chooses
// which of the server's lines to print and keeps what the session was shown.
//
// After a read, a file's block ends with the sections that cover the file, or
// for a repository's Markdown file its open marks. Before an edit, lines name
// the sections that describe the anchored symbols the file's last answer named,
// those of the symbols the edit names or changes first: no server call. Every
// sentence is the server's; the plugin selects lines and joins them with
// newlines.
//
// A section of a repository document of the checkout's own repository is also
// a file of the checkout: when the checkout's copy of the section does not
// hash as trunk's, the row prints no trunk text, points to the local file and,
// when it is marked, says what the copy means for the mark (checkoutVerdict).
//
// The state is a file of its own (`doc-context`), so the read hook's state stays
// small: the document tokens the session printed (blocks and edit lines, sent
// back as `session_document_tokens` and the budget after which only short lines
// print), the short edit lines printed, what each agent context was shown, the
// anchored symbols of the files answered last, whether a checkout tracks
// Markdown its client does not load, and the merge bases the checkout
// comparison read. A compaction forgets what was shown and the symbols; the
// counts and the git facts stay, since the budget is the session's.

import fs from "node:fs";
import path from "node:path";
import { dueNotice, onceNotice, tokensOf } from "./attention.mjs";
import { sectionFinder, textSha256, WORD_CHAR } from "./doc-sections.mjs";
import { heldLine, markedWithin, seenKey, withHeld, withMarks } from "./file-context.mjs";
import { hookClient } from "./hook-client.mjs";
import { envNumber, envSwitch, patchText } from "./loom-client.mjs";
import { COMMIT_ID } from "./run-hook.mjs";
import { gitBeside, gitExitBeside } from "./session-memory.mjs";
import { readSessionState, writeSessionState } from "./tmp-state.mjs";

export const DOC_CONTEXT_STATE = "doc-context";
export const DOC_TOKENS_DEFAULT = 300;
// memory.for_file's bound on document_token_budget
export const DOC_TOKENS_MAX = 2000;
export const DOC_SESSION_TOKENS_DEFAULT = 3000;
export const EDIT_LINES_MAX = 3;
export const EDIT_SHORT_MAX_DEFAULT = 40;
export const ANCHORED_FILES_KEPT = 16;
// memory.for_file's bound on session_document_tokens: a count past it would refuse the lookup
const SESSION_TOKENS_SENT_MAX = 1_000_000;
// A larger file is not read for the lines an edit covers; its edit lines rank by names.
const EDITED_FILE_MAX_BYTES = 2 * 1024 * 1024;
// git ls-files' answer for about 250,000 Markdown paths: past execFile's default
// of 1 MiB (about 20,000) the probe would answer nothing.
const MARKDOWN_LIST_MAX_BYTES = 16 * 1024 * 1024;

/** The install's document settings: {on, tokens, sessionTokens, editShortMax}.
 *  Documents are on for a client whose own instruction files the server knows
 *  (HOST_LOADED): it offers such a client no section of a file the client loads
 *  by itself. `tokens` caps one file's documents part (the server's budget),
 *  `sessionTokens` the session's printed document tokens before only short
 *  lines print, and `editShortMax` the short edit lines a session prints after
 *  that. Each is floored: a fraction of a short line left would have an edit
 *  read its file for no line. */
export function docSettings(env = process.env, client = hookClient()) {
  return {
    on: HOST_LOADED.has(client) && envSwitch("LOOM_FILE_CONTEXT_DOCS", true, env),
    tokens: Math.floor(
      envNumber("LOOM_FILE_CONTEXT_DOC_TOKENS", DOC_TOKENS_DEFAULT, { min: 0, max: DOC_TOKENS_MAX, env }),
    ),
    sessionTokens: Math.floor(
      envNumber("LOOM_FILE_CONTEXT_DOC_SESSION_TOKENS", DOC_SESSION_TOKENS_DEFAULT, { min: 0, env }),
    ),
    editShortMax: Math.floor(envNumber("LOOM_FILE_CONTEXT_EDIT_SHORT_MAX", EDIT_SHORT_MAX_DEFAULT, { min: 0, env })),
  };
}

/** The documents fields of a `memory.for_file` request: none when documents are
 *  off, so the request is the one an install without them sends. The session's
 *  printed tokens are the server's hook budget metric. */
export function documentsRequest(settings, state) {
  if (!settings.on) return {};
  return {
    include_documents: true,
    document_token_budget: settings.tokens,
    session_document_tokens: Math.min(Math.floor(Number(state.tokens) || 0), SESSION_TOKENS_SENT_MAX),
  };
}

export const readDocState = (sessionId) => readSessionState(DOC_CONTEXT_STATE, sessionId);
export const writeDocState = (sessionId, state) => writeSessionState(DOC_CONTEXT_STATE, sessionId, state);

/** What a compaction leaves of the state: the session's counts, the checkout
 *  probe and the merge bases. What the context was shown goes with it. */
export const afterCompaction = ({ tokens, short, markdown, bases }) => ({
  tokens,
  short,
  markdown,
  ...(bases ? { bases } : {}),
});

/** Whether the session printed its document tokens: rows then print short lines. */
export const sessionSpent = (state, settings) => (Number(state.tokens) || 0) >= settings.sessionTokens;
const shortLeft = (state, settings) => settings.editShortMax - (Number(state.short) || 0);
const sectionId = (s) => `${s.namespace}\n${s.source_uri}\n${s.section}`;

/** What a covering row shown to an agent context is held under: its section, the
 *  section's text hash and its note, so a section whose text changed, or whose
 *  note words another mark (its own, an empty-bodied ancestor's, the
 *  document's), is shown again. */
export const docKey = (agentId, row) =>
  heldLine(seenKey(agentId, `doc\n${sectionId(row)}\n${row.section_sha256}`), row.note || "");

/** What an open mark of the repository document read is held under: the file,
 *  the section and its hash, and the mark. */
export const markKey = (agentId, fileAbs, row) =>
  seenKey(agentId, `mark\n${fileAbs}\n${row.section}\n${row.section_sha256}\n${row.mark?.mark_id || ""}`);

/** What an edit line is held under: the edited file and the section. */
export const editKey = (agentId, fileAbs, section) => seenKey(agentId, `edit\n${fileAbs}\n${sectionId(section)}`);

// --- the documents part of a file's block --------------------

const present = (line) => (line ? [line] : []);

/** Whether a row's checkout copy (withCheckout's `compared`) differs from
 *  trunk's; false for a row no comparison read, which prints as served. */
const differs = (item, asServed) => !asServed && Boolean(item.compared) && item.compared.verdict !== "equal";

/** The server's line for what the checkout's copy means for a marked section,
 *  by the verdict; "" for a copy that only differs. */
function checkoutLine(item) {
  const lines = item.checkout || {};
  const { verdict, name } = item.compared;
  if (verdict === "changes") return lines.changes || "";
  if (verdict === "still_names") return lines.still_names?.[name] || "";
  return verdict === "predates" ? lines.predates || "" : "";
}

/** A covering row's lines: its line, then its text (labelled when nearer rows
 *  are marked) or, for the nearest row, where to read it, then its note. A row
 *  whose checkout copy differs prints no trunk text: its line, the pointer to
 *  the local file, then its checkout line in place of its note. */
const rowLines = (row, nearest, asServed) =>
  differs(row, asServed)
    ? [row.line, row.pointer, checkoutLine(row) || row.note].filter(Boolean)
    : [row.line, ...(row.text ? [row.substituted, row.text] : present(nearest && row.pointer)), row.note].filter(
        Boolean,
      );

/** A mark's line: its checkout line in place of it when the checkout's copy of
 *  the section differs. */
const markLine = (m, asServed) => (differs(m, asServed) && checkoutLine(m)) || m.line;

/** The lines of `marks` and `rows` in the server's order: each part under its
 *  header and closed by the line naming what it left out. Once the session's
 *  budget is spent (`spent`) each mark and row prints its short line alone.
 *  `asServed` prints every row as the server rendered it. */
function documentLines(answer, marks, rows, spent, asServed = false) {
  const out = [];
  if (marks.length) {
    out.push(answer.documentMarksHeader, ...marks.map((m) => (spent ? m.short_line : markLine(m, asServed))));
    out.push(...present(answer.documentMarksMore));
  }
  if (rows.length) {
    out.push(answer.documentsHeader);
    for (const row of rows) {
      out.push(...(spent ? [row.short_line] : rowLines(row, row === answer.documents[0], asServed)));
    }
    out.push(...present(answer.documentsMore));
  }
  return out;
}

/** The line the server closes its documents part with when it holds a mark of
 *  the document read or a repository section whose note words a code mark
 *  (what follows the part's own lines in `documents_rendered`), or "". */
function closingLine(answer) {
  const full = documentLines(answer, answer.documentMarks, answer.documents, false, true).join("\n");
  return full && answer.documentsRendered.startsWith(`${full}\n`)
    ? answer.documentsRendered.slice(full.length + 1)
    : "";
}

/** The documents part of one file's block (`answer` is lookupFileContext's):
 *  the open marks of a repository document read, then the sections that cover
 *  the file, each unless this agent context was shown it within `ttlMs` (a read
 *  passes Infinity, an edit its window). Returns {text, keys}: "" when nothing
 *  is left to print, and what the printed marks and rows are held under. */
export function documentsBlock(answer, state, { agentId, fileAbs, now, ttlMs, settings }) {
  const spent = sessionSpent(state, settings);
  const unshown = (item) => !markedWithin(state.held, item.key, now, ttlMs);
  const marks = answer.documentMarks.map((m) => ({ m, key: markKey(agentId, fileAbs, m) })).filter(unshown);
  const rows = answer.documents.map((r) => ({ r, key: docKey(agentId, r) })).filter(unshown);
  const lines = documentLines(
    answer,
    marks.map(({ m }) => m),
    rows.map(({ r }) => r),
    spent,
  );
  // A repository document, Loom's copy of a file, is built from no other
  // document: every mark its note words is a code mark. The answer does not
  // say which rows' notes word one, so a repository row whose note only says
  // its repository is not checked brings the sentence back too.
  const closing = spent ? "" : closingLine(answer);
  if (closing && (marks.length || rows.some(({ r }) => r.note && r.text_owner?.kind === "repository"))) {
    lines.push(closing);
  }
  return { text: lines.join("\n"), keys: [...marks, ...rows].map(({ key }) => key) };
}

/** `state` once `block` (documentsBlock's or editLines') printed at `now`: its
 *  tokens counted, what it printed held, and its short edit lines counted. */
export function withPrinted(state, { text, keys, edits = false, short = 0 }, now) {
  if (!text) return state;
  const out = { ...state, tokens: (Number(state.tokens) || 0) + tokensOf(text) };
  if (!edits) return withHeld(out, keys, now);
  return { ...out, edits: withMarks(state.edits, keys, now), short: (Number(state.short) || 0) + short };
}

// --- anchored symbols ----------------------------------------
// An edit's lines are printed from the anchored symbols the file's last answer
// named, without a server call: each is kept with only what ranking and the
// lines need, under the file's path on disk (the symbols are the file's, not an
// agent context's).

const keptSection = (s) => ({
  namespace: s.namespace,
  source_uri: s.source_uri,
  section: s.section,
  edit_line: s.edit_line,
  edit_line_short: s.edit_line_short,
});

const keptSymbol = (s) => ({
  name: s.name,
  start_line: s.start_line,
  end_line: s.end_line,
  blob_sha: s.blob_sha,
  indexed_commit: s.indexed_commit,
  sections: Array.isArray(s.sections) ? s.sections.map(keptSection) : [],
});

/** `state` with the anchored symbols `answer` names for the file at `fileAbs`
 *  (`rel` from the checkout's root), over the ones kept before; an answer with
 *  none forgets them, and leaves a state that kept none as it is. The
 *  ANCHORED_FILES_KEPT newest files are kept. */
export function withAnchored(state, fileAbs, rel, answer, now) {
  if (!answer.anchored.length && !state.files?.[fileAbs]) return state;
  const files = { ...state.files };
  delete files[fileAbs];
  if (answer.anchored.length) {
    files[fileAbs] = { at: now, path: rel, more: answer.anchoredMore, symbols: answer.anchored.map(keptSymbol) };
  }
  const kept = Object.keys(files)
    .sort((a, b) => files[b].at - files[a].at)
    .slice(0, ANCHORED_FILES_KEPT);
  return { ...state, files: Object.fromEntries(kept.map((key) => [key, files[key]])) };
}

// --- what an edit changes ------------------------------------

const IDENTIFIER = /[A-Za-z_$][\w$]*/g;
const FILE_HEADER = /^\*\*\* (?:Update|Add|Delete) File: (.+)$/;

/** How many lines `text` covers (a final newline ends its last line). */
const lineCount = (text) => text.replace(/\n$/, "").split("\n").length;

/** The 1-based line of `text` that holds the character at `at`. */
function lineAt(text, at) {
  let line = 1;
  for (let i = text.indexOf("\n"); i !== -1 && i < at; i = text.indexOf("\n", i + 1)) line += 1;
  return line;
}

/** A hunk of an apply_patch call as the old text to find on disk, as whole
 *  lines: its old lines together, else its first line that is not blank, after
 *  the old lines before it (`before`); null for a hunk that only adds. */
function hunkOld(oldLines) {
  const first = oldLines.findIndex((line) => line.trim());
  if (first < 0) return null;
  const finds = [
    { find: oldLines.join("\n"), before: 0 },
    { find: oldLines[first], before: first },
  ];
  return { finds, lines: oldLines.length, wholeLines: true };
}

/** What an apply_patch call says of the file it names by any of `paths`: the
 *  text of its parts (each hunk's `@@` context and its lines) and each hunk's
 *  old text (its context and removed lines). A first hunk a part opens without
 *  `@@` counts too. */
function patchChange(text, paths) {
  const said = [];
  const hunks = [];
  let mine = false;
  let hunk = null;
  for (const line of String(text).split("\n")) {
    const header = FILE_HEADER.exec(line);
    if (header) {
      mine = paths.includes(header[1].trim());
      hunk = null;
    } else if (mine && line.startsWith("@@")) {
      said.push(line.slice(2));
      hunk = [];
      hunks.push(hunk);
    } else if (mine && ["+", "-", " "].includes(line[0])) {
      said.push(line.slice(1));
      if (!hunk) hunks.push((hunk = []));
      if (line[0] !== "+") hunk.push(line.slice(1));
    }
  }
  return { said, olds: hunks.map(hunkOld).filter(Boolean) };
}

/** The text an edit tool call writes and replaces in the file it names by any
 *  of `paths`, and the old texts by which its lines are found on disk. */
function changeOf(toolName, toolInput, paths) {
  const ti = toolInput || {};
  // An edit's old text is unique in the file, and may start or end inside a line.
  const replaced = (old) => ({
    finds: [{ find: old, before: 0 }],
    lines: typeof old === "string" ? lineCount(old) : 0,
    wholeLines: false,
  });
  switch (toolName) {
    case "Edit":
      return { said: [ti.old_string, ti.new_string], olds: [replaced(ti.old_string)] };
    case "MultiEdit": {
      const edits = Array.isArray(ti.edits) ? ti.edits.filter(Boolean) : [];
      return {
        said: edits.flatMap((e) => [e.old_string, e.new_string]),
        olds: edits.map((e) => replaced(e.old_string)),
      };
    }
    case "Write":
      return { said: [ti.content], olds: [] };
    case "NotebookEdit":
      return { said: [ti.new_source], olds: [] };
    case "apply_patch":
      return patchChange(patchText(ti), paths);
    default:
      return { said: [], olds: [] };
  }
}

/** Where `find` fills whole lines of `text`: the offset of its first such
 *  occurrence, or -1. A line may end in a carriage return. */
function wholeLinesAt(text, find) {
  for (let at = text.indexOf(find); at !== -1; at = text.indexOf(find, at + 1)) {
    const end = at + find.length;
    if ((at === 0 || text[at - 1] === "\n") && (end === text.length || text[end] === "\n" || text[end] === "\r")) {
      return at;
    }
  }
  return -1;
}

/** Where `old` is in `text`, by the first of its texts found, as [first line,
 *  last line], or none. */
function located(text, { finds, lines, wholeLines }) {
  for (const { find, before } of finds) {
    if (typeof find !== "string" || !find) continue;
    const at = wholeLines ? wholeLinesAt(text, find) : text.indexOf(find);
    if (at === -1) continue;
    const start = lineAt(text, at) - before;
    return [[Math.max(1, start), start + lines - 1]];
  }
  return [];
}

/** What an edit tool call changes in the file it names by any of `paths` (an
 *  apply_patch may name one file in two spellings): {names, ranges}. `names`
 *  are the identifiers of the text it writes and replaces; `ranges` the lines
 *  it changes in the file on disk before the edit, which `readText` reads only
 *  for an edit that replaces text (none when it answers null). */
export function editedText(toolName, toolInput, paths, readText = () => null) {
  const { said, olds } = changeOf(String(toolName || ""), toolInput, paths);
  const names = new Set(said.flatMap((part) => (typeof part === "string" ? part.match(IDENTIFIER) || [] : [])));
  const text = olds.length ? readText() : null;
  return { names, ranges: typeof text === "string" ? olds.flatMap((old) => located(text, old)) : [] };
}

/** The file at `abs` as an edit finds it, or null when it is missing, not a
 *  file or larger than EDITED_FILE_MAX_BYTES. */
export function editedFileText(abs) {
  try {
    if (fs.statSync(abs).size > EDITED_FILE_MAX_BYTES) return null;
    return fs.readFileSync(abs, "utf8");
  } catch {
    return null;
  }
}

// --- trunk lines onto the checkout ---------------------------

const HUNK = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/gm;

/** The hunks of a `git diff -U0` output: {a, b, c, d} of `@@ -a,b +c,d @@`. */
export function hunksOf(diff) {
  const count = (n) => (n === undefined ? 1 : Number(n));
  return [...String(diff).matchAll(HUNK)].map((m) => ({
    a: Number(m[1]),
    b: count(m[2]),
    c: Number(m[3]),
    d: count(m[4]),
  }));
}

/** The map from indexed lines to the file's lines that `hunks` give: a line
 *  after a hunk moves by what the hunk added; a range end inside a changed
 *  range maps to that range's new lines. */
export function shiftedBy(hunks) {
  const at = (line, last) => {
    let delta = 0;
    for (const { a, b, c, d } of hunks) {
      if (b > 0 && line >= a && line < a + b) return last ? c + Math.max(d, 1) - 1 : c;
      // A hunk that only adds (b = 0) sits after old line a.
      if (line < (b > 0 ? a : a + 1)) break;
      delta += d - b;
    }
    return line + delta;
  };
  return (start, end) => [at(start, false), at(end, true)];
}

/** Where the indexed lines of a kept file's symbols are in the file on disk:
 *  unchanged while it is the indexed blob, else moved by the hunks of `git diff
 *  -U0 <indexed commit>`; null when the commit is no full commit id or not in
 *  this clone, or git does not answer, and the edit's lines then rank by names
 *  alone. */
export async function lineMap(root, entry) {
  const { blob_sha: blob, indexed_commit: commit } = entry.symbols[0] || {};
  if (!root || !entry.path || !blob) return null;
  const disk = await gitBeside(["hash-object", "--", entry.path], root);
  if (disk !== null && disk.trim() === blob) return (start, end) => [start, end];
  if (typeof commit !== "string" || !COMMIT_ID.test(commit)) return null;
  const diff = await gitBeside(
    ["diff", "-U0", "--no-color", "--no-ext-diff", "--no-textconv", commit, "--", entry.path],
    root,
  );
  return diff === null ? null : shiftedBy(hunksOf(diff));
}

// --- edit lines ----------------------------------------------

const overlaps = ([start, end], [from, to]) => start <= to && from <= end;

/** A kept file's symbols as an edit ranks them: the ones its text names (tier
 *  0), the ones whose lines it changes (1; only with `map`), the rest (2); by
 *  line inside a tier. */
function rankedSymbols(symbols, { names, ranges }, map) {
  const tier = (s) => {
    if (names.has(s.name)) return 0;
    return map && ranges.some((range) => overlaps(range, map(s.start_line, s.end_line))) ? 1 : 2;
  };
  return symbols.map((s) => ({ s, tier: tier(s) })).sort((x, y) => x.tier - y.tier || x.s.start_line - y.s.start_line);
}

/** Whether an edit of the kept file at `abs` may print a line: one of its
 *  sections was not shown to this agent context for the file within `ttlMs`
 *  and, once the session's budget is spent, short lines are left. An edit of
 *  any other file reads nothing and asks git nothing. */
export function editMayPrint(abs, state, { agentId, now, ttlMs, settings }) {
  const entry = state.files?.[abs];
  if (!entry || (sessionSpent(state, settings) && shortLeft(state, settings) <= 0)) return false;
  return entry.symbols.some((s) =>
    s.sections.some((section) => !markedWithin(state.edits, editKey(agentId, abs, section), now, ttlMs)),
  );
}

/** The sections an edit of one file may name, best symbol first: each section
 *  once, by the best-ranked symbol it describes, unless this agent context was
 *  shown its line for the file within `ttlMs`. Once the session's budget is
 *  spent, only sections of the symbols the edit names or changes. */
function fileSections(file, entry, state, { agentId, now, ttlMs, spent }) {
  const seen = new Set();
  const out = [];
  for (const { s, tier } of rankedSymbols(entry.symbols, file.edited, file.map)) {
    if (spent && tier > 1) break;
    for (const section of s.sections) {
      const id = sectionId(section);
      if (seen.has(id)) continue;
      seen.add(id);
      const key = editKey(agentId, file.abs, section);
      if (!markedWithin(state.edits, key, now, ttlMs)) out.push({ tier, section, key });
    }
  }
  return out;
}

/** The line naming how many sections of a file an edit's lines left out. */
function overflowLine(more, left) {
  if (!left || !more) return "";
  return left === 1 ? more.one || "" : String(more.many || "").replace("{n}", String(left));
}

/** The edit lines of one edit tool call (`files` in the call's order, each
 *  {abs, edited, map}: editedText's answer and lineMap's), printed from the
 *  anchored symbols kept for its files. Lines rank together across the files
 *  (tier, then file) and stop at EDIT_LINES_MAX; each file with sections left
 *  out adds its own overflow line. Once the session's budget is spent, short
 *  lines of the symbols the edit names or changes, no overflow, and none past
 *  `settings.editShortMax` a session. Returns {text, keys, edits, short} for
 *  withPrinted, `text` "" when there is no line. */
export function editLines(files, state, { agentId, now, ttlMs, settings }) {
  const spent = sessionSpent(state, settings);
  const kept = files.map((file) => state.files?.[file.abs]);
  const perFile = files.map((file, i) =>
    kept[i] ? fileSections(file, kept[i], state, { agentId, now, ttlMs, spent }).map((c) => ({ ...c, file: i })) : [],
  );
  // Array.prototype.sort is stable: inside a tier and a file, the file's own order stays.
  const ranked = perFile.flat().sort((x, y) => x.tier - y.tier || x.file - y.file);
  const printed = ranked.slice(
    0,
    spent ? Math.max(0, Math.min(EDIT_LINES_MAX, shortLeft(state, settings))) : EDIT_LINES_MAX,
  );
  const lines = printed.map((c) => (spent ? c.section.edit_line_short : c.section.edit_line));
  if (!spent) {
    perFile.forEach((sections, i) => {
      const left = sections.length - printed.filter((c) => c.file === i).length;
      lines.push(...present(overflowLine(kept[i]?.more, left)));
    });
  }
  return {
    text: lines.filter(Boolean).join("\n"),
    keys: printed.map((c) => c.key),
    edits: true,
    short: spent ? printed.length : 0,
  };
}

// --- the checkout comparison ---------------------------------
// Rows with a `local_path` (a repository document of the repository the
// request named) and the open marks of a repository document read are files of
// this checkout when that repository is the checkout's. Each is compared by the
// text hash of its section, found by heading path and ordinal: equal prints the
// row as served; otherwise a marked one asks git whether the branch changed
// the section since the commit that marked it.

// The merge bases kept in the state, newest last: one per HEAD and the
// commit or origin/HEAD they were taken against.
export const BASES_KEPT = 32;
// A larger local file is not read; its sections count as absent.
const LOCAL_FILE_MAX_BYTES = 1024 * 1024;
const GIT_CALL_MS = 1000;
// A marking commit passed to git: 7 to 40 hex characters, the server's
// `seen_commit` rule and loom._checkout.COMMIT. Any other text, which git could
// read as an option, counts as no mark.
const MARKING_COMMIT = /^[0-9a-f]{7,40}$/i;

/** The checkout verdict of a section (tests/fixtures/checkout_compare/cases.json,
 *  shared with loom._checkout.checkout_verdict). `localSha` is "" when the
 *  section is not in the checkout's file; `baseSha` null when no merge base
 *  could be read, "" when the section was not there; `containsMarking` null
 *  when unknown. A marked copy git answered nothing about is only `different`. */
export function checkoutVerdict({ localSha, trunkSha, marked, containsMarking, baseSha, citesGone }) {
  if (localSha && localSha === trunkSha) return "equal";
  if (!marked || (containsMarking === null && baseSha === null)) return "different";
  const branchChanged = containsMarking === true || (baseSha !== null && localSha !== baseSha);
  if (!branchChanged) return "predates";
  return citesGone ? "still_names" : "changes";
}

const escaped = (name) => name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

/** The first of `names` that `text` cites as a word, "" for none: a superset of
 *  the server's citation rule, so an uncertain case still names the name. A word
 *  character is Python's `\w`, as loom._checkout.cited_name reads it. */
export function citedName(text, names) {
  for (const name of Array.isArray(names) ? names : []) {
    if (typeof name !== "string" || !name) continue;
    if (new RegExp(`(?<![${WORD_CHAR}.:])${escaped(name)}(?![${WORD_CHAR}])`, "u").test(text)) return name;
  }
  return "";
}

/** The checkout's file at `rel` (from its root `root`), or null when it is not
 *  read: missing, outside the checkout once links are resolved (as
 *  loom._checkout.local_text reads it), not a file, over LOCAL_FILE_MAX_BYTES
 *  or unreadable. */
function localText(root, rel) {
  try {
    const top = fs.realpathSync(root);
    const abs = fs.realpathSync(path.resolve(top, String(rel)));
    if (!abs.startsWith(top + path.sep) || fs.statSync(abs).size > LOCAL_FILE_MAX_BYTES) return null;
    return fs.readFileSync(abs, "utf8");
  } catch {
    return null;
  }
}

/** The git reads of one hook's comparisons in the checkout at `root`, each
 *  bounded by GIT_CALL_MS and none started past `deadline` (epoch ms): HEAD,
 *  read once; whether HEAD holds a commit, once per commit; a merge base; and
 *  a file at a commit, read and split once per commit and path. */
export function checkoutGit(root, deadline) {
  const left = () => Math.min(GIT_CALL_MS, deadline - Date.now());
  const once = new Map();
  const memo = (key, read) => {
    if (!once.has(key)) once.set(key, read());
    return once.get(key);
  };
  const exit = (args) => {
    const ms = left();
    return ms > 0 ? gitExitBeside(args, root, { timeoutMs: ms }) : Promise.resolve({ code: null, stdout: "" });
  };
  return {
    head: () => memo("head", async () => (await exit(["rev-parse", "--verify", "HEAD"])).stdout.trim()),
    contains: (commit) =>
      memo(`contains\n${commit}`, async () => {
        const { code } = await exit(["merge-base", "--is-ancestor", commit, "HEAD"]);
        return code === 0 ? true : code === 1 ? false : null;
      }),
    mergeBase: (ref) => memo(`base\n${ref}`, async () => (await exit(["merge-base", "HEAD", ref])).stdout.trim()),
    /** The file at `rel` in `commit`: its sectionFinder, false when the
     *  commit has no such file, null when git did not answer. */
    show: (commit, rel) =>
      memo(`show\n${commit}\n${rel}`, async () => {
        const { code, stdout } = await exit(["show", `${commit}:${rel}`]);
        return code === 0 ? sectionFinder(stdout) : code === null ? null : false;
      }),
  };
}

const sectionPath = (row) => (Array.isArray(row.section_path) ? row.section_path : []);
const sectionOrdinal = (row) => Number(row.section_ordinal) || 1;

/** The section's text hash at the merge base of HEAD with the marking commit
 *  (when the checkout knows it), else with origin/HEAD, from `known` (the
 *  state's merge bases) when this HEAD's was read before, else read into
 *  `read`: "" when the section was not there, null when no merge base or file
 *  could be read. */
async function baseSha(git, { known, read }, { commit, containsMarking, rel, row }) {
  const head = await git.head();
  const ref = containsMarking === false ? commit : "refs/remotes/origin/HEAD";
  const key = `${head}\n${ref}`;
  let base = head ? known[key] : "";
  if (!base) {
    base = await git.mergeBase(ref);
    if (base && head) read[key] = base;
  }
  if (!base) return null;
  const sections = await git.show(base, rel);
  if (!sections) return sections === false ? "" : null;
  const sec = sections(sectionPath(row), sectionOrdinal(row));
  return sec ? textSha256(sec) : "";
}

/** What the checkout's copy of a served section at `rel` means (`row` a
 *  covering row or an open mark of the file read, `sections` the copy's
 *  sectionFinder): {verdict, name}, `name` the gone name a `still_names` copy
 *  cites; null, which compares nothing, when the file is not read (`sections`
 *  null), for the document level (no text of its own) and for a row served
 *  without trunk's text hash: only a copy known to differ from trunk's can
 *  hold a change of the branch, as in `loom docs stale`. Git is asked only for
 *  a marked section whose copy differs from trunk's; `bases` ({known, read})
 *  holds the merge bases read before and gains the ones read. */
export async function compareCheckout({ sections, rel, row, git, bases }) {
  if (!sections || !row.section || !row.section_sha256) return null;
  const local = sections(sectionPath(row), sectionOrdinal(row));
  const localSha = local ? textSha256(local) : "";
  const trunkSha = String(row.section_sha256);
  const commit = String(row.checkout?.marking_commit || "");
  const marked = MARKING_COMMIT.test(commit);
  if ((localSha && localSha === trunkSha) || !marked) {
    return { verdict: checkoutVerdict({ localSha, trunkSha, marked, containsMarking: null, baseSha: null }), name: "" };
  }
  const containsMarking = await git.contains(commit);
  const base = containsMarking === true ? null : await baseSha(git, bases, { commit, containsMarking, rel, row });
  const name = local ? citedName(local.text, row.checkout.gone_names) : "";
  const verdict = checkoutVerdict({ localSha, trunkSha, marked, containsMarking, baseSha: base, citesGone: name });
  return { verdict, name: verdict === "still_names" ? name : "" };
}

/** `files` ({abs, rel, answer} each, rel from the checkout's root `root`) with
 *  each row a file of this checkout compared (`compared` on the row): the
 *  covering rows by their `local_path`, the open marks of a repository document
 *  read by the file itself. A row this agent context was shown within `ttlMs`
 *  of `now` is not printed (documentsBlock), so it is not compared. Rows and
 *  files are compared side by side, each local file read and split once.
 *  Returns {files, bases}, `bases` the merge bases git read, which the caller
 *  keeps with withBases. */
export async function withCheckout(files, { root, state, deadline, agentId, now, ttlMs }) {
  const git = checkoutGit(root, deadline);
  const bases = { known: state.bases || {}, read: {} };
  const copies = new Map();
  const copy = (rel) => {
    if (!copies.has(rel)) {
      const text = localText(root, rel);
      copies.set(rel, text === null ? null : sectionFinder(text));
    }
    return copies.get(rel);
  };
  const compared = async (row, rel, key) => {
    if (!rel || markedWithin(state.held, key, now, ttlMs)) return row;
    const c = await compareCheckout({ sections: copy(rel), rel, row, git, bases });
    return c ? { ...row, compared: c } : row;
  };
  const out = await Promise.all(
    files.map(async (f) => {
      const [documents, documentMarks] = await Promise.all([
        Promise.all(f.answer.documents.map((r) => compared(r, r.local_path, docKey(agentId, r)))),
        Promise.all(f.answer.documentMarks.map((m) => compared(m, f.rel, markKey(agentId, f.abs, m)))),
      ]);
      return { ...f, answer: { ...f.answer, documents, documentMarks } };
    }),
  );
  return { files: out, bases: bases.read };
}

/** `state` with the merge bases `read` (withCheckout's) added newest, the
 *  BASES_KEPT newest kept. */
export function withBases(state, read) {
  const added = Object.entries(read);
  if (!added.length) return state;
  const older = Object.entries(state.bases || {}).filter(([key]) => !(key in read));
  return { ...state, bases: Object.fromEntries([...older, ...added].slice(-BASES_KEPT)) };
}

// --- the documents-off notice --------------------------------

// Which repository files each client loads by itself: the copy of
// server/memory/domain/instruction_lines.py HOST_LOADED that
// tests/fixtures/host_loaded_paths.json checks on both sides.
const HOST_LOADED = new Map([
  ["claude-code", /^(?:(?:[^/]+\/)*(?:CLAUDE|CLAUDE\.local)\.md|\.claude\/rules\/.+\.md)$/],
  ["codex", /^(?:[^/]+\/)*(?:AGENTS|AGENTS\.override)\.md$/],
]);

/** Whether `client` loads `path` (from the repository root) by itself; for any
 *  other client, whether either does. */
export function hostLoads(client, path) {
  const known = HOST_LOADED.get(client);
  return (known ? [known] : [...HOST_LOADED.values()]).some((re) => re.test(path));
}

/** Whether the checkout at `root` tracks Markdown that `client` does not load
 *  by itself: only then can turning repository documents on give the agent
 *  something its instruction files do not. null when git does not answer. */
export async function markdownBeyondHost(root, client) {
  const out = await gitBeside(["ls-files", "-z", "--", "*.md", "*.markdown"], root, {
    maxBuffer: MARKDOWN_LIST_MAX_BYTES,
  });
  return out === null ? null : out.split("\0").some((path) => path && !hostLoads(client, path));
}

/** The documents-off notice of `repositoryDocuments` (the server's) as
 *  attention.mjs keeps it: once per repository on this machine; null without a
 *  repository id or a text. */
const offNotice = ({ repo_id: repoId, notice: text }) =>
  repoId && text ? { key: `docs-off:${repoId}`, text, once: true, machine: true } : null;

/** Whether the documents-off notice of `repositoryDocuments` is still to be
 *  shown on this machine. Writes no marker. */
export const documentsOffDue = (repositoryDocuments) => Boolean(dueNotice([offNotice(repositoryDocuments)]));

/** The documents-off notice of a repository whose Markdown files are not
 *  documents (`repositoryDocuments`, the server's), once per repository on this
 *  machine: {systemMessage} where the host shows the person a hook's
 *  systemMessage (Claude Code), else {notice}, the `Tell the user once:` line
 *  the agent relays and, on the next line, the agent's own instruction, which
 *  is never relayed. null when it was shown before. */
export function documentsOffNotice(repositoryDocuments, client) {
  const shown = onceNotice(offNotice(repositoryDocuments), { systemMessage: client === "claude-code" });
  if (!shown) return null;
  return shown.systemMessage
    ? { systemMessage: shown.systemMessage }
    : { notice: [shown.line, ...present(repositoryDocuments.agent_note)] };
}
