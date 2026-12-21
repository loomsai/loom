// What the code hook does in one checkout, for `loom doctor --client` and the
// loom-status skill: bin/loom-code-check.mjs prints it, and
// bin/loom-client-status.mjs adds its lines. It names the switch that turns the
// hook off, the repository and indexed commit the hook answers from, the base
// its unchanged check compares against (lib/code-policy.mjs localChanges), the
// files that run locally, the principal the hook writes as and the events
// still to post. It resolves the repository as the hook does, but leaves the
// repository cache the hooks share as they wrote it: this process may lack an
// option of theirs (`code_repo`) that changes which repository matches. The
// `local_first` option reaches hooks alone: the one the last SessionStart
// saved stands in for it (lib/plugin-options.mjs).

import { CHANGED_PATHS_CAP, LOCAL_DIFF_CAP } from "./code-contract.mjs";
import { MAX_AGE_MS, spoolBacklog } from "./code-events.mjs";
import { gitBefore, localChanges, repositoryOff } from "./code-policy.mjs";
import { localFirstOn } from "./code-shunt.mjs";
import { installLocalFirst } from "./plugin-options.mjs";
import {
  decodeTokenClaims,
  envSwitch,
  gitToplevel,
  planeEnabled,
  tokenLookup,
  tokenSourceName,
} from "./loom-client.mjs";
import { readCache } from "./repo-due.mjs";
import { checkoutRemotes, lookupIndexedRepo } from "./repo-scope.mjs";

const CONSUMER = "loom-code-check";
const SHA_RE = /^[0-9a-f]{40}$/;
// The repository lookup's share of the whole check: the rest goes to git and
// code.changed_paths (1.5 s at most, lib/code-policy.mjs).
const LOOKUP_SHARE = 0.5;
// How many local files the result names; the lines name fewer.
const SAMPLE_FILES = 10;
const LINE_FILES = 5;
// An event this old waited through every flush and idle sweep
// (lib/code-events.mjs): something keeps it from the server.
const STUCK_S = 60 * 60;
// How long an event waits to be posted before it is dropped.
const KEPT_DAYS = MAX_AGE_MS / (24 * 60 * 60 * 1000);

/**
 * What the code hook does in the checkout around `cwd`, within `timeoutMs`:
 * {checkout, repository, lookup, indexedCommit, base, localFiles, principal,
 * off, reporting}. `checkout` is {root} or null outside a git checkout;
 * `repository` the index the hook answers from ({org, namespace, repo,
 * branch, matchedVia, defaultBranch}), or null with `lookup.reason` saying
 * why: no_token, no_remote, unanswered, not_indexed or unreadable (with the
 * refused index's `repo` and `namespace`). `base` is the unchanged check's
 * {mode, commit, ref, reason}: mode local (the checkout holds the indexed
 * commit), server (the server listed what changed from `commit`, the merge
 * base with `ref`), unknown or capped (nothing in the checkout is answered;
 * `reason` is localChanges' cause). `localFiles` counts the files that run
 * locally in modes local and server: changed in a commit since the base or
 * in the working tree, ignored files left out; `sample` names the first
 * SAMPLE_FILES; `worktree` is false when `git status` did not answer in time,
 * so only the committed changes are counted, and null where `git status` was
 * not asked (no lookup, or mode unknown or capped). `principal` is read from the
 * token, unverified, for display; for a token no header carries it holds the
 * line that refuses it (`refusal`) and nothing is looked up. `off` names each
 * switch that stands the hook down; in memory mode (`off.mode`) nothing is
 * looked up. `reporting` says whether it records (LOOM_SHUNT_REPORT), what
 * waits for the current server and token to post it, and how many events wait
 * for another.
 * Never throws.
 */
export async function codeCheck({ cwd = process.cwd(), timeoutMs = 6000 } = {}) {
  const deadline = Date.now() + timeoutMs;
  const { token, kind, refusal } = tokenLookup();
  const { sub, creator } = decodeTokenClaims(token);
  const root = gitToplevel(cwd);
  const backlog = spoolBacklog();
  const out = {
    checkout: root ? { root } : null,
    repository: null,
    lookup: { reason: "", repo: "", namespace: "" },
    indexedCommit: "",
    base: { mode: "unknown", commit: "", ref: "", reason: "" },
    localFiles: { count: 0, sample: [], worktree: null },
    principal: {
      subject: String(sub || ""),
      delegatedBy: creator && creator !== sub ? String(creator) : "",
      source: kind,
      // The line that refuses a token no header carries; absent for any other.
      ...(refusal ? { refusal } : {}),
    },
    off: {
      mode: !planeEnabled("code"),
      env: !envSwitch("LOOM_CODE_SHUNT", true),
      localFirst: localFirstOn({
        ...process.env,
        CLAUDE_PLUGIN_OPTION_LOCAL_FIRST: process.env.CLAUDE_PLUGIN_OPTION_LOCAL_FIRST || installLocalFirst(),
      }),
      repository: Boolean(root) && repositoryOff(root, deadline),
    },
    reporting: {
      on: envSwitch("LOOM_SHUNT_REPORT", true),
      pendingEvents: backlog.events,
      oldestPendingAge_s: backlog.oldestMs ? Math.max(0, Math.floor((Date.now() - backlog.oldestMs) / 1000)) : 0,
      otherIdentityEvents: backlog.others,
      oldServer: backlog.oldServer,
    },
  };
  // Memory mode runs no code hook, so there is nothing to look up.
  if (!root || out.off.mode) return out;
  const missed = (reason, refused = {}) => ({
    ...out,
    lookup: { reason, repo: String(refused.repo || ""), namespace: String(refused.namespace || "") },
  });
  if (!token) return missed("no_token");
  const entry = await checkoutEntry(root, token, deadline);
  if (!entry) return missed("no_remote");
  if (entry.unresolved) return missed("unanswered");
  if (!entry.indexed || !entry.namespace)
    return missed(entry.unreadable ? "unreadable" : "not_indexed", entry.unreadable);
  const asOf = SHA_RE.test(entry.asOf || "") ? entry.asOf : "";
  const state = await localChanges(root, entry, { deadline });
  const counted = state.mode === "local" || state.mode === "server";
  const worktree = counted ? worktreePaths(root, deadline) : null;
  const local = counted ? [...new Set([...state.committed, ...(worktree || [])])].sort() : [];
  return {
    ...out,
    repository: {
      org: String(entry.org || ""),
      namespace: entry.namespace,
      repo: String(entry.repo || ""),
      branch: String(entry.branch || ""),
      matchedVia: String(entry.matchedVia || ""),
      defaultBranch: String(entry.defaultBranch || ""),
    },
    indexedCommit: asOf,
    base: { mode: state.mode, commit: state.mode === "local" ? asOf : state.base, ref: state.ref, reason: state.cause },
    localFiles: {
      count: local.length,
      sample: local.slice(0, SAMPLE_FILES),
      worktree: counted ? worktree != null : null,
    },
  };
}

/** The hooks' fresh, definite entry for `root`, read before the remotes: it
 *  may have matched through a `code_repo` this process lacks. Else a lookup
 *  of this process's own that writes no cache; null when the checkout has no
 *  remote to match an index by. */
async function checkoutEntry(root, token, deadline) {
  const cached = readCache(root);
  if (cached && !cached.unresolved) return cached;
  if (!checkoutRemotes(root).length) return null;
  const timeoutMs = Math.max(500, Math.floor((deadline - Date.now()) * LOOKUP_SHARE));
  return (await lookupIndexedRepo(root, { token, cache: false, consumer: CONSUMER, timeoutMs })).entry;
}

/** The paths `git status` lists as differing from HEAD, untracked ones
 *  included (an untracked directory as one entry) and ignored ones not; both
 *  names of a rename. null when git failed or did not answer by `deadline`. */
function worktreePaths(root, deadline) {
  const args = ["--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=normal"];
  const out = gitBefore(deadline, args, root, true);
  if (out == null) return null;
  const parts = out.split("\0");
  const paths = [];
  for (let i = 0; i < parts.length; i++) {
    const entry = parts[i];
    if (entry.length < 4) continue;
    paths.push(entry.slice(3));
    // A rename or a copy, in the index or the work tree (an intent-to-add file),
    // is followed by the path it came from.
    if ("RC".includes(entry[0]) || "RC".includes(entry[1])) paths.push(parts[++i]);
  }
  return paths.filter(Boolean);
}

const short = (sha) => String(sha || "").slice(0, 12);

/** The switch that stands the hook down in a checkout, in words; "" when
 *  none does. Memory mode is the install's (codeCheckLines). */
function offWords(off) {
  if (off.env) return "off by LOOM_CODE_SHUNT";
  if (off.localFirst) return "off by local_first";
  if (off.repository) return "off for this repository: git config loom.codeShunt";
  return "";
}

/** The remote or setting the index was matched through. */
function viaWords(via) {
  if (via === "configured") return "the configured code_repo";
  if (via === "fork_of") return "origin, a fork of it";
  return `the ${via.startsWith("remote:") ? via.slice("remote:".length) : via || "origin"} remote`;
}

const PUSH_OR_PULL = "Fix: push or pull, then the index can answer.";
/** Why nothing in the checkout is answered, by localChanges' cause, and the fix. */
const BASE_CAUSES = {
  base_unknown: (r) => `the server's mirror does not hold the base commit ${short(r.base.commit)}. ${PUSH_OR_PULL}`,
  as_of_unknown: (r) =>
    r.indexedCommit
      ? "the server's mirror does not hold the indexed commit yet. Fix: run the check again once it fetched."
      : "the index names no commit yet. Fix: wait for its first index to finish.",
  no_mirror: () => "the server has no mirror of this repository to compare with. Fix: run the check again in a minute.",
  old_server: () => "the Loom server is older than this plugin. Fix: upgrade the server.",
  unreachable: () => "code.changed_paths got no answer. Fix: the server and auth lines.",
  no_time: () => "git or the server did not answer in time. Fix: run the check again.",
  no_head: () => "this checkout has no commit yet. Fix: commit, then push.",
  git_failed: () => "git diff failed or timed out. Fix: run the check again.",
  local_diff: () =>
    `more than ${LOCAL_DIFF_CAP.toLocaleString("en-US")} files differ between this checkout and the indexed commit. ${PUSH_OR_PULL}`,
  capped: () =>
    `more than ${CHANGED_PATHS_CAP.toLocaleString("en-US")} files changed between the base and the indexed commit. ${PUSH_OR_PULL}`,
};

/** Why the hook found no repository to answer from: [grade, words]. */
function lookupWords(lookup) {
  switch (lookup.reason) {
    case "no_token":
      return ["WARN", "no Loom token, so the hook looks nothing up and every call runs. Fix: the token line."];
    case "no_remote":
      return ["PASS", "no git remote that names a repository to match an index by: every call runs"];
    case "unanswered":
      return ["WARN", "the repository lookup got no answer, so every call runs until it does. Fix: the server line."];
    case "unreadable":
      return [
        "WARN",
        `${lookup.repo} is indexed here as ${lookup.namespace}, which this token cannot read, so every call runs. Fix: ask for a reader grant on ${lookup.namespace}.`,
      ];
    default:
      return ["PASS", "not in this Loom's code index: every call runs"];
  }
}

/** The base line: [grade, detail]. A switch that stands the hook down
 *  (`off`, offWords) is the person's choice and passes, named. */
function baseLine(r, off) {
  const { mode, commit, ref, reason } = r.base;
  let grade = "PASS";
  let detail;
  if (mode === "local") {
    detail = `local: this checkout holds the indexed commit ${short(commit)}; a file changed since it runs locally`;
  } else if (mode === "server") {
    const from = ref ? `the merge base with ${ref.replace(/^refs\/remotes\//, "")}` : "this checkout's HEAD";
    detail = `server: base ${short(commit)}, ${from}; the server lists the files changed from it to ${short(r.indexedCommit)}`;
  } else {
    const code = mode === "capped" ? "base_diff_capped" : "index_base_unknown";
    const why = (BASE_CAUSES[reason] || (() => `no base both sides hold (${reason || "unknown"}). ${PUSH_OR_PULL}`))(r);
    detail = `${mode}: every read and search here runs locally (${code}): ${why}`;
    grade = "WARN";
  }
  return off ? ["PASS", `${off}; ${detail}`] : [grade, detail];
}

/** The local-files line: the files that differ from the indexed commit and
 *  run locally, the committed ones alone when `git status` did not answer. */
function localFilesWords({ count, sample, worktree }) {
  const named = `${sample.slice(0, LINE_FILES).join(", ")}${count > LINE_FILES ? ` and ${count - LINE_FILES} more` : ""}`;
  if (!worktree) {
    const committed = count
      ? `${count} committed file(s) differ from the indexed commit and run locally: ${named}`
      : "no committed file differs from the indexed commit";
    return `git status did not answer in time, so edited and untracked files are not counted; ${committed}`;
  }
  return count
    ? `${count} file(s) differ from the indexed commit and run locally: ${named}`
    : "no file differs from the indexed commit: the index may answer any of them";
}

/**
 * The result of codeCheck as status lines, [{name, grade, detail}], named
 * checkout, base, local-files, principal and reporting; base and local-files
 * only where the hook has a repository to answer from, principal only where
 * a token was found. In memory mode one checkout line says the hook is off.
 * WARN where the person can change something that keeps the hook from
 * answering or recording, with the fix; PASS otherwise, an off switch
 * included, named.
 */
export function codeCheckLines(r) {
  if (r.off.mode) return [{ name: "checkout", grade: "PASS", detail: "off: this install runs in memory mode" }];
  const lines = [];
  const add = (name, grade, detail) => lines.push({ name, grade, detail });
  const off = offWords(r.off);
  if (!r.checkout) {
    add("checkout", "PASS", "not inside a git checkout: the hook judges nothing here");
  } else if (!r.repository) {
    const [grade, words] = lookupWords(r.lookup);
    // A switch that stands the hook down is the person's choice: the line names it.
    add("checkout", off ? "PASS" : grade, `${off ? `${off}; ` : ""}${r.checkout.root}: ${words}`);
  } else {
    const { org, namespace, repo, branch, matchedVia } = r.repository;
    const at = r.indexedCommit ? `indexed at ${short(r.indexedCommit)}` : "no indexed commit yet";
    add(
      "checkout",
      "PASS",
      `${r.checkout.root}: ${repo} branch ${branch} in ${org}/${namespace}, matched through ${viaWords(matchedVia)}; ${at}`,
    );
    const [grade, detail] = baseLine(r, off);
    add("base", grade, detail);
    if (r.base.mode === "local" || r.base.mode === "server") add("local-files", "PASS", localFilesWords(r.localFiles));
  }
  // With no token at all the checkout line says so, and the token line has the fix.
  const { subject, delegatedBy, source, refusal } = r.principal;
  if (refusal) {
    add("principal", "WARN", refusal);
  } else if (subject) {
    const by = delegatedBy ? `, by the grants of ${delegatedBy}` : "";
    add("principal", "PASS", `the hook asks and records as ${subject}${by} (token from ${tokenSourceName(source)})`);
  } else if (source) {
    add(
      "principal",
      "WARN",
      `the token from ${tokenSourceName(source)} names no subject: the server refuses it. Fix: the token line.`,
    );
  }
  const { on, pendingEvents, oldestPendingAge_s, otherIdentityEvents, oldServer } = r.reporting;
  const waiting = pendingEvents ? `${pendingEvents} event(s) wait to be posted` : "nothing waits to be posted";
  // Only the server and token that judged an event post it (lib/code-events.mjs
  // ownedBy): nothing done with this identity moves the others, so they never warn.
  const others = otherIdentityEvents
    ? `; ${otherIdentityEvents} event(s) of another server or token wait for it, dropped after ${KEPT_DAYS} days`
    : "";
  if (!on) {
    add("reporting", "PASS", `off by LOOM_SHUNT_REPORT: the hook records nothing; ${waiting}${others}`);
  } else if (pendingEvents && oldServer) {
    add(
      "reporting",
      "WARN",
      `${waiting}: the server does not serve code.hook_events yet, so they wait (up to ${KEPT_DAYS} days)${others}. Fix: upgrade the server.`,
    );
  } else if (pendingEvents && oldestPendingAge_s > STUCK_S) {
    const hours = Math.floor(oldestPendingAge_s / 3600);
    add(
      "reporting",
      "WARN",
      `${waiting}, the oldest for ${hours} h: the server has not taken them${others}. Fix: the server, auth and namespace lines.`,
    );
  } else {
    add("reporting", "PASS", `on: ${waiting}${others}`);
  }
  return lines;
}
