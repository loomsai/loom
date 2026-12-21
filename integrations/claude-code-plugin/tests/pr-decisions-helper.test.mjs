// bin/loom-pr-decisions.mjs, the coding plugins' copy of `loom pr decisions`: one test
// per row of its exit table, as tests/unit/test_cli_pr_decisions.py has them, with the
// lines of lib/pr-lines.json, the commands in their absolute form, the write through a
// private file and the offer state it keeps.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { PLUGIN_ROOT, PR_TEXT, filePaths, fill, offerStateFile, offered, readOffers } from "../lib/pr-offer.mjs";

process.env.LOOM_HOOK_NO_MAIN = "1";
process.env.LOOM_API_KEY = "test-token";
process.env.LOOM_BASE_URL = "http://example.invalid";
process.env.LOOM_NAMESPACE = "coding";
const { parseArgs, run } = await import("../bin/loom-pr-decisions.mjs");

const L = PR_TEXT.lines;
const REPO = "github.com/acme/shop";
const RUN = "cc-5d1c2e9a";
const HASH = "9c1e04b7aa21";
const HELPER = `sh "${PLUGIN_ROOT}/bin/loom-node" "${PLUGIN_ROOT}/bin/loom-pr-decisions.mjs"`;
const D1 = {
  key: "decision:3f9a0c2e7b1d4a55",
  namespace: "code-shop",
  stage: "decided",
  line: "Retry failed upload parts with backoff.",
};
const D2 = {
  key: "decision:a17c0e44b2d9f310",
  namespace: "coding",
  stage: "proposed",
  line: "Keep part size at 8 MiB.",
};
const D3 = { key: "decision:0b6f4a8c2d17e9a1", namespace: "coding", stage: "decided", line: "Cap retries at 60 s." };
const BLOCK = [
  `<!-- loom:decisions-start v1 keys=${D1.key},${D2.key} sha256=${HASH} -->`,
  "### Decisions behind this change",
  "",
  `Recorded with ClickHouse Loom: run ${RUN}.`,
  "<!-- loom:decisions-end",
  `Loom-Run: ${RUN}`,
  "-->",
].join("\n");
const PREVIEW = `Decisions behind this change\nDecision: ${D1.line}\n\nDecision: ${D2.line}`;
const BODY = "Retry uploads.\r\n\r\nFixes #12.\r\n";
const VIEW = {
  body: BODY,
  url: `https://${REPO}/pull/42`,
  headRefName: "feat/x",
  files: [{ path: "src/upload.py" }],
  changedFiles: 1,
};
const LISTED = { ...VIEW, number: 42, headRepositoryOwner: { login: "acme" } };

/** A decision.pr_block answer: D1 and D2 of one linked run, already current. */
const answer = (over = {}) => ({
  block: BLOCK,
  hash: HASH,
  offer_hash: HASH,
  preview: PREVIEW,
  body: BODY,
  changed: false,
  body_chars: BODY.length,
  decisions: [D1, D2],
  added: [],
  removed: [],
  more: 0,
  elsewhere: { count: 0, prs: [] },
  withheld: { private: 0, sensitive: 0, private_keys: [] },
  not_current: { superseded: 0, retired: 0, expired: 0 },
  redacted: 0,
  runs: [RUN],
  runs_from: ["linked"],
  edited: false,
  forge: "github",
  degraded: [],
  ignored_args: [],
  ...over,
});
/** The answer for a description with no block: D1 and D2 added after it. */
const added = (over = {}) => answer({ body: `${BODY}\n${BLOCK}`, changed: true, added: [D1, D2], ...over });

/** gh answered by its first two words from `replies` ({code, stdout, stderr}, null for
 *  one that does not finish, or a function of the arguments); every call recorded. */
function stubGh(replies = {}) {
  const all = {
    "auth status": { code: 0, stdout: "" },
    "repo set-default": { code: 0, stdout: "acme/shop\n" },
    "pr view": { code: 0, stdout: JSON.stringify(VIEW) },
    "pr list": { code: 0, stdout: JSON.stringify([LISTED]) },
    "pr edit": { code: 0, stdout: "" },
    ...replies,
  };
  const calls = [];
  const gh = async (args, opts) => {
    calls.push({ args, opts });
    const reply = all[args.slice(0, 2).join(" ")];
    const done = typeof reply === "function" ? reply(args) : reply;
    return done === null ? null : { stderr: "", ...done };
  };
  gh.calls = calls;
  gh.named = (words) => calls.filter((c) => c.args.join(" ").startsWith(words)).map((c) => c.args);
  return gh;
}

/** The op answering with `reply` (a body, {status, body}, or a function of the request
 *  body), keeping the bodies sent. */
function stubPost(reply) {
  const sent = [];
  const post = async (op, body) => {
    assert.equal(op, "decision.pr_block");
    sent.push(body);
    const a = typeof post.reply === "function" ? post.reply(body) : post.reply;
    return a && "status" in a ? a : { status: 200, body: a };
  };
  post.reply = reply;
  post.sent = sent;
  return post;
}

function tmpDir(t) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-pr-helper-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

/** A checkout on `branch` whose origin is `origin`, and no offer state yet. */
function checkout(t, { branch = "feat/x", origin = "https://github.com/acme/shop.git" } = {}) {
  const dir = tmpDir(t);
  const g = (...args) => execFileSync("git", args, { cwd: dir, encoding: "utf8" }).trim();
  g("init", "-q", "-b", branch);
  g("config", "user.name", "t");
  g("config", "user.email", "t@example.com");
  g("commit", "-q", "--allow-empty", "-m", "first");
  g("remote", "add", "origin", origin);
  fs.rmSync(offerStateFile(), { force: true });
  return { dir, g };
}

/** The helper on `argv` in `cwd` with these stand-ins: [code, out lines, err lines]. */
async function helper(cwd, argv, { gh = stubGh(), post = stubPost(answer()), platform = "linux" } = {}) {
  const { out, err, code } = await run(argv, { cwd, gh, post, platform });
  return [code, out, err];
}

const head = (n = 42) => fill(L.head, { repo_name: "acme/shop", n });
const decisionLines = (...ds) =>
  ds.flatMap((d) => [
    `  ${d.namespace}/${d.key}  ${d.line}`,
    `    http://example.invalid/memories?namespace=${d.namespace}&memory=${d.key}`,
  ]);
/** The words after the helper's launch in the apply line of `out`. */
const applyWords = (out) => {
  const [line] = out.filter((x) => x.startsWith("To apply this block: "));
  const command = line.slice("To apply this block: ".length);
  assert.ok(command.startsWith(`${HELPER} `), command);
  return command.slice(HELPER.length + 1).split(" ");
};

test("the helper takes a number and its flags, and nothing else", () => {
  assert.deepEqual(parseArgs(["42", "--repo", REPO, "--apply", "--expect=abc", "--overwrite", "--raw"]), {
    number: 42,
    repo: REPO,
    expect: "abc",
    apply: true,
    overwrite: true,
    raw: true,
  });
  for (const argv of [["--run", "x"], ["--json"], ["0"], ["42", "43"], ["--repo"], ["--expect="]]) {
    assert.equal(parseArgs(argv), null, argv.join(" "));
  }
});

test("row 1: offers off for the repository prints so and exits 0 in every flow, writing nothing", async (t) => {
  const { dir } = checkout(t);
  // The switch off answers no block and every other field at its default.
  const off = { inactive_because: ["offers_off"], forge: "github", degraded: ["registry_unread"] };
  const said = [fill(L.offers_off, { repo_name: "acme/shop" })];
  const gh = stubGh();
  for (const argv of [["42"], ["42", "--apply"], ["42", "--apply", "--expect", HASH]]) {
    assert.deepEqual(await helper(dir, argv, { gh, post: stubPost(off) }), [0, said, []]);
  }
  assert.deepEqual(gh.named("pr edit"), []);
  assert.deepEqual(readOffers(), {});
  const noPr = stubGh({ "pr list": { code: 0, stdout: "[]" } });
  assert.deepEqual(await helper(dir, [], { gh: noPr, post: stubPost(off) }), [0, said, []]);
  const forgejo = checkout(t, { origin: "https://codeberg.org/acme/shop.git" });
  const pasted = stubPost({ ...off, forge: "forgejo" });
  assert.deepEqual(await helper(forgejo.dir, ["12", "--apply"], { gh: stubGh(), post: pasted }), [0, said, []]);
});

test("row 2: a degraded answer prints its parts as words and exits 1, also with --apply", async (t) => {
  const { dir } = checkout(t);
  const gh = stubGh();
  const unread = answer({ runs: [], runs_from: [], decisions: [], degraded: ["runs_unread"] });
  for (const apply of [[], ["--apply"]]) {
    assert.deepEqual(await helper(dir, ["42", ...apply], { gh, post: stubPost(unread) }), [
      1,
      [
        `${head()}some decisions could not be read (the runs linked to the PR or on its branch); not applied. Try again.`,
      ],
      [],
    ]);
  }
  const parts = await helper(dir, ["42"], {
    post: stubPost(added({ degraded: ["decisions_unread:2", "a_later_part"] })),
  });
  assert.deepEqual(parts[1], [
    `${head()}some decisions could not be read (decisions in 2 namespaces, another part); not applied. Try again.`,
  ]);
  // An unread repository switch has its own line, whatever else could not be read.
  for (const degraded of [["switch_unread"], ["runs_unread", "switch_unread"]]) {
    assert.deepEqual(await helper(dir, ["42", "--apply"], { gh, post: stubPost(added({ degraded })) }), [
      1,
      [`${head()}${L.switch_unread}`],
      [],
    ]);
  }
  assert.deepEqual(gh.named("pr edit"), []);
});

test("row 3: no run exits 1 with no --run to pass, and the call sends the PR's body, branch and paths", async (t) => {
  const { dir } = checkout(t);
  const post = stubPost(answer({ runs: [], runs_from: [], decisions: [] }));
  assert.deepEqual(await helper(dir, ["42"], { post }), [
    1,
    [
      `${head()}no Loom run is linked to it and none of your runs reported branch feat/x; with the Loom CLI, loom pr decisions --run <id> reads one run (loom runs list --namespace coding lists runs).`,
    ],
    [],
  ]);
  assert.deepEqual(post.sent[0], {
    org: "default",
    namespace: "coding",
    repo: REPO,
    pr_number: 42,
    branch: "feat/x",
    pr_files: ["src/upload.py"],
    pr_files_complete: true,
    body: BODY,
  });
  // A number on another forge, from a detached HEAD: no branch to name.
  const forgejo = checkout(t, { origin: "https://codeberg.org/acme/shop.git" });
  forgejo.g("checkout", "-q", "--detach");
  const [code, out] = await helper(forgejo.dir, ["12"], { gh: stubGh(), post });
  assert.deepEqual([code, out], [1, [`${head(12)}${fill(L.helper_no_run_no_branch, { namespace: "coding" })}`]]);
  assert.doesNotMatch(L.helper_no_run_no_branch, /pass --run/);
});

test("rows 4 and 5: a broken block and a description with no room refuse in the dry run as with --apply", async (t) => {
  const { dir } = checkout(t);
  for (const [degraded, said] of [
    [["block_markers_broken"], L.broken],
    [["body_too_long"], fill(L.too_long, { chars: "65,102" })],
  ]) {
    for (const apply of [[], ["--apply"]]) {
      const post = stubPost(added({ degraded, body_chars: 65_102 }));
      assert.deepEqual(await helper(dir, ["42", ...apply], { post }), [1, [`${head()}${said}`], []]);
    }
  }
});

test("row 6: nothing to show prints why and exits 0; with --apply it stores the offer hash", async (t) => {
  const { dir } = checkout(t);
  assert.deepEqual(await helper(dir, ["42"], { post: stubPost(answer({ decisions: [] })) }), [
    0,
    [`${head()}its runs (${RUN}) recorded no decisions; nothing to add.`],
    [],
  ]);
  const gone = answer({ decisions: [], not_current: { superseded: 1, retired: 1, expired: 0 } });
  assert.deepEqual((await helper(dir, ["42"], { post: stubPost(gone) }))[1], [
    `${head()}its runs recorded 2 decisions, none current (1 superseded, 1 withdrawn); nothing to add.`,
  ]);
  const a = "decision:aaaaaaaaaaaaaaaa";
  const b = "decision:bbbbbbbbbbbbbbbb";
  const held = {
    private: 3,
    sensitive: 1,
    private_keys: [
      { key: a, namespace: "coding" },
      { key: b, namespace: "coding" },
    ],
  };
  assert.deepEqual((await helper(dir, ["42"], { post: stubPost(answer({ decisions: [], withheld: held })) }))[1], [
    `${head()}4 decisions, all kept private (3 for a person, session or branch, 1 sensitive); nothing added. A decision kept for a person, session or branch is added once it applies everywhere, which also serves it to every session in coding:`,
    `  memory.apply_everywhere with namespace coding and memory_key ${a}`,
    `  memory.apply_everywhere with namespace coding and memory_key ${b}`,
    "  and 1 more",
  ]);
  const gh = stubGh();
  const stored = await helper(dir, ["42", "--apply"], {
    gh,
    post: stubPost(answer({ decisions: [], offer_hash: "cccccccccccc" })),
  });
  assert.equal(stored[0], 0);
  assert.equal(offered(readOffers(), REPO, 42), "cccccccccccc");
  assert.deepEqual(gh.named("pr edit"), []);
});

test("row 7: with no open PR the block is printed to paste, and --apply exits 1; another forge makes no gh call", async (t) => {
  const { dir } = checkout(t);
  const gh = stubGh({ "pr list": { code: 0, stdout: "[]" } });
  const post = stubPost(answer({ body: null }));
  assert.deepEqual(await helper(dir, [], { gh, post }), [
    0,
    [fill(L.no_open_pr, { branch: "feat/x", repo: REPO }), ...BLOCK.split("\n")],
    [],
  ]);
  assert.equal("body" in post.sent[0], false);
  assert.deepEqual([post.sent[0].pr_number, post.sent[0].branch], [0, "feat/x"]);
  assert.deepEqual(await helper(dir, ["--apply"], { gh, post }), [
    1,
    [],
    [fill(L.no_open_pr_apply, { branch: "feat/x", repo: REPO })],
  ]);
  assert.equal(post.sent.length, 1);
  // A PR listed from a stranger's fork is not this checkout's.
  const stranger = stubGh({
    "pr list": { code: 0, stdout: JSON.stringify([{ ...LISTED, headRepositoryOwner: { login: "stranger" } }]) },
  });
  assert.match((await helper(dir, [], { gh: stranger, post }))[1][0], /^No open PR for branch feat\/x/);
  // The branch pushed to a fork remote: its PR is the one whose head is the fork's.
  const pushed = checkout(t);
  pushed.g("remote", "add", "me", "git@github.com:Stranger/shop.git");
  pushed.g("config", "branch.feat/x.pushRemote", "me");
  const fromFork = stubPost(answer());
  assert.equal((await helper(pushed.dir, [], { gh: stranger, post: fromFork }))[0], 0);
  assert.deepEqual([fromFork.sent[0].pr_number, "body" in fromFork.sent[0]], [42, true]);
  // A fork's PR checked out by gh: the push remote is a URL, not a remote's name.
  const checkedOut = checkout(t);
  checkedOut.g("config", "branch.feat/x.pushRemote", "https://github.com/Stranger/shop.git");
  const fromUrl = stubPost(answer());
  assert.equal((await helper(checkedOut.dir, [], { gh: stranger, post: fromUrl }))[0], 0);
  assert.deepEqual([fromUrl.sent[0].pr_number, "body" in fromUrl.sent[0]], [42, true]);

  const forgejo = checkout(t, { origin: "https://codeberg.org/acme/shop.git" });
  const none = stubGh();
  const pasted = stubPost(answer({ body: null, forge: "forgejo" }));
  assert.deepEqual(await helper(forgejo.dir, ["12"], { gh: none, post: pasted }), [
    0,
    [...BLOCK.split("\n"), fill(L.paste_forge, { repo_name: "acme/shop", forge: "Forgejo", n: 12 })],
    [],
  ]);
  assert.equal((await helper(forgejo.dir, ["12", "--apply"], { gh: none, post: pasted }))[0], 1);
  assert.deepEqual(
    (await helper(forgejo.dir, [], { gh: none, post: pasted }))[1][0],
    fill(L.helper_paste_forge_unnumbered, { forge: "Forgejo", command: `${HELPER} <n> --repo codeberg.org/acme/shop` }),
  );
  assert.deepEqual(none.calls, []);
});

test("row 8: an --expect the block no longer has writes nothing and exits 1", async (t) => {
  const { dir } = checkout(t);
  const gh = stubGh();
  assert.deepEqual(
    await helper(dir, ["42", "--apply", "--expect", HASH], { gh, post: stubPost(added({ hash: "ffff00001111" })) }),
    [1, [`${head()}${L.changed}`], []],
  );
  assert.deepEqual(gh.named("pr edit"), []);
});

test("row 9: an edited block is not replaced without --overwrite; the diff ends with the agent's line", async (t) => {
  const { dir } = checkout(t);
  const hand = BLOCK.replace("Recorded with", "Edited by hand, recorded with");
  const gh = stubGh({ "pr view": { code: 0, stdout: JSON.stringify({ ...VIEW, body: `${BODY}\n${hand}` }) } });
  const post = stubPost(
    answer({ changed: true, edited: true, body: `${BODY}\n${BLOCK}`, body_chars: BODY.length + 1 }),
  );
  const [code, out] = await helper(dir, ["42", "--apply"], { gh, post });
  assert.equal(code, 1);
  assert.equal(out[0], `${head()}${L.edited}`);
  assert.ok(out.includes(`-Edited by hand, recorded with ClickHouse Loom: run ${RUN}.`));
  assert.ok(out.includes(`+Recorded with ClickHouse Loom: run ${RUN}.`));
  assert.equal(out.at(-1), L.edited_agent);
  assert.deepEqual(gh.named("pr edit"), []);
  const [again, done] = await helper(dir, ["42", "--apply", "--overwrite"], { gh, post });
  assert.equal(again, 0);
  assert.equal(done[0], `${head()}decisions block updated (2 shown): added 0, removed 0`);
  assert.equal(gh.named("pr edit").length, 1);
});

test("row 10: a current block prints current; with --apply it writes nothing and stores the offer hash", async (t) => {
  const { dir } = checkout(t);
  assert.deepEqual(await helper(dir, ["42"]), [
    0,
    [`${head()}2 decisions from run ${RUN} (linked to the PR)`, ...decisionLines(D1, D2), `${head()}${L.current}`],
    [],
  ]);
  const gh = stubGh();
  assert.deepEqual(
    await helper(dir, ["42", "--apply"], { gh, post: stubPost(answer({ offer_hash: "aaaaaaaaaaaa" })) }),
    [0, [`${head()}${L.current}`], []],
  );
  assert.deepEqual(gh.named("pr edit"), []);
  assert.equal(offered(readOffers(), REPO, 42), "aaaaaaaaaaaa");
});

test("row 11: --apply writes the body through a 0600 file in ~/.loom, removed after, and stores the offer hash", async (t) => {
  const { dir } = checkout(t);
  const written = [];
  const gh = stubGh({
    "pr edit": (args) => {
      const file = args[args.indexOf("--body-file") + 1];
      written.push({ file, mode: fs.statSync(file).mode & 0o777, text: fs.readFileSync(file, "utf8") });
      return { code: 0, stdout: "" };
    },
  });
  const post = stubPost(added({ offer_hash: "bbbbbbbbbbbb" }));
  assert.deepEqual(await helper(dir, ["42", "--apply"], { gh, post }), [
    0,
    [`${head()}decisions block added (2 decisions):`, `+ ${D1.line}`, `+ ${D2.line}`],
    [],
  ]);
  const [{ file, mode, text }] = written;
  assert.equal(text, `${BODY}\n${BLOCK}`);
  if (process.platform !== "win32") assert.equal(mode, 0o600);
  assert.equal(path.dirname(file), path.dirname(offerStateFile()));
  assert.equal(fs.existsSync(file), false);
  assert.deepEqual(gh.named("pr edit")[0].slice(0, 5), ["pr", "edit", "42", "--repo", REPO]);
  assert.equal(offered(readOffers(), REPO, 42), "bbbbbbbbbbbb");
  // A failed edit, or one gh does not finish, exits 2 and stores nothing.
  fs.rmSync(offerStateFile(), { force: true });
  for (const [reply, said] of [
    [{ code: 1, stdout: "", stderr: "HTTP 403: Resource not accessible\n" }, "HTTP 403: Resource not accessible"],
    [null, fill(L.edit_timeout, { seconds: 20 })],
  ]) {
    assert.deepEqual(await helper(dir, ["42", "--apply"], { gh: stubGh({ "pr edit": reply }), post }), [2, [], [said]]);
  }
  assert.equal(fs.existsSync(offerStateFile()), false);
});

test("row 12: the dry run lists the decisions, the preview, what applying changes and the absolute apply command", async (t) => {
  const { dir } = checkout(t);
  const gone = { key: D1.key, line: D1.line, why: "superseded", successor_line: "" };
  const later = { key: D2.key, line: D2.line, why: "a_later_reason", successor_line: "" };
  const post = stubPost(
    answer({
      changed: true,
      decisions: [D3],
      added: [D3],
      removed: [gone, later],
      body_chars: BODY.length - 1,
      elsewhere: { count: 2, prs: [41] },
      redacted: 1,
    }),
  );
  const [code, out, err] = await helper(dir, ["42", "--raw"], { post });
  assert.equal(code, 0);
  assert.deepEqual(err, [L.dry_run]);
  assert.deepEqual(out.slice(0, 4), [
    `${head()}1 decision from run ${RUN} (linked to the PR)`,
    ...decisionLines(D3),
    "2 decisions from this session belong to its other PRs (acme/shop#41); not added.",
  ]);
  const at = out.indexOf("Applying updates the block: adds 1, removes 2; text outside it is unchanged.");
  assert.deepEqual(out.slice(at - 5, at), [L.preview_title, ...PREVIEW.split("\n").map((x) => (x ? `  ${x}` : ""))]);
  assert.deepEqual(out.slice(at + 1, at + 5), [
    `+ ${D3.line}`,
    `- ${D1.line} (superseded)`,
    `- ${D2.line}`,
    "1 span will show as [redacted]; reword the decision in Loom first if that reads badly.",
  ]);
  assert.deepEqual(applyWords(out), ["--repo", REPO, "42", "--apply", "--expect", HASH]);
  assert.deepEqual(out.slice(-BLOCK.split("\n").length), BLOCK.split("\n"));
  // On Windows the command runs through node.
  const windows = await helper(dir, ["42"], { post, platform: "win32" });
  assert.ok(
    windows[1].some((x) =>
      x.startsWith(
        `To apply this block: node "${path.win32.join(PLUGIN_ROOT, "bin", "loom-pr-decisions.mjs")}" --repo`,
      ),
    ),
  );
});

test("the request fields the server did not apply are noted after the lines, as the CLI notes them", async (t) => {
  // tests/unit/test_pr_lines.py checks the CLI's note of the same answer is this line.
  const { dir } = checkout(t);
  const cut = added({ ignored_args: ["branch", "pr_files_complete"], did_you_mean: { pr_files_complete: "pr_files" } });
  const [code, , err] = await helper(dir, ["42"], { post: stubPost(cut) });
  const note = "not applied by the server: branch, pr_files_complete (did you mean pr_files?)";
  assert.deepEqual([code, err], [0, [L.dry_run, note]]);
  const failed = await helper(dir, ["42"], {
    post: stubPost(answer({ runs: [], runs_from: [], ignored_args: ["branch"] })),
  });
  assert.deepEqual([failed[0], failed[2]], [1, ["not applied by the server: branch"]]);
});

test("a dry run from the branch's runs names the CLI to choose a run, the helper taking no --run", async (t) => {
  const { dir } = checkout(t);
  const post = stubPost(added({ runs_from: ["branch"], body_chars: BODY.length }));
  const [code, out] = await helper(dir, ["42"], { post });
  assert.equal(code, 0);
  assert.equal(out[0], `${head()}2 decisions from run ${RUN} (yours, on branch feat/x)`);
  assert.ok(out.includes(fill(L.helper_using_branch_runs, { runs: RUN, branch: "feat/x" })), out.join("\n"));
  assert.ok(!out.some((x) => x.includes("pass --run")));
});

test("a public emptying dry run prints an apply command, which empties the block", async (t) => {
  const { dir } = checkout(t);
  const empty = [
    "<!-- loom:decisions-start v1 keys= sha256=0123456789ab -->",
    "### Decisions behind this change",
    "",
    "No current decisions to show here.",
    "<!-- loom:decisions-end",
    `Loom-Run: ${RUN}`,
    "-->",
  ].join("\n");
  const emptied = answer({
    block: empty,
    hash: "0123456789ab",
    preview: "Decisions behind this change\nNo current decisions to show here.",
    body: `${BODY}\n${empty}`,
    changed: true,
    body_chars: BODY.length + 1,
    decisions: [],
    removed: [
      { key: D1.key, line: D1.line, why: "superseded", successor_line: D3.line },
      { key: D2.key, line: D2.line, why: "retired", successor_line: "" },
    ],
  });
  const gh = stubGh({ "pr view": { code: 0, stdout: JSON.stringify({ ...VIEW, body: `${BODY}\n${BLOCK}` }) } });
  const post = stubPost(emptied);
  const [code, out, err] = await helper(dir, ["42"], { gh, post });
  assert.equal(code, 0);
  assert.deepEqual(out, [
    `${head()}0 decisions from run ${RUN} (linked to the PR)`,
    L.preview_title,
    "  Decisions behind this change",
    "  No current decisions to show here.",
    "Applying updates the block: adds 0, removes 2; text outside it is unchanged.",
    `- ${D1.line} (superseded by: ${D3.line})`,
    `- ${D2.line} (withdrawn)`,
    `To apply this block: ${HELPER} --repo ${REPO} 42 --apply --expect 0123456789ab`,
  ]);
  assert.deepEqual(err, [L.dry_run]);
  assert.deepEqual(gh.named("pr edit"), []);
  assert.deepEqual(await helper(dir, applyWords(out), { gh, post }), [
    0,
    [`${head()}decisions block emptied:`, `- ${D1.line} (superseded by: ${D3.line})`, `- ${D2.line} (withdrawn)`],
    [],
  ]);
  assert.equal(gh.named("pr edit").length, 1);
});

test("an edited dry run adds the diff, the agent's line and --overwrite to its command", async (t) => {
  const { dir } = checkout(t);
  const hand = BLOCK.replace("Recorded with", "Edited by hand, recorded with");
  const gh = stubGh({ "pr view": { code: 0, stdout: JSON.stringify({ ...VIEW, body: `${BODY}\n${hand}` }) } });
  const post = stubPost(
    answer({ changed: true, edited: true, body: `${BODY}\n${BLOCK}`, body_chars: BODY.length + 1 }),
  );
  const [code, out] = await helper(dir, ["42"], { gh, post });
  assert.equal(code, 0);
  const edited = out.indexOf(`${head()}${L.edited}`);
  assert.ok(edited > 0);
  assert.ok(out.includes(`-Edited by hand, recorded with ClickHouse Loom: run ${RUN}.`));
  const agent = out.indexOf(L.edited_agent);
  assert.ok(agent > edited && out[agent + 1].startsWith("To apply this block: "));
  assert.deepEqual(applyWords(out).slice(-4), ["--apply", "--expect", HASH, "--overwrite"]);
});

test("a PR with more than 100 files reads every page, with gh's timeout a page", async (t) => {
  const { dir } = checkout(t);
  const shown = Array.from({ length: 100 }, (_, i) => ({ path: `src/f${i}.py` }));
  for (const [changed, listed, count, complete] of [
    [150, 150, 150, true],
    [3500, 3000, 3000, false],
  ]) {
    const gh = stubGh({
      "pr view": { code: 0, stdout: JSON.stringify({ ...VIEW, files: shown, changedFiles: changed }) },
      "api --paginate": { code: 0, stdout: Array.from({ length: listed }, (_, i) => `src/f${i}.py\n`).join("") },
    });
    const post = stubPost(answer());
    assert.equal((await helper(dir, ["42"], { gh, post }))[0], 0);
    const [api] = gh.calls.filter((c) => c.args[0] === "api");
    assert.deepEqual(api.args, [
      "api",
      "--paginate",
      "--hostname",
      "github.com",
      "repos/acme/shop/pulls/42/files?per_page=100",
      "--jq",
      ".[].filename",
    ]);
    assert.equal(api.opts.timeoutMs, 20_000 * Math.min(Math.ceil(changed / 100), 30));
    assert.deepEqual([post.sent[0].pr_files.length, post.sent[0].pr_files_complete], [count, complete]);
  }
  // A failed read, or one that lists nothing, keeps gh's first 100, marked incomplete.
  for (const read of [
    { code: 1, stdout: "", stderr: "HTTP 502" },
    { code: 0, stdout: "" },
  ]) {
    const gh = stubGh({
      "pr view": { code: 0, stdout: JSON.stringify({ ...VIEW, files: shown, changedFiles: 150 }) },
      "api --paginate": read,
    });
    const post = stubPost(answer());
    await helper(dir, ["42"], { gh, post });
    assert.deepEqual(post.sent[0].pr_files, filePaths(shown));
    assert.equal(post.sent[0].pr_files_complete, false);
  }
});

test("the could-not-run rows exit 2: another repository, gh missing, an older server, no repository, no branch, no token", async (t) => {
  const { dir, g } = checkout(t);
  const other = stubGh({
    "pr view": { code: 0, stdout: JSON.stringify({ ...VIEW, url: "https://github.com/fork/shop/pull/42" }) },
  });
  const post = stubPost(answer());
  assert.deepEqual(await helper(dir, ["42", "--apply"], { gh: other, post }), [
    2,
    [],
    [fill(L.other_repo, { n: 42, found: "github.com/fork/shop", repo: REPO })],
  ]);
  for (const auth of [{ code: 1, stdout: "", stderr: "not logged in" }, null]) {
    assert.deepEqual(await helper(dir, ["42"], { gh: stubGh({ "auth status": auth }), post }), [
      2,
      [],
      [fill(L.no_gh, { host: "github.com" })],
    ]);
  }
  assert.deepEqual(post.sent, []);
  assert.deepEqual(await helper(dir, ["42"], { post: stubPost({ status: 404, body: { detail: "Not Found" } }) }), [
    2,
    [],
    [L.helper_older_server],
  ]);
  const missing = { status: 404, body: { detail: { code: "NOT_FOUND", message: "No repository you can read" } } };
  assert.deepEqual(await helper(dir, ["42"], { post: stubPost(missing) }), [
    2,
    [],
    [fill(L.not_readable, { repo: REPO })],
  ]);
  const refused = { status: 422, body: { detail: { code: "VALIDATION", message: "pr_files: too many" } } };
  assert.deepEqual(await helper(dir, ["42"], { post: stubPost(refused) }), [
    2,
    [],
    ["loom-pr-decisions: pr_files: too many (VALIDATION)"],
  ]);
  // Every 401 the server sends is coded: the token line, never its message.
  const expired = { status: 401, body: { detail: { code: "AUTH_INVALID", message: "token expired" } } };
  assert.deepEqual(await helper(dir, ["42"], { post: stubPost(expired) }), [2, [], [L.token_refused]]);
  assert.deepEqual(await helper(dir, ["42"], { post: stubPost({ status: 0, body: null }) }), [2, [], [L.no_answer]]);
  // A hash that is not the server's 12 hex digits never reaches a printed command.
  for (const hash of ["9c1e04b7aa21; rm -rf ~", "$(id)", "9C1E04B7AA21"]) {
    const gh = stubGh();
    assert.deepEqual(await helper(dir, ["42"], { gh, post: stubPost(added({ hash })) }), [2, [], [L.no_answer]]);
    assert.deepEqual(gh.named("pr edit"), []);
  }
  // A ~/.loom that is no folder: no file for gh to read, and the PR is not edited.
  const folder = path.dirname(offerStateFile());
  fs.rmSync(folder, { recursive: true, force: true });
  fs.writeFileSync(folder, "");
  try {
    const gh = stubGh();
    const [code, out, [said]] = await helper(dir, ["42", "--apply"], { gh, post: stubPost(added()) });
    assert.deepEqual([code, out], [2, []]);
    assert.match(
      said,
      /^loom-pr-decisions: could not write the description to a file for gh \(.+\); the PR is unchanged\.$/,
    );
    assert.deepEqual(gh.named("pr edit"), []);
  } finally {
    fs.rmSync(folder, { force: true });
  }
  // A --repo that names no host, never echoing a credential.
  assert.deepEqual(await helper(dir, ["42", "--repo", "acme/shop"]), [
    2,
    [],
    [fill(L.not_readable, { repo: "acme/shop" })],
  ]);
  const [, , err] = await helper(dir, ["42", "--repo", "https://sam:tok@github.com/acme"]);
  assert.ok(!err.join("").includes("tok"));
  // A --repo that names no repository and holds `://`, an `@`, a `?` or a `#`,
  // written or percent-encoded, or a `\`, or is a path on the machine, of any length,
  // is not printed: the line names what --repo takes, and nothing is asked of gh or
  // the server.
  for (const unnamed of [
    "ci:made-up@git.example/api",
    "ci:made/up/more@git.example/acme/api",
    "https://git.example/acme/api.git?name=made-up",
    "git.example/acme/api#made-up",
    "https://ci:made-up@git.example/api",
    "acme/api@v2",
    "ssh://ci:made-up%40git.example/acme/api.git",
    "ci%40git.example:acme/api.git",
    "git.example/acme/api%3Fmade-up",
    "git.example/acme/api%23made-up",
    // An escape split by a character that renders as nothing is the escape as read.
    "ci:made-up%4\u200b0git.example/acme/api",
    "/srv/git/acme/api.git",
    "C:\\Users\\ci\\acme\\api",
    "git.example/acme/api\\1234",
    "~/git/acme/api",
    "ci@/srv/git/acme/api.git",
    `/srv/git/${"team/".repeat(256)}acme/api.git`,
  ]) {
    const gh = stubGh();
    const post = stubPost(answer());
    assert.deepEqual(await helper(dir, ["42", "--repo", unnamed], { gh, post }), [2, [], [L.helper_repo_not_named]]);
    assert.deepEqual([gh.calls.length, post.sent.length], [0, 0], unnamed);
  }
  assert.doesNotMatch(L.helper_repo_not_named, /\{/);
  // A --repo that names a host/owner/name is named by it in every line, as
  // `loom pr decisions` names it: here one whose name is no word the helper takes.
  const named = { gh: stubGh(), post: stubPost(answer()) };
  assert.deepEqual(await helper(dir, ["42", "--repo", "ci:made-up@git.example/acme/a+b"], named), [
    2,
    [],
    [fill(L.not_readable, { repo: "git.example/acme/a+b" })],
  ]);
  assert.deepEqual([named.gh.calls.length, named.post.sent.length], [0, 0]);
  // Outside a checkout, or on a detached HEAD, a PR is named.
  const outside = tmpDir(t);
  assert.deepEqual(await helper(outside, ["--repo", REPO]), [
    2,
    [],
    [fill(L.no_branch, { command: `${HELPER} <n> --repo ${REPO}` })],
  ]);
  g("checkout", "-q", "--detach");
  assert.deepEqual(await helper(dir, []), [
    2,
    [],
    [fill(L.no_branch_detached, { command: `${HELPER} <n> --repo ${REPO}` })],
  ]);
  const token = process.env.LOOM_API_KEY;
  delete process.env.LOOM_API_KEY;
  try {
    assert.deepEqual(await helper(dir, ["42"]), [2, [], [L.no_token]]);
  } finally {
    process.env.LOOM_API_KEY = token;
  }
  assert.deepEqual(await helper(dir, ["--json"]), [2, [], [L.helper_usage]]);
});

test("without --repo the repository is gh's default for the checkout, else its origin", async (t) => {
  const fork = checkout(t, { origin: "git@github.com:fork/shop.git" });
  const post = stubPost(answer());
  const gh = stubGh();
  await helper(fork.dir, ["42"], { gh, post });
  assert.equal(post.sent[0].repo, REPO);
  assert.deepEqual(gh.named("repo set-default"), [["repo", "set-default", "--view"]]);
  const viewed = gh.named("pr view")[0];
  assert.equal(viewed[viewed.indexOf("--repo") + 1], REPO);
  // No default: the origin, the fork.
  const forkView = stubGh({
    "repo set-default": { code: 1, stdout: "", stderr: "no default repository has been set" },
    "pr view": { code: 0, stdout: JSON.stringify({ ...VIEW, url: "https://github.com/fork/shop/pull/42" }) },
  });
  const sent = stubPost(answer());
  await helper(fork.dir, ["42"], { gh: forkView, post: sent });
  assert.equal(sent.sent[0].repo, "github.com/fork/shop");
});
