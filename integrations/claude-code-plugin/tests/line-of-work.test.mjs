// The line of work a hook serves (lib/line-of-work.mjs): the branch, none on the
// default branch or a detached HEAD, the lineage, the headers every hook request
// carries and the tags a capture carries.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { currentBranch, lineHeaders, lineOf, lineTags, LINEAGE_RE, normalizeBranch } from "../lib/line-of-work.mjs";
import { HOOK_LINES_MAX, git, hookLine, repoIdentity } from "../lib/loom-client.mjs";

const REMOTE = "git@github.com:ClickHouse/example-private.git";
const REPO_TAG = `repo:${repoIdentity(REMOTE).id}`;

/** A git stub answering `symbolic-ref` with `head` and `for-each-ref` with `refs`,
 *  recording each call. */
function fakeGit(head, refs = "") {
  const calls = [];
  const run = (args) => {
    calls.push(args[0]);
    return args[0] === "symbolic-ref" ? head : refs;
  };
  return { run, calls };
}

function checkout(branch) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-line-repo-")));
  execFileSync("git", ["init", "-q"], { cwd: dir });
  execFileSync("git", ["remote", "add", "origin", REMOTE], { cwd: dir });
  execFileSync("git", ["checkout", "-q", "-b", branch], { cwd: dir });
  return dir;
}

test("normalizeBranch keeps what the server reads, lowercased", () => {
  assert.equal(normalizeBranch("  Feat/X "), "feat/x");
  assert.equal(normalizeBranch("release-1.2+fix_3"), "release-1.2+fix_3");
  assert.equal(normalizeBranch("a".repeat(200)), "a".repeat(200));
  for (const bad of ["a".repeat(201), "feat x", "feat~1", "", null, undefined]) {
    assert.equal(normalizeBranch(bad), "", String(bad));
  }
});

test("currentBranch names no default branch and no detached HEAD", () => {
  // The remote's HEAD names the default branch.
  assert.equal(currentBranch("/r", { git: fakeGit("develop", "origin/develop").run }), "");
  assert.equal(currentBranch("/r", { git: fakeGit("Feat/X", "origin/develop").run }), "feat/x");
  // An upstream remote's HEAD counts as origin's does.
  assert.equal(currentBranch("/r", { git: fakeGit("trunk", "upstream/trunk\norigin/main").run }), "");
  assert.equal(currentBranch("/r", { git: fakeGit("main", "upstream/trunk\norigin/main").run }), "");
  // No remote HEAD: main and master are the default.
  for (const head of ["main", "master"]) assert.equal(currentBranch("/r", { git: fakeGit(head).run }), "");
  assert.equal(currentBranch("/r", { git: fakeGit("develop").run }), "develop");
  // Detached HEAD, or no repository: one git call, no branch.
  const detached = fakeGit("");
  assert.equal(currentBranch("/r", { git: detached.run }), "");
  assert.deepEqual(detached.calls, ["symbolic-ref"]);
  // A name the server would not read is no branch.
  assert.equal(currentBranch("/r", { git: fakeGit("feat x").run }), "");
});

test("currentBranch reads a real checkout", () => {
  assert.equal(currentBranch(checkout("Feat/Login"), { git }), "feat/login");
  assert.equal(currentBranch(checkout("main"), { git }), "");
});

test("lineOf: the repository, its branch and the session's lineage", () => {
  const scope = () => ({ repo: { id: "0a1b2c3d4e" } });
  const deps = (head, lineage) => ({ git: fakeGit(head).run, resolveScope: scope, lineageOf: () => lineage });
  assert.deepEqual(lineOf({ session_id: "S-2", cwd: "/r" }, deps("feat/x", "s-1")), {
    repo: "repo:0a1b2c3d4e",
    branch: "feat/x",
    lineage: "s-1",
    session: "s-2",
  });
  // Outside a repository no branch is read.
  const noRepo = fakeGit("feat/x");
  const outside = lineOf({ session_id: "s" }, { git: noRepo.run, resolveScope: () => ({}), lineageOf: () => "s" });
  assert.deepEqual(outside, { repo: "", branch: "", lineage: "s", session: "s" });
  assert.deepEqual(noRepo.calls, []);
  // A lineage the server would not read is none; a reader that fails gives the session.
  assert.equal(lineOf({ session_id: "s" }, deps("", "bad lineage")).lineage, "");
  const failing = {
    ...deps("", ""),
    lineageOf: () => {
      throw new Error("unreadable");
    },
  };
  assert.equal(lineOf({ session_id: "S" }, failing).lineage, "s");
  assert.ok(LINEAGE_RE.test("cc-1a2b:3.c_d"));
  // The server reads a lineage only from a letter or digit on.
  assert.ok(!LINEAGE_RE.test("-x") && !LINEAGE_RE.test(":x"));
  assert.equal(lineOf({ session_id: "_s" }, deps("", "")).lineage, "");
});

test("lineHeaders: each part only when known, a branch only beside a repository", () => {
  const line = { repo: "repo:0a1b2c3d4e", branch: "feat/x", lineage: "s-1", session: "s-2" };
  assert.deepEqual(lineHeaders(line), {
    "X-Loom-Repo": "repo:0a1b2c3d4e",
    "X-Loom-Branch": "feat/x",
    "X-Loom-Lineage": "s-1",
  });
  assert.deepEqual(lineHeaders({ ...line, repo: "" }), { "X-Loom-Lineage": "s-1" });
  assert.deepEqual(lineHeaders({ ...line, branch: "", lineage: "" }), { "X-Loom-Repo": "repo:0a1b2c3d4e" });
  // A value the redactor changes is not sent.
  const redact = (v) => (v === "feat/x" ? "[redacted]" : v);
  assert.equal(lineHeaders(line, redact)["X-Loom-Branch"], undefined);
  assert.deepEqual(lineHeaders(null), {});
});

test("lineTags: the branch, and the lineage only when the session continues another", () => {
  const line = { repo: "repo:0a1b2c3d4e", branch: "feat/x", lineage: "s-1", session: "s-2" };
  assert.deepEqual(lineTags(line), ["branch:feat/x", "lineage:s-1"]);
  assert.deepEqual(lineTags({ ...line, lineage: "s-2" }), ["branch:feat/x"]);
  assert.deepEqual(lineTags({ ...line, repo: "" }), ["lineage:s-1"]);
  assert.deepEqual(lineTags({ ...line, branch: "", lineage: "" }), []);
  assert.deepEqual(lineTags(null), []);
  // A value the redactor changes is not sent, as `lineHeaders` leaves it out.
  const redact = (v) => (v === "feat/x" ? "[redacted]" : v);
  assert.deepEqual(lineTags(line, redact), ["lineage:s-1"]);
});

test("hookLine is read once per session and checkout", () => {
  const dir = checkout("feat/memo");
  const first = hookLine({ session_id: "memo-session", cwd: dir });
  assert.deepEqual(first, { repo: REPO_TAG, branch: "feat/memo", lineage: "memo-session", session: "memo-session" });
  // A copy of the payload (each script of a shared process gets one) reads the memo.
  assert.equal(hookLine({ session_id: "memo-session", cwd: dir }), first);
  assert.notEqual(hookLine({ session_id: "other-session", cwd: dir }), first);
  assert.equal(hookLine(null), null);
});

test("hookLine keeps at most HOOK_LINES_MAX lines: a host's process judges calls of many sessions", () => {
  const cwd = path.join(os.tmpdir(), `loom-no-such-dir-${process.pid}`);
  const line = (session_id) => hookLine({ session_id, cwd });
  const first = line("bounded-first");
  let added = 0;
  while (line("bounded-first") === first && added <= HOOK_LINES_MAX) line(`bounded-${added++}`);
  // The memo started again within HOOK_LINES_MAX new lines: the first session's line was read anew.
  assert.ok(added <= HOOK_LINES_MAX, String(added));
  assert.deepEqual(line("bounded-first"), first);
});

test("every hook request carries its line, a caller's header first", () => {
  const dir = checkout("feat/Headers");
  const client = JSON.stringify(new URL("../lib/loom-client.mjs", import.meta.url).href);
  const script = `
    const { readStdinJson, requestJson } = await import(${client});
    await readStdinJson();
    const capture = async (_url, options) => {
      console.log(JSON.stringify(options.headers));
      return { status: 200, json: async () => ({}) };
    };
    await requestJson("http://127.0.0.1:1/v1/memory.get", { body: {}, fetchImpl: capture });
    await requestJson("http://127.0.0.1:1/v1/memory.get", {
      body: {},
      headers: { "X-Loom-Repo": "repo:ffffffffff" },
      fetchImpl: capture,
    });
  `;
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "loom-line-home-"));
  const child = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
    input: JSON.stringify({ session_id: "S-Line", cwd: dir }),
    encoding: "utf8",
    timeout: 10000,
    env: {
      ...process.env,
      HOME: home,
      USERPROFILE: home,
      LOOM_CONFIG_FILE: "/nonexistent/loom-config.json",
      LOOM_API_KEY_FILE: "/nonexistent/loom-token",
      LOOM_API_KEY: "test-secret-must-not-leak",
      LOOM_CLIENT: "claude-code",
      CLAUDE_PLUGIN_OPTION_TOKEN: "",
    },
  });
  assert.equal(child.status, 0, child.stderr);
  const [plain, overridden] = child.stdout
    .trim()
    .split("\n")
    .map((l) => JSON.parse(l));
  assert.equal(plain["X-Loom-Repo"], REPO_TAG);
  assert.equal(plain["X-Loom-Branch"], "feat/headers");
  assert.equal(plain["X-Loom-Lineage"], "s-line");
  assert.equal(plain["X-Loom-Client"], "claude-code");
  assert.equal(overridden["X-Loom-Repo"], "repo:ffffffffff");
});
