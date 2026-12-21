#!/usr/bin/env node
// Preview and apply the Loom decisions block of a pull request's description, the current
// decisions of the runs behind the PR as the server renders them (decision.pr_block). The
// coding plugins' copy of `loom pr decisions`, whose command the offer after `gh pr create`
// or `gh pr edit` names (lib/pr-offer.mjs), run through bin/loom-node:
//
//   loom-pr-decisions.mjs [<n>] [--repo host/owner/name] [--apply] [--expect <hash>]
//                         [--overwrite] [--raw]
//
// The repository is --repo, else gh's default repository of a github.com checkout, else
// its origin. On github.com gh reads the PR: the one named, else the open PR of the
// checkout's branch pushed to its push remote (its origin unless git names another).
// Without --apply it prints the decisions with
// their dashboard links, the block as reviewers read it, what applying adds and removes,
// and the command that applies this block; --apply writes it with `gh pr edit`, only while
// the block is still the one shown (--expect), and a block edited by hand only with
// --overwrite. With no open PR for the branch, or on a host other than github.com, it
// prints the block to paste.
//
// It prints the lines `loom pr decisions` prints (lib/pr-lines.json) and exits as it does:
// 0 shown, applied, already current or nothing to add; 1 nothing written; 2 could not run.
// It differs in that its commands are absolute, the CLI's lines that ask for --run, name
// the CLI or print a `loom` command are its own (helper_*), an edited block's diff ends
// with an instruction to the agent (edited_agent), it takes no --run, --namespace or
// --json, its token and server are the hooks', and where an apply stores what the PR's
// block now is it stores `offer_hash` in ~/.loom/pr-decisions.json, which the offer reads.
// The description goes to gh through a file in ~/.loom only this user reads, deleted after.

import { randomBytes } from "node:crypto";
import { mkdirSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";

import { NO_IDENTITY, onTheMachine, withoutUserInfo } from "../lib/code-shunt.mjs";
import {
  git,
  gitToplevel,
  postBoundedResult,
  repoIdentity,
  resolveScope,
  resolveServerUrl,
  resolveToken,
} from "../lib/loom-client.mjs";
import { EndpointError } from "../lib/mcp-endpoint.mjs";
import { useHooksServer } from "../lib/plugin-options.mjs";
import {
  GITHUB,
  PR_FILES_MAX,
  PR_TEXT,
  REPO_WORD,
  allFiles,
  countNoun,
  filePages,
  filePaths,
  fill,
  ghJson,
  headOwner,
  helperCommand,
  lineDiff,
  linesOf,
  offerStateFile,
  originOf,
  pushOwner,
  rememberOffer,
  runGh,
} from "../lib/pr-offer.mjs";

const L = PR_TEXT.lines;
const OP = "decision.pr_block";
const GH_TIMEOUT_S = 20; // one gh call: a hung gh never holds the helper
const OP_TIMEOUT_MS = 30_000;
const BRANCH_PRS_READ = 30; // open PRs of one branch name read: PRs from forks share names
const APPLY_EVERYWHERE_SHOWN = 3; // private keys printed with the op that lets them in
const FIELDS = "body,url,headRefName,files,changedFiles";
// The server's block hash, or "" for no block: the apply command prints it unquoted.
const BLOCK_HASH = /^(?:[0-9a-f]{12})?$/;
// Degraded parts of the sent description, each with a line of its own.
const BODY_PARTS = new Set(["block_markers_broken", "body_too_long"]);
const FLAGS = new Set(["--apply", "--overwrite", "--raw"]);
const VALUES = new Set(["--repo", "--expect"]);

/** A result: the lines for standard output and for standard error, and the exit code. */
const result = (out, err, code) => ({ out, err, code });
const failed = (text, code = 2) => result([], linesOf(text), code);
const list = (value) => (Array.isArray(value) ? value : []);

/** The arguments of `argv`: {number, repo, expect, apply, overwrite, raw}; null for a
 *  word the helper does not take. */
export function parseArgs(argv) {
  const args = { number: 0, repo: "", expect: "", apply: false, overwrite: false, raw: false };
  for (let i = 0; i < argv.length; i += 1) {
    const [flag, joined] = argv[i].split(/=(.*)/s);
    if (FLAGS.has(argv[i])) args[argv[i].slice(2)] = true;
    else if (VALUES.has(flag)) {
      const value = joined ?? argv[++i];
      if (!value) return null;
      args[flag.slice(2)] = value;
    } else if (/^[1-9]\d*$/.test(argv[i]) && !args.number) args.number = Number(argv[i]);
    else return null;
  }
  return args;
}

/** The checkout at `cwd`: its root, its origin as host/owner/name and its branch
 *  ("HEAD" when detached); null outside one. */
function checkoutOf(cwd) {
  const root = gitToplevel(cwd);
  if (!root) return null;
  return { root, remote: originOf(root), branch: git(["rev-parse", "--abbrev-ref", "HEAD"], root) };
}

/** Whether `repo`, a --repo value, names no host/owner/name (`repoIdentity`) and, as
 *  `withoutUserInfo` reads it, holds `://`, an `@`, a `?` or a `#`, written or
 *  percent-encoded, or a `\` (`NO_IDENTITY`), or is a path on the machine
 *  (`onTheMachine`): no line prints a part of such a value, as `loom pr decisions`
 *  prints none. The value read is the one the identity is reduced from and the one a
 *  line would print, with every character that renders as nothing removed, so an
 *  escape such a character splits is tested whole. Its user info can be a credential,
 *  a query or a fragment is no part of a repository's name, an escape is its
 *  character in another spelling, and the folders of a path name no repository. */
function unnamed(repo) {
  const read = withoutUserInfo(repo);
  return !repoIdentity(repo) && (read.includes("://") || NO_IDENTITY.test(read) || onTheMachine(repo));
}

/** The repository to act on, host/owner/name, and how a line names it when the helper
 *  cannot act on it: --repo, else gh's default repository of a checkout of a github.com
 *  repository (a fork's names its upstream), else the checkout's origin. A --repo that
 *  names a host/owner/name is named by it in every line, as `loom pr decisions` names
 *  it; one that is `unnamed` by "", which no line names; any other as it is read. */
async function repository(args, checkout, gh) {
  if (args.repo) {
    const repo = repoIdentity(args.repo)?.canonical ?? "";
    return { repo, named: repo || (unnamed(args.repo) ? "" : withoutUserInfo(args.repo)) };
  }
  let viewed = "";
  if (checkout?.remote.startsWith(`${GITHUB}/`)) {
    const done = await gh(["repo", "set-default", "--view"], { cwd: checkout.root, timeoutMs: GH_TIMEOUT_S * 1000 });
    viewed = done?.code === 0 ? done.stdout.trim() : "";
  }
  // gh names a github.com repository by owner/name alone.
  const full = repoIdentity(viewed)?.canonical || repoIdentity(`${GITHUB}/${viewed}`)?.canonical;
  return { repo: full || checkout?.remote || "", named: viewed || L.this_directory };
}

/** The PR on github.com: the one named, else the open PR of the checkout's `branch`
 *  pushed to its push remote (its origin unless git names another), as gh reads it:
 *  `{pr}`, or a result with its line when gh cannot read it or --apply has no open PR to
 *  write. */
async function githubPr(args, { checkout, branch, repo, gh }) {
  const noGh = fill(L.no_gh, { host: GITHUB });
  const timeoutMs = GH_TIMEOUT_S * 1000;
  const auth = await gh(["auth", "status", "--hostname", GITHUB], { timeoutMs });
  if (auth?.code !== 0) return failed(noGh);
  const listed = ["--head", branch, "--state", "open", "--limit", String(BRANCH_PRS_READ)];
  const done = args.number
    ? await gh(["pr", "view", String(args.number), "--repo", repo, "--json", FIELDS], { timeoutMs })
    : await gh(["pr", "list", "--repo", repo, ...listed, "--json", `number,headRepositoryOwner,${FIELDS}`], {
        timeoutMs,
      });
  if (!done) return failed(noGh);
  let view = ghJson(done);
  if (view === null) return failed(done.stderr.trim() || done.stdout.trim() || noGh);
  if (Array.isArray(view)) {
    // `--head` matches the branch name alone: the newest PR whose head owner is the
    // branch's (pushOwner). A list means no number, which run refused outside a checkout.
    const owner = pushOwner(checkout.root, branch, repo);
    view = view.find((pr) => headOwner(pr) === owner) ?? null;
  }
  if (!view || typeof view !== "object") {
    if (args.apply) return failed(fill(L.no_open_pr_apply, { branch, repo }), 1);
    return { pr: { number: 0, branch, body: null, files: [], complete: true } };
  }
  const n = Number(view.number || args.number);
  const at = repoIdentity(String(view.url || "").replace(/\/pull\/\d+\/?$/, ""))?.canonical ?? "";
  if (at !== repo) return failed(fill(L.other_repo, { n, found: at, repo }));
  let files = filePaths(view.files);
  const count = Number(view.changedFiles) || 0;
  if (count > files.length) {
    // gh's timeout a page: a slow network never cuts the list, which the offer reads
    // whole. A read that fails or lists nothing keeps gh pr view's first 100, as the CLI.
    const all = await allFiles(gh, repo, n, timeoutMs * filePages(count));
    if (all?.length) files = all;
  }
  files = files.slice(0, PR_FILES_MAX);
  const body = String(view.body ?? "");
  return { pr: { number: n, branch: String(view.headRefName || ""), body, files, complete: count <= files.length } };
}

/** The result of an answer that is no 200: the op's refusal, in the helper's words. */
function refusal(res, repo) {
  if (res.status === 404)
    return failed(res.body?.detail === "Not Found" ? L.helper_older_server : fill(L.not_readable, { repo }));
  // Every 401 is AUTH_INVALID with the verifier's message: the token is the cause.
  if (res.status === 401) return failed(L.token_refused);
  const detail = res.body?.detail;
  if (res.status >= 400 && res.status < 500 && typeof detail?.message === "string") {
    return failed(fill(L.helper_error, { error: `${detail.message} (${detail.code})` }));
  }
  return failed(L.no_answer);
}

/** The degraded line's `{part}`: each code's words, in the answer's order. */
function parts(codes) {
  const words = codes.map((code) => {
    const [name, count] = code.split(":");
    const known = PR_TEXT.degraded_words[name];
    const n = /^\d+$/.test(count ?? "") ? Number(count) : 0;
    return known === undefined ? L.degraded_part_unknown : fill(known, { namespaces: countNoun(n, "namespace") });
  });
  return [...new Set(words)].join(", ");
}

/** Why there is nothing to show, the first line to follow the head: every decision kept
 *  private (with the commands that let the private ones in), none current, or none
 *  recorded. */
function nothingToShow(answer) {
  const withheld = answer.withheld ?? {};
  const priv = Number(withheld.private) || 0;
  const sensitive = Number(withheld.sensitive) || 0;
  if (priv + sensitive) {
    const text = fill(L.all_private, { decisions: countNoun(priv + sensitive, "decision"), private: priv, sensitive });
    if (!priv) return [text];
    const keys = list(withheld.private_keys).filter((k) => k && typeof k === "object");
    const spaces = new Set(keys.map((k) => String(k.namespace)));
    const where = spaces.size === 1 ? [...spaces][0] : L.private_where_many;
    const shown = keys.slice(0, APPLY_EVERYWHERE_SHOWN);
    const out = [text + fill(L.all_private_apply, { where })];
    for (const k of shown) out.push(fill(L.helper_apply_everywhere, { key: k.key, namespace: k.namespace }));
    if (priv > shown.length) out.push(fill(L.and_more, { count: priv - shown.length }));
    return out;
  }
  const gone = answer.not_current ?? {};
  const counts = Object.keys(PR_TEXT.reason_words).map((why) => [why, Number(gone[why]) || 0]);
  const total = counts.reduce((sum, [, n]) => sum + n, 0);
  if (total) {
    const reasons = counts
      .filter(([, n]) => n)
      .map(([why, n]) => `${n} ${PR_TEXT.reason_words[why]}`)
      .join(", ");
    return [fill(L.none_current, { decisions: countNoun(total, "decision"), reasons })];
  }
  return [fill(L.no_decisions, { runs: list(answer.runs).join(", ") })];
}

/** The block to paste: for a branch with no open PR, or on a host gh does not read for
 *  Loom, where --apply cannot write. */
function paste(args, ask, answer) {
  const block = linesOf(answer.block);
  if (ask.repo.startsWith(`${GITHUB}/`)) {
    return result([fill(L.no_open_pr, { branch: ask.pr.branch, repo: ask.repo }), ...block], [], 0);
  }
  const host = ask.repo.split("/")[0];
  const forge = PR_TEXT.forge_words[String(answer.forge || "")] ?? host;
  const code = args.apply ? 1 : 0;
  if (ask.pr.number) {
    const pasted = fill(L.paste_forge, { repo_name: ask.repoName, forge, n: ask.pr.number });
    return result([...block, pasted], [], code);
  }
  const command = helperCommand(["<n>", "--repo", ask.repo], { platform: ask.platform });
  return result([fill(L.helper_paste_forge_unnumbered, { forge, command }), ...block], [], code);
}

/** dry_header: the decisions shown, the runs by how they were found, and the decisions
 *  kept private. */
function header(ask, answer) {
  const groups = new Map();
  const sources = list(answer.runs_from);
  list(answer.runs).forEach((runId, i) => {
    if (i < sources.length) groups.set(sources[i], [...(groups.get(sources[i]) ?? []), runId]);
  });
  const runs = [...groups]
    .map(([source, ids]) =>
      fill(L[ids.length === 1 ? "run_group" : "runs_group"], {
        ids: ids.join(", "),
        found_by: fill(PR_TEXT.found_by[source] ?? source, { branch: ask.pr.branch }),
      }),
    )
    .join(" and ");
  const priv = Number(answer.withheld?.private) || 0;
  const sensitive = Number(answer.withheld?.sensitive) || 0;
  const kept = priv + sensitive ? fill(L.kept_tail, { count: priv + sensitive, private: priv, sensitive }) : "";
  return fill(L.dry_header, { decisions: countNoun(list(answer.decisions).length, "decision"), runs, kept });
}

/** The dashboard's Memories page query value: as Python's `quote`, `:` kept. */
const queryValue = (text) =>
  encodeURIComponent(text)
    .replace(/[!'()*]/g, (c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`)
    .replace(/%3A/g, ":");

/** Each decision shown, with its link to the dashboard's Memories page. */
function decisionLines(ask, decisions) {
  return decisions.flatMap((d) => {
    const ns = String(d.namespace);
    const key = String(d.key);
    const url = `${ask.server}/memories?namespace=${queryValue(ns)}&memory=${queryValue(key)}`;
    return [fill(L.decision_line, { namespace: ns, key, line: d.line }), fill(L.decision_link, { url })];
  });
}

/** One line a decision applying adds, then one a decision it removes, with why. */
function changes(answer) {
  const out = list(answer.added).map((d) => fill(L.plus, { line: d.line }));
  for (const r of list(answer.removed)) {
    const successor = String(r.successor_line || "");
    const why = r.why === "superseded" && !successor ? "superseded_hidden" : String(r.why);
    out.push(fill(L[`minus_${why}`] ?? L.minus_other, { line: r.line, successor }));
  }
  return out;
}

/** The sent description against the answer's, and what the agent does about the
 *  difference. */
const diff = (ask, answer) => [...lineDiff(ask.pr.body, answer.body), L.edited_agent];

/** With --apply on an open PR, store the answer's `offer_hash` as what the PR's block now
 *  is. A state file that cannot be written costs one more offer, never the write. */
function remember(args, ask, answer) {
  if (!args.apply || ask.pr.body === null) return;
  try {
    rememberOffer(ask.repo, ask.pr.number, String(answer.offer_hash || ""));
  } catch {
    /* one more offer */
  }
}

/** Whether the sent description holds a block: its characters outside one, as the server
 *  counts them, are fewer than its own. */
const hadBlock = (ask, answer) => ask.pr.body !== null && (Number(answer.body_chars) || 0) < [...ask.pr.body].length;

/** Write the answer's description to the PR with gh, through a file only this user reads,
 *  deleted after; then what changed. */
async function write(args, ask, answer, head) {
  let done;
  try {
    const folder = path.dirname(offerStateFile());
    mkdirSync(folder, { recursive: true, mode: 0o700 });
    const file = path.join(folder, `.pr-body-${process.pid}-${randomBytes(6).toString("hex")}`);
    try {
      // Inside the try: a write that fails after the open leaves no partial description.
      writeFileSync(file, String(answer.body), { mode: 0o600, flag: "wx" });
      const edit = ["pr", "edit", String(ask.pr.number), "--repo", ask.repo, "--body-file", file];
      done = await ask.gh(edit, { timeoutMs: GH_TIMEOUT_S * 1000 });
    } finally {
      rmSync(file, { force: true });
    }
  } catch (e) {
    // A home this user cannot write: no file for gh to read.
    return failed(fill(L.helper_no_body_file, { error: e.message }));
  }
  // gh answered `auth status` a moment ago: the edit did not finish.
  if (!done) return failed(fill(L.edit_timeout, { seconds: GH_TIMEOUT_S }));
  if (done.code !== 0) return failed(done.stderr.trim() || done.stdout.trim());
  remember(args, ask, answer);
  const decisions = list(answer.decisions);
  let said;
  if (!decisions.length) said = L.emptied;
  else if (hadBlock(ask, answer)) {
    const counts = { count: decisions.length, added: list(answer.added).length, removed: list(answer.removed).length };
    said = fill(L.updated_block, counts);
  } else said = fill(L.added_block, { decisions: countNoun(decisions.length, "decision") });
  return result([head + said, ...changes(answer)], [], 0);
}

/** A block to add, update or empty: its decisions, its preview, what applying it adds and
 *  removes, and the command that applies it. */
function dryRun(args, ask, answer, head) {
  const out = [head + header(ask, answer), ...decisionLines(ask, list(answer.decisions))];
  const runs = list(answer.runs);
  const sources = list(answer.runs_from);
  if (sources.length && sources.every((source) => source === "branch")) {
    out.push(fill(L.helper_using_branch_runs, { runs: runs.join(", "), branch: ask.pr.branch }));
  }
  const count = Number(answer.elsewhere?.count) || 0;
  if (count) {
    const prs = list(answer.elsewhere.prs)
      .map((n) => `${ask.repoName}#${n}`)
      .join(", ");
    out.push(fill(L.elsewhere, { decisions: countNoun(count, "decision"), prs }));
  }
  out.push(L.preview_title, ...linesOf(answer.preview).map((text) => (text ? `  ${text}` : "")));
  if (hadBlock(ask, answer)) {
    out.push(fill(L.updates, { added: list(answer.added).length, removed: list(answer.removed).length }));
  } else out.push(L.adds);
  out.push(...changes(answer));
  const spans = Number(answer.redacted) || 0;
  if (spans) out.push(fill(L.redacted, { spans: countNoun(spans, "span") }));
  if (answer.edited) out.push(head + L.edited, ...diff(ask, answer));
  const words = ["--repo", ask.repo, String(ask.pr.number), "--apply", "--expect", String(answer.hash || "")];
  if (answer.edited) words.push("--overwrite");
  out.push(fill(L.apply_command, { command: helperCommand(words, { platform: ask.platform }) }));
  if (args.raw) out.push(...linesOf(answer.block));
  return result(out, [L.dry_run], 0);
}

/** What the answer prints and the exit code; with --apply, the write. The first row that
 *  holds decides: the states that show nothing come before any block, paste line or
 *  apply command. */
async function outcome(args, ask, answer) {
  if (list(answer.inactive_because).includes("offers_off")) {
    return result([fill(L.offers_off, { repo_name: ask.repoName })], [], 0);
  }
  const head = ask.pr.number
    ? fill(L.head, { repo_name: ask.repoName, n: ask.pr.number })
    : fill(L.head_branch, { branch: ask.pr.branch, repo_name: ask.repoName });
  const degraded = list(answer.degraded).map(String);
  const unread = degraded.filter((d) => !BODY_PARTS.has(d));
  if (unread.includes("switch_unread")) return result([head + L.switch_unread], [], 1);
  if (unread.length) return result([head + fill(L.degraded, { part: parts(unread) })], [], 1);
  if (!list(answer.runs).length) {
    const noRun = fill(L[ask.pr.branch ? "helper_no_run" : "helper_no_run_no_branch"], {
      branch: ask.pr.branch,
      namespace: ask.namespace,
    });
    return result([head + noRun], [], 1);
  }
  if (degraded.includes("block_markers_broken")) return result([head + L.broken], [], 1);
  if (degraded.includes("body_too_long")) {
    const chars = (Number(answer.body_chars) || 0).toLocaleString("en-US");
    return result([head + fill(L.too_long, { chars })], [], 1);
  }
  const decisions = list(answer.decisions);
  if (!decisions.length && !answer.changed) {
    remember(args, ask, answer);
    const [first, ...rest] = nothingToShow(answer);
    return result([head + first, ...rest], [], 0);
  }
  if (ask.pr.body === null) return paste(args, ask, answer);
  if (args.apply && args.expect && answer.hash !== args.expect) return result([head + L.changed], [], 1);
  if (args.apply && answer.edited && !args.overwrite) return result([head + L.edited, ...diff(ask, answer)], [], 1);
  if (!answer.changed) {
    if (!args.apply) {
      return result([head + header(ask, answer), ...decisionLines(ask, decisions), head + L.current], [], 0);
    }
    remember(args, ask, answer);
    return result([head + L.current], [], 0);
  }
  return args.apply ? write(args, ask, answer, head) : dryRun(args, ask, answer, head);
}

/** One run of the helper on `argv` in `cwd`: what it prints and its exit code. `gh` runs
 *  gh (runGh), `post` calls the op (postBoundedResult); `platform` forms the printed
 *  commands. */
export async function run(
  argv,
  { cwd = process.cwd(), gh = runGh, post = postBoundedResult, platform = process.platform } = {},
) {
  const args = parseArgs(argv);
  if (!args) return failed(L.helper_usage);
  const checkout = checkoutOf(cwd);
  const { repo, named } = await repository(args, checkout, gh);
  if (!REPO_WORD.test(repo)) return failed(named ? fill(L.not_readable, { repo: named }) : L.helper_repo_not_named);
  // A detached HEAD is named "HEAD", which no PR has as its head.
  const branch = checkout && checkout.branch !== "HEAD" ? checkout.branch : "";
  if (!args.number && !branch) {
    const command = helperCommand(["<n>", "--repo", repo], { platform });
    return failed(fill(L[checkout ? "no_branch_detached" : "no_branch"], { command }));
  }
  const token = resolveToken();
  if (!token) return failed(L.no_token);
  let pr = { number: args.number, branch, body: null, files: [], complete: true };
  if (repo.startsWith(`${GITHUB}/`)) {
    const read = await githubPr(args, { checkout, branch, repo, gh });
    if (!read.pr) return read;
    pr = read.pr;
  }
  const scope = resolveScope(cwd);
  const serverUrl = resolveServerUrl();
  const body = {
    org: scope.org,
    namespace: scope.namespace,
    repo,
    pr_number: pr.number,
    branch: pr.branch,
    pr_files: pr.files,
    pr_files_complete: pr.complete,
    ...(pr.body !== null ? { body: pr.body } : {}),
  };
  const res = await post(OP, body, { token, serverUrl, timeoutMs: OP_TIMEOUT_MS });
  if (res.status !== 200 || !res.body || typeof res.body !== "object") return refusal(res, repo);
  if (!BLOCK_HASH.test(String(res.body.hash ?? ""))) return failed(L.no_answer);
  const repoName = repo.slice(repo.indexOf("/") + 1);
  const ask = { repo, repoName, pr, namespace: scope.namespace, server: withoutUserInfo(serverUrl), gh, platform };
  const done = await outcome(args, ask, res.body);
  // After the lines, as the CLI notes them: an answer to a request the server cut, each
  // name with the field the server guessed for it.
  const guesses = res.body.did_you_mean;
  const ignored = list(res.body.ignored_args).map((name) => {
    const guess = guesses?.[name];
    return typeof guess === "string" && guess ? `${name} (did you mean ${guess}?)` : String(name);
  });
  if (ignored.length) done.err.push(fill(L.not_applied, { names: ignored.join(", ") }));
  return done;
}

/** `text` for `stream`: on a terminal every control character but a tab is shown
 *  escaped, so stored control sequences never reach it. */
const shown = (text, stream) =>
  stream.isTTY ? text.replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f]/g, (c) => JSON.stringify(c).slice(1, -1)) : text;

if (process.env.LOOM_HOOK_NO_MAIN !== "1") {
  let done;
  try {
    // The hooks' server and mode, where the agent's shell lacks the install's options.
    useHooksServer();
    done = await run(process.argv.slice(2));
  } catch (e) {
    if (!(e instanceof EndpointError)) throw e;
    done = failed(e.message);
  }
  for (const text of done.out) process.stdout.write(`${shown(text, process.stdout)}\n`);
  for (const text of done.err) process.stderr.write(`${shown(text, process.stderr)}\n`);
  process.exitCode = done.code;
}
