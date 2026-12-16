// The main checkout a start directory belongs to. Claude Code keeps one auto
// memory folder per main checkout, shared by its linked worktrees and
// subdirectories, so the native-memory reader and the session record's
// `main_root` (which an import of those notes reads) both need it.
//
// One git call per start directory. Imports only node: modules and
// loom-client's git and realPath.

import fs from "node:fs";
import path from "node:path";

import { git, realPath } from "./loom-client.mjs";

/** One memo per git runner, so a test's fake runner starts empty. */
const memos = new WeakMap();

/**
 * `{root, known}` for `start`. Where git answers: the main checkout of a
 * linked worktree, the top of a checkout or of a submodule, `known` true.
 * Outside any checkout: `start` itself, also `known` (Claude Code names the
 * folder after it). Inside a checkout whose git gave no usable answer (a
 * timeout, no git, a `safe.directory` refusal, output that is not UTF-8, a
 * git too old to print a usable common dir): `start`, `known` false, which
 * serves only advice and is never compared. No `--path-format`: a git older
 * than 2.31 echoes it.
 */
export function mainRootOf(start, { run = git } = {}) {
  if (!memos.has(run)) memos.set(run, new Map());
  const memo = memos.get(run);
  const key = String(start);
  if (!memo.has(key)) memo.set(key, resolveRoot(key, run));
  return memo.get(key);
}

/** The main root a session record keeps: "" without a git call for another
 *  client than Claude Code (no reader needs it), and "" where git gave no
 *  usable answer, which every reader counts for every folder. */
export function recordRoot(start, client, { run = git } = {}) {
  if (client !== "claude-code") return "";
  const { root, known } = mainRootOf(start, { run });
  return known ? root : "";
}

function resolveRoot(start, run) {
  // Joined and walked on the real path: git ran there, symlinks resolved.
  const real = realPath(start);
  const out = run(["rev-parse", "--git-common-dir", "--show-toplevel"], start, { fallback: null });
  // Node decodes bytes that are not UTF-8 as U+FFFD: no answer.
  const lines = typeof out === "string" && !out.includes("\uFFFD") ? out.split("\n").map((l) => l.trim()) : [];
  if (lines.length === 2 && path.isAbsolute(lines[1])) {
    const [printed, top] = lines;
    // git 2.13+ prints the main checkout's common dir relative to its working
    // directory; one that does not exist there is an older git's answer.
    const common = path.isAbsolute(printed) ? printed : path.normalize(path.join(real, printed));
    if (path.isAbsolute(printed) || lexists(common)) {
      return { root: path.basename(common) === ".git" ? path.dirname(common) : top, known: true };
    }
  }
  return { root: start, known: !insideCheckout(real) };
}

function lexists(p) {
  try {
    fs.lstatSync(p);
    return true;
  } catch {
    return false;
  }
}

/** Whether `dir` or an ancestor holds a `.git` (a directory, a file or a link). */
function insideCheckout(dir) {
  for (let d = dir; ; d = path.dirname(d)) {
    if (lexists(path.join(d, ".git"))) return true;
    if (path.dirname(d) === d) return false;
  }
}
