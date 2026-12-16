// Repository rules: the plugin's side of memory.instructions_plan and
// memory.instructions_sync, shared by bin/loom-instructions.mjs (the
// loom-promote skill runs it) and the SessionStart hook.
//
// A rule Loom adds to AGENTS.md or CLAUDE.md ends with a marker,
// `<!-- loom:<12 hex>.<8 hex> -->`: the first 12 hex digits of the memory's
// id and 8 of its content hash. SessionStart reads the markers of the
// default branch (`git grep` on the remote-tracking ref, so neither the
// working tree nor an unmerged branch counts) and sends them, with the
// clients that load each file, before it asks for the primer. The server
// then leaves those memories out of the session: the file already says them.
//
// The plan sends the repository's instruction files through redactSecrets
// and applies the server's line edits to the real text, so a secret in a
// file never leaves the machine and is never lost.
//
// Every git call is async and bounded (gitRun) and never asks for a
// credential: SessionStart starts the sync beside its other reads.

import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, lstatSync, readFileSync, readlinkSync } from "node:fs";
import { dirname, isAbsolute, join, posix, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";

import { instructionFile } from "./agent-instructions.mjs";
import { WEEK_MS, countLabel, markQuestionAsked, questionAsked } from "./attention.mjs";
import { teamRulesNamespace } from "./file-context.mjs";
import { spawnDetached } from "./flush-job.mjs";
import {
  askedStatePath,
  loomConfigPath,
  planeEnabled,
  postBoundedResult,
  readConfigFile,
  realPath,
  redactSecrets,
  repoIdentity,
  resolveScope,
  writeConfigMerged,
} from "./loom-client.mjs";
import { lastLookup } from "./repo-scope.mjs";
import { readJsonFile, tmpStatePath, writeJsonFile } from "./tmp-state.mjs";

// The files Claude Code and Codex load (the server's `loaded_path`); "**/"
// matches the root and .claude/ too. For `git grep` and `git show` only:
// `git ls-tree` refuses glob magic (exit 128).
export const PATHSPECS = [
  ":(glob)**/AGENTS.md",
  ":(glob)**/CLAUDE.md",
  ":(glob)**/AGENTS.override.md",
  ":(glob).claude/rules/**/*.md",
];
const LOADED_FILE = /^(?:(?:[^/]+\/)*(?:AGENTS|CLAUDE|AGENTS\.override)\.md|\.claude\/rules\/.+\.md)$/;
// `git grep` output as markerPaths parses it, whatever the user's git config
// says: no line or column numbers, no colour.
const GREP_PLAIN = ["-c", "grep.lineNumber=false", "-c", "grep.column=false", "-c", "color.grep=never"];
// The marker as `git grep -E` matches it, and as a line holds it.
const MARKER_ERE = "<!-- loom:[0-9a-f]{12}\\.[0-9a-f]{8} -->";
const MARKER_IN_TEXT = /<!-- (loom:[0-9a-f]{12}\.[0-9a-f]{8}) -->/g;
/** A marker as the user or a PR names it: `loom:<12 hex>.<8 hex>`. */
export const MARKER_NAME = /^loom:[0-9a-f]{12}\.[0-9a-f]{8}$/;
// The instruction files sent with every plan, beside its target: the ones
// that decide what counts as already stated, and two that only `also_in` names.
const ROOT_FILES = [
  "AGENTS.md",
  "CLAUDE.md",
  "AGENTS.override.md",
  ".claude/CLAUDE.md",
  ".claude/AGENTS.md",
  "GEMINI.md",
  ".github/copilot-instructions.md",
];
const MAX_FILE_BYTES = 262144; // the server's limit on one file's text
const MAX_MARKERS = 2000; // the server's limit on one sync's markers
const MAX_LEVEL_FILES = 1500; // candidate paths for loadedBy (about 500 folders with markers)
const LS_TREE_CHUNK = 200; // paths per ls-tree call: a Windows command line holds 32,767 characters
const LINK_MODE = "120000";
const DAY_MS = 86_400_000;
export const BOT_EMAIL = "loom-instructions@users.noreply.github.com";
// The committer of GitHub's web "Update with rebase".
const GITHUB_COMMITTER = "noreply@github.com";
// Git never asks for a credential inside a hook or a background run.
export const QUIET_GIT_ENV = {
  GIT_TERMINAL_PROMPT: "0",
  GCM_INTERACTIVE: "never",
  GIT_SSH_COMMAND: "ssh -o BatchMode=yes",
};
const UTF8 = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });

/** One git call that never holds the event loop: {code, stdout, failed}.
 *  `failed` for a signal, a timeout, an overflow of maxBuffer or a git that
 *  did not start; else `code` is git's exit status. `input` is written to
 *  stdin; `encoding: "buffer"` gives a Buffer. Never throws. */
export function gitRun(args, cwd, { timeoutMs = 1500, maxBuffer = 8 << 20, env, input, encoding = "utf8" } = {}) {
  return new Promise((done) => {
    const opts = { cwd, encoding, timeout: timeoutMs, maxBuffer, windowsHide: true };
    opts.env = { ...process.env, ...QUIET_GIT_ENV, ...env };
    try {
      const child = execFile("git", args, opts, (error, stdout) => {
        const exitCode = error ? error.code : 0;
        const failed = Boolean(error) && (typeof exitCode !== "number" || error.killed || Boolean(error.signal));
        done({ code: typeof exitCode === "number" ? exitCode : -1, stdout, failed });
      });
      // Git may exit before it reads all of its input.
      child.stdin.on("error", () => {});
      child.stdin.end(input);
    } catch {
      done({ code: -1, stdout: encoding === "buffer" ? Buffer.alloc(0) : "", failed: true });
    }
  });
}

/** The stdout of a git call that exited 0, else null. */
async function gitOut(args, cwd, opts) {
  const run = await gitRun(args, cwd, opts);
  return run.failed || run.code !== 0 ? null : run.stdout;
}

/** Whether `path` (repository-relative, "/" separators) is a file Claude
 *  Code or Codex loads, the shapes PATHSPECS names. */
export const isLoadedFile = (path) => LOADED_FILE.test(path);

/** `refs/remotes/origin/main` as a person reads it: `origin/main`. */
export const shortRef = (ref) => String(ref || "").replace(/^refs\/remotes\//, "");

export const sha256 = (text) => createHash("sha256").update(text, "utf8").digest("hex");

// --- the default branch -------------------------------------------------------

/** The default branch's ref of the remote whose URL is this repository
 *  (repoIdentity(url).id === repoId): what refs/remotes/<remote>/HEAD points
 *  at, else <remote>/main, else <remote>/master. "" when no remote matches:
 *  in a fork whose origin is the fork, the upstream remote is read, and a
 *  checkout with neither is skipped rather than filed under the wrong
 *  repository. */
export async function defaultRef(root, repoId) {
  for (const remote of await repoRemotes(root, repoId)) {
    const ref = await remoteDefaultRef(root, remote);
    if (ref) return ref;
  }
  return "";
}

/** The names of the remotes whose URL is this repository, in config order. */
async function repoRemotes(root, repoId) {
  const listed = await gitOut(["config", "--get-regexp", "^remote\\..*\\.url$"], root);
  const names = [];
  for (const line of (listed || "").split("\n")) {
    const space = line.indexOf(" "); // "remote.<name>.url <url>"
    if (space > 0 && repoIdentity(line.slice(space + 1))?.id === repoId) {
      names.push(line.slice("remote.".length, space - ".url".length));
    }
  }
  return names;
}

async function remoteDefaultRef(root, remote) {
  const base = `refs/remotes/${remote}/`;
  const found = await gitOut(
    ["for-each-ref", "--format=%(refname)%00%(symref)", `${base}HEAD`, `${base}main`, `${base}master`],
    root,
  );
  const refs = new Map((found || "").split("\n").map((line) => line.split("\0")));
  if (refs.has(`${base}HEAD`)) return refs.get(`${base}HEAD`) || `${base}HEAD`;
  return [`${base}main`, `${base}master`].find((ref) => refs.has(ref)) || "";
}

/** {commit, committedAt} of `ref` (epoch seconds), or null. */
export async function commitOf(root, ref) {
  // log.showSignature would print gpg's lines first.
  const out = await gitOut(["log", "-1", "--no-show-signature", "--format=%H %ct", ref, "--"], root);
  const [commit, at] = (out || "").trim().split(" ");
  return /^[0-9a-f]{40}(?:[0-9a-f]{24})?$/.test(commit) ? { commit, committedAt: Number(at) } : null;
}

// --- the markers of one commit ------------------------------------------------

/** {ok: true, markers: [{marker, path, loaded_by}]} or {ok: false, why}.
 *  Each marker once: its first path, and loaded_by the clients that load any
 *  file holding it. `why` is "git" when a git call fails (a partial list
 *  would decline every marker left out) and "too_many" past the server's
 *  2,000 markers or past 1,500 files to look at for loaded_by. `review` reads
 *  the markers alone (`withLoadedBy: false`). */
export async function markersAt(root, ref, { withLoadedBy = true } = {}) {
  const grep = await gitRun([...GREP_PLAIN, "grep", "-z", "-I", "-o", "-E", MARKER_ERE, ref, "--", ...PATHSPECS], root);
  // Exit 1 with no output: no file holds a marker.
  if (grep.failed || (grep.code !== 0 && !(grep.code === 1 && grep.stdout === ""))) return { ok: false, why: "git" };
  const found = markerPaths(grep.stdout, `${ref}:`);
  if (!found) return { ok: false, why: "git" };
  if (found.size > MAX_MARKERS) return { ok: false, why: "too_many" };
  const markers = [...found].map(([marker, paths]) => ({ marker, path: paths[0] }));
  if (!withLoadedBy || !found.size) return { ok: true, markers };
  const files = [...new Set([...found.values()].flat())];
  const candidates = levelFiles(files);
  if (candidates.length > MAX_LEVEL_FILES) return { ok: false, why: "too_many" };
  const tree = await treeAt(root, ref, candidates);
  const texts = tree && (await blobTexts(root, tree, textsNeeded(files, tree)));
  if (!texts) return { ok: false, why: "git" };
  const clients = loadedBy(files, tree, texts);
  for (const entry of markers) {
    const union = new Set(found.get(entry.marker).flatMap((path) => clients[path]));
    entry.loaded_by = CLIENTS.filter((client) => union.has(client));
  }
  return { ok: true, markers };
}

/** marker → the paths that hold it, from `git grep -z -o` records
 *  "<ref>:<path>\0<match>\n". A path holds no NUL, so each record parses
 *  whatever else the path holds. null when a record does not parse: a list
 *  cut short would decline every marker after it. */
function markerPaths(out, prefix) {
  const found = new Map();
  let end = 0;
  for (const m of out.matchAll(/([^\0]*)\0<!-- (loom:[0-9a-f]{12}\.[0-9a-f]{8}) -->\n/gy)) {
    const [, named, marker] = m;
    end = m.index + m[0].length;
    const path = named.startsWith(prefix) ? named.slice(prefix.length) : named;
    const paths = found.get(marker);
    if (!paths) found.set(marker, [path]);
    else if (!paths.includes(path)) paths.push(path);
  }
  return end === out.length ? found : null;
}

const CLIENTS = ["claude-code", "codex"];
const inFolder = (folder, name) => (folder ? `${folder}/${name}` : name);
const claudeFilesOf = (level) => (level ? [`${level}/CLAUDE.md`] : ["CLAUDE.md", ".claude/CLAUDE.md"]);
const agentsFilesOf = (level) => (level ? [`${level}/AGENTS.md`] : ["AGENTS.md", ".claude/AGENTS.md"]);

/** The folder whose files decide who loads `path`: its own, except that
 *  .claude/CLAUDE.md and .claude/AGENTS.md are the root's (""). null for a
 *  .claude/rules/ file, which Claude Code alone loads whatever lies beside it. */
function levelOf(path) {
  if (path.startsWith(".claude/rules/")) return null;
  if (path === ".claude/CLAUDE.md" || path === ".claude/AGENTS.md") return "";
  const folder = posix.dirname(path);
  return folder === "." ? "" : folder;
}

/** Every file that decides who loads the marker files `files`, by literal path. */
function levelFiles(files) {
  const levels = new Set(files.map(levelOf).filter((level) => level !== null));
  const out = [];
  for (const level of levels) {
    out.push(...["AGENTS.md", "AGENTS.override.md", "CLAUDE.md"].map((name) => inFolder(level, name)));
    if (!level) out.push(".claude/CLAUDE.md", ".claude/AGENTS.md");
  }
  return out;
}

/** path → {mode, oid} for the `candidates` that are files at `ref`, or null
 *  when git fails. Literal paths only, LS_TREE_CHUNK at a time: a recursive
 *  listing of a large repository would overflow the buffer. */
async function treeAt(root, ref, candidates) {
  const wanted = new Set(candidates);
  const tree = new Map();
  for (let i = 0; i < candidates.length; i += LS_TREE_CHUNK) {
    const chunk = candidates.slice(i, i + LS_TREE_CHUNK);
    const listed = await gitOut(["--literal-pathspecs", "ls-tree", "-z", ref, "--", ...chunk], root);
    if (listed === null) return null;
    for (const record of listed.split("\0")) {
      // "<mode> <type> <oid>\t<path>"; a folder of a candidate's name prints as a tree.
      const tab = record.indexOf("\t");
      const [mode, type, oid] = record.slice(0, tab).split(" ");
      const path = record.slice(tab + 1);
      if (type === "blob" && wanted.has(path)) tree.set(path, { mode, oid });
    }
  }
  return tree;
}

/** The files whose text loadedBy reads: every link (its text is the path it
 *  names), and each CLAUDE.md of a level whose AGENTS.md holds a marker. */
function textsNeeded(files, tree) {
  const needed = new Set([...tree].filter(([, entry]) => entry.mode === LINK_MODE).map(([path]) => path));
  for (const file of files) {
    if (posix.basename(file) !== "AGENTS.md") continue;
    for (const claude of claudeFilesOf(levelOf(file))) if (tree.has(claude)) needed.add(claude);
  }
  return [...needed];
}

/** {path: text} for `paths`, from one `git cat-file --batch`; null when git
 *  fails or does not answer for one of them. */
async function blobTexts(root, tree, paths) {
  if (!paths.length) return {};
  const oids = paths.map((path) => tree.get(path).oid);
  const out = await gitOut(["cat-file", "--batch"], root, { input: `${oids.join("\n")}\n`, encoding: "buffer" });
  const byOid = new Map();
  // Each answer: "<oid> blob <size>\n", <size> bytes, "\n".
  for (let at = 0; out && at < out.length; ) {
    const eol = out.indexOf(10, at);
    const [oid, type, size] = out.toString("utf8", at, eol < 0 ? out.length : eol).split(" ");
    if (eol < 0 || type !== "blob") return null;
    byOid.set(oid, out.toString("utf8", eol + 1, eol + 1 + Number(size)));
    at = eol + 1 + Number(size) + 1;
  }
  const texts = {};
  for (const [i, path] of paths.entries()) {
    if (!byOid.has(oids[i])) return null;
    texts[path] = byOid.get(oids[i]);
  }
  return texts;
}

/** Whether `text` holds anything outside HTML comments. */
const hasText = (text) => text.replace(/<!--[\s\S]*?-->/g, "").trim() !== "";

/** Whether a line of `text` (the file `importer`) outside a code fence and an
 *  HTML comment is `@<path>` naming `target`, read from the importer's folder. */
function importsText(text, importer, target) {
  let fence = "";
  for (const line of text
    .replace(/^﻿/, "")
    .replace(/<!--[\s\S]*?-->/g, "")
    .split(/\r?\n/)) {
    const trimmed = line.trim();
    // \x60 is a backtick, spelled so that no tool reading this file takes it for a string.
    const mark = /^(?:\x60{3,}|~{3,})/.exec(trimmed)?.[0];
    // A fence ends at a run of its own character, at least as long.
    if (mark && !fence) fence = mark;
    else if (mark?.startsWith(fence)) fence = "";
    const to = !mark && !fence && /^@(\S+)$/.exec(trimmed)?.[1];
    if (to && posix.normalize(posix.join(posix.dirname(importer), to)) === target) return true;
  }
  return false;
}

/** {path: ["claude-code"?, "codex"?]} for the marker files `paths` at one
 *  commit, from `tree` (path → {mode, oid}) and `texts` (path → text, a
 *  link's text being the path it names). Pure. Per level d:
 *  - codex reads d/AGENTS.override.md, else d/AGENTS.md (never under .claude/);
 *  - claude-code reads every CLAUDE.md of d (the root's are CLAUDE.md and
 *    .claude/CLAUDE.md) and every .claude/rules/ file, and d's AGENTS.md (at
 *    the root also .claude/AGENTS.md) when no CLAUDE.md of d holds text
 *    outside HTML comments, or one imports it (`@AGENTS.md`);
 *  - a link is read as the file it names. A CLAUDE.md link to an AGENTS.md
 *    of its level imports it and holds no text; any other CLAUDE.md link
 *    holds text and imports nothing (the safe side: nothing more is hidden).
 *  This is instructionFile's rule (lib/agent-instructions.mjs) applied to the
 *  tree. CLAUDE.local.md and the files above the checkout differ per machine
 *  and are not read. */
export function loadedBy(paths, tree, texts) {
  const isLink = (path) => tree.get(path)?.mode === LINK_MODE;
  const linkTarget = (path) => {
    const to = String(texts[path] ?? "");
    return to.startsWith("/") ? "" : posix.normalize(posix.join(posix.dirname(path), to));
  };
  const readAs = (path) => (isLink(path) ? linkTarget(path) : path);
  const reads = new Map(); // path → Set of clients that load it
  const load = (path, client) => {
    if (!reads.has(path)) reads.set(path, new Set());
    reads.get(path).add(client);
  };
  for (const level of new Set(paths.map(levelOf).filter((level) => level !== null))) {
    const codexFile = [inFolder(level, "AGENTS.override.md"), inFolder(level, "AGENTS.md")].find((p) => tree.has(p));
    if (codexFile) load(readAs(codexFile), "codex");
    const agents = agentsFilesOf(level);
    const claudes = claudeFilesOf(level).filter((path) => tree.has(path));
    const holdsText = (claude) =>
      isLink(claude) ? !agents.includes(linkTarget(claude)) : hasText(String(texts[claude] ?? ""));
    const imports = (claude, file) =>
      isLink(claude) ? linkTarget(claude) === file : importsText(String(texts[claude] ?? ""), claude, file);
    for (const claude of claudes) load(readAs(claude), "claude-code");
    const anyText = claudes.some(holdsText);
    for (const file of agents.filter((path) => tree.has(path))) {
      if (!anyText || claudes.some((claude) => imports(claude, file))) load(readAs(file), "claude-code");
    }
  }
  const out = {};
  for (const path of paths) {
    const clients = path.startsWith(".claude/rules/") ? new Set(["claude-code"]) : reads.get(path) || new Set();
    out[path] = CLIENTS.filter((client) => clients.has(client));
  }
  return out;
}

// --- namespaces ---------------------------------------------------------------

/** The namespaces CI names (LOOM_NAMESPACES, a comma list). */
export function ciNamespaces(env = process.env) {
  const names = String(env.LOOM_NAMESPACES || "").split(",");
  return [...new Set(names.map((name) => name.trim()).filter(Boolean))];
}

/** {namespaces, optional_namespaces, include_taken_up}: what every plan,
 *  sync, review and decline of a marker sends, so a sync writes where the
 *  plan read. `named` (--namespace values) alone when given; with `ci`,
 *  LOOM_NAMESPACES with no taken-up ones; else the write namespace, the
 *  checkout's code namespace in `optional_namespaces` (the person never
 *  named it, so a refused one is skipped, not an error) and the namespaces
 *  the person took up. Pure. */
export function planNamespaces(scope, { named = [], ci = false, codeNamespace = "" } = {}) {
  if (named.length) return { namespaces: [...new Set(named)], optional_namespaces: [], include_taken_up: false };
  if (ci) return { namespaces: ciNamespaces(), optional_namespaces: [], include_taken_up: false };
  const optional = codeNamespace && codeNamespace !== scope.namespace ? [codeNamespace] : [];
  return { namespaces: [scope.namespace], optional_namespaces: optional, include_taken_up: true };
}

/** planNamespaces with the checkout's code namespace: the repository's
 *  primary one, where its team rules live, from the last repository lookup
 *  the hooks cached (no request). */
export function checkoutNamespaces(scope, root, opts = {}) {
  const local = root && !opts.ci && !opts.named?.length;
  const codeNamespace = local ? teamRulesNamespace(lastLookup(root), scope) : "";
  return planNamespaces(scope, { ...opts, codeNamespace });
}

/** What a numbered decline, keep or undecline sends: the namespace the plan
 *  read the rule from and no other, so a token that cannot write it gets
 *  `not_writable` naming it, never a silent `unmatched`. */
export function entryNamespaces(entry) {
  return { namespaces: [entry.namespace], optional_namespaces: [], include_taken_up: false };
}

// --- the sync -----------------------------------------------------------------

const SYNC_STATE = "instructions-sync";
// Failed outcomes the next session does not retry: for the same commit
// (`too_many` holds until the tree changes), or for a day whatever the commit
// (a grant or a server upgrade reaches the sync by then; a new token is a new
// state file, since askedStatePath keys by server and token). `git`,
// `http_<status>` and `unreachable` are retried at the next session start. An
// ok outcome that names unwritable namespaces is retried for its commit after
// a day: the server answers from the tree and its stored refs whether or not
// the retry applies anything, so the partial line stays until a writer syncs.
const DONE_FOR_COMMIT = new Set(["too_many"]);
const RETRY_DAILY = new Set(["no_namespace", "not_writable", "too_many_namespaces", "old_server"]);

/** Whether `commit` needs a sync, given the last saved outcome. */
function syncDue(last, commit, now) {
  if (!last || typeof last !== "object") return true;
  const fresh = now - Number(last.at || 0) < DAY_MS;
  if (last.ok) return last.commit !== commit || (Boolean(last.unwritable?.length) && !fresh);
  if (RETRY_DAILY.has(last.why)) return !fresh;
  if (DONE_FOR_COMMIT.has(last.why)) return last.commit !== commit;
  return true;
}

/** The saved outcomes of one checkout, by repository id. */
function savedOutcomes(file) {
  const saved = readJsonFile(file, {});
  return saved && typeof saved === "object" && !Array.isArray(saved) ? saved : {};
}

/** Sync the markers of the default branch (or `ref`) when the repository's
 *  commit changed since the last saved sync (`syncDue`; `force` skips that).
 *  Saves the outcome of every try that names a ref: {commit, ok, why, ns,
 *  unwritable, ref, at} under the repository id. Resolves to {ref, commit,
 *  markers (the count sent), outcome, body} after a request; {ref, skipped:
 *  why} when git could not read the ref ("git") or it holds too many markers
 *  ("too_many"); {skipped: "no_remote"} when no remote is the repository;
 *  null when there is nothing to sync. Throws only for a server URL it
 *  cannot use (EndpointError) or a fault: SessionStart catches. */
export async function syncFromDefaultBranch(
  scope,
  root,
  { token, serverUrl, ref = "", force = false, ns, timeoutMs = 1000, now = Date.now() } = {},
) {
  if (!scope?.repo || !root) return null;
  const at = ref || (await defaultRef(root, scope.repo.id));
  if (!at) return { skipped: "no_remote" };
  const head = await commitOf(root, at);
  const file = askedStatePath(SYNC_STATE, root);
  const sent = ns || checkoutNamespaces(scope, root);
  const save = (outcome) =>
    writeJsonFile(file, {
      ...savedOutcomes(file),
      [scope.repo.id]: { commit: head?.commit || "", ref: at, ns: sent.namespaces[0] || "", at: now, ...outcome },
    });
  if (!head) {
    save({ ok: false, why: "git", unwritable: [] });
    return { ref: at, skipped: "git" };
  }
  if (!force && !syncDue(savedOutcomes(file)[scope.repo.id], head.commit, now)) return null;
  const found = await markersAt(root, at);
  if (!found.ok) {
    save({ ok: false, why: found.why, unwritable: [] });
    return { ref: at, skipped: found.why };
  }
  const body = {
    org: scope.org,
    repo: `repo:${scope.repo.id}`,
    repo_name: scope.repo.slug,
    commit: head.commit,
    committed_at: head.committedAt,
    markers: found.markers,
    ...sent,
  };
  const res = await postBoundedResult("memory.instructions_sync", body, { token, serverUrl, timeoutMs });
  const outcome = syncOutcome(res);
  save(outcome);
  return { ref: at, commit: head.commit, markers: found.markers.length, outcome, body: res.body };
}

/** {ok, why, ns?, unwritable} from a sync answer. Pure. ok: a 200 with
 *  reason "", `unwritable` its unwritable_namespaces. why: "old_server" for
 *  a 404 (the server has no such op); the reason of a 200 that has one, with
 *  `ns` the refused namespace for "not_writable"; "http_<status>" for any
 *  other answer; "unreachable" when none came. */
export function syncOutcome(res) {
  const status = res?.status || 0;
  const body = res?.body && typeof res.body === "object" ? res.body : {};
  if (status === 200 && !body.reason) {
    const unwritable = Array.isArray(body.unwritable_namespaces) ? body.unwritable_namespaces.map(String) : [];
    return { ok: true, why: "", unwritable };
  }
  if (status === 200) {
    const ns = body.reason === "not_writable" ? { ns: String(body.refused_namespace || "") } : {};
    return { ok: false, why: String(body.reason), ...ns, unwritable: [] };
  }
  if (status === 404) return { ok: false, why: "old_server", unwritable: [] };
  return { ok: false, why: status ? `http_${status}` : "unreachable", unwritable: [] };
}

/** The saved outcome of this checkout's last sync of the repository, or
 *  null: the client check's input. Reads the file the sync writes, so it
 *  runs where this process names the hooks' server and token. */
export function lastSyncOutcome(root, repoId) {
  if (!root || !repoId) return null;
  return savedOutcomes(askedStatePath(SYNC_STATE, root))[repoId] || null;
}

const SYNC_GAP = {
  git: (o) => `git could not read ${shortRef(o.ref)}; run git fetch, then start a new session`,
  too_many: (o) =>
    `more than 2,000 Loom markers, or markers in more than 500 folders, on ${shortRef(o.ref)}; ` +
    "run loom-instructions sync to see the count",
  no_namespace: (o) => `this token can neither read nor write ${o.ns}; ask its admin for writer access`,
  not_writable: (o) =>
    `this token cannot write ${o.ns}; merged rules are hidden once the CI sync job or a writer token syncs`,
  too_many_namespaces: () => "the token writes more than 16 namespaces; pass --namespace to loom-instructions sync",
  old_server: () => "the server does not have repository rules yet; the Loom operator updates the server",
  unreachable: () => "the server did not answer; start a new session once the server check passes",
};

/** The client check's line for a failed sync outcome, or for an ok one that
 *  names namespaces the token cannot write; "" otherwise. Pure. */
export function syncGapLine(outcome) {
  if (!outcome) return "";
  if (outcome.ok) {
    const names = Array.isArray(outcome.unwritable) ? outcome.unwritable : [];
    if (!names.length) return "";
    return (
      `partial: repository rules sync — this token cannot write ${names.join(", ")}; merged rules from ` +
      `${names.length === 1 ? "it" : "them"} stay in your sessions until the CI sync job or a writer token syncs`
    );
  }
  const why = String(outcome.why || "");
  const http = /^http_(\d+)$/.exec(why);
  const cause = http
    ? `the server answered HTTP ${http[1]}; fix the server or token check above, then start a new session`
    : SYNC_GAP[why]?.(outcome);
  return cause ? `unavailable: repository rules sync — ${cause}` : "";
}

// --- the files a plan sends -----------------------------------------------------

/** A file's text as UTF-8, with a byte order mark kept so the hash of what
 *  is sent matches the server's: {text}, {why: "too_large" | "not_utf8"},
 *  or {} for a file that cannot be read (missing, a folder). */
export function readFileText(file) {
  let bytes;
  try {
    bytes = readFileSync(file);
  } catch {
    return {};
  }
  if (bytes.length > MAX_FILE_BYTES) return { why: "too_large" };
  try {
    return { text: UTF8.decode(bytes) };
  } catch {
    return { why: "not_utf8" };
  }
}

/** The repository-relative paths of `rels` the index holds as links (mode
 *  120000): where core.symlinks is false (Windows) git checks a link out as
 *  a plain file holding the path it names. */
async function indexLinks(root, rels) {
  if (!rels.length) return new Set();
  const out = await gitOut(["--literal-pathspecs", "ls-files", "-s", "-z", "--", ...rels], root);
  const links = new Set();
  for (const record of (out || "").split("\0")) {
    const tab = record.indexOf("\t");
    if (tab > 0 && record.startsWith(`${LINK_MODE} `)) links.add(record.slice(tab + 1));
  }
  return links;
}

/** The absolute path `rel` names once one link is followed: its own path
 *  when it is no link or missing. */
function pointsTo(root, rel, links) {
  const file = join(root, rel);
  try {
    if (lstatSync(file).isSymbolicLink()) return resolve(dirname(file), readlinkSync(file));
    if (links.has(rel)) return resolve(dirname(file), readFileSync(file, "utf8").trim());
  } catch {
    /* a missing file: as given */
  }
  return file;
}

function resolveWith(root, rel, links) {
  const inside = relative(realPath(root), realPath(pointsTo(root, rel, links)));
  if (!inside || inside === ".." || inside.startsWith(`..${sep}`) || isAbsolute(inside)) return { outside: true };
  return { path: inside.split(sep).join("/") };
}

/** {path} — `rel` with its links resolved, repository-relative — or
 *  {outside: true}. A missing file comes back as given. Where
 *  core.symlinks=false a link is a plain file holding its target, resolved
 *  the same way when the index holds it with mode 120000. The plan writes
 *  the resolved path, so a write never replaces a link. */
export async function resolveTarget(root, rel) {
  return resolveWith(root, rel, await indexLinks(root, [rel]));
}

/** {files: [{path, text}], skipped: [{path, why}]} for ROOT_FILES and
 *  `target` (repository-relative, already resolved), each at most 256 KiB of
 *  UTF-8. A path whose links resolve to another path of the list is left
 *  out, so a CLAUDE.md linked to AGENTS.md is sent once, as AGENTS.md; any
 *  other link is sent under its own path with the text it reads. */
export async function readRootFiles(root, target) {
  const wanted = [...new Set([...ROOT_FILES, target])];
  const present = wanted.filter((rel) => existsSync(join(root, rel)) || isLink(join(root, rel)));
  const links = await indexLinks(root, present);
  const files = [];
  const skipped = [];
  for (const rel of present) {
    const resolved = resolveWith(root, rel, links);
    if (resolved.path && resolved.path !== rel && wanted.includes(resolved.path)) continue;
    const read = readFileText(resolved.path ? join(root, resolved.path) : join(root, rel));
    if (read.text !== undefined) files.push({ path: rel, text: read.text });
    else if (read.why) skipped.push({ path: rel, why: read.why });
  }
  return { files, skipped };
}

function isLink(file) {
  try {
    return lstatSync(file).isSymbolicLink();
  } catch {
    return false;
  }
}

const lineCount = (text) => text.split("\n").length;

/** The only way file text leaves the machine: readRootFiles with every text
 *  through redactSecrets. `keyBlock` is true when the target's redacted text
 *  has fewer lines than its real one (a multi-line private key block): its
 *  line edits would land on the wrong lines. */
export async function redactedRootFiles(root, target) {
  const { files, skipped } = await readRootFiles(root, target);
  let keyBlock = false;
  const redacted = files.map(({ path, text }) => {
    const sent = redactSecrets(text);
    if (path === target && lineCount(sent) !== lineCount(text)) keyBlock = true;
    return { path, text: sent };
  });
  return { files: redacted, skipped, keyBlock };
}

/** The file the agent loads, repository-relative with "/" separators:
 *  1. Codex: AGENTS.override.md when present (in a folder that has one,
 *     Codex never reads AGENTS.md), else AGENTS.md.
 *  2. Others, where none of AGENTS.md, CLAUDE.md, .claude/CLAUDE.md and
 *     .claude/AGENTS.md exists: AGENTS.md, which both clients read.
 *  3. Otherwise instructionFile's choice (lib/agent-instructions.mjs).
 *  It names a link by its own path: callers pass it to resolveTarget. */
export function targetFile(root, client) {
  if (client === "codex") return existsSync(join(root, "AGENTS.override.md")) ? "AGENTS.override.md" : "AGENTS.md";
  const known = ["AGENTS.md", "CLAUDE.md", ".claude/CLAUDE.md", ".claude/AGENTS.md"];
  if (!known.some((rel) => existsSync(join(root, rel)))) return "AGENTS.md";
  return relative(root, instructionFile(root, client)).split(sep).join("/");
}

// --- line edits ----------------------------------------------------------------

/** `text` split at "\n" as the server splits it: each line without its end,
 *  and each end ("\n", "\r\n", or "" for a last line without one). */
function splitLines(text) {
  const parts = text.split("\n");
  const last = parts.pop();
  const lines = [];
  const ends = [];
  for (const part of parts) {
    const crlf = part.endsWith("\r");
    lines.push(crlf ? part.slice(0, -1) : part);
    ends.push(crlf ? "\r\n" : "\n");
  }
  if (last) {
    lines.push(last);
    ends.push("");
  }
  return { lines, ends };
}

/** The lines of `text` without their ends or a byte order mark, numbered
 *  from 0 as the server's line N is index N - 1. */
export function textLines(text) {
  return splitLines(text.replace(/^﻿/, "")).lines;
}

// Python's str.rstrip(): the server strips these before it appends a marker.
const trailingSpace = (line) => line.replace(/[\p{White_Space}\u001c-\u001f]+$/u, "");

/** `text` with the server's line edits applied (InstructionEdit, in the
 *  order given), exactly as the server applies them: a replaced or marked
 *  line keeps its line end, an inserted one takes the file's (CRLF when most
 *  lines end so), the last line keeps whether it ended with one, an empty
 *  text gains one, and a byte order mark stays. null for an edit past the
 *  text's lines. */
export function applyEdits(text, edits) {
  const bom = text.startsWith("﻿");
  const { lines, ends } = splitLines(bom ? text.slice(1) : text);
  const crlf = ends.filter((end) => end === "\r\n").length;
  const eol = crlf > ends.filter((end) => end === "\n").length ? "\r\n" : "\n";
  const finalEol = !lines.length || ends[ends.length - 1] !== "";
  const rows = lines.map((line, i) => [line, ends[i]]);
  for (const edit of edits) {
    const i = edit.line - 1;
    if (!(i >= 0 && i < rows.length + (edit.op === "insert" ? 1 : 0))) return null;
    if (edit.op === "replace") rows[i][0] = String(edit.lines[0]);
    else if (edit.op === "remove") rows.splice(i, 1);
    else if (edit.op === "mark") rows[i][0] = `${trailingSpace(rows[i][0])} <!-- ${edit.marker} -->`;
    else if (edit.op === "insert") rows.splice(i, 0, ...edit.lines.map((line) => [String(line), ""]));
    else return null;
  }
  let out = bom ? "﻿" : "";
  rows.forEach(([line, end], n) => {
    out += line + (n < rows.length - 1 || finalEol ? end || eol : "");
  });
  return out;
}

/** Where old line `oldLine` (1-based) stands once `edits` are applied: plus
 *  the lines inserted at or before it, minus the lines removed before it.
 *  For a removed line, the line its text goes back before ("keep N"). Pure. */
export function newLineOf(edits, oldLine) {
  let at = oldLine;
  for (const edit of edits) {
    if (edit.op === "insert" && edit.line <= oldLine) at += edit.lines.length;
    else if (edit.op === "remove" && edit.line < oldLine) at -= 1;
  }
  return at;
}

/** The 1-based line of `text` that holds `marker`, 0 when none does. */
export function lineWithMarker(text, marker) {
  const want = `<!-- ${marker} -->`;
  return textLines(text).findIndex((line) => line.includes(want)) + 1;
}

/** Every marker `line` holds, as `loom:<12>.<8>`. */
export const markersIn = (line) => [...line.matchAll(MARKER_IN_TEXT)].map((m) => m[1]);

// --- the saved plan ------------------------------------------------------------

// Keyed by repository and checkout: two checkouts of one repository number
// their own plans.
const planFile = (repoId, root) => tmpStatePath("instructions-plan", `${repoId}\n${realPath(root)}`);

/** The saved plan of the repository's checkout at `root`, or null:
 *  {target, after_sha256, next, entries: {"<n>": {op, marker, memory_id,
 *  namespace, text, line, old, at}}}. `op` is "+", "~", "-" or "?";
 *  `namespace` is the namespace the plan read the rule from; `marker` is
 *  the line's marker after the plan ("~": the new one; "-": the removed
 *  line's); `text` is the rule or file line cut to 60 characters; `old`
 *  ("~", "-") is the real line before the plan; `at` ("-") is where it goes
 *  back (newLineOf). */
export function readSavedPlan(repoId, root) {
  const saved = readJsonFile(planFile(repoId, root), null);
  return saved && typeof saved === "object" && saved.entries && typeof saved.entries === "object" ? saved : null;
}

/** Number this plan's entries and save them; returns them with their
 *  numbers (`n`). The numbers continue the saved plan when it is for the
 *  same target and the target's text before this plan hashes to its
 *  after_sha256 (a plan on the last one's output, such as "add 7 anyway"),
 *  and each removed line of the old entries moves with this plan's `edits`;
 *  otherwise they start at 1 and the old entries are dropped. */
export function savePlan(repoId, root, { target, beforeSha256, afterSha256, entries, edits = [] }) {
  const saved = readSavedPlan(repoId, root);
  const continues = saved?.target === target && saved.after_sha256 === beforeSha256;
  let next = continues ? Number(saved.next) || 1 : 1;
  const numbered = entries.map((entry) => ({ ...entry, n: next++ }));
  const kept = continues ? saved.entries : {};
  for (const entry of Object.values(kept)) if (entry?.op === "-") entry.at = newLineOf(edits, entry.at);
  const added = Object.fromEntries(numbered.map(({ n, ...entry }) => [String(n), entry]));
  writeJsonFile(planFile(repoId, root), { target, after_sha256: afterSha256, next, entries: { ...kept, ...added } });
  return numbered;
}

/** Carry the saved plan across a decline or keep that edited the target
 *  from `before` to `after`, when `before` was the plan's output: its
 *  after_sha256 becomes `after`'s, so the next keep and a plan on this text
 *  continue the numbers, and each removed line moves with the line removed
 *  at `removedLine` or with entry `keptNumber` put back. Lines that went back
 *  before the same line keep their order in the old text. */
export function noteTargetEdited(repoId, root, before, after, { removedLine = 0, keptNumber = "" } = {}) {
  const saved = readSavedPlan(repoId, root);
  if (!saved || saved.after_sha256 !== sha256(before)) return;
  const back = saved.entries[keptNumber];
  for (const [n, entry] of Object.entries(saved.entries)) {
    if (entry?.op !== "-" || n === keptNumber) continue;
    if (removedLine && entry.at > removedLine) entry.at -= 1;
    if (back && (entry.at > back.at || (entry.at === back.at && entry.line > back.line))) entry.at += 1;
  }
  writeJsonFile(planFile(repoId, root), { ...saved, after_sha256: sha256(after) });
}

// --- commits the CI workflow wrote ------------------------------------------------

/** A commit the workflow wrote: author BOT_EMAIL, a `Loom-Instructions:`
 *  trailer, and committer BOT_EMAIL or GitHub's (the web "Update with
 *  rebase"). A person who rebases or amends it is its committer, so it is
 *  theirs. The one test for the guarded plan, `foreign-commits` and `review`. */
export function isLoomCommit({ authorEmail, committerEmail, trailers }) {
  const author = String(authorEmail || "").toLowerCase();
  const committer = String(committerEmail || "").toLowerCase();
  const trailerText = [].concat(trailers || []).join("\n");
  return (
    author === BOT_EMAIL &&
    /^Loom-Instructions:/im.test(trailerText) &&
    (committer === BOT_EMAIL || committer === GITHUB_COMMITTER)
  );
}

// --- the offer state ------------------------------------------------------------

/** The repository's offer state in ~/.loom/config.json ("instructions_offer"):
 *  {off, last, unanswered, shown_at, pending: {n, target, at} | null,
 *  refreshing_at}; {} when none is saved. `last`, `pending.at` and
 *  `refreshing_at` are epoch milliseconds; `shown_at` is the epoch second of
 *  the last printed offer, which every plugin plan sends as `offer_shown_at`. */
export function offerState(repoId) {
  const all = readConfigFile(loomConfigPath()).instructions_offer;
  const state = all && typeof all === "object" ? all[repoId] : null;
  return state && typeof state === "object" ? state : {};
}

/** Merge `patch` into the repository's offer state. Throws when the config
 *  file cannot be written. */
export function setOfferState(repoId, patch) {
  const path = loomConfigPath();
  const all = readConfigFile(path).instructions_offer;
  const others = all && typeof all === "object" && !Array.isArray(all) ? all : {};
  writeConfigMerged(path, { instructions_offer: { ...others, [repoId]: { ...offerState(repoId), ...patch } } });
}

// The largest offer_shown_at the server takes (a UInt32 of epoch seconds).
const MAX_SHOWN_AT = 4_294_967_295;

/** The `offer_shown_at` every plugin plan of the repository sends: the epoch
 *  second of the last printed offer, 0 for none. A value the server would
 *  refuse is sent as 0, so a hand-edited config never fails a plan. */
export function offerShownAt(repoId) {
  const shownAt = Number(offerState(repoId).shown_at);
  return Number.isInteger(shownAt) && shownAt > 0 && shownAt <= MAX_SHOWN_AT ? shownAt : 0;
}

// --- the session-start offer ------------------------------------------------------
//
// At most once a week per repository, SessionStart's "needs attention" section
// offers to add the rules Loom holds for the repository (slot 4). The primer
// never waits for a plan: the count comes from a background plan with
// `count_only` that an earlier session started (`maybeRefreshOffer`), saved
// as the offer state's `pending`. An offer counts as made only when the
// composer prints it as its own line (`noteOfferPrinted`, after compose).

const OFFER_KEY_PREFIX = "instructions_offer:";
const OFFER_NOUN = "memories that could become rules";
const OFFER_SLOT = 4;
const OFFER_MIN_RULES = 2; // one rule is not worth a question
const OFFER_MAX_UNANSWERED = 2; // two printed offers with no plan since: no more offers
const REPO_NAME_MAX = 32; // a longer name would take the line past 40 tokens
const RULES_BRANCH = "refs/heads/loom/instructions"; // the CI workflow's rules branch
const LS_REMOTE_TIMEOUT_MS = 10_000;
const REFRESH_TIMEOUT_MS = 20_000;
const REFRESH_LIMIT = 10;
const INSTRUCTIONS_BIN = fileURLToPath(new URL("../bin/loom-instructions.mjs", import.meta.url));

/** The attention item's key for the repository's offer. */
export const offerKey = (repoId) => `${OFFER_KEY_PREFIX}${repoId}`;
const isOffer = (item) => String(item?.key).startsWith(OFFER_KEY_PREFIX);

/** How long ago `at` (epoch milliseconds) was; a missing time is long ago. */
const ageOf = (at, now) => now - (Number(at) || 0);

/** The offer's line. Its fixed words are 103 characters; with "9+", a
 *  32-character name and AGENTS.override.md it is 155, 39 tokens: under the
 *  composer's 40-token line cap, which would cut it mid-sentence. */
export function offerLine(n, slug, target) {
  const name = String(slug || "")
    .split("/")
    .pop();
  const repo = name && name.length <= REPO_NAME_MAX ? name : "this repository";
  return (
    `${countLabel(n)} memories for ${repo} could become rules in ${posix.basename(String(target))}. ` +
    "At a natural break, offer once to add them (loom-promote skill)."
  );
}

/** Start `loom-instructions offer-refresh` detached, with `job` ({root,
 *  client}) in its job file. True when it started. */
function startOfferRefresh(job, spawnImpl) {
  return spawnDetached([INSTRUCTIONS_BIN, "offer-refresh"], JSON.stringify(job), {
    kind: "instructions-offer",
    spawnImpl,
  });
}

/** SessionStart's attention provider for the offer. It reads the offer state
 *  alone (no request, no git call), so the primer never waits for it:
 *  - [] with the memory plane off, no repository, the offers turned off, two
 *    printed offers unanswered, or an offer printed less than a week ago;
 *  - the slot-4 item while a count of 2 or more rules is less than a week old;
 *  - otherwise [], and once a day at most it starts the background plan that
 *    saves a new count (`refreshing_at` holds when it last did).
 *  It writes nothing for the item: whether the composer prints it is known
 *  only after compose (`noteOfferPrinted`). Never throws. */
export async function instructionsOfferProvider({
  scope,
  root = "",
  client = "claude-code",
  now = Date.now(),
  spawnImpl,
} = {}) {
  try {
    if (!planeEnabled("memory") || !scope?.repo) return [];
    const repoId = scope.repo.id;
    const state = offerState(repoId);
    const unanswered = Number(state.unanswered) || 0;
    if (state.off || unanswered >= OFFER_MAX_UNANSWERED || ageOf(state.last, now) < WEEK_MS) return [];
    const pending = state.pending;
    const ready = Number(pending?.n) || 0;
    if (ready >= OFFER_MIN_RULES && ageOf(pending.at, now) < WEEK_MS) {
      const line = offerLine(ready, scope.repo.slug, pending.target || "AGENTS.md");
      return [{ slot: OFFER_SLOT, key: offerKey(repoId), line, noun: OFFER_NOUN, count: ready }];
    }
    if (root && ageOf(state.refreshing_at, now) >= DAY_MS) {
      // Stamped first: a config that cannot be written starts no refresh at every session.
      setOfferState(repoId, { refreshing_at: now });
      startOfferRefresh({ root, client }, spawnImpl);
    }
    return [];
  } catch {
    return [];
  }
}

/** Before compose: X1 allows Loom one question a session, and the offer asks
 *  one. When the session already asked it (`questionAsked`), or a slot-1 item
 *  with a line will (design 06's out-of-date question, printed first), the
 *  offer keeps its count and loses its line, so the composer counts it in
 *  "Also waiting" and does not print it. Every other item is returned as it is. */
export function offerYields(items, sessionId) {
  if (!items.some(isOffer)) return items;
  const taken = items.some((item) => item.slot === 1 && item.line) || questionAsked(sessionId);
  return taken ? items.map((item) => (isOffer(item) ? { ...item, line: "" } : item)) : items;
}

/** After compose, with the keys the composer printed as their own line. When
 *  the repository's offer is among them: the offer takes the session's
 *  question (markQuestionAsked, so no other Loom question is asked this
 *  session), the offer state records it (`last`, `shown_at`, one more
 *  unanswered, no pending count), and a count-only refresh starts at once, so
 *  the ledger holds the printed offer within seconds. A folded offer changes
 *  nothing and is made again at the next session start. Nothing with the
 *  memory plane off. Never throws. */
export function noteOfferPrinted(repoId, printed, job, { sessionId, now = Date.now(), spawnImpl } = {}) {
  try {
    if (!planeEnabled("memory") || !printed.includes(offerKey(repoId))) return;
    markQuestionAsked(sessionId);
    const unanswered = (Number(offerState(repoId).unanswered) || 0) + 1;
    setOfferState(repoId, { last: now, shown_at: Math.floor(now / 1000), unanswered, pending: null });
    startOfferRefresh(job, spawnImpl);
  } catch {
    /* the offer is a courtesy: a session never fails on it */
  }
}

/** Whether `remote` has the CI workflow's rules branch: asked of the remote
 *  (never prompting for a credential), else, when it does not answer, read
 *  from the last fetch. */
async function rulesBranchExists(root, remote) {
  const listed = await gitRun(["-c", "credential.helper=", "ls-remote", "--heads", remote, RULES_BRANCH], root, {
    timeoutMs: LS_REMOTE_TIMEOUT_MS,
  });
  if (!listed.failed && listed.code === 0) {
    return listed.stdout.split("\n").some((line) => line.endsWith(`\t${RULES_BRANCH}`));
  }
  const fetched = await gitRun(["rev-parse", "--verify", "-q", `refs/remotes/${remote}/loom/instructions`], root);
  return !fetched.failed && fetched.code === 0;
}

/** The offer's background plan, run by the detached `offer-refresh`: count
 *  the rules a plan of the checkout at `root` would add (`count_only`) and
 *  save the count as the offer state's `pending`. Skipped, with nothing sent:
 *  with the memory plane off (before any git call), without a remote that is
 *  the repository, while the repository has a rules branch (a rules PR is
 *  open; a count saved before is dropped), for a target outside the checkout,
 *  not loaded or too large to send, and for a private key block. The files go
 *  through redactedRootFiles, as a plan's do. Resolves to the saved count, or
 *  null. */
export async function maybeRefreshOffer({ root, client = "claude-code" } = {}) {
  if (!planeEnabled("memory") || !root) return null;
  const scope = resolveScope(root);
  if (!scope.repo) return null;
  const repoId = scope.repo.id;
  const [remote] = await repoRemotes(root, repoId);
  if (!remote) return null;
  if (await rulesBranchExists(root, remote)) {
    setOfferState(repoId, { pending: null });
    return null;
  }
  const target = (await resolveTarget(root, targetFile(root, client))).path;
  if (!target || !isLoadedFile(target)) return null;
  const { files, skipped, keyBlock } = await redactedRootFiles(root, target);
  if (keyBlock || skipped.some((file) => file.path === target)) return null;
  const body = {
    org: scope.org,
    ...checkoutNamespaces(scope, root),
    repo: `repo:${repoId}`,
    files,
    target_path: target,
    client,
    limit: REFRESH_LIMIT,
    count_only: true,
    offer_shown_at: offerShownAt(repoId),
  };
  const res = await postBoundedResult("memory.instructions_plan", body, { timeoutMs: REFRESH_TIMEOUT_MS });
  if (res.status !== 200 || !res.body || typeof res.body !== "object") return null;
  const pending = { n: Number(res.body.scanned?.addable) || 0, target, at: Date.now() };
  setOfferState(repoId, { pending });
  return pending;
}
