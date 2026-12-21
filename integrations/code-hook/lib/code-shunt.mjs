// The rules and refusal text of the code hook, which lib/code-policy.mjs
// applies to every client's calls. Pure functions of what the policy hands
// in, so every rule is unit-testable.
//
// An agent spends most of its tokens on reflexive I/O, whole-file reads and
// tree-wide greps, before it thinks. The index already holds every symbol
// with its path, line span, callers and as-of commit, so the hook answers the
// BULK reflex from it; anything targeted runs.
//
// A refusal costs the agent a request, so it must hand over what the call was
// after: a read is refused only with the declarations of the lines it asked
// for, a symbol grep only with the one definition the index holds. When the
// index did not answer in full, the call runs. The declarations are the kinds
// code.outline lists by default: functions, methods, classes, structs and the
// units of tests, build files and SQL. An interface, type alias, enum or
// constant is not among them, and the refusal says so.
//
// The rules here judge a call by its shape: classifyRead and classifyGrep
// name the calls the hook would refuse. Whether it may refuse one now is the
// policy's: the file must be unchanged since the indexed commit, the call not
// a repeat, its budget not spent, and the index must answer in full.
//
// Shell parsing lives in shell-command.mjs, the event spool in
// code-events.mjs, which repository the checkout is in repo-scope.mjs, the
// closed sets the verdicts name in code-contract.mjs, the GitHub issue search
// in tracker-shunt.mjs.

import { withoutTrailing, withoutTrailingSlashes } from "./end-strip.mjs";
import { INVISIBLE_RANGES } from "./invisible-ranges.mjs";

export const DEFAULT_MAX_LINES = 800;

// Read-window cap. A RANGED read (offset/limit given) of an indexed file,
// unchanged since the indexed commit, whose span is longer than this many
// lines is refused with the declarations in its lines; 0 = off, the default
// until a bench sets one. The cap has a per-session, per-file budget so a
// model that insists is never denied the same file forever.
export const DEFAULT_READ_CAP = 0;
export const READ_CAP_DENIALS_PER_FILE = 2;

// The token budget of the code.outline call behind a read refusal: the
// refusal carries every declaration of the lines asked for, so a file whose
// outline does not fit is read, not refused. Measured on 301 files over 800
// lines of a large C++ repository, an outline costs a median 2.2 budgeted
// tokens per file line and its lines in the refusal 1.9 characters per
// budgeted token: 4000 held the outline of 62% of those files, and the
// longest refusal was 8,400 characters. That is a measurement, not a limit:
// the server counts an entry at a quarter of its JSON length, so long
// signatures make a longer refusal.
export const DEFAULT_OUTLINE_BUDGET = 4000;

// The kinds of the outline that confirms a symbol answer, asked with no token
// budget so that no entry is cut: the declaration kinds the parsers record for
// the names a symbol grep finds (code.outline takes at most 16). A definition
// of another kind runs.
export const DEFINITION_KINDS = Object.freeze([
  "function",
  "method",
  "fixture",
  "class",
  "struct",
  "record",
  "interface",
  "trait",
  "enum",
  "union",
  "type",
  "module",
  "const",
  "var",
  "macro",
  "table",
]);

const BINARY_EXT = new Set([
  ".png",
  ".jpg",
  ".jpeg",
  ".gif",
  ".webp",
  ".pdf",
  ".ico",
  ".zip",
  ".gz",
  ".tar",
  ".parquet",
  ".bin",
  ".so",
  ".dylib",
  ".a",
  ".o",
  ".wasm",
  ".woff",
  ".woff2",
  ".ttf",
]);

// The server's rule for a repository reference (`without_user_info` in
// server/code/domain/index/remote.py), pattern for pattern; each is matched at
// a position (sticky), as the server matches it. tests/fixtures/
// repo_reference_rows.json holds both to one table of forms.
//
// The four letters past `a-z` are the ones the server's case-insensitive
// `[a-z]` takes.
const LETTER = "a-z\\u0130\\u0131\\u017f\\u212a";
// The remote-helper prefixes (`<helper>::`) a value starts with: any number,
// none too.
const HELPER_PREFIX = `(?:[${LETTER}0-9+.-]+::)*`;
// A URL's scheme, after any remote-helper prefixes. `user@host:path` has no
// scheme and holds an SSH login name alone.
const SCHEME = new RegExp(`${HELPER_PREFIX}[${LETTER}][${LETTER}0-9+.-]*://`, "iy");
// The user info of the authority that follows: all of it up to its last `@`.
const USER = /[^/?#]*@/y;
// A host and a `:` followed by anything but a port (a run of digits, an empty
// one too, that ends the authority): the `:` stands inside a user info that
// holds a raw `/`, `?` or `#`, which ends at the next `@`. A `[` that opens
// the authority starts a host in brackets, read whole with the `:` it holds;
// anywhere else it is a character of the run.
const NO_PORT = /(?:\[[^\]/?#@]*\]|(?!\[)[^/?#@:]*):(?![0-9]*(?:[/?#]|$))[^@]*@/y;
// The server's reduction of a reference to its parts (`remote_parts` in that
// module), pattern for pattern, so one reference names one `host/owner/name`,
// and one id, here and on the server.
//
// The remote-helper prefixes alone: the pattern matches at the start of every
// value, the empty text where the value starts with none.
const REDUCED_HELPERS = new RegExp(`^${HELPER_PREFIX}`, "i");
// The scheme the reduction drops, written with the letters the reader takes
// (`LETTER`): a letter, a digit or a `+`, then any of those, `.` and `-`. git
// hands a URL to the program its scheme names, whatever the name.
const REDUCED_SCHEME = new RegExp(`^[${LETTER}0-9+][${LETTER}0-9+.-]*://`, "i");
// The login of `user@host:path`: one run with no `/` before the first `@`.
const REDUCED_LOGIN = /^[^@/]+@/;
// What ends the host, in the text up to the first `/` that follows it: a port
// that ends that text, a run of decimal digits of any script as the server's
// `\d` is, an empty one too; else the first `:`.
const REDUCED_HOST_END = /:\p{Nd}*$|:/u;
// A host in brackets, after what a login that holds an `@` leaves before it:
// read whole, with the `:` it holds.
const REDUCED_BRACKETED = /^(?:[^@/:[]*@)*\[[^\]/?#@]*\]/;
// `.git`, with the three letters the server's case-insensitive `i` takes, at
// the end of the value or before a line feed that ends it: the server's `$`
// takes a final line feed too.
const REDUCED_SUFFIX = /\.g[i\u0130\u0131]t(?=\n?$)/i;
// What a path on the machine starts with, after the remote-helper prefixes
// (`address`): `file://` in any letter case, `/`, `~/`, `./`, `../`, or one
// letter followed by `:` and a `/` or a `\`. The letters are the reader's
// (`LETTER`) and the `i` of `file` is spelled as `REDUCED_SUFFIX` spells its
// own, so the server's case-insensitive pattern and this one take the same
// values. No host is `~`; an owner that starts with one stands after a host.
// git reads a value with no `:` before its first `/` as a path, so such a
// value is one too where its login, the text up to its first `@` that the
// reduction cuts, stands right before `/`, `~/`, `./` or `../`, or holds a
// `\`: the cut would leave the folders that follow it. With a `:` before the
// first `/` the value names a host.
const LOCAL_PATH = new RegExp(
  `^(?:f[i\\u0130\\u0131]le://|(?:~|\\.\\.?)?/|[${LETTER}]:[\\\\/]` +
    "|(?![^/:]*:)(?:[^@/]+@(?:~|\\.\\.?)?/|[^@/\\\\]*\\\\[^@/]*@))",
  "i",
);
// What no part of a reduction with a repository identity holds: an `@`, a `?`,
// a `#` or a `\`, or one of the first three percent-encoded, which is that
// character in another spelling. The hex letter is written in both cases: the
// reduction lower-cases its parts, and the PR helper tests a value as
// `withoutUserInfo` reads it, in the letter case it was typed in.
export const NO_IDENTITY = /[@?#\\]|%(?:40|3[fF]|23)/;
// The characters that render as nothing, as the body of a character class
// for a pattern with the `u` flag.
const classRange = ([a, b]) => `\\u{${a.toString(16)}}-\\u{${b.toString(16)}}`;
export const INVISIBLE_CLASS = INVISIBLE_RANGES.map(classRange).join("");
// They are removed wherever they stand.
const INVISIBLE = new RegExp(`[${INVISIBLE_CLASS}]`, "gu");
// The white space the server strips at the ends: `\s` without U+FEFF, which is
// removed above, and with the five separators `\s` lacks.
const SPACE = "[\\s\\x1c-\\x1f\\x85]";
const LEADING_SPACE = new RegExp(`^${SPACE}+`);
const A_SPACE = new RegExp(SPACE);

/** The end of `pattern` matched at `at` in `value`, -1 when it does not match there. */
function endAt(pattern, value, at) {
  pattern.lastIndex = at;
  return pattern.test(value) ? pattern.lastIndex : -1;
}

/** A repository address (a checkout's git remote, or a value a person set or
 *  typed) as Loom reads it, by the server's rule: every character that renders
 *  as nothing removed wherever it stands, the white space around the value
 *  stripped, then the user info of a URL with a scheme, which can be a
 *  credential, cut after any remote-helper prefixes. The cut takes the
 *  authority up to its last `@`; while what remains holds a `:` followed by
 *  anything but a port, it takes the text through the next `@` (a user info
 *  that holds a raw `/`, `?` or `#`). A value that does not start with a
 *  scheme is read as given, the login of `user@host:path` included. A value
 *  of any length is read, in one pass: a server address is read here too. */
export function withoutUserInfo(remoteUrl) {
  const value = withoutTrailing(
    String(remoteUrl || "")
      .replace(INVISIBLE, "")
      .replace(LEADING_SPACE, ""),
    A_SPACE,
  );
  const scheme = endAt(SCHEME, value, 0);
  if (scheme < 0) return value;
  // Each cut starts where the last one ended: the value is never rebuilt.
  let at = scheme;
  for (;;) {
    let cut = endAt(USER, value, at);
    if (cut < 0) cut = endAt(NO_PORT, value, at);
    if (cut < 0) break;
    at = cut;
  }
  return value.slice(0, scheme) + value.slice(at);
}

// The most characters of a repository reference the server takes
// (`REFERENCE_CHARS_MAX` in server/code/domain/index/remote.py), counted as
// the server counts them: a character outside the BMP is one.
export const REFERENCE_CHARS_MAX = 1024;

/** A repository reference (a remote's URL, `LOOM_REPO_REMOTE`, the configured
 *  repository, a `--repo` value) as the plugin's reductions take it: the value
 *  `withoutUserInfo` reads, or "" for one of more than REFERENCE_CHARS_MAX
 *  characters, which names no repository. The bound is counted on the value
 *  read, since the plugin sends reductions of that value alone: the characters
 *  that render as nothing, the white space at the ends and the user info of a
 *  URL are not counted. The count stops one past the bound, so no reduction's
 *  pattern reads a longer value. `identityParts`, `repoSlug`, `repoIdentity`
 *  in lib/loom-client.mjs and the candidates of lib/repo-scope.mjs reduce the
 *  value read here. */
export function readReference(value) {
  const read = withoutUserInfo(value);
  // No more characters than UTF-16 units.
  if (read.length <= REFERENCE_CHARS_MAX) return read;
  let characters = 0;
  for (const _ of read) if (++characters > REFERENCE_CHARS_MAX) return "";
  return read;
}

/** A repository reference as `readReference` reads it, without the
 *  remote-helper prefixes it starts with. */
function address(reference) {
  return readReference(reference).replace(REDUCED_HELPERS, "");
}

/** Whether a repository reference is a path on the machine (`LOCAL_PATH`),
 *  whose folders name no repository: the test `identityParts` makes before it
 *  reduces a reference, made here on the value `withoutUserInfo` reads, of
 *  any length. A path of more than REFERENCE_CHARS_MAX characters is one too:
 *  `readReference` reads it as "", which starts no path. The pattern is
 *  anchored at the start, so its cost grows with the length of the value and
 *  no faster. */
export function onTheMachine(reference) {
  return LOCAL_PATH.test(withoutUserInfo(reference).replace(REDUCED_HELPERS, ""));
}

/** Whether `first`, the first part of a reduction, holds a `:` outside a host
 *  in brackets that it starts with. The reduction replaces the `:` that ends
 *  the host part, so one is left in the first part only where no host stands
 *  before that `:`, or where brackets follow other text. Read again, such a
 *  part is a host and a port, or a host and a path: with no identity for it,
 *  no `:` of the parts a reference has ends a host when they are read again. */
function unhosted(first) {
  const rest = first.startsWith("[") ? first.slice(first.indexOf("]") + 1) : first;
  return rest.includes(":");
}

/** The parts of a repository reference that has a repository identity, by the
 *  server's rule (`identity_parts` in server/code/domain/index/remote.py):
 *  the value `readReference` reads, lower-cased, with the remote-helper
 *  prefixes it starts with, the scheme, the login of `login@host:path`, a
 *  port and `.git` dropped, split at `/`. The prefixes name the program git
 *  hands the address to, and the address names the repository. A scheme is
 *  a name of letters, digits, `+`, `.` and `-` before `://` that starts with
 *  a letter, a digit or a `+`. A port
 *  stands after the host of a URL with a scheme, of a `host:port/path`
 *  written with none, and of a value with no scheme whose text before the
 *  `@` holds a `:`; in `login@host:path` the digits after the `:` are a
 *  part of the path, as git reads them. A `:` ends the host only before the
 *  first `/` that follows the host: one after that `/` stays in the owner
 *  or the name it stands in, and is read there again in the
 *  `host/owner/name` the reduction gives. A URL that ends with its port has
 *  the host alone; with no scheme and no `/`, `host:digits` is a host and a
 *  path, as git reads it. A host written in brackets is one
 *  part, with the `:` it holds. The host part is read after its last `@`: a
 *  host holds no `@`, so what stands before it is a login. [] for a
 *  reference with no identity: a path on the machine (`LOCAL_PATH`), one
 *  with an empty host, one whose first part holds a `:` outside a host in
 *  brackets that it starts with (`unhosted`), or one with an `@`, a `?` or a
 *  `#`, written or
 *  percent-encoded, or a `\` in any part (`NO_IDENTITY`), the first three or
 *  one past them. The folders of a path are no host, owner or name, and a
 *  `\` stands between them where the reduction splits at `/` alone. The
 *  reader cuts a user info only where it knows its end, so the text before
 *  an `@` that is left can be a part of one, and a query or a fragment is no
 *  part of a repository's name. An escape inside a user info the reader cuts
 *  is dropped with it.
 *  tests/fixtures/repo_reference_rows.json holds this rule, the server's
 *  and the Python SDK's to one section of references. */
export function identityParts(remoteUrl) {
  const read = address(remoteUrl);
  if (LOCAL_PATH.test(read)) return [];
  const schemed = REDUCED_SCHEME.test(read);
  let u = read.replace(REDUCED_SCHEME, "");
  const login = u.match(REDUCED_LOGIN);
  if (login) u = u.slice(login[0].length);
  // `login@host:path` has no port number. A `:` before the `@` is a user info
  // written without its scheme, where a port can follow the host.
  const portless = !schemed && login !== null && !login[0].includes(":");
  const host = u.match(REDUCED_BRACKETED);
  // The host ends at the first `/` after a host in brackets, or after the
  // slashes the value starts with. A `:` ends it only in that text: one after
  // the `/` is a character of the owner or the name it stands in, as git
  // keeps it in the path.
  let at = host ? host[0].length : 0;
  if (!host) while (u[at] === "/") at += 1;
  const slash = u.indexOf("/", at);
  const head = slash < 0 ? u.slice(at) : u.slice(at, slash);
  // A port ends that text, in a URL with a scheme or before the `/`. With
  // neither, the `:` stands between a host and a path, digits alone included.
  const ported = !portless && (schemed || slash >= 0);
  u = u.slice(0, at) + head.replace(ported ? REDUCED_HOST_END : ":", "/") + (slash < 0 ? "" : u.slice(slash));
  u = withoutTrailingSlashes(withoutTrailingSlashes(u).replace(REDUCED_SUFFIX, "")).toLowerCase();
  const parts = u.split("/").filter(Boolean);
  if (parts.length) parts[0] = parts[0].slice(parts[0].lastIndexOf("@") + 1);
  if (!parts.length || !parts[0] || unhosted(parts[0]) || parts.some((part) => NO_IDENTITY.test(part))) return [];
  return parts;
}

/** owner/name of a git remote URL or a repository reference: the last two
 *  parts of its reduction (`identityParts`), so no login, port or `.git` is
 *  read as a part of it, and a URL whose path has one part is named by its
 *  host and name. "" for one that names no owner and name, and for a
 *  reference with no repository identity. */
export function repoSlug(remoteUrl) {
  const parts = identityParts(remoteUrl);
  return parts.length >= 2 ? parts.slice(-2).join("/") : "";
}

/** Is `rel` inside (or an ancestor of) one of the indexed path prefixes? */
export function underPrefixes(rel, prefixes) {
  if (!prefixes || prefixes.length === 0) return true;
  if (rel === "" || rel === ".") return true; // repo root scope covers them all
  const p = rel.endsWith("/") ? rel : rel + "/";
  return prefixes.some((pre) => p.startsWith(pre) || pre.startsWith(p));
}

export function looksBinary(rel) {
  const dot = rel.lastIndexOf(".");
  return dot >= 0 && BINARY_EXT.has(rel.slice(dot).toLowerCase());
}

// A grep whose pattern names one symbol is a symbol lookup: the index is
// asked once per symbol per session, and the grep is denied with its answer.
export const SYMBOL_GREP_DENIALS_PER_SYMBOL = 1;

/** The symbol a grep pattern names, or "": a `Class::method` path, or a
 *  mixed-case / snake_case identifier of eight or more characters with a
 *  lowercase letter (an ALL_CAPS constant or a short word is a string, not a
 *  symbol). Anchors, `\\b`, quotes and a trailing `(` are stripped first. */
export function symbolInPattern(pattern) {
  let q = String(pattern || "").trim();
  q = q
    .replace(/^["']|["']$/g, "")
    .replace(/^\^/, "")
    .replace(/\$$/, "");
  q = q
    .replace(/^\\b/, "")
    .replace(/\\b$/, "")
    .replace(/\\?\($/, "")
    .trim();
  if (!/^[A-Za-z_][A-Za-z0-9_]*(?:::~?[A-Za-z_][A-Za-z0-9_]*)*$/.test(q)) return "";
  if (q.includes("::")) return q;
  if (q.length >= 8 && /[a-z]/.test(q) && (/[a-z][A-Z]/.test(q) || q.includes("_"))) return q;
  return "";
}

/** Has this session already denied `rel` READ_CAP_DENIALS_PER_FILE times?
 *  `counts` is the per-session map {rel: denials} the hook keeps on disk;
 *  anything unreadable counts as zero (fail-open). */
export function capBudgetSpent(counts, rel, perFile = READ_CAP_DENIALS_PER_FILE) {
  const n = Number(counts && typeof counts === "object" ? counts[rel] : 0);
  return Number.isFinite(n) && n >= perFile;
}

/** The counts map after `by` more denials of `rel` (a new object); `by` -1
 *  gives one back, never below zero. */
export function spendCapBudget(counts, rel, by = 1) {
  const base = counts && typeof counts === "object" ? counts : {};
  const n = Number(base[rel]);
  return { ...base, [rel]: Math.max(0, (Number.isFinite(n) && n > 0 ? n : 0) + by) };
}

/**
 * The verdict on a read by its shape: `{reason: "hit"}` for a read the hook
 * would refuse with the declarations of its lines (`capped: true` for a ranged
 * read longer than the read-window cap, which spends one of the file's
 * denials), else `{reason}` with the RAN_LOCALLY_REASONS reason it runs with
 * (lib/code-contract.mjs). `ctx` = {rel, prefixes, lineCount, offset, limit,
 * readCap}. Rule order is the attribution: a ranged read within the cap is
 * targeted_span whatever the file, a short whole file under_max_lines.
 */
export function classifyRead(ctx, maxLines = DEFAULT_MAX_LINES) {
  const { rel, prefixes, lineCount } = ctx;
  if (rel == null || rel === "") return { reason: "not_indexed" };
  const ranged = ctx.offset != null || ctx.limit != null;
  if (ranged) {
    const cap = Number(ctx.readCap ?? DEFAULT_READ_CAP);
    const span = readSpan(ctx);
    if (!(cap > 0) || !span.start || span.end - span.start + 1 <= cap) return { reason: "targeted_span" };
  }
  if (looksBinary(rel)) return { reason: "binary" };
  if (!underPrefixes(rel, prefixes)) return { reason: "not_indexed" };
  if (!ranged && !(lineCount > maxLines)) return { reason: "under_max_lines" };
  return ranged ? { reason: "hit", capped: true } : { reason: "hit" };
}

/**
 * The verdict on a grep by its shape: `{reason: "hit", symbol}` for a
 * one-file grep for a symbol under the indexed prefixes, which the hook would
 * refuse with the symbol's definition, else `{reason}` as classifyRead's.
 * `ctx` = {rel (of the search root; null outside the checkout), isFile,
 * prefixes, outputMode, symbol (symbolInPattern of a one-file grep)}.
 */
export function classifyGrep(ctx) {
  const { rel, isFile, prefixes } = ctx;
  if (rel == null) return { reason: "not_indexed" };
  if (isFile) {
    if (!ctx.symbol) return { reason: "single_file_grep" };
    if (!underPrefixes(rel, prefixes)) return { reason: "not_indexed" };
    return { reason: "hit", symbol: ctx.symbol };
  }
  if (!underPrefixes(rel, prefixes)) return { reason: "not_indexed" };
  // A list of files or of counts is the cheap way to locate code.
  if (ctx.outputMode && ctx.outputMode !== "content") return { reason: "file_list_grep" };
  // Matching lines pass too: measured in paired agent runs, a tree-wide content grep
  // returned a median ~500 tokens, and its redirect cost a turn plus a code.grep
  // answer about twice that size.
  return { reason: "tree_content_grep" };
}

/** The outline entries a read of `span` would show: the declarations that
 *  overlap it, in source order. [] when `outline` (a code.outline answer) does
 *  not hold them all: nothing indexed for the file, or a list its budget cut
 *  at or before the span's last line. */
export function declarationsInSpan(outline, span) {
  const entries = (Array.isArray(outline?.entries) ? outline.entries : []).filter(
    (e) => e && e.qualified_name && e.start_line > 0,
  );
  if (!entries.length || !span?.start) return [];
  if (Number(outline.elided) > 0 && entries[entries.length - 1].start_line <= span.end) return [];
  return entries.filter((e) => e.start_line <= span.end && Math.max(e.end_line || 0, e.start_line) >= span.start);
}

/** One line per declaration: its lines, its qualified name, its header. */
function declarationLines(declarations) {
  return (Array.isArray(declarations) ? declarations : []).map((e) => {
    const header = String(e.signature || "")
      .replace(/\s+/g, " ")
      .trim();
    return `${e.start_line}-${e.end_line || e.start_line} ${e.qualified_name}${header ? ` ${header}` : ""}`;
  });
}

// --- the refusal ------------------------------------------------------------------
// One text for every client: what answered the call, the answer, and the one
// way to the original call. The adapter places it in its client's reply.

// Not a setting: Claude Code keeps 10,000 characters of a hook's text and
// Codex spills hook text over 2,500 tokens to a file, so the refusal as built
// stays under both; a read answer's declarations are cut from the end to fit.
// The escapes of lib/host-text.mjs are written after the count.
export const MAX_REFUSAL_CHARS = 9_000;

const REPEAT_LINE = "To run the original anyway, repeat the identical call once.";

// What a read answer's list holds, said in the answer: code.outline's default kinds.
const READ_ANSWER_CONTENTS =
  "lines, qualified name, header; functions, methods, classes and structs, " +
  "not interfaces, type aliases, enums or constants";

/** `key="value"`, the value escaped as in JSON: how every hint names an argument. */
function arg(key, value) {
  return `${key}=${JSON.stringify(String(value))}`;
}

/** The lines that fit in `room` characters (each with its newline); when not
 *  all do, the first ones and `more(k)` for the k left out. */
function fitLines(lines, room, more) {
  const cost = (line) => line.length + 1;
  if (!lines.length || lines.reduce((n, line) => n + cost(line), 0) <= room) return lines;
  // The note for every line left out is the longest the note can be.
  let left = room - cost(more(lines.length));
  let keep = 0;
  while (keep < lines.length && cost(lines[keep]) <= left) left -= cost(lines[keep++]);
  return [...lines.slice(0, keep), more(lines.length - keep)];
}

/**
 * The refusal text: the line that says the index answered at `sha` instead of
 * running `tool` on `path`, the answer, and how to run the call anyway. At
 * most MAX_REFUSAL_CHARS characters: `answer` is {head, lines, tail, more}
 * (readAnswer, symbolAnswer), and its `lines` are cut from the end to fit,
 * `more(k)` naming the call that lists the k cut.
 */
export function refusalText({ sha, tool, path, answer }) {
  const open =
    `Answered from the Loom code index at ${String(sha).slice(0, 7)} instead of running ${tool} on ${path}; ` +
    "this is the result, not an error.";
  const fixed = [open, answer.head, answer.tail, REPEAT_LINE].join("\n").length;
  const lines = fitLines(answer.lines || [], MAX_REFUSAL_CHARS - fixed, answer.more);
  return [open, answer.head, ...lines, answer.tail, REPEAT_LINE].join("\n");
}

/**
 * The index's answer to a read of `path` at `sha`: the declarations of the
 * lines it asked for. `span` and `cap` are set for a ranged read longer than
 * the read-window cap. `mcpTool` names an op's tool as the client's model sees
 * it (the adapter's).
 */
export function readAnswer({ path, lineCount, sha, namespace, declarations, mcpTool, span = null, cap = 0 }) {
  const since = `unchanged since ${String(sha).slice(0, 7)}`;
  const symbolCall = `${mcpTool("code.symbol")} ${arg("name", "<qualified name>")} ${arg("namespace", namespace)}`;
  const head = span
    ? `Lines ${span.start}-${span.end} of ${path} are ${span.end - span.start + 1} lines, over the ${cap}-line read ` +
      `window, and the file is ${since}. Their declarations (${READ_ANSWER_CONTENTS}):`
    : `${path} has ${lineCount} lines and is ${since}. Its declarations (${READ_ANSWER_CONTENTS}):`;
  const read = span
    ? `Read only the lines you need, at most ${cap} at a time`
    : "Read only the lines you need (a ranged read runs locally)";
  return {
    head,
    lines: declarationLines(declarations),
    tail: `${read}, or call ${symbolCall} for one definition with its callers.`,
    more: (k) =>
      `${k} more declarations omitted; call ${mcpTool("code.outline")} ${arg("path", path)} ` +
      `${arg("namespace", namespace)} for all`,
  };
}

/** The one definition a code.symbol answer holds, or null when it holds none
 *  or several (a choice the caller's own grep settles). */
export function soleDefinition(result) {
  const defs = Array.isArray(result?.definitions) ? result.definitions : [];
  const d = defs.length === 1 ? defs[0] : null;
  return d && d.path && d.start_line > 0 ? d : null;
}

/** A definition's lines as an answer names them: `start-end`, or one line. */
function definitionSpan(d) {
  return d.end_line && d.end_line !== d.start_line ? `${d.start_line}-${d.end_line}` : `${d.start_line}`;
}

/**
 * The index's answer to a one-file grep whose `pattern` names `symbol`: its
 * one `definition` (soleDefinition), unchanged since `sha`, and the calls for
 * its callers.
 */
export function symbolAnswer({ pattern, symbol, definition: d, sha, namespace, mcpTool }) {
  const name = d.symbol || symbol;
  const span = definitionSpan(d);
  const where = [namespace, d.tier ? `${d.tier} tier` : ""].filter(Boolean).join(", ");
  return {
    head:
      `${JSON.stringify(String(pattern))} names a symbol. ${name} is defined at ${d.path}:${span} (${where}), ` +
      `unchanged since ${String(sha).slice(0, 7)}.`,
    tail:
      `For its callers call ${mcpTool("code.symbol")} ${arg("name", name)} ${arg("namespace", namespace)}: its lead ` +
      `counts the callers and lists the first three; ${mcpTool("code.callers")} for all or more hops.`,
  };
}

/** One line naming where a code.symbol answer says the symbol is defined, as
 *  the prompt pack shows it: "" when it names no definition. */
export function symbolAnswerText(result, { asOf = "", namespace = "" } = {}) {
  const defs = Array.isArray(result?.definitions) ? result.definitions : [];
  const d = defs.find((x) => x && x.path && x.start_line);
  if (!d) return "";
  const at = String(asOf || "").slice(0, 9);
  const span = definitionSpan(d);
  const where = [`${namespace || "index"}${at ? ` @ ${at}` : ""}`, d.tier ? `${d.tier} tier` : ""]
    .filter(Boolean)
    .join(", ");
  return (
    `Index answer: ${d.symbol || "the symbol"} is defined at ${d.path}:${span} (${where})` +
    `${defs.length > 1 ? `; ${defs.length - 1} more definition(s) — call loom_code_symbol for all` : ""}.`
  );
}

/** The local-first switch, OFF by default: `LOOM_CODE_LOCAL_FIRST=on` (or the
 *  plugin's `local_first` option, which Claude Code exports as
 *  CLAUDE_PLUGIN_OPTION_LOCAL_FIRST) says "I work from my local tree": the
 *  hook stands down entirely. */
export function localFirstOn(env = process.env) {
  const v = String(env.LOOM_CODE_LOCAL_FIRST || env.CLAUDE_PLUGIN_OPTION_LOCAL_FIRST || "")
    .trim()
    .toLowerCase();
  return v === "on" || v === "true" || v === "1" || v === "yes";
}

/** Claude Code's Read returns this many lines when `limit` is omitted. */
export const DEFAULT_READ_LIMIT = 2000;

/** The line count of a file too large to count (over 4 MiB,
 *  lib/code-policy.mjs countLines): over every cap, so its read is bulk; a
 *  read of it is priced by the mean length of a line in its first bytes
 *  (lib/code-events.mjs estimateTokensRead). */
export const UNCOUNTED_LINES = Number.MAX_SAFE_INTEGER;

/** The 1-based line span a Read covers: whole file when offset/limit are
 *  absent, else offset..offset+limit-1 clipped to the file (limit defaults to
 *  Claude Code's 2000). {start:0,end:0} when the file's length is unknown. */
export function readSpan({ lineCount, offset, limit }) {
  const n = Number(lineCount);
  if (!Number.isFinite(n) || n <= 0) return { start: 0, end: 0 };
  const start = Math.max(1, Math.floor(Number(offset) || 1));
  const want = limit != null && Number(limit) > 0 ? Math.floor(Number(limit)) : DEFAULT_READ_LIMIT;
  const end = Math.min(n, start + want - 1);
  return end >= start ? { start, end } : { start: 0, end: 0 };
}
