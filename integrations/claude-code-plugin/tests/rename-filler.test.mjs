// A call of the Loom rename-plan tool runs with the files the checkout
// changed since the indexed commit added to its `changed_paths`, which the
// plan never edits, and with the checkout's org and namespace when it names
// none (lib/code-policy.mjs fillRenamePlan). Real git
// repositories in a temp directory, a stub server for code.changed_paths, the
// policy called in process, and the entry run as Claude Code and Codex start
// it, Codex with the payload it was recorded handing the hook.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { execFileSync } from "node:child_process";
import { ALLOW, judge } from "../lib/code-policy.mjs";
import { RENAME_CHANGED_PATHS_MAX } from "../lib/code-contract.mjs";
import { mcpTool } from "../lib/adapters/claude-code.mjs";
import { indexedSession, payload } from "./code-hook-entry.mjs";
import { placeCache, seedCache } from "./seeded-cache.mjs";
import { hostEnv, withEnv } from "./host-env.mjs";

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
  const dir = temp("loom-rename-");
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  for (const name of ["a.py", "b.py", "c.py"]) fs.writeFileSync(path.join(dir, name), `def ${name[0]}():\n    pass\n`);
  git(dir, "init", "-q", "-b", "main");
  git(dir, "add", ".");
  git(dir, "commit", "-qm", "c1");
  return { dir, sha: git(dir, "rev-parse", "HEAD") };
}

/**
 * `fn({seen})` with a stub server answering `answers` (url → body), the
 * hook's settings reset and `env` set, and `dir` seeded as an indexed
 * checkout of o/code-x at `asOf`.
 */
async function session(t, dir, asOf, answers, fn, env = {}) {
  const tmp = temp("loom-rename-tmp-");
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const seen = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      seen.push({ url: req.url, body: raw ? JSON.parse(raw) : {} });
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify(answers[req.url] || {}));
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const url = `http://127.0.0.1:${server.address().port}`;
  seedCache(dir, tmp, {
    ts: Date.now(),
    indexed: true,
    org: "o",
    namespace: "code-x",
    repo: "x/y",
    branch: "main",
    remoteName: "origin",
    prefixes: [],
    fetchedAt: "",
    asOf,
  });
  placeCache(tmp, url, "t");
  const settings = Object.fromEntries(
    Object.keys(process.env)
      .filter((k) => /^(LOOM_|CLAUDE_PLUGIN_OPTION_|CLAUDE_PLUGIN_ROOT$)/.test(k))
      .map((k) => [k, undefined]),
  );
  const vars = hostEnv({
    ...settings,
    TMPDIR: tmp,
    LOOM_BASE_URL: url,
    LOOM_API_KEY: "t",
    LOOM_SHUNT_REPORT: "off",
    ...env,
  });
  try {
    return await withEnv(vars, () => fn({ seen }));
  } finally {
    server.close();
  }
}

let calls = 0;
/** The policy's verdict on a rename plan with `input`, called from `cwd`. */
const plan = (cwd, input, client = "claude-code") =>
  judge(
    {
      client,
      session_id: `s${++calls}`,
      tool_use_id: `toolu_${calls}`,
      prompt_id: "",
      cwd,
      enforce: true,
      tool: "mcp__loom__loom_code_rename_plan",
      kind: "rename_plan",
      rename_plan: { input },
    },
    { deadline: Date.now() + 10000, segments: [], mcpTool },
  );

test("a rename plan runs with the checkout's committed, modified and untracked files and the caller's own, sorted", async (t) => {
  const { dir, sha } = repository(t);
  git(dir, "checkout", "-q", "-b", "feature");
  fs.writeFileSync(path.join(dir, "b.py"), "def b():\n    return 1\n");
  git(dir, "commit", "-qam", "since the index");
  fs.writeFileSync(path.join(dir, "c.py"), "def c():\n    return 2\n");
  fs.mkdirSync(path.join(dir, "new dir"));
  fs.writeFileSync(path.join(dir, "new dir", "d.py"), "def d():\n    pass\n");
  fs.writeFileSync(path.join(dir, ".gitignore"), "*.gen.py\n");
  fs.writeFileSync(path.join(dir, "x.gen.py"), "ignored\n");
  await session(t, dir, sha, {}, async ({ seen }) => {
    const input = { name: "a", new_name: "renamed", changed_paths: ["z.py", "a.py"], include_mentions: true };
    // From a subdirectory as from the root: every path is the repository's.
    for (const cwd of [dir, path.join(dir, "new dir")]) {
      assert.deepEqual(await plan(cwd, input), {
        action: "rewrite",
        input: {
          ...input,
          org: "o",
          namespace: "code-x",
          changed_paths: [".gitignore", "a.py", "b.py", "c.py", "new dir/d.py", "z.py"],
        },
        events: [],
        decision: "allow",
      });
    }
    // The checkout holds the indexed commit: git alone answers, and nothing is recorded.
    assert.deepEqual(seen, []);
  });
});

test("a clean checkout at the indexed commit sends the caller's list as given, an empty one included", async (t) => {
  const { dir, sha } = repository(t);
  await session(t, dir, sha, {}, async () => {
    assert.deepEqual(await plan(dir, { name: "a", new_name: "b" }), {
      action: "rewrite",
      input: { name: "a", new_name: "b", org: "o", namespace: "code-x", changed_paths: [] },
      events: [],
      decision: "allow",
    });
    const v = await plan(dir, { name: "a", new_name: "b", changed_paths: ["b.py", "a.py", "b.py"] });
    assert.deepEqual(v.input.changed_paths, ["a.py", "b.py"]);
  });
});

test("a checkout behind the index adds the files the server lists since the base", async (t) => {
  const upstream = repository(t);
  const dir = temp("loom-rename-clone-");
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  git(dir, "clone", "-q", `file://${upstream.dir}`, ".");
  const answers = { "/v1/code.changed_paths": { known: true, paths: ["c.py"], reason: "" } };
  await session(t, dir, SERVER_ONLY, answers, async ({ seen }) => {
    fs.writeFileSync(path.join(dir, "a.py"), "def a():\n    return 3\n");
    const v = await plan(dir, { name: "a", new_name: "b" });
    assert.deepEqual(v.input.changed_paths, ["a.py", "c.py"]);
    assert.deepEqual(
      seen.map((s) => s.url),
      ["/v1/code.changed_paths"],
    );
  });
});

test("a checkout whose changes cannot be told runs the plan as sent", async (t) => {
  const { dir } = repository(t);
  for (const reason of ["base_unknown", "capped"]) {
    const answers = { "/v1/code.changed_paths": { known: false, reason, paths: [] } };
    await session(t, dir, SERVER_ONLY, answers, async () => {
      assert.equal(await plan(dir, { name: "a", new_name: "b", changed_paths: ["a.py"] }), ALLOW, reason);
    });
  }
});

test("a list over the op's 5,000 paths runs the plan as sent; one at the cap is sent", async (t) => {
  assert.equal(RENAME_CHANGED_PATHS_MAX, 5000);
  const { dir, sha } = repository(t);
  fs.writeFileSync(path.join(dir, "a.py"), "def a():\n    return 4\n");
  const given = (n) => Array.from({ length: n }, (_, i) => `gen/f${String(i).padStart(5, "0")}.py`);
  await session(t, dir, sha, {}, async () => {
    const at = await plan(dir, { name: "a", new_name: "b", changed_paths: given(RENAME_CHANGED_PATHS_MAX - 1) });
    assert.equal(at.action, "rewrite");
    assert.equal(at.input.changed_paths.length, RENAME_CHANGED_PATHS_MAX);
    assert.equal(at.input.changed_paths[0], "a.py");
    const over = { name: "a", new_name: "b", changed_paths: given(RENAME_CHANGED_PATHS_MAX) };
    assert.equal(await plan(dir, over), ALLOW);
  });
});

test("a plan for another repository, a call outside an indexed checkout and a hook turned off run as sent", async (t) => {
  const { dir, sha } = repository(t);
  fs.writeFileSync(path.join(dir, "a.py"), "def a():\n    return 5\n");
  await session(t, dir, sha, {}, async () => {
    assert.equal(await plan(dir, { name: "a", new_name: "b", namespace: "code-other" }), ALLOW);
    assert.equal(await plan(dir, { name: "a", new_name: "b", org: "p" }), ALLOW);
    const own = await plan(dir, { name: "a", new_name: "b", org: "o", namespace: "code-x" });
    assert.deepEqual(own.input.changed_paths, ["a.py"]);
    const outside = temp("loom-rename-outside-");
    t.after(() => fs.rmSync(outside, { recursive: true, force: true }));
    assert.equal(await plan(outside, { name: "a", new_name: "b" }), ALLOW);
    git(dir, "config", "loom.codeShunt", "off");
    assert.equal(await plan(dir, { name: "a", new_name: "b" }), ALLOW);
    git(dir, "config", "--unset", "loom.codeShunt");
  });
  for (const env of [{ LOOM_CODE_SHUNT: "off" }, { LOOM_CODE_LOCAL_FIRST: "on" }, { LOOM_MODE: "memory" }]) {
    await session(
      t,
      dir,
      sha,
      {},
      async () => assert.equal(await plan(dir, { name: "a", new_name: "b" }), ALLOW, JSON.stringify(env)),
      env,
    );
  }
});

test("a plan that names no namespace is sent for the checkout's repository, the org it names kept", async (t) => {
  const { dir, sha } = repository(t);
  fs.writeFileSync(path.join(dir, "a.py"), "def a():\n    return 6\n");
  await session(t, dir, sha, {}, async () => {
    // The server would fill neither from a connection the checkout does not bind.
    assert.deepEqual((await plan(dir, { name: "a", new_name: "b" }, "codex")).input, {
      name: "a",
      new_name: "b",
      org: "o",
      namespace: "code-x",
      changed_paths: ["a.py"],
    });
    const named = await plan(dir, { name: "a", new_name: "b", org: "o" });
    assert.deepEqual([named.input.org, named.input.namespace], ["o", "code-x"]);
  });
});

test("a changed path the op would refuse runs the plan as sent", async (t) => {
  const { dir, sha } = repository(t);
  await session(t, dir, sha, {}, async () => {
    // Untracked files git lists that the op refuses as not repository-relative.
    for (const name of ["c:notes.txt", "C:\\Users\\x\\out.txt", " ", "\x1c"]) {
      const file = path.join(dir, name);
      fs.writeFileSync(file, "x\n");
      assert.equal(await plan(dir, { name: "a", new_name: "b" }), ALLOW, JSON.stringify(name));
      fs.rmSync(file);
    }
    // So does one of the caller's own: the op then names it at its own index.
    for (const given of ["/abs.py", "../up.py", "src/../x.py", ".\\..\\x.py", ""]) {
      const input = { name: "a", new_name: "b", changed_paths: ["a.py", given] };
      assert.equal(await plan(dir, input), ALLOW, JSON.stringify(given));
    }
    // So does a caller's list the op refuses whole: not a list, or not of strings.
    for (const changed_paths of ["a.py", [1], ["a.py", null], null]) {
      const input = { name: "a", new_name: "b", changed_paths };
      assert.equal(await plan(dir, input), ALLOW, JSON.stringify(changed_paths));
    }
    // A path the op reads as repository-relative once trimmed is sent as git lists it.
    fs.writeFileSync(path.join(dir, " lead.py"), "x\n");
    assert.deepEqual((await plan(dir, { name: "a", new_name: "b", changed_paths: ["./b.py"] })).input.changed_paths, [
      " lead.py",
      "./b.py",
    ]);
  });
});

test("the entry gives Claude Code and Codex the filled input with the allow decision", async () => {
  const session = await indexedSession({});
  try {
    fs.writeFileSync(path.join(session.dir, "src", "a.h"), "bool renamed(\n");
    const claude = {
      session_id: "0b9d3c1e-cc01",
      transcript_path: path.join(session.tmp, "t.jsonl"),
      cwd: session.dir,
      hook_event_name: "PreToolUse",
      tool_name: "mcp__plugin_clickhouse-loom_loom__loom_code_rename_plan",
      tool_input: { name: "f0", new_name: "f1" },
      tool_use_id: "toolu_09rename",
    };
    const expected =
      '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow",' +
      '"updatedInput":{"name":"f0","new_name":"f1","org":"o","namespace":"code-x","changed_paths":["src/a.h"]}}}\n';
    for (const [args, input] of [
      [["PreToolUse"], claude],
      [["PreToolUse", "codex"], payload("codex", "mcp-rename-plan", session.dir)],
    ]) {
      const r = await session.run(args, input);
      assert.deepEqual([r.status, r.stdout, r.stderr], [0, expected, ""], args.join(" "));
    }
    // A rename plan is no read or search: nothing is spooled.
    assert.deepEqual(session.spooled(), []);
  } finally {
    session.close();
  }
});

test("the entry writes a changed path as git lists it, with a character that is not drawn in it", async () => {
  const session = await indexedSession({});
  try {
    fs.writeFileSync(path.join(session.dir, "src", "a\u200b.h"), "bool renamed(\n");
    const r = await session.run(["PreToolUse"], {
      session_id: "0b9d3c1e-cc02",
      transcript_path: path.join(session.tmp, "t.jsonl"),
      cwd: session.dir,
      hook_event_name: "PreToolUse",
      tool_name: "mcp__plugin_clickhouse-loom_loom__loom_code_rename_plan",
      tool_input: { name: "f0", new_name: "f1" },
      tool_use_id: "toolu_10rename",
    });
    // A replaced tool input is data the tool reads: no character of it is written as an escape.
    const expected =
      '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow",' +
      '"updatedInput":{"name":"f0","new_name":"f1","org":"o","namespace":"code-x","changed_paths":["src/a\u200b.h"]}}}\n';
    assert.deepEqual([r.status, r.stdout, r.stderr], [0, expected, ""]);
  } finally {
    session.close();
  }
});
