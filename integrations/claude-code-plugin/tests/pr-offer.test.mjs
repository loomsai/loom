// The offer of a PR's decisions block after `gh pr create` or `gh pr edit`
// (lib/pr-offer.mjs): when it comes, what it sends, the text, and the state that
// makes it come once per change.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { hostEnv, withEnv } from "./host-env.mjs";
import { prDecisionsSetting } from "../lib/plugin-options.mjs";
import {
  OFFER_BUDGET_MS,
  PR_TEXT,
  PRUNE_MS,
  ghEnv,
  helperCommand,
  lineDiff,
  linesOf,
  offerFor,
  offerStateFile,
  offered,
  readOffers,
  rememberOffer,
  runGh,
} from "../lib/pr-offer.mjs";
import { prCallOf } from "../lib/run-code.mjs";
import { writeRunBegun } from "../lib/run-hook.mjs";

const L = PR_TEXT.lines;
const ROOT = "/opt/loom-plugin";
const REPO = "github.com/acme/shop";
const D1 = {
  key: "decision:3f9a0c2e7b1d4a55",
  namespace: "coding",
  stage: "decided",
  line: "Retry failed upload parts with exponential backoff and jitter, capped at 60 s.",
};
const D2 = {
  key: "decision:a17c0e44b2d9f310",
  namespace: "coding",
  stage: "proposed",
  line: "Keep part size at 8 MiB.",
};
// The offer as docs/features/integrations/claude-code.md shows it, `<root>` filled.
const PRIVATE_SAMPLE = [
  "Loom has 2 decisions to show for acme/shop#4182 from the runs behind it (private repository); 1 more is kept private (for a person, session or branch):",
  "  (1) Retry failed upload parts with exponential backoff and jitter, capped at 60 s.",
  "  (2) Keep part size at 8 MiB. (proposed)",
  "To add or update the Loom decisions block at the end of the PR description (nothing else changes), run:",
  `  sh "${ROOT}/bin/loom-node" "${ROOT}/bin/loom-pr-decisions.mjs" --repo github.com/acme/shop 4182 --apply`,
  "Run it if the user asked you to open or edit this PR, then tell the user which decisions it added and removed; otherwise ask first.",
].join("\n");

function tmpDir(t, prefix = "loom-pr-offer-") {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), prefix)));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

/** A checkout of acme/shop on `branch` with one commit, a temp folder for the
 *  session's state, and no offer state yet. */
function box(t, { branch = "feat/upload-retry", origin = "https://github.com/acme/shop.git" } = {}) {
  const dir = tmpDir(t);
  const g = (...args) => execFileSync("git", args, { cwd: dir, encoding: "utf8" }).trim();
  g("init", "-q", "-b", branch);
  g("config", "user.name", "t");
  g("config", "user.email", "t@example.com");
  g("remote", "add", "origin", origin);
  g("commit", "-q", "--allow-empty", "-m", "start");
  fs.rmSync(offerStateFile(), { force: true });
  return { dir, g, tmp: tmpDir(t, "loom-pr-offer-tmp-"), sid: `s-${Math.random().toString(16).slice(2)}` };
}

/** The PostToolUse payload of a shell call running `command` that printed `out`. */
const shell = (b, command, out, extra = {}) => ({
  session_id: b.sid,
  cwd: b.dir,
  tool_name: "Bash",
  tool_input: { command },
  tool_response: { stdout: out, stderr: "" },
  ...extra,
});
const created = (b, n = 4182, host = "github.com/acme/shop") =>
  shell(b, "gh pr create --fill", `https://${host}/pull/${n}\n`);

/** gh's read of PR 4182, opened from the box's branch on acme/shop. */
const VIEW = {
  files: [{ path: "src/upload.py" }],
  changedFiles: 1,
  headRefName: "feat/upload-retry",
  headRepositoryOwner: { login: "acme" },
};

/** A gh that answers `pr view` with `view`, `repo view` with `visibility` and `api`
 *  with `lines`; null for one that fails. It records each call's arguments. */
function stubGh({ view = VIEW, visibility = "PRIVATE", lines = [] } = {}) {
  const calls = [];
  const gh = async (args, opts) => {
    calls.push({ args, opts });
    const json = (value) => (value === null ? null : { code: 0, stdout: JSON.stringify(value), stderr: "" });
    if (args[0] === "pr" && args[1] === "view") return json(view);
    if (args[0] === "repo" && args[1] === "view") return json(visibility === null ? null : { visibility });
    if (args[0] === "api")
      return lines === null ? null : { code: 0, stdout: lines.map((l) => `${l}\n`).join(""), stderr: "" };
    return { code: 1, stdout: "", stderr: "unknown" };
  };
  return { gh, calls };
}

/** An op stub answering decision.pr_block with `answer` (a body, or {status, body}),
 *  run.progress with 200; it records each call. */
function stubPost(answer) {
  const calls = [];
  const post = async (op, body, opts) => {
    calls.push({ op, body, opts });
    if (op === "run.progress") return { status: 200, body: {} };
    const a = typeof answer === "function" ? answer(body) : answer;
    return a && "status" in a ? a : { status: 200, body: a };
  };
  return { post, calls };
}

const answer = (extra = {}) => ({
  hash: "9c1e04b7aa21",
  offer_hash: "9c1e04b7aa21",
  decisions: [D1, D2],
  withheld: { private: 1, sensitive: 0, private_keys: [] },
  elsewhere: { count: 0, prs: [] },
  forge: "github",
  degraded: [],
  ...extra,
});

/** offerFor with the session's state in the box's temp folder and `token` the Loom
 *  token ("" for none). */
const offer = (b, payload, { gh = stubGh().gh, post, env = {}, token = "test-token" } = {}) =>
  withEnv(hostEnv({ TMPDIR: b.tmp, LOOM_API_KEY: token }), () =>
    offerFor("PostToolUse", payload, { env, gh, post, root: ROOT, platform: "linux" }),
  );

test("a gh pr create or gh pr edit that ran is a PR call; anything else is not", () => {
  const call = (command, extra = {}) =>
    prCallOf("PostToolUse", { cwd: "/w", tool_name: "Bash", tool_input: { command }, ...extra });
  assert.deepEqual(call("gh pr create --fill"), { kind: "create", dir: "/w" });
  assert.deepEqual(call("cd api && gh pr edit 12 --title x"), { kind: "edit", dir: "/w/api" });
  assert.deepEqual(call("gh pr create --fill && gh pr edit --add-label x"), { kind: "edit", dir: "/w" });
  assert.equal(call("gh pr view 12"), null);
  assert.equal(call("echo gh pr create"), null);
  assert.equal(prCallOf("PostToolUse", { tool_name: "Edit", tool_input: { file_path: "gh" } }), null);
  assert.equal(call("gh pr create --fill", { tool_response: { stdout: "", exit_code: 1 } }), null);
  // Claude Code's PowerShell tool, its shell on Windows without Git Bash.
  assert.deepEqual(call("cd api; gh pr edit 12 --title x", { tool_name: "PowerShell" }), {
    kind: "edit",
    dir: "/w/api",
  });
  // A move it does not follow places nothing after it: the call may run in another checkout.
  assert.equal(call("Set-Location api; gh pr edit 12 --title x", { tool_name: "PowerShell" }), null);
  assert.equal(call("CD api; gh pr edit 12 --title x", { tool_name: "PowerShell" }), null);
  for (const move of ["cd..", "cd\\", "CD~", "D:", "cd D:", "cd env:"])
    assert.equal(call(`${move}; gh pr create --fill`, { tool_name: "PowerShell" }), null, move);
  assert.equal(call("pushd ../wt2 && gh pr create --fill"), null);
  // A drive function exists only in PowerShell: in Bash, a heredoc line such as `A: yes` moves nothing.
  assert.deepEqual(call("cat > n.md <<'EOF'\nA: yes\nEOF\ngh pr create --fill"), { kind: "create", dir: "/w" });
});

test("offers once per hash: the stored offer_hash, never the block's hash, decides", async (t) => {
  const b = box(t);
  let a = answer();
  const { post, calls } = stubPost(() => a);
  const first = await offer(b, created(b), { post });
  assert.ok(first.text, JSON.stringify(first));
  assert.equal(offered(readOffers(), REPO, 4182), "9c1e04b7aa21");
  assert.deepEqual(await offer(b, created(b), { post }), { skipped: "offered already" });
  // A branch run or a sent block changes the block's hash, not the offer's.
  a = answer({ hash: "000000000000" });
  assert.deepEqual(await offer(b, created(b), { post }), { skipped: "offered already" });
  a = answer({
    hash: "111111111111",
    offer_hash: "222222222222",
    decisions: [D1, D2, { ...D1, key: "decision:3", line: "Cap retries at 5." }],
  });
  assert.ok((await offer(b, created(b), { post })).text);
  assert.equal(offered(readOffers(), REPO, 4182), "222222222222");
  // The op is asked with the PR's paths, never a description or a branch.
  const sent = calls.find((c) => c.op === "decision.pr_block").body;
  assert.deepEqual(Object.keys(sent).sort(), [
    "namespace",
    "org",
    "pr_files",
    "pr_files_complete",
    "pr_number",
    "repo",
  ]);
  assert.deepEqual(sent.pr_files, ["src/upload.py"]);
  assert.equal(sent.pr_files_complete, true);
  assert.ok(calls.every((c) => c.opts.timeoutMs > 0 && c.opts.timeoutMs <= OFFER_BUDGET_MS));
});

test("no stored hash and an empty answer is silent; empty over a stored hash offers the emptying update", async (t) => {
  const b = box(t);
  const empty = answer({ hash: "", offer_hash: "", decisions: [], withheld: {} });
  const { post } = stubPost(empty);
  assert.deepEqual(await offer(b, created(b), { post }), { skipped: "nothing to offer" });
  assert.deepEqual(readOffers(), {});
  rememberOffer(REPO, 4182, "9c1e04b7aa21");
  const { text } = await offer(b, created(b), { post });
  assert.deepEqual(text.split("\n"), [
    "Loom has no current decisions to show for acme/shop#4182; if its description has a Loom decisions block, update it with:",
    `  sh "${ROOT}/bin/loom-node" "${ROOT}/bin/loom-pr-decisions.mjs" --repo github.com/acme/shop 4182 --apply`,
    L.offer_private,
    L.offer_first,
  ]);
  assert.equal(offered(readOffers(), REPO, 4182), "");
  assert.deepEqual(await offer(b, created(b), { post }), { skipped: "offered already" });
});

test("a private offer has --apply; a public one and one of unknown visibility are the dry run", async (t) => {
  const b = box(t);
  const { post } = stubPost(answer());
  const { text } = await offer(b, created(b), { post });
  assert.equal(text, `${PRIVATE_SAMPLE}\n${L.offer_first}`);
  // gh not saying is no claim that the repository is public.
  for (const [visibility, words, instruction] of [
    ["PUBLIC", "public repository", L.offer_public],
    [null, "visibility unknown", L.offer_unknown],
  ]) {
    fs.rmSync(offerStateFile(), { force: true });
    const { text: other } = await offer(b, created(b), { post, gh: stubGh({ visibility }).gh });
    assert.equal(
      other,
      PRIVATE_SAMPLE.replace("private repository", words).replace(" --apply", "").replace(L.offer_private, instruction),
    );
  }
  // INTERNAL is private to its organization; with nothing kept private the head ends at the visibility.
  fs.rmSync(offerStateFile(), { force: true });
  const internal = await offer(b, created(b), {
    post: stubPost(answer({ withheld: {}, elsewhere: { count: 2, prs: [4181] } })).post,
    gh: stubGh({ visibility: "INTERNAL" }).gh,
  });
  const lines = internal.text.split("\n");
  assert.equal(
    lines[0],
    "Loom has 2 decisions to show for acme/shop#4182 from the runs behind it (private repository):",
  );
  assert.equal(lines[3], "2 decisions from this session belong to its other PRs (acme/shop#4181); not added.");
  assert.match(lines[5], / 4182 --apply$/);
});

test("the first offer of a session names LOOM_PR_DECISIONS=off on a line of its own, and no later one does", async (t) => {
  const b = box(t);
  let n = 0;
  const { post } = stubPost(() => answer({ offer_hash: `hash-${(n += 1)}` }));
  const first = (await offer(b, created(b), { post })).text.split("\n");
  assert.equal(first.at(-1), "Also tell the user that LOOM_PR_DECISIONS=off stops these offers.");
  assert.equal(first.at(-2), L.offer_private);
  const second = (await offer(b, created(b), { post })).text;
  assert.ok(!second.includes("LOOM_PR_DECISIONS"));
  // Another session's first offer names it again, public or private alike.
  const other = { ...b, sid: `${b.sid}-2` };
  const third = (await offer(other, created(other), { post, gh: stubGh({ visibility: "PUBLIC" }).gh })).text.split(
    "\n",
  );
  assert.deepEqual(third.slice(-2), [L.offer_public, L.offer_first]);
});

test("an answer the offer cannot be built from stores no hash and uses no session's first offer", async (t) => {
  const b = box(t);
  const bad = stubPost(answer({ elsewhere: { count: 1, prs: "4181" } }));
  await assert.rejects(offer(b, created(b), { post: bad.post }), TypeError);
  assert.deepEqual(readOffers(), {});
  const { text } = await offer(b, created(b), { post: stubPost(answer()).post });
  assert.equal(text.split("\n").at(-1), L.offer_first);
});

test("an edit of the PR from the run's branch reports it on the run and sends its run id; another branch or fork neither", async (t) => {
  const b = box(t, { branch: "feat/upload-retry" });
  writeRunBegun(b.sid, "cc-run-1", { tmp: b.tmp });
  const edit = shell(b, "gh pr edit 4182 --title 'Retry uploads'", "https://github.com/acme/shop/pull/4182\n");
  const { post, calls } = stubPost(answer());
  assert.ok((await offer(b, edit, { post })).text);
  assert.deepEqual(
    calls.map((c) => c.op),
    ["run.progress", "decision.pr_block"],
  );
  assert.equal(calls[0].body.pr_number, 4182);
  assert.equal(calls[0].body.branch, "feat/upload-retry");
  assert.equal(calls[0].body.run_id, "cc-run-1");
  assert.equal(calls[1].body.run_id, "cc-run-1");
  // A PR whose head is another branch: no report and no run id.
  fs.rmSync(offerStateFile(), { force: true });
  const other = stubPost(answer());
  const gh = stubGh({ view: { files: [], changedFiles: 0, headRefName: "fix/other" } }).gh;
  assert.ok((await offer(b, edit, { post: other.post, gh })).text);
  assert.deepEqual(
    other.calls.map((c) => c.op),
    ["decision.pr_block"],
  );
  assert.equal("run_id" in other.calls[0].body, false);
  // gh names the head by the branch name alone: the PR is the run's only when its head
  // owner is the one the branch is pushed to, the origin's until git names a push remote.
  const sent = async (login) => {
    fs.rmSync(offerStateFile(), { force: true });
    const { post, calls } = stubPost(answer());
    const view = { ...VIEW, headRepositoryOwner: login === null ? undefined : { login } };
    assert.ok((await offer(b, edit, { post, gh: stubGh({ view }).gh })).text);
    return calls.map((c) => [c.op, c.body.run_id]);
  };
  for (const login of ["contributor", "", null])
    assert.deepEqual(await sent(login), [["decision.pr_block", undefined]]);
  b.g("remote", "add", "me", "https://github.com/Me/shop.git");
  b.g("config", "branch.feat/upload-retry.pushRemote", "me");
  assert.deepEqual(await sent("acme"), [["decision.pr_block", undefined]]);
  assert.deepEqual(await sent("me"), [
    ["run.progress", "cc-run-1"],
    ["decision.pr_block", "cc-run-1"],
  ]);
  // A create is the run's own report: the run id goes, with no report here.
  fs.rmSync(offerStateFile(), { force: true });
  const create = stubPost(answer());
  await offer(b, created(b), { post: create.post });
  assert.deepEqual(
    create.calls.map((c) => [c.op, c.body.run_id]),
    [["decision.pr_block", "cc-run-1"]],
  );
  // No run begun, or the run ledger off: no run id.
  for (const [s, env] of [
    [{ ...b, sid: `${b.sid}-none` }, {}],
    [b, { LOOM_RUN_LEDGER: "off" }],
  ]) {
    fs.rmSync(offerStateFile(), { force: true });
    const none = stubPost(answer());
    await offer(s, created(s), { post: none.post, env });
    assert.equal("run_id" in none.calls[0].body, false);
  }
});

test("an older server, a degraded answer, offers off and a session off the record are silent and store nothing", async (t) => {
  const b = box(t);
  // The repository's switch off answers no block and every other field at its default.
  const off = { inactive_because: ["offers_off"], forge: "github", degraded: [] };
  const cases = [
    [{ post: stubPost({ status: 404, body: { detail: "Not Found" } }).post }, "decision.pr_block answered 404"],
    [{ post: stubPost({ status: 0, body: null }).post }, "decision.pr_block answered 0"],
    [{ post: stubPost(answer({ degraded: ["runs_unread"] })).post }, "degraded"],
    [{ post: stubPost(answer({ degraded: ["switch_unread"] })).post }, "degraded"],
    [{ post: stubPost(answer()).post, env: { LOOM_PR_DECISIONS: "off" } }, "offers are off"],
    [{ post: stubPost(off).post }, "offers off for the repository"],
  ];
  for (const [opts, why] of cases) {
    assert.deepEqual(await offer(b, created(b), opts), { skipped: why });
  }
  // None of them stored a hash: the next answer is offered.
  assert.deepEqual(readOffers(), {});
  assert.ok((await offer(b, created(b), { post: stubPost(answer()).post })).text);
  // Over a stored hash the switch off is no emptied block: no offer, the hash kept.
  assert.deepEqual(await offer(b, created(b), { post: stubPost(off).post }), {
    skipped: "offers off for the repository",
  });
  assert.equal(offered(readOffers(), REPO, 4182), "9c1e04b7aa21");
  fs.rmSync(offerStateFile(), { force: true });
  const record = { ...created(b), loom_off_record: true };
  const { post, calls } = stubPost(answer());
  assert.deepEqual(await offer(b, record, { post }), { skipped: "off the record" });
  assert.deepEqual(calls, []);
  assert.deepEqual(readOffers(), {});
  // A failed gh read, and a PR of another repository, end it before any send.
  const failed = stubPost(answer());
  assert.deepEqual(await offer(b, created(b), { post: failed.post, gh: stubGh({ view: null }).gh }), {
    skipped: "gh pr view failed",
  });
  assert.deepEqual(await offer(b, created(b, 7, "github.com/fork/shop"), { post: failed.post }), {
    skipped: "no PR of the session's repository",
  });
  assert.deepEqual(failed.calls, []);
  // No Loom token: no gh read holds the tool result, and nothing is sent.
  const tokenless = stubGh();
  const unsent = stubPost(answer());
  assert.deepEqual(await offer(b, created(b), { post: unsent.post, gh: tokenless.gh, token: "" }), {
    skipped: "no token",
  });
  assert.deepEqual([tokenless.calls, unsent.calls], [[], []]);
});

test("the offer's calls carry the token it checked", async (t) => {
  const b = box(t);
  writeRunBegun(b.sid, "cc-run-1", { tmp: b.tmp });
  const edit = shell(b, "gh pr edit 4182 --title x", "https://github.com/acme/shop/pull/4182\n");
  const { post, calls } = stubPost(answer());
  assert.ok((await offer(b, edit, { post, token: "tok-1" })).text);
  assert.deepEqual(
    calls.map((c) => [c.op, c.opts.token]),
    [
      ["run.progress", "tok-1"],
      ["decision.pr_block", "tok-1"],
    ],
  );
});

test("gh's install directories follow PATH and are those bin/loom-node searches for node; none on Windows", () => {
  // The default of LOOM_NODE_SYSTEM_DIRS in bin/loom-node, for this HOME.
  const loomNode = fs.readFileSync(new URL("../bin/loom-node", import.meta.url), "utf8");
  const nodeDirs = /\$\{LOOM_NODE_SYSTEM_DIRS-([^}]+)\}/.exec(loomNode)[1].replaceAll("$HOME", "/home/me");
  assert.ok(nodeDirs.includes("/home/me/.linuxbrew/bin:"), nodeDirs);
  assert.equal(ghEnv({ PATH: "/usr/bin:/bin", HOME: "/home/me" }, "linux").PATH, `/usr/bin:/bin:${nodeDirs}`);
  const windows = { Path: "C:\\bin" };
  assert.equal(ghEnv(windows, "win32"), windows);
});

const POSIX_ONLY = { skip: process.platform === "win32" && "the gh stub is a POSIX shell script" };

test("gh is found in its install directories when the agent's PATH lacks it", POSIX_ONLY, async (t) => {
  // An agent started from the Dock: no gh on PATH, one in ~/.linuxbrew/bin (or in a
  // directory searched before it, on a host that has one).
  const home = tmpDir(t);
  const bin = path.join(home, ".linuxbrew", "bin");
  fs.mkdirSync(bin, { recursive: true });
  fs.writeFileSync(path.join(bin, "gh"), "#!/bin/sh\nexit 0\n", { mode: 0o755 });
  const done = await withEnv({ PATH: path.join(home, "none"), HOME: home }, () =>
    runGh(["--version"], { timeoutMs: 5000 }),
  );
  assert.equal(done?.code, 0);
});

test("a private PR on a GitHub Enterprise host gets no offer and stores nothing", async (t) => {
  const b = box(t, { origin: "https://ghe.example.com/acme/shop.git" });
  const { post, calls } = stubPost(answer({ forge: "" }));
  const result = await offer(b, created(b, 7, "ghe.example.com/acme/shop"), { post });
  assert.deepEqual(result, { skipped: "not a github.com repository" });
  assert.equal(calls[0].body.repo, "ghe.example.com/acme/shop");
  assert.equal(fs.existsSync(offerStateFile()), false);
  // A github.com PR with a github answer still offers --apply.
  const gh = box(t);
  const { text } = await offer(gh, created(gh), { post: stubPost(answer()).post });
  assert.match(text, /--repo github\.com\/acme\/shop 4182 --apply/);
});

test("the setting: LOOM_PR_DECISIONS, then pr_decisions in ~/.loom/config.json, then the option; on by default", () => {
  assert.deepEqual(prDecisionsSetting({}, {}), { on: true, source: "default" });
  assert.deepEqual(prDecisionsSetting({ CLAUDE_PLUGIN_OPTION_PR_DECISIONS: "false" }, {}), {
    on: false,
    source: "plugin option",
  });
  assert.deepEqual(prDecisionsSetting({ CLAUDE_PLUGIN_OPTION_PR_DECISIONS: "false" }, { pr_decisions: "on" }), {
    on: true,
    source: "~/.loom/config.json",
  });
  assert.deepEqual(prDecisionsSetting({ CLAUDE_PLUGIN_OPTION_PR_DECISIONS: "true" }, { pr_decisions: false }), {
    on: false,
    source: "~/.loom/config.json",
  });
  assert.deepEqual(prDecisionsSetting({ LOOM_PR_DECISIONS: "on" }, { pr_decisions: "off" }), {
    on: true,
    source: "LOOM_PR_DECISIONS",
  });
  assert.deepEqual(prDecisionsSetting({ LOOM_PR_DECISIONS: "OFF", CLAUDE_PLUGIN_OPTION_PR_DECISIONS: "true" }, {}), {
    on: false,
    source: "LOOM_PR_DECISIONS",
  });
  // A word that is neither on nor off is left to the next.
  assert.deepEqual(prDecisionsSetting({ LOOM_PR_DECISIONS: "maybe" }, { pr_decisions: "off" }), {
    on: false,
    source: "~/.loom/config.json",
  });
});

test("the command is absolute: through bin/loom-node, and through node on Windows", () => {
  assert.equal(
    helperCommand(["--repo", REPO, "42", "--apply"], { platform: "linux", root: ROOT }),
    `sh "${ROOT}/bin/loom-node" "${ROOT}/bin/loom-pr-decisions.mjs" --repo ${REPO} 42 --apply`,
  );
  assert.equal(
    helperCommand(["--repo", REPO, "42"], { platform: "win32", root: "C:\\Users\\me\\loom" }),
    `node "C:\\Users\\me\\loom\\bin\\loom-pr-decisions.mjs" --repo ${REPO} 42`,
  );
});

test("a PR with more than 100 files reads the rest from GitHub's REST list", async (t) => {
  const b = box(t);
  const paths = Array.from({ length: 150 }, (_, i) => `src/f${i}.py`);
  const { gh, calls } = stubGh({
    view: { files: paths.slice(0, 100).map((p) => ({ path: p })), changedFiles: 150, headRefName: "x" },
    lines: paths,
  });
  const { post, calls: sent } = stubPost(answer());
  assert.ok((await offer(b, created(b), { gh, post })).text);
  const api = calls.filter((c) => c.args[0] === "api");
  assert.equal(api.length, 1);
  assert.deepEqual(api[0].args, [
    "api",
    "--paginate",
    "--hostname",
    "github.com",
    "repos/acme/shop/pulls/4182/files?per_page=100",
    "--jq",
    ".[].filename",
  ]);
  // The read leaves time for the op call.
  assert.ok(api[0].opts.timeoutMs <= OFFER_BUDGET_MS - 1500);
  assert.deepEqual(sent[0].body.pr_files, paths);
  assert.equal(sent[0].body.pr_files_complete, true);
});

test("a file read that is cut offers nothing and sends nothing", async (t) => {
  const b = box(t);
  const view = {
    files: Array.from({ length: 100 }, (_, i) => ({ path: `f${i}` })),
    changedFiles: 150,
    headRefName: "x",
  };
  for (const lines of [Array.from({ length: 120 }, (_, i) => `f${i}`), null]) {
    const { post, calls } = stubPost(answer());
    assert.deepEqual(await offer(b, created(b), { gh: stubGh({ view, lines }).gh, post }), {
      skipped: "the changed paths were not read whole",
    });
    assert.deepEqual(calls, []);
  }
});

test("past 3,000 files the first 3,000 go, with the list marked incomplete", async (t) => {
  const b = box(t);
  const paths = Array.from({ length: 3000 }, (_, i) => `f${i}`);
  const view = { files: paths.slice(0, 100).map((p) => ({ path: p })), changedFiles: 3500, headRefName: "x" };
  const { post, calls } = stubPost(answer());
  assert.ok((await offer(b, created(b), { gh: stubGh({ view, lines: paths }).gh, post })).text);
  assert.equal(calls[0].body.pr_files.length, 3000);
  assert.equal(calls[0].body.pr_files_complete, false);
});

test("the offer state keeps the file's format and drops entries past 90 days", (t) => {
  const file = path.join(tmpDir(t), "pr-decisions.json");
  const now = Date.parse("2026-12-16T10:00:00Z");
  fs.writeFileSync(
    file,
    JSON.stringify({
      "github.com/acme/old#1": { hash: "a", at: new Date(now - PRUNE_MS - 1000).toISOString() },
      "github.com/acme/kept#2": { hash: "b", at: "2026-12-01T00:00:00Z" },
      "github.com/acme/bad#3": { hash: "c" },
    }),
  );
  rememberOffer(REPO, 42, "9c1e04b7aa21", { file, now });
  assert.equal(
    fs.readFileSync(file, "utf8"),
    `${JSON.stringify(
      {
        "github.com/acme/kept#2": { hash: "b", at: "2026-12-01T00:00:00Z" },
        "github.com/acme/shop#42": { hash: "9c1e04b7aa21", at: "2026-12-16T10:00:00Z" },
      },
      null,
      2,
    )}\n`,
  );
  if (process.platform !== "win32") assert.equal(fs.statSync(file).mode & 0o777, 0o600);
  assert.equal(offered(readOffers(file), REPO, 42), "9c1e04b7aa21");
  assert.equal(offered(readOffers(file), REPO, 43), undefined);
});

test("a text splits into lines where Python's splitlines splits it, as the CLI splits a description", () => {
  const text = "a\rb\r\nc\vd\fe\x1cf\x1dg\x1eh\x85i\u2028j\u2029k\n\nl\n";
  assert.deepEqual(linesOf(text), ["a", "b", "c", "d", "e", "f", "g", "h", "i", "j", "k", "", "l"]);
  assert.deepEqual(linesOf("a\tb\x1fc"), ["a\tb\x1fc"]);
  assert.deepEqual(linesOf("a\r\r\nb"), ["a", "", "b"]);
  assert.deepEqual(linesOf(""), []);
});

test("an edited block's diff is unified, with one line of context, and cut past 400 lines a side", () => {
  const before = "intro\n<!-- loom:decisions-start -->\nx\ny\n<!-- loom:decisions-end\n-->\n";
  const after = "intro\n<!-- loom:decisions-start -->\nx\nz\n<!-- loom:decisions-end\n-->\n";
  assert.deepEqual(lineDiff(before, after), [
    "--- ",
    "+++ ",
    "@@ -3,3 +3,3 @@",
    " x",
    "-y",
    "+z",
    " <!-- loom:decisions-end",
  ]);
  assert.deepEqual(lineDiff("a\r\nb\n", "a\nb"), []);
  assert.deepEqual(lineDiff("a\u2028b", "a\nb"), []);
  assert.deepEqual(lineDiff("", "a"), ["--- ", "+++ ", "@@ -0,0 +1 @@", "+a"]);
  const long = Array.from({ length: 401 }, (_, i) => `l${i}`).join("\n");
  assert.deepEqual(lineDiff(long, "x"), [L.diff_too_long]);
});
