// The offer of a pull request's Loom decisions block, which the coding plugins add to
// the agent's context after a `gh pr create` or `gh pr edit` (hooks/loom-pr-offer.mjs),
// and what the helper that applies the block (bin/loom-pr-decisions.mjs) shares with it:
// the lines of lib/pr-lines.json, gh run with no shell, the owner a branch's PR has, the
// offer state and a line diff.
//
// The server renders, splices and hashes the block (decision.pr_block); the plugin never
// parses it. An offer names the helper's command, with --apply on a private repository
// and as the dry run whose preview the user approves on a public one or one whose
// visibility gh does not report. It comes once per change of the block's decisions:
// ~/.loom/pr-decisions.json keeps, per PR, the `offer_hash` last offered or applied, the
// file `loom pr decisions` keeps too. The hook sends no description and no branch, so
// the answer reads the runs linked to the PR and the session's run, and its
// `offer_hash`, which leaves out runs found by branch, is the one an apply stores.
//
// Silent, writing no state, when offers are off for the install or for the repository,
// the session is off the record, there is no Loom token, the PR is not of the session's
// repository, `gh pr view` or the read of the changed paths fails, the server lacks the
// op, the answer is degraded or not for a github.com repository (the helper applies on
// github.com alone), or the calls pass OFFER_BUDGET_MS.

import { execFile } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  checkoutAt,
  git,
  planeEnabled,
  postBoundedResult,
  readConfigFile,
  repoIdentity,
  resolveToken,
  writePrivateFile,
} from "./loom-client.mjs";
import { prDecisionsSetting } from "./plugin-options.mjs";
import { prCallOf, prNumberOf } from "./run-code.mjs";
import { readRunState, runLedgerEnabled, sessionRunId } from "./run-hook.mjs";
import { checkoutFacts, progressBody } from "./run-progress.mjs";
import { offView } from "./session-switches.mjs";
import { visibleOutput } from "./test-report.mjs";
import { sessionStatePath, writeJsonFile } from "./tmp-state.mjs";

export const OFFER_BUDGET_MS = 5000;
export const PRUNE_MS = 90 * 86_400_000;
// The op's cap, and where GitHub's REST list of a PR's files stops.
export const PR_FILES_MAX = 3000;
// Left for the op call when the file pages are read or the edit is reported.
const POST_RESERVE_MS = 1500;
// Paths a page of GitHub's REST list of a PR's files.
const FILES_PAGE = 100;
// A repository as a printed command names it, host/owner/name in the characters GitHub
// allows, none of which a shell reads.
export const REPO_WORD = /^[\w.-]+\/[\w.-]+\/[\w.-]+$/;
export const GITHUB = "github.com";
const VISIBILITY = { PRIVATE: "private", INTERNAL: "private", PUBLIC: "public" };
// An edited block's diff is printed up to this many lines a side.
const DIFF_LINES_MAX = 400;
// Where gh is installed, searched after PATH: a hook starts with the agent's own
// environment, which for an agent started from the Dock or a desktop launcher lacks them.
// bin/loom-node searches the same directories for node.
const ghDirs = (home) => [
  "/opt/homebrew/bin",
  "/usr/local/bin",
  "/home/linuxbrew/.linuxbrew/bin",
  `${home}/.linuxbrew/bin`,
  "/usr/bin",
  "/bin",
  "/snap/bin",
  "/opt/local/bin",
];

/** The lines `loom pr decisions` prints, and the offer's: `lines`, `found_by`,
 *  `reason_words`, `degraded_words`, `forge_words` (scripts/codegen/pr_lines.py). */
export const PR_TEXT = JSON.parse(readFileSync(new URL("./pr-lines.json", import.meta.url), "utf8"));
export const PLUGIN_ROOT = path.dirname(path.dirname(fileURLToPath(import.meta.url)));

/** `template` with each `{name}` replaced by `values[name]`; throws for a name it lacks. */
export function fill(template, values = {}) {
  return template.replace(/\{(\w+)\}/g, (_, name) => {
    if (!Object.hasOwn(values, name)) throw new Error(`no value for {${name}}`);
    return String(values[name]);
  });
}

/** `1 decision`, `2 decisions`. */
export const countNoun = (n, noun) => `${n} ${noun}${n === 1 ? "" : "s"}`;

/** `text` split into lines at each line boundary Python's `splitlines` splits at, as the
 *  CLI splits a description: no last empty line for a closing one. */
export function linesOf(text) {
  const lines = String(text ?? "").split(/\r\n|[\n\v\f\r\x1c-\x1e\x85\u2028\u2029]/);
  if (lines.at(-1) === "") lines.pop();
  return lines;
}

/** `env` with gh's install directories (ghDirs) after its PATH; as it is on Windows,
 *  where none of them exists. */
export function ghEnv(env = process.env, platform = process.platform) {
  if (platform === "win32") return env;
  return { ...env, PATH: [env.PATH, ...ghDirs(env.HOME || os.homedir())].filter(Boolean).join(":") };
}

/** gh with `args`, run with no shell in `cwd` for at most `timeoutMs`, found on PATH or
 *  in its install directories (ghEnv): `{code, stdout, stderr}`, or null when gh is
 *  missing, does not finish in time or prints past the buffer. A bound of 0 or less runs
 *  nothing: execFile reads 0 as no bound. */
export function runGh(args, { timeoutMs, cwd } = {}) {
  if (!(timeoutMs > 0)) return Promise.resolve(null);
  return new Promise((resolve) => {
    const opts = {
      cwd,
      env: ghEnv(),
      timeout: timeoutMs,
      maxBuffer: 64 * 1024 * 1024,
      encoding: "utf8",
      windowsHide: true,
    };
    execFile("gh", args, opts, (error, stdout, stderr) => {
      if (error && typeof error.code !== "number") resolve(null);
      else resolve({ code: error ? error.code : 0, stdout, stderr });
    });
  });
}

/** The JSON gh printed in `done`, or null when it failed or printed none. */
export function ghJson(done) {
  if (done?.code !== 0) return null;
  try {
    return JSON.parse(done.stdout);
  } catch {
    return null;
  }
}

/** The paths of a `gh pr view --json files` answer's `files`. */
export const filePaths = (files) =>
  (Array.isArray(files) ? files : []).map((f) => f?.path).filter((p) => typeof p === "string" && p);

/** Every changed path of PR `n` of `repo` from GitHub's REST list, which `gh pr view`
 *  cuts at 100 and GitHub at 3,000; null when gh does not read it within `timeoutMs`. */
export async function allFiles(gh, repo, n, timeoutMs) {
  const [host, owner, name] = repo.split("/");
  const page = `repos/${owner}/${name}/pulls/${n}/files?per_page=${FILES_PAGE}`;
  const done = await gh(["api", "--paginate", "--hostname", host, page, "--jq", ".[].filename"], { timeoutMs });
  return done?.code === 0 ? linesOf(done.stdout).filter(Boolean) : null;
}

/** The pages of GitHub's REST list that hold `count` paths. */
export const filePages = (count) => Math.max(1, Math.min(Math.ceil(count / FILES_PAGE), PR_FILES_MAX / FILES_PAGE));

/** The lowercased owner of a PR's head repository as gh reads it; "" when gh names none. */
export const headOwner = (pr) => String(pr?.headRepositoryOwner?.login || "").toLowerCase();

/** The origin of the checkout at `dir`, host/owner/name; "" when it has none. */
export const originOf = (dir) => repoIdentity(git(["config", "--get", "remote.origin.url"], dir))?.canonical ?? "";

/** The repository `branch` is pushed to, host/owner/name, at the push URL of the remote
 *  git resolves for a push (`branch.<name>.pushRemote`, `remote.pushDefault`, then the
 *  `branch.<name>.remote` that `git push -u` sets), or at the URL git names there in place
 *  of a remote, as `gh pr checkout` sets for a fork's PR; "" when git names none. */
function pushRemote(dir, branch) {
  const name = git(["for-each-ref", "--format=%(push:remotename)", `refs/heads/${branch}`], dir);
  return (name && repoIdentity(git(["remote", "get-url", "--push", "--", name], dir) || name)?.canonical) || "";
}

/** The owner, lowercased, of the repository the checkout at `dir` pushes `branch` to,
 *  else of its origin, else of `repo`: the head owner of a PR from that branch, as gh's
 *  own lookup reads it. `gh` names a PR's head by the branch name alone, which a PR from
 *  any fork may share. */
export const pushOwner = (dir, branch, repo) => (pushRemote(dir, branch) || originOf(dir) || repo).split("/")[1];

// --- the offer state ----------------------------------------------------------------

/** ~/.loom/pr-decisions.json, read at call time so a test's HOME applies. */
export const offerStateFile = () => path.join(os.homedir(), ".loom", "pr-decisions.json");

/** The offer state: {"<host/owner/name>#<n>": {hash, at}}; {} when absent or unreadable. */
export const readOffers = (file = offerStateFile()) => readConfigFile(file);

/** The hash stored for PR `n` of `repo`, or undefined when there is none. */
export function offered(state, repo, n) {
  const entry = state[`${repo}#${n}`];
  return typeof entry?.hash === "string" ? entry.hash : undefined;
}

/** Store `hash` for PR `n` of `repo` with the time `now`, dropping the entries older
 *  than PRUNE_MS or with no time, as sdk/python/loom/pr_offer_state.py does. The file is
 *  replaced whole, readable by this user only; throws when it cannot be written. */
export function rememberOffer(repo, n, hash, { file = offerStateFile(), now = Date.now() } = {}) {
  const kept = Object.entries(readOffers(file)).filter(([, entry]) => Date.parse(entry?.at) > now - PRUNE_MS);
  kept.push([`${repo}#${n}`, { hash, at: new Date(now).toISOString().replace(/\.\d{3}Z$/, "Z") }]);
  const sorted = Object.fromEntries(kept.sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)));
  writePrivateFile(file, `${JSON.stringify(sorted, null, 2)}\n`);
}

// --- the offer ----------------------------------------------------------------------

/** The helper's command with `words` after it, absolute: through bin/loom-node, or on
 *  Windows through node. The words are printed unquoted: a caller passes only words a shell
 *  takes as they are (a REPO_WORD, a number, a flag, a checked hash) or the placeholder
 *  `<n>`. */
export function helperCommand(words, { platform = process.platform, root = PLUGIN_ROOT } = {}) {
  const launch =
    platform === "win32"
      ? `node "${path.win32.join(root, "bin", "loom-pr-decisions.mjs")}"`
      : `sh "${path.posix.join(root, "bin", "loom-node")}" "${path.posix.join(root, "bin", "loom-pr-decisions.mjs")}"`;
  return [launch, ...words].join(" ");
}

/** The offer of answer `a` for PR `n` of `repo`: its decisions, the helper's command and
 *  what to do with it on a repository of `visibility` ("private", "public" or
 *  "unknown"), or the emptying update when no decision is current; a session's `first`
 *  offer ends with how to stop them. */
function offerText(a, { repo, n, visibility, first, platform, root }) {
  const L = PR_TEXT.lines;
  const repoName = repo.slice(repo.indexOf("/") + 1);
  const words = ["--repo", repo, String(n), ...(visibility === "private" ? ["--apply"] : [])];
  const command = fill(L.offer_command, { command: helperCommand(words, { platform, root }) });
  const instruction = L[`offer_${visibility}`];
  const decisions = Array.isArray(a.decisions) ? a.decisions : [];
  const out = [];
  if (decisions.length) {
    out.push(offerHead(a, decisions, { repoName, n, visibility }));
    decisions.forEach((d, i) => {
      const proposed = d.stage === "proposed" ? L.offer_proposed : "";
      out.push(fill(L.offer_item, { i: i + 1, line: d.line, proposed }));
    });
    const count = Number(a.elsewhere?.count) || 0;
    if (count) {
      const prs = (a.elsewhere.prs || []).map((p) => `${repoName}#${p}`).join(", ");
      out.push(fill(L.elsewhere, { decisions: countNoun(count, "decision"), prs }));
    }
    out.push(L.offer_run);
  } else {
    out.push(fill(L.offer_empty, { repo_name: repoName, n }));
  }
  out.push(command, instruction);
  if (first) out.push(L.offer_first);
  return out.join("\n");
}

/** The offer's first line: how many decisions, whose PR, the repository's visibility and
 *  how many more are kept private, and why. */
function offerHead(a, decisions, { repoName, n, visibility }) {
  const L = PR_TEXT.lines;
  const priv = Number(a.withheld?.private) || 0;
  const sensitive = Number(a.withheld?.sensitive) || 0;
  const count = priv + sensitive;
  const why = priv && sensitive ? L.why_both : priv ? L.why_private : L.why_sensitive;
  const kept = count ? fill(L[count === 1 ? "offer_kept_one" : "offer_kept_many"], { count, why }) : "";
  return fill(L.offer_head, {
    decisions: countNoun(decisions.length, "decision"),
    repo_name: repoName,
    n,
    visibility: L[`visibility_${visibility}`],
    kept,
  });
}

/** The PR's changed paths, `view` being what `gh pr view` read, with the rest read from
 *  GitHub's REST list when there are more than its first 100 (allFiles), within what is
 *  left before `deadline` less POST_RESERVE_MS: `{files, complete}`, at most
 *  PR_FILES_MAX. Null when that read fails or answers fewer paths than it should: an
 *  offer from part of the list could place a decision in no block, and its
 *  `offer_hash` would differ from the one an apply, which reads every page, stores. */
async function changedPaths(view, { gh, repo, n, deadline }) {
  let files = filePaths(view.files);
  const changed = Number.isInteger(view.changedFiles) ? view.changedFiles : files.length;
  if (changed > files.length) {
    const all = await allFiles(gh, repo, n, deadline - POST_RESERVE_MS - Date.now());
    if (!all || all.length < Math.min(changed, PR_FILES_MAX)) return null;
    files = all;
  }
  files = files.slice(0, PR_FILES_MAX);
  return { files, complete: changed <= files.length };
}

/** Whether the session's run holds PR `n` (`view`, gh's read of it) in this call, so the
 *  op reads the run's decisions through its `run_id`: a `gh pr create`, which the run's
 *  report after the call carries (lib/run-code.mjs), or a `gh pr edit` of the PR whose
 *  head is the checkout's branch, by its name and the owner of the repository it is
 *  pushed to (pushOwner), which is reported here with `token`, waited for within what is
 *  left before `deadline` less POST_RESERVE_MS. Neither without the session's begun run. */
async function reportedRun(call, payload, { env, scope, repo, view, n, post, token, deadline }) {
  const sid = payload.session_id;
  if (!sid || !planeEnabled("ledger", env) || !runLedgerEnabled(env) || readRunState(sid).begun !== true) {
    return false;
  }
  if (call.kind === "create") return true;
  const head = typeof view.headRefName === "string" ? view.headRefName : "";
  if (!head || head !== checkoutFacts(call.dir).branch || headOwner(view) !== pushOwner(call.dir, head, repo)) {
    return false;
  }
  const timeoutMs = deadline - POST_RESERVE_MS - Date.now();
  if (timeoutMs <= 0) return false;
  const res = await post("run.progress", progressBody(scope, sid, { pr_number: n, branch: head }), {
    token,
    timeoutMs,
  });
  return res.status === 200;
}

/**
 * What to offer for the shell call of `payload`, a `gh pr create` or `gh pr edit` that
 * ran (prCallOf): `{text}`, the offer, or `{skipped}`, why there is none. `gh` runs gh
 * (runGh), `post` calls an op (postBoundedResult); `now` stamps the stored hash;
 * `platform` and `root` form the helper's command.
 */
export async function offerFor(
  event,
  payload,
  { env = process.env, now = Date.now(), gh = runGh, post = postBoundedResult, platform, root } = {},
) {
  const deadline = Date.now() + OFFER_BUDGET_MS;
  const call = prCallOf(event, payload);
  if (!call) return { skipped: "no gh pr create or edit ran" };
  if (!prDecisionsSetting(env).on) return { skipped: "offers are off" };
  if (offView(payload, { env }).off) return { skipped: "off the record" };
  // The bearer every call sends: without one, no gh read holds up the tool result.
  const token = resolveToken();
  if (!token) return { skipped: "no token" };
  const scope = checkoutAt(payload.cwd).scope();
  const repo = scope.repo?.canonical ?? "";
  const n = prNumberOf(visibleOutput(payload), repo);
  if (!n || !REPO_WORD.test(repo)) return { skipped: "no PR of the session's repository" };
  const ask = (args) => gh(args, { timeoutMs: deadline - Date.now() });
  const [view, vis] = (
    await Promise.all([
      ask(["pr", "view", String(n), "--repo", repo, "--json", "files,changedFiles,headRefName,headRepositoryOwner"]),
      ask(["repo", "view", repo, "--json", "visibility"]),
    ])
  ).map(ghJson);
  if (!view) return { skipped: "gh pr view failed" };
  const paths = await changedPaths(view, { gh, repo, n, deadline });
  if (!paths) return { skipped: "the changed paths were not read whole" };
  const reported = await reportedRun(call, payload, { env, scope, repo, view, n, post, token, deadline });
  const timeoutMs = deadline - Date.now();
  if (timeoutMs <= 0) return { skipped: "out of time" };
  const body = {
    org: scope.org,
    namespace: scope.namespace,
    repo,
    pr_number: n,
    pr_files: paths.files,
    pr_files_complete: paths.complete,
    ...(reported ? { run_id: sessionRunId(payload.session_id) } : {}),
  };
  const res = await post("decision.pr_block", body, { token, timeoutMs });
  const a = res.status === 200 && res.body && typeof res.body === "object" ? res.body : null;
  if (!a) return { skipped: `decision.pr_block answered ${res.status}` };
  // The repository's maintainers turned offers off: its answer holds no block, and an
  // `offer_hash` of "" that would read as an emptied one.
  if (Array.isArray(a.inactive_because) && a.inactive_because.includes("offers_off")) {
    return { skipped: "offers off for the repository" };
  }
  if (Array.isArray(a.degraded) && a.degraded.length) return { skipped: "degraded" };
  // gh opens PRs on GitHub Enterprise hosts too, where the helper's --apply refuses:
  // `loom pr decisions` prints the block to paste there.
  if (a.forge !== "github") return { skipped: "not a github.com repository" };
  const hash = typeof a.offer_hash === "string" ? a.offer_hash : "";
  const before = offered(readOffers(), repo, n);
  if (before === undefined && hash === "") return { skipped: "nothing to offer" };
  if (hash === before) return { skipped: "offered already" };
  // The text first: an answer it cannot be built from stores nothing.
  const marker = sessionStatePath("pr-offer", payload.session_id);
  const first = !existsSync(marker);
  const visibility = VISIBILITY[vis?.visibility] ?? "unknown";
  const text = offerText(a, { repo, n, visibility, first, platform, root });
  rememberOffer(repo, n, hash, { now });
  // A session's first offer ends with how to stop them: a marker in $TMPDIR records it.
  if (first) writeJsonFile(marker, {});
  return { text };
}

// --- the diff of an edited block ----------------------------------------------------

/** The unified range of `count` lines from line `start` (0-based), as difflib writes it. */
function range(start, count) {
  if (count === 1) return String(start + 1);
  return `${count ? start + 1 : start},${count}`;
}

/** The lines of a diff of `before` against `after`, line ends read as the server reads
 *  them, in the unified format `loom pr decisions` prints (one line of context, a
 *  change's removed lines before its added ones), from a longest common subsequence of
 *  lines; one line saying so when either side has more than DIFF_LINES_MAX lines; none
 *  when they are equal. */
export function lineDiff(before, after) {
  const a = linesOf(String(before).replace(/\r\n/g, "\n"));
  const b = linesOf(String(after).replace(/\r\n/g, "\n"));
  if (a.length > DIFF_LINES_MAX || b.length > DIFF_LINES_MAX) return [PR_TEXT.lines.diff_too_long];
  // common[i][j]: the longest common subsequence of a[i..] and b[j..].
  const common = Array.from({ length: a.length + 1 }, () => new Uint16Array(b.length + 1));
  for (let i = a.length - 1; i >= 0; i -= 1) {
    for (let j = b.length - 1; j >= 0; j -= 1) {
      common[i][j] = a[i] === b[j] ? common[i + 1][j + 1] + 1 : Math.max(common[i + 1][j], common[i][j + 1]);
    }
  }
  const ops = [];
  let removed = [];
  let added = [];
  const flush = () => {
    ops.push(...removed, ...added);
    removed = [];
    added = [];
  };
  let i = 0;
  let j = 0;
  while (i < a.length || j < b.length) {
    if (i < a.length && j < b.length && a[i] === b[j]) {
      flush();
      ops.push([" ", a[i++]]);
      j += 1;
    } else if (j >= b.length || (i < a.length && common[i + 1][j] >= common[i][j + 1])) {
      removed.push(["-", a[i++]]);
    } else {
      added.push(["+", b[j++]]);
    }
  }
  flush();
  const changes = ops.flatMap(([tag], k) => (tag === " " ? [] : [k]));
  if (!changes.length) return [];
  const out = ["--- ", "+++ "];
  let k = 0;
  while (k < changes.length) {
    let last = k;
    while (last + 1 < changes.length && changes[last + 1] - changes[last] - 1 <= 2) last += 1;
    const start = Math.max(0, changes[k] - 1);
    const end = Math.min(ops.length, changes[last] + 2);
    const prior = ops.slice(0, start);
    const hunk = ops.slice(start, end);
    const lines = (tags, rows) => rows.filter(([tag]) => tags.includes(tag)).length;
    out.push(
      `@@ -${range(lines(" -", prior), lines(" -", hunk))} +${range(lines(" +", prior), lines(" +", hunk))} @@`,
      ...hunk.map(([tag, text]) => tag + text),
    );
    k = last + 1;
  }
  return out;
}
