// Which files the code hook may answer: only those whose working-tree content
// is their content at the indexed commit. Real git repositories in a temp
// directory, a stub server for code.changed_paths, code.outline and
// code.symbol, and the policy called in process. Every fixture checks a
// changed and an unchanged file, and that no changed file is ever answered.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { execFileSync } from "node:child_process";
import { judge, localChanges, pathState, worktreeStatus } from "../lib/code-policy.mjs";
import { mcpTool } from "../lib/adapters/claude-code.mjs";
import { placeCache, seedCache } from "./seeded-cache.mjs";
import { hostEnv, withEnv } from "./host-env.mjs";

const BIG = Array.from({ length: 900 }, (_, i) => `def f${i}():\n    return ${i}`).join("\n") + "\n";
/** The index's outline of a file, read at `commit`. */
const outlineAt = (commit) => ({
  entries: [{ kind: "function", qualified_name: "f0", signature: "def f0()", start_line: 1, end_line: 2 }],
  total: 1,
  returned: 1,
  elided: 0,
  as_of: { commit },
});
// A commit no checkout here holds: one the server indexed after the clone.
const SERVER_ONLY = "0123456789abcdef0123456789abcdef01234567";

function git(dir, ...args) {
  return execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...args], {
    cwd: dir,
    stdio: ["ignore", "pipe", "ignore"],
  })
    .toString()
    .trim();
}

const temp = (prefix) => fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), prefix)));

/** A repository on `main` with a.py, b.py and c.py committed once; its dir and sha. */
function repository(t) {
  const dir = temp("loom-local-");
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  for (const name of ["a.py", "b.py", "c.py"]) fs.writeFileSync(path.join(dir, name), BIG);
  git(dir, "init", "-q", "-b", "main");
  git(dir, "add", ".");
  git(dir, "commit", "-qm", "c1");
  return { dir, sha: git(dir, "rev-parse", "HEAD") };
}

/** Commit `files` (name → text) in `dir`; the new sha. */
function commit(dir, files, message = "change") {
  for (const [name, text] of Object.entries(files)) fs.writeFileSync(path.join(dir, name), text);
  git(dir, "add", ".");
  git(dir, "commit", "-qm", message);
  return git(dir, "rev-parse", "HEAD");
}

function clone(t, source, ...flags) {
  const dir = temp("loom-clone-");
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  git(dir, "clone", "-q", ...flags, `file://${source}`, ".");
  return dir;
}

/**
 * `fn({seen, tmp})` with a stub server answering `answers` (url → body, or
 * body → body), the hook's settings reset, and each of `roots` (dir → entry
 * fields) seeded as an indexed checkout of o/code-x.
 */
async function session(t, roots, answers, fn) {
  const tmp = temp("loom-local-tmp-");
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const seen = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => {
      raw += c;
    });
    req.on("end", () => {
      const body = raw ? JSON.parse(raw) : {};
      seen.push({ url: req.url, body });
      const answer = answers[req.url];
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify((typeof answer === "function" ? answer(body) : answer) || {}));
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const url = `http://127.0.0.1:${server.address().port}`;
  for (const [root, entry] of Object.entries(roots)) {
    seedCache(root, tmp, {
      ts: Date.now(),
      indexed: true,
      org: "o",
      namespace: "code-x",
      repo: "x/y",
      branch: "main",
      remoteName: "origin",
      prefixes: [],
      fetchedAt: "",
      ...entry,
    });
  }
  placeCache(tmp, url, "t");
  const settings = Object.fromEntries(
    Object.keys(process.env)
      .filter((k) => /^(LOOM_|CLAUDE_PLUGIN_OPTION_|CLAUDE_PLUGIN_ROOT$)/.test(k))
      .map((k) => [k, undefined]),
  );
  const vars = hostEnv({ ...settings, TMPDIR: tmp, LOOM_BASE_URL: url, LOOM_API_KEY: "t", LOOM_SHUNT_REPORT: "off" });
  try {
    return await withEnv(vars, () => fn({ seen, tmp }));
  } finally {
    server.close();
  }
}

let calls = 0;
const ample = () => ({ deadline: Date.now() + 10000, segments: [], mcpTool });
const call = (dir, session_id) => ({
  client: "claude-code",
  session_id: session_id || `s${++calls}`,
  tool_use_id: `toolu_${calls}`,
  prompt_id: "",
  cwd: dir,
  enforce: true,
});

/** The decision on a whole read of `rel`: "answered" or the reason it runs. */
async function readDecision(dir, rel, sessionId) {
  const v = await judge(
    { ...call(dir, sessionId), tool: "Read", kind: "read", read: { path: path.join(dir, rel) } },
    ample(),
  );
  const [e] = v.events;
  assert.equal(v.action, e.decision === "answered" ? "deny" : "allow");
  return e.decision === "answered" ? "answered" : e.reason;
}

const changedPathsOf = (seen) => seen.filter((s) => s.url === "/v1/code.changed_paths").map((s) => s.body);

test("(1) a local branch: a file a commit since the indexed one changed runs, an unchanged one is answered", async (t) => {
  const { dir, sha } = repository(t);
  git(dir, "checkout", "-q", "-b", "feature");
  commit(dir, { "a.py": `${BIG}# mine\n` });
  await session(t, { [dir]: { asOf: sha } }, { "/v1/code.outline": outlineAt(sha) }, async ({ seen }) => {
    assert.equal(await readDecision(dir, "a.py"), "changed_since_index");
    assert.equal(await readDecision(dir, "b.py"), "answered");
    assert.deepEqual(changedPathsOf(seen), [], "the checkout holds the indexed commit: git alone answers");
  });
});

test("(2) a checkout behind the index: the server lists what changed since the base", async (t) => {
  const upstream = repository(t);
  const dir = clone(t, upstream.dir);
  const base = git(dir, "rev-parse", "HEAD");
  commit(upstream.dir, { "c.py": `${BIG}# two\n` });
  const asOf = commit(upstream.dir, { "c.py": `${BIG}# three\n` });
  const answers = {
    "/v1/code.outline": outlineAt(asOf),
    "/v1/code.changed_paths": { known: true, paths: ["c.py"], reason: "" },
  };
  await session(t, { [dir]: { asOf } }, answers, async ({ seen }) => {
    assert.equal(await readDecision(dir, "c.py"), "changed_since_index");
    assert.equal(await readDecision(dir, "b.py"), "answered");
    assert.deepEqual(changedPathsOf(seen), [
      { org: "o", namespace: "code-x", base_commit: base, as_of: asOf, consumer: "claude-code-shunt" },
    ]);
  });
});

test("(3) a depth-1 clone of an older commit asks the server with the base at HEAD", async (t) => {
  const upstream = repository(t);
  commit(upstream.dir, { "b.py": `${BIG}# two\n` });
  const dir = clone(t, upstream.dir, "--depth", "1");
  const head = git(dir, "rev-parse", "HEAD");
  const asOf = commit(upstream.dir, { "a.py": `${BIG}# three\n` });
  const answers = {
    "/v1/code.outline": outlineAt(asOf),
    "/v1/code.changed_paths": ({ base_commit }) => ({ known: base_commit === head, paths: ["a.py"], reason: "" }),
  };
  await session(t, { [dir]: { asOf } }, answers, async ({ seen }) => {
    assert.equal(await readDecision(dir, "a.py"), "changed_since_index");
    assert.equal(await readDecision(dir, "c.py"), "answered");
    assert.deepEqual(
      changedPathsOf(seen).map((b) => b.base_commit),
      [head],
    );
  });
});

test("(4) a linked worktree on another branch has its own state and its own entry", async (t) => {
  const { dir, sha } = repository(t);
  const wt = path.join(temp("loom-wt-"), "wt");
  t.after(() => fs.rmSync(path.dirname(wt), { recursive: true, force: true }));
  git(dir, "worktree", "add", "-q", "-b", "other", wt);
  commit(wt, { "a.py": `${BIG}# other\n` });
  const roots = { [dir]: { asOf: sha }, [wt]: { asOf: sha } };
  await session(t, roots, { "/v1/code.outline": outlineAt(sha) }, async ({ tmp }) => {
    assert.equal(await readDecision(wt, "a.py"), "changed_since_index");
    assert.equal(await readDecision(wt, "b.py"), "answered");
    assert.equal(await readDecision(dir, "a.py"), "answered", "the main checkout is still at the indexed commit");
    const states = fs.readdirSync(tmp).filter((n) => n.includes("code-local"));
    assert.equal(states.length, 2, states.join(", "));
  });
});

test("(5) a base the server does not hold answers nothing in the checkout, asked again after ten minutes", async (t) => {
  const { dir } = repository(t);
  const entry = { org: "o", namespace: "code-x", branch: "main", asOf: SERVER_ONLY };
  const tmp = temp("loom-local-tmp-");
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  for (const [reply, cause, ttl] of [
    [{ status: 200, body: { known: false, reason: "base_unknown", paths: [] } }, "base_unknown", 600_000],
    [{ status: 200, body: { known: false, reason: "as_of_unknown", paths: [] } }, "as_of_unknown", 600_000],
    [{ status: 404, body: { detail: "Not Found" } }, "old_server", 600_000],
    [{ status: 200, body: { known: false, reason: "no_mirror", paths: [] } }, "no_mirror", 60_000],
    [{ status: 0, body: null }, "unreachable", 60_000],
  ]) {
    const asked = [];
    const post = async (op, body) => {
      asked.push([op, body.base_commit]);
      return reply;
    };
    let clock = 1_000_000 + asked.length;
    const opts = { now: () => clock, post, tmp: fs.mkdtempSync(path.join(tmp, "case-")) };
    const state = await localChanges(dir, entry, opts);
    assert.deepEqual(
      [state.mode, state.reason, state.cause, state.expires - clock],
      ["unknown", "index_base_unknown", cause, ttl],
    );
    for (const rel of ["a.py", "b.py"])
      assert.equal(pathState(state, worktreeStatus(dir, rel), rel), "index_base_unknown");
    clock += ttl - 1;
    await localChanges(dir, entry, opts);
    assert.equal(asked.length, 1, `${cause}: kept until it expires`);
    clock += 2;
    await localChanges(dir, entry, opts);
    assert.equal(asked.length, 2, `${cause}: asked again once expired`);
    assert.deepEqual(asked[0], ["code.changed_paths", git(dir, "rev-parse", "HEAD")]);
  }
});

test("(5) through the hook: a server that cannot tell answers no file", async (t) => {
  const { dir } = repository(t);
  const answers = {
    "/v1/code.outline": outlineAt(SERVER_ONLY),
    "/v1/code.changed_paths": { known: false, reason: "base_unknown", paths: [] },
  };
  await session(t, { [dir]: { asOf: SERVER_ONLY } }, answers, async ({ seen }) => {
    assert.equal(await readDecision(dir, "a.py"), "index_base_unknown");
    assert.equal(await readDecision(dir, "b.py"), "index_base_unknown");
    assert.equal(changedPathsOf(seen).length, 1, "the answer is cached");
    assert.equal(seen.filter((s) => s.url === "/v1/code.outline").length, 0);
  });
});

test("(6) a list the server caps, or a local diff over the cap, answers nothing in the checkout", async (t) => {
  const { dir, sha } = repository(t);
  const answers = {
    "/v1/code.outline": outlineAt(SERVER_ONLY),
    "/v1/code.changed_paths": { known: false, reason: "capped", paths: [] },
  };
  await session(t, { [dir]: { asOf: SERVER_ONLY } }, answers, async () => {
    assert.equal(await readDecision(dir, "a.py"), "base_diff_capped");
  });
  // More files differ between the indexed commit and HEAD than the cap.
  commit(dir, { "a.py": `${BIG}#1\n`, "b.py": `${BIG}#2\n`, "c.py": `${BIG}#3\n` });
  const tmp = temp("loom-local-tmp-");
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const state = await localChanges(dir, { namespace: "code-x", asOf: sha }, { cap: 2, tmp });
  assert.deepEqual([state.mode, state.reason, state.cause], ["capped", "base_diff_capped", "local_diff"]);
  for (const rel of ["a.py", "b.py", "c.py"]) assert.equal(pathState(state, "", rel), "base_diff_capped");
  const under = await localChanges(
    dir,
    { namespace: "code-x", asOf: sha },
    { cap: 3, tmp: fs.mkdtempSync(path.join(tmp, "x-")) },
  );
  assert.deepEqual([under.mode, under.committed], ["local", ["a.py", "b.py", "c.py"]]);
});

test("(7) untracked and ignored files run as untracked", async (t) => {
  const { dir } = repository(t);
  const sha = commit(dir, { ".gitignore": "*.gen.py\n" });
  fs.writeFileSync(path.join(dir, "d.py"), BIG);
  fs.writeFileSync(path.join(dir, "x.gen.py"), BIG);
  await session(t, { [dir]: { asOf: sha } }, { "/v1/code.outline": outlineAt(sha) }, async () => {
    assert.equal(await readDecision(dir, "d.py"), "untracked");
    assert.equal(await readDecision(dir, "x.gen.py"), "untracked");
    assert.equal(await readDecision(dir, "b.py"), "answered");
  });
});

test("(7) git's untracked mode is named: status.showUntrackedFiles=no changes nothing", async (t) => {
  const { dir, sha } = repository(t);
  git(dir, "config", "status.showUntrackedFiles", "no");
  fs.writeFileSync(path.join(dir, "d.py"), BIG);
  await session(t, { [dir]: { asOf: sha } }, { "/v1/code.outline": outlineAt(sha) }, async () => {
    assert.equal(await readDecision(dir, "b.py"), "answered");
    assert.equal(await readDecision(dir, "d.py"), "untracked");
  });
});

test("(7) a file name git would read as pathspec magic is asked about as written", async (t) => {
  const { dir } = repository(t);
  // `:x.py` is the short magic form of `x.py`: as a pathspec its status is empty.
  const sha = commit(dir, { ":x.py": BIG });
  fs.appendFileSync(path.join(dir, ":x.py"), "# edited\n");
  assert.match(worktreeStatus(dir, ":x.py"), /^ M :x\.py\0$/);
  await session(t, { [dir]: { asOf: sha } }, { "/v1/code.outline": outlineAt(sha) }, async () => {
    assert.equal(await readDecision(dir, ":x.py"), "modified");
    assert.equal(await readDecision(dir, "b.py"), "answered");
  });
});

test("(8) an edit after the state is cached runs at once: the working tree is asked on every call", async (t) => {
  const { dir, sha } = repository(t);
  await session(t, { [dir]: { asOf: sha } }, { "/v1/code.outline": outlineAt(sha) }, async () => {
    assert.equal(await readDecision(dir, "b.py", "same"), "answered");
    fs.appendFileSync(path.join(dir, "b.py"), "# edited\n");
    assert.equal(await readDecision(dir, "b.py", "same"), "modified", "never answered, and not a mere repeat");
    assert.equal(await readDecision(dir, "c.py", "same"), "answered");
  });
});

test("(9) a rename since the indexed commit makes both names local", async (t) => {
  const { dir, sha } = repository(t);
  git(dir, "mv", "a.py", "renamed.py");
  git(dir, "commit", "-qm", "rename");
  const tmp = temp("loom-local-tmp-");
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const state = await localChanges(dir, { namespace: "code-x", asOf: sha }, { tmp });
  assert.deepEqual(state.committed, ["a.py", "renamed.py"]);
  assert.equal(pathState(state, worktreeStatus(dir, "a.py"), "a.py"), "changed_since_index");
  assert.equal(pathState(state, worktreeStatus(dir, "renamed.py"), "renamed.py"), "changed_since_index");
  assert.equal(pathState(state, worktreeStatus(dir, "b.py"), "b.py"), "");
  await session(t, { [dir]: { asOf: sha } }, { "/v1/code.outline": outlineAt(sha) }, async () => {
    assert.equal(await readDecision(dir, "renamed.py"), "changed_since_index");
    assert.equal(await readDecision(dir, "b.py"), "answered");
  });
});

test("(10) a fetch that moves the remote ref makes the base recompute", async (t) => {
  const upstream = repository(t);
  const dir = clone(t, upstream.dir);
  const first = git(dir, "rev-parse", "HEAD");
  const second = commit(upstream.dir, { "c.py": `${BIG}# two\n` });
  // HEAD takes the new commit while origin/main still names the old one.
  git(dir, "fetch", "-q", `file://${upstream.dir}`, "main");
  git(dir, "reset", "-q", "--hard", "FETCH_HEAD");
  const tmp = temp("loom-local-tmp-");
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const bases = [];
  const post = async (op, body) => {
    bases.push(body.base_commit);
    return { status: 200, body: { known: true, paths: [], reason: "" } };
  };
  const entry = { namespace: "code-x", branch: "main", remoteName: "origin", asOf: SERVER_ONLY };
  const before = await localChanges(dir, entry, { post, tmp });
  assert.deepEqual([before.mode, before.base, before.ref], ["server", first, "refs/remotes/origin/main"]);
  assert.deepEqual(before.committed, ["c.py"], "the base's own diff to HEAD is local");
  await localChanges(dir, entry, { post, tmp });
  assert.deepEqual(bases, [first], "cached while the ref stands");
  git(dir, "fetch", "-q", "origin");
  const after = await localChanges(dir, entry, { post, tmp });
  assert.deepEqual([after.mode, after.base, after.remoteSha], ["server", second, second]);
  assert.deepEqual(after.committed, []);
  assert.deepEqual(bases, [first, second]);
});

/** The index's outline of a definition's file, read at `commit`: pkg.render_value at lines 3-4. */
const definedAt = (commit) => ({
  entries: [{ kind: "function", qualified_name: "pkg.render_value", start_line: 3, end_line: 4 }],
  total: 1,
  returned: 1,
  elided: 0,
  as_of: { commit },
});

const symbolGrep = (dir, sessionId) => ({
  ...call(dir, sessionId),
  tool: "Grep",
  kind: "grep",
  grep: { pattern: "render_value", path: "b.py", output_mode: "content", input: {}, wants_lines: false },
});

test("(11) a symbol answer whose definition is in a changed file runs", async (t) => {
  const { dir, sha } = repository(t);
  git(dir, "checkout", "-q", "-b", "feature");
  commit(dir, { "a.py": `${BIG}# mine\n` });
  const symbol = (where) => ({
    "/v1/code.symbol": { definitions: [{ path: where, start_line: 3, end_line: 4, symbol: "pkg.render_value" }] },
    "/v1/code.outline": definedAt(sha),
  });
  await session(t, { [dir]: { asOf: sha } }, symbol("a.py"), async ({ seen }) => {
    const v = await judge(symbolGrep(dir), ample());
    assert.deepEqual(
      [v.action, v.events[0].decision, v.events[0].reason, v.events[0].path],
      ["allow", "ran_locally", "changed_since_index", "a.py"],
    );
    assert.equal(seen.filter((s) => s.url === "/v1/code.symbol").length, 1);
  });
  await session(t, { [dir]: { asOf: sha } }, symbol("c.py"), async () => {
    const v = await judge(symbolGrep(dir), ample());
    assert.equal(v.action, "deny");
    assert.match(v.text, /pkg\.render_value is defined at c\.py:3-4 \(code-x\), unchanged since [0-9a-f]{7}\./);
  });
});

test("(12) an answer the index read at another commit than the entry names runs, and the next call renews the entry", async (t) => {
  // The entry is cached while the index moves on: the proof covers the
  // entry's commit, so only an answer read at that commit is given, and the
  // next call looks the repository up again.
  const { dir, sha } = repository(t);
  git(dir, "remote", "add", "origin", "https://github.com/x/y.git");
  const moved = commit(dir, { "a.py": `${BIG}# merged\n` });
  git(dir, "reset", "-q", "--hard", sha);
  const answers = {
    "/v1/code.outline": ({ path: rel }) => (rel === "c.py" ? definedAt(moved) : outlineAt(moved)),
    "/v1/code.symbol": { definitions: [{ path: "c.py", start_line: 3, end_line: 4, symbol: "pkg.render_value" }] },
    "/v1/code.repos": { repos: [{ repo: "x/y", org: "o", namespace: "code-x", branch: "main", readable: true }] },
    "/v1/code.index_status": { repo: "x/y", git_head: moved, path_prefixes: [] },
  };
  const urls = (seen) => seen.map((s) => s.url);
  const renewal = ["/v1/code.repos", "/v1/code.index_status"];
  await session(t, { [dir]: { asOf: sha } }, answers, async ({ seen }) => {
    assert.equal(await readDecision(dir, "b.py", "moved"), "index_error");
    assert.deepEqual(urls(seen), ["/v1/code.outline"]);
    // Not remembered as a file the index cannot outline: the next call renews
    // the entry, and the same session's read is answered at the new commit,
    // where a.py has changed.
    assert.equal(await readDecision(dir, "b.py", "moved"), "answered");
    assert.equal(await readDecision(dir, "a.py", "moved"), "changed_since_index");
    assert.deepEqual(urls(seen), ["/v1/code.outline", ...renewal, "/v1/code.outline"]);
  });
  await session(t, { [dir]: { asOf: sha } }, answers, async ({ seen }) => {
    const first = await judge(symbolGrep(dir, "sym"), ample());
    assert.deepEqual([first.action, first.events[0].reason], ["allow", "index_error"]);
    assert.deepEqual(urls(seen), ["/v1/code.symbol", "/v1/code.outline"]);
    // The symbol's one answer was not spent on an outline of another commit.
    const second = await judge(symbolGrep(dir, "sym"), ample());
    assert.equal(second.action, "deny");
    assert.match(
      second.text,
      new RegExp(`defined at c\\.py:3-4 \\(code-x\\), unchanged since ${moved.slice(0, 7)}\\.`),
    );
    assert.deepEqual(urls(seen).slice(2), [...renewal, "/v1/code.symbol", "/v1/code.outline"]);
  });
  // At the entry's commit the outline puts the definition on other lines than
  // code.symbol read: the symbol answer runs too.
  const elsewhere = definedAt(sha);
  elsewhere.entries = [{ ...elsewhere.entries[0], start_line: 5, end_line: 6 }];
  await session(t, { [dir]: { asOf: sha } }, { ...answers, "/v1/code.outline": elsewhere }, async () => {
    const grep = await judge(symbolGrep(dir), ample());
    assert.deepEqual([grep.action, grep.events[0].reason], ["allow", "index_partial"]);
  });
});
