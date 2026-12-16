// The file-context hook reads the repository's primary code
// namespace (team file rules) beside the person's own, in one request.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { forFileBody, lookupFileContext, teamRulesLine, teamRulesNamespace } from "../lib/file-context.mjs";
import { CACHE_TTL_MS, readCache } from "../lib/repo-due.mjs";
import { cachePathFor, primaryNamespaceOf, resolveIndexedRepo } from "../lib/repo-scope.mjs";
import { hostEnv } from "./host-env.mjs";

const scope = { org: "clickhouse", namespace: "jdoe-ns", tags: ["project:ClickHouse", "repo:gh-1"] };
const repoIds = ["gh-1"];
const entry = {
  indexed: true,
  org: "clickhouse",
  namespace: "code-clickhouse-26-8",
  primaryNamespace: "code-clickhouse",
};

test("teamRulesNamespace: the cached entry's primary namespace, same org, not the caller's own", () => {
  assert.equal(teamRulesNamespace(entry, scope), "code-clickhouse");
  assert.equal(teamRulesNamespace(null, scope), "");
  assert.equal(teamRulesNamespace({ indexed: false, primaryNamespace: "code-clickhouse" }, scope), "");
  assert.equal(teamRulesNamespace({ ...entry, primaryNamespace: "" }, scope), ""); // no primary namespace
  assert.equal(teamRulesNamespace({ ...entry, org: "other" }, scope), "");
  assert.equal(teamRulesNamespace(entry, { ...scope, namespace: "code-clickhouse" }), "");
});

test("the hook asks for the team namespace when the cached repo entry has one", async () => {
  const calls = [];
  const post = async (op, body, bound) => {
    calls.push({ op, body, bound });
    return {
      total: 2,
      rendered:
        "Loom: 2 memories anchored to src/Interpreters/GraceHashJoin.cpp — read before editing:\n" +
        "- Team rule (by alice, 3 days ago) [constraint]: Don't change the default bucket count without the join benchmark. [id: rules/join/bucket_count]\n" +
        "- my/grace_notes: I traced the spill path last week.\n" +
        '- A team rule wrong or outdated? memory.delete(namespace="code-clickhouse", memory_key=<id>) removes it if you wrote it or are a maintainer; otherwise write a corrected rule for the file and tell its author.',
    };
  };
  const out = await lookupFileContext({
    scope,
    rel: "src/Interpreters/GraceHashJoin.cpp",
    tokenBudget: 300,
    entry,
    repoIds,
    post,
    bound: { token: "t" },
  });
  assert.equal(calls.length, 1, "one request");
  assert.equal(calls[0].op, "memory.for_file");
  assert.deepEqual(calls[0].body, {
    org: "clickhouse",
    namespace: "jdoe-ns",
    path: "src/Interpreters/GraceHashJoin.cpp",
    tags: ["repo:gh-1"],
    token_budget: 300,
    include_taken_up: true,
    extra_namespaces: ["code-clickhouse"],
  });
  // The scope names no repository, so the request names none either.
  assert.deepEqual(calls[0].bound, { token: "t", headers: {} });
  assert.match(
    out.rendered,
    /^- Team rule \(by alice, 3 days ago\) \[constraint\]: .* \[id: rules\/join\/bucket_count\]$/m,
  );
  assert.match(out.rendered, /^- my\/grace_notes:/m);
  assert.deepEqual(out.rows, [], "this answer names no rows");
});

test("each lookup names its own scope's repository: nothing is left over from another directory", async () => {
  const sent = [];
  const post = async (_op, _body, opts) => {
    sent.push(opts.headers);
    return null;
  };
  const ask = (repo) =>
    lookupFileContext({ scope: { ...scope, repo }, rel: "a.cpp", tokenBudget: 300, entry: null, repoIds, post });
  await ask({ id: "0123456789", slug: "o/a" });
  await ask(null);
  await ask({ id: "abcdefabcd", slug: "o/b" });
  assert.deepEqual(sent, [
    { "X-Loom-Repo": "repo:0123456789", "X-Loom-Client": "claude-code" },
    {},
    { "X-Loom-Repo": "repo:abcdefabcd", "X-Loom-Client": "claude-code" },
  ]);
});

test("no team namespace: the body names only the caller's namespace; no answer injects nothing", async () => {
  const bodies = [];
  const post = async (_op, body) => {
    bodies.push(body);
    return null;
  };
  const out = await lookupFileContext({ scope, rel: "a.cpp", tokenBudget: 300, entry: null, repoIds, post });
  assert.equal(out, null, "no answer is told apart from an answer with nothing in it");
  assert.equal("extra_namespaces" in bodies[0], false);
  assert.deepEqual(forFileBody(scope, "a.cpp", 300, null, repoIds), {
    org: "clickhouse",
    namespace: "jdoe-ns",
    path: "a.cpp",
    tags: ["repo:gh-1"],
    token_budget: 300,
    include_taken_up: true,
  });
  const empty = await lookupFileContext({
    scope,
    rel: "a.cpp",
    tokenBudget: 300,
    entry,
    repoIds,
    post: async () => ({ total: 0, rendered: "" }),
  });
  assert.deepEqual({ rendered: empty.rendered, rows: empty.rows }, { rendered: "", rows: [] });
});

test("resolveIndexedRepo caches the repository's primary namespace", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-13840-"));
  const root = path.join(tmp, "checkout");
  fs.mkdirSync(root);
  const post = async (op) => {
    if (op === "code.repos") {
      return {
        repos: [
          {
            org: "clickhouse",
            namespace: "code-clickhouse",
            repo: "ClickHouse/ClickHouse",
            branch: "master",
            primary_namespace: "code-clickhouse",
          },
        ],
      };
    }
    return { path_prefixes: [], git_head: "abc" };
  };
  const out = await resolveIndexedRepo(root, {
    env: { LOOM_CODE_REPO: "ClickHouse/ClickHouse" },
    tmp,
    post,
    token: "t",
  });
  assert.equal(out.primaryNamespace, "code-clickhouse");
  assert.equal(readCache(root, Date.now(), tmp, { token: "t" }).primaryNamespace, "code-clickhouse");
  assert.equal(primaryNamespaceOf({}), "");
});

test("teamRulesLine: one primer line naming the trunk for team rules and decisions, empty when none", () => {
  const line = teamRulesLine("code-example-private");
  assert.match(line, /"code-example-private", its trunk code namespace/);
  assert.match(line, /memory\.set with files \+ tag constraint/);
  // A member's viewer grant writes rules there, not decisions: a refused decision goes in the own namespace.
  assert.match(line, /a maintainer records a choice settled for the team there \(decision\.record\)/);
  assert.match(line, /refused for your role the choice goes in your own namespace/);
  assert.equal(line.includes("\n"), false);
  assert.equal(teamRulesLine(""), "");
});

/** Run loom-file-context on an Edit of src/a.cpp in a checkout whose cached repo
 *  entry names the team namespace code-x, against a server answering `rendered`.
 *  Returns the for_file request and the text after the recalled-data block.
 *  `event` and `call` make it another tool call, `cached` another cache entry,
 *  `env` more of the hook's environment; `seen` is every request. */
async function runFileContextHook(rendered, { event, call, cached = {}, env = {} } = {}) {
  const hook = fileURLToPath(new URL("../hooks/loom-file-context.mjs", import.meta.url));
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-fc-hook-")));
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-fc-tmp-")));
  fs.mkdirSync(path.join(dir, "src"));
  fs.writeFileSync(path.join(dir, "src/a.cpp"), "int x;\n");
  const g = (...a) => execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...a], { cwd: dir });
  g("init", "-q");
  g("add", ".");
  g("commit", "-qm", "c");
  const seen = [];
  const srv = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      seen.push({ url: req.url, body: raw ? JSON.parse(raw) : {} });
      res.setHeader("content-type", "application/json");
      const row = { org: "o", namespace: "code-x-1", repo: "o/x", branch: "main", primary_namespace: "code-x" };
      res.end(JSON.stringify(req.url === "/v1/code.repos" ? { repos: [row] } : { total: 2, rendered }));
    });
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  // The entry a lookup of this server left for the session's token.
  fs.writeFileSync(
    cachePathFor(dir, tmp, { serverUrl: `http://127.0.0.1:${srv.address().port}`, token: "t" }),
    JSON.stringify({
      ts: Date.now(),
      indexed: true,
      org: "o",
      namespace: "code-x-1",
      primaryNamespace: "code-x",
      ...cached,
    }),
  );
  try {
    const out = await new Promise((resolve) => {
      const child = spawn(process.execPath, event ? [hook, event] : [hook], {
        cwd: dir,
        env: hostEnv({
          PATH: process.env.PATH,
          HOME: tmp,
          TMPDIR: tmp,
          LOOM_BASE_URL: `http://127.0.0.1:${srv.address().port}`,
          LOOM_API_KEY: "t",
          LOOM_ORG: "o",
          LOOM_NAMESPACE: "me",
          ...env,
        }),
      });
      let stdout = "";
      child.stdout.on("data", (c) => (stdout += c));
      child.on("close", () => resolve(stdout));
      child.stdin.end(
        JSON.stringify({
          tool_name: "Edit",
          tool_input: { file_path: path.join(dir, "src/a.cpp") },
          cwd: dir,
          session_id: "s",
          ...call,
        }),
      );
    });
    const ctx = JSON.parse(out).hookSpecificOutput.additionalContext;
    const close = ctx.lastIndexOf("</loom-recalled-data");
    return {
      asked: seen.find((x) => x.url === "/v1/memory.for_file"),
      after: ctx.slice(ctx.indexOf(">", close) + 1),
      seen,
    };
  } finally {
    srv.close();
    fs.rmSync(dir, { recursive: true, force: true });
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

const HEAD = "Loom: 4 memories anchored to src/a.cpp — read before editing:";
// What the plugin says after the block for REMOVAL, a rule-or-decision footer that names decision.record.
const REMOVAL_GUIDANCE =
  'A team rule or decision above that is wrong or outdated: memory.delete(namespace="code-x", memory_key=<its id>) ' +
  "removes it if you wrote it or are a maintainer; otherwise write a corrected rule for the file and tell its " +
  "author, or ask a maintainer to record the corrected decision with decision.record.";
const TEAM_ROW = "- Team rule (by alice, 2 days ago): keep the lock order [id: rules/a/lock]";
const REMOVAL =
  '- A team rule or decision wrong or outdated? memory.delete(namespace="code-x", memory_key=<id>) removes it if you ' +
  "wrote it or are a maintainer; otherwise write a corrected rule for the file and tell its author; or ask a " +
  "maintainer to record the corrected decision with decision.record.";

test("the hook passes the file's path and the team namespace through to the guidance after the block", async () => {
  const { asked, after } = await runFileContextHook(
    [HEAD, TEAM_ROW, '- … 1 more; memory.for_file(path="src/a.cpp") lists them.', REMOVAL].join("\n"),
  );
  assert.deepEqual(asked.body.extra_namespaces, ["code-x"]);
  assert.equal(
    after,
    "\n" +
      [
        REMOVAL_GUIDANCE,
        'Rows left out of the block: memory.for_file(path="src/a.cpp", extra_namespaces=["code-x"]) returns every row in its hits.',
      ].join("\n"),
  );
});

test("a shell read or an edit renews a lapsed repository entry, so its file's team rules are still asked for", async () => {
  // No hook runs before a shell command, so nothing else renews the entry of a
  // session that reads through the shell.
  const read = { tool_name: "Bash", tool_input: { command: "cat src/a.cpp" } };
  const lapsed = { ts: Date.now() - CACHE_TTL_MS - 1000 };
  const env = { LOOM_CODE_REPO: "o/x" };
  const rendered = [HEAD, TEAM_ROW].join("\n");
  const urls = (r) => r.seen.map((x) => x.url);
  const renewed = await runFileContextHook(rendered, { event: "PostToolUse", call: read, cached: lapsed, env });
  assert.deepEqual(urls(renewed), ["/v1/code.repos", "/v1/code.index_status", "/v1/memory.for_file"]);
  assert.deepEqual(renewed.asked.body.extra_namespaces, ["code-x"]);
  // Nor does anything renew it before an edit of a file the session was not shown.
  const edited = await runFileContextHook(rendered, { cached: lapsed, env });
  assert.deepEqual(urls(edited), ["/v1/code.repos", "/v1/code.index_status", "/v1/memory.for_file"]);
  assert.deepEqual(edited.asked.body.extra_namespaces, ["code-x"]);
  // A fresh entry is read, not asked for again.
  const fresh = await runFileContextHook(rendered, { event: "PostToolUse", call: read, env });
  assert.deepEqual(urls(fresh), ["/v1/memory.for_file"]);
  assert.deepEqual(fresh.asked.body.extra_namespaces, ["code-x"]);
  // The entry is the code index's: a mode without it looks nothing up.
  const memory = await runFileContextHook(rendered, {
    event: "PostToolUse",
    call: read,
    cached: lapsed,
    env: { ...env, LOOM_MODE: "memory" },
  });
  assert.deepEqual(urls(memory), ["/v1/memory.for_file"]);
  assert.equal("extra_namespaces" in memory.asked.body, false);
});

test("the hook restates a left-out team decision line and a more line of ceiling-hidden rows", async () => {
  // Ceiling-hidden rows (older rows a left-out decision supersedes) count on the "… more" line,
  // and the decision line names a team key with its namespace.
  const { after } = await runFileContextHook(
    [
      HEAD,
      TEAM_ROW,
      '- … 2 more; memory.for_file(path="src/a.cpp") lists them.',
      "- … 1 more decision or constraint left out to keep this block short; memory.get on the key reads each, " +
        'or loom_search: decisions/a/lock-order (namespace "code-x").',
      REMOVAL,
    ].join("\n"),
  );
  const lines = after.split("\n").slice(1);
  assert.equal(lines.length, 3, after);
  assert.equal(lines[0], REMOVAL_GUIDANCE);
  assert.match(
    lines[1],
    /^Rows left out of the block: memory\.for_file\(path="src\/a\.cpp", extra_namespaces=\["code-x"\]\)/,
  );
  assert.equal(
    lines[2],
    "Decisions or constraints left out of the block: memory.get on each key it names, with the namespace it names " +
      "for a team key; loom_search for the rest, and for a key memory.get does not find (a row filed under another user).",
  );
});
