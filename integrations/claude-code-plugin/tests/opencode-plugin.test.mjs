// The code hook as an OpenCode plugin (opencode/plugin.mjs), loaded as
// OpenCode loads it: `setup` registers `execute.before`, a deny is the error
// the hook throws, and a policy that fails, fails to load or never finishes
// lets the call run without ending the host; a judge starts only once the one
// before has finished. Run through the real policy in a host process of its
// own on recorded events, it answers a read, records the call of the Loom tool
// the answer named that a Code Mode program makes, judges a subagent's call
// under its session, and posts its events in process when the host disposes
// it or the host's process runs out of work; an answer it has only past the
// policy's deadline lets the call run, is recorded as index_timeout and is
// not kept; a token saved to the config file while it runs signs the next
// call's requests.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { durablePath } from "../lib/durable-state.mjs";
import { agentTokenPath, proofHash, repoIdentity } from "../lib/loom-client.mjs";
import { offholdPath } from "../lib/session-lineage.mjs";
import { readSessionState, tmpStatePath, writeJsonFile } from "../lib/tmp-state.mjs";
import { PLUGIN, checkout, outlineAt, payload, pluginCopy, stub } from "./code-hook-entry.mjs";
import { hostEnv } from "./host-env.mjs";
import { placeCache, seedCache } from "./seeded-cache.mjs";

const CWD = path.resolve("/work/repo");
const ALLOW = { action: "allow", events: [] };
/** A JWT-shaped token whose one claim is `jti: "t"`, the id its spool lines carry. */
const TOKEN = "e30.eyJqdGkiOiJ0In0.sig";

// A policy whose answers each test sets on globalThis.loomOpenCodeSpy.
const SPY_POLICY =
  "const spy = () => globalThis.loomOpenCodeSpy;\n" +
  "export const ALLOW = Object.freeze({ action: 'allow', events: [] });\n" +
  "export function markHostProcess() { spy().marks += 1; }\n" +
  "export function startInlineFlush() { spy().flushes += 1; return spy().dispose; }\n" +
  "export async function judge(call, ctx) { return spy().judge(call, ctx); }\n";

/** Load a copy of the plugin whose policy is `policy` (the spy's unless
 *  given) and whose other files in `replaced` hold the text given, as
 *  OpenCode does, in `directory`. Resolves to {hooks, disposed, run(event),
 *  cleanup}: `run` resolves to {ran} or {threw: message}. */
async function load({ policy = SPY_POLICY, directory = CWD, replaced = {} } = {}) {
  const copy = pluginCopy({ "lib/code-policy.mjs": policy, ...replaced });
  const hooks = [];
  const ctx = { location: { directory }, tool: { hook: async (name, fn) => void hooks.push([name, fn]) } };
  const { default: plugin } = await import(pathToFileURL(copy.opencode).href);
  const disposed = await plugin.setup(ctx);
  const run = async (event) => {
    try {
      return { ran: await hooks[0][1](event) };
    } catch (e) {
      assert.ok(e instanceof Error);
      return { threw: e.message };
    }
  };
  return { plugin, hooks, disposed, run, cleanup: copy.cleanup };
}

/** A fresh spy: `judge` answers as given and every call it got is kept. */
function spyOn(answer) {
  const spy = { marks: 0, flushes: 0, dispose: () => Promise.resolve(), calls: [] };
  spy.judge = async (call, ctx) => {
    spy.calls.push({ call, ctx });
    return answer(call, ctx);
  };
  globalThis.loomOpenCodeSpy = spy;
  return spy;
}

/** Run `fn` with process.exit replaced by a recorder; resolves to its exits. */
async function withoutExit(fn) {
  const exit = process.exit;
  const exits = [];
  process.exit = (code) => void exits.push(code);
  try {
    await fn();
  } finally {
    process.exit = exit;
  }
  return exits;
}

const ev = (name) => payload("opencode", name, CWD);

test("the plugin registers execute.before; a deny throws the refusal, anything else lets the call run", async () => {
  const spy = spyOn((call) =>
    call.kind === "read" ? { action: "deny", text: `no ${call.read.path}`, events: [] } : ALLOW,
  );
  const plugin = await load();
  try {
    assert.equal(plugin.plugin.id, "loom-code-hook");
    assert.deepEqual(
      plugin.hooks.map(([name]) => name),
      ["execute.before"],
    );
    assert.deepEqual([spy.marks, spy.flushes], [1, 1], "the process is marked as the host's, and flushes in process");
    assert.equal(plugin.disposed, spy.dispose, "setup returns the inline flush's dispose");
    const exits = await withoutExit(async () => {
      assert.deepEqual(await plugin.run(ev("read")), { threw: "no src/a.cpp" });
      assert.deepEqual(await plugin.run(ev("grep")), { ran: undefined });
      assert.deepEqual(await plugin.run(ev("mcp-symbol")), { ran: undefined });
      assert.deepEqual(await plugin.run({ ...ev("read"), tool: "edit" }), { ran: undefined });
    });
    assert.deepEqual(exits, []);
    assert.deepEqual(
      spy.calls.map(({ call }) => [call.kind, call.tool_use_id]),
      [
        ["read", "call_01read"],
        ["grep", "call_03grep"],
        ["tool_call", "call_26f5661d7002pW2R2LApsk99pw"],
      ],
    );
    const { ctx } = spy.calls[0];
    assert.deepEqual(
      [ctx.readCaps, ctx.shellPrefix, ctx.mcpTool("code.symbol")],
      [
        { read: { lines: 2000, tokens: 12_800 }, shell: { lines: 2000, tokens: 12_800 } },
        "Shell",
        "tools.loom.loom_code_symbol",
      ],
    );
    // The policy's deadline comes 150 ms before the call stops waiting.
    assert.ok(ctx.deadline > Date.now() && ctx.deadline <= Date.now() + 3850, String(ctx.deadline - Date.now()));
  } finally {
    plugin.cleanup();
  }
});

test("a refusal is thrown with what is not drawn escaped; with no module to write that text no hook is registered", async () => {
  const deny = (call) => ({ action: "deny", text: `no ${call.read.path}\u200b at f\u202e0\tkept`, events: [] });
  spyOn(deny);
  const plugin = await load();
  try {
    assert.deepEqual(await plugin.run(ev("read")), { threw: "no src/a.cpp\\u200b at f\\u202e0\tkept" });
  } finally {
    plugin.cleanup();
  }
  // The module that writes the text fails to load: as for a policy that does, every call runs.
  const spy = spyOn(deny);
  const broken = await load({ replaced: { "lib/host-text.mjs": "throw new Error('host text failed to load');\n" } });
  try {
    assert.equal(broken.disposed, undefined);
    assert.deepEqual(broken.hooks, []);
    assert.deepEqual([spy.marks, spy.flushes, spy.calls], [0, 0, []]);
  } finally {
    broken.cleanup();
  }
});

test("a shell command is judged with its segments; one that reads and searches nothing is not", async () => {
  const spy = spyOn(() => ALLOW);
  const plugin = await load();
  try {
    await plugin.run(ev("shell"));
    await plugin.run({ ...ev("shell"), input: { command: "npm test" } });
    assert.equal(spy.calls.length, 1);
    const [{ call, ctx }] = spy.calls;
    assert.deepEqual([call.shell.command, ctx.segments.length > 0], ["cat a.cpp", true]);
  } finally {
    plugin.cleanup();
  }
});

test("calls are judged one at a time, in the order they came", async () => {
  let active = 0;
  let most = 0;
  const spy = spyOn(async (call) => {
    active += 1;
    most = Math.max(most, active);
    await new Promise((r) => setTimeout(r, 30));
    active -= 1;
    return call.tool_use_id === "call_02read" ? { action: "deny", text: "second", events: [] } : ALLOW;
  });
  const plugin = await load();
  try {
    const results = await Promise.all(["read", "read-range", "grep", "subagent-read"].map((n) => plugin.run(ev(n))));
    assert.deepEqual(results, [{ ran: undefined }, { threw: "second" }, { ran: undefined }, { ran: undefined }]);
    assert.equal(most, 1);
    assert.deepEqual(
      spy.calls.map(({ call }) => call.tool_use_id),
      ["call_01read", "call_02read", "call_03grep", "call_09subread"],
    );
  } finally {
    plugin.cleanup();
  }
});

/** Run `fn` with the host's own work keeping this process alive while a call waits. */
async function whileHostRuns(fn) {
  const host = setInterval(() => {}, 1000);
  try {
    return await fn();
  } finally {
    clearInterval(host);
  }
}

/** The ms `fn` takes to settle, and its value. */
async function timed(fn) {
  const started = Date.now();
  const value = await fn();
  return { ms: Date.now() - started, value };
}

test("a policy that throws lets the call run; one that never finishes lets it run at the deadline, and the next call runs unjudged at its own", async () => {
  const spy = spyOn((call) => {
    if (call.kind === "grep") throw new Error("policy failed");
    return new Promise(() => {});
  });
  await whileHostRuns(async () => {
    const plugin = await load();
    try {
      const exits = await withoutExit(async () => {
        assert.deepEqual(await plugin.run(ev("grep")), { ran: undefined });
        for (const name of ["read", "read-range"]) {
          const { ms, value } = await timed(() => plugin.run(ev(name)));
          assert.deepEqual(value, { ran: undefined }, name);
          assert.ok(ms >= 3900 && ms < 6000, `${name}: ${ms} ms`);
        }
      });
      assert.deepEqual(exits, []);
      // The judge that never finished is never joined by another.
      assert.deepEqual(
        spy.calls.map(({ call }) => call.tool_use_id),
        ["call_03grep", "call_01read"],
      );
    } finally {
      plugin.cleanup();
    }
  });
});

test("a judge that outlasts its deadline lets its call run then, and the next call is judged once it has finished", async () => {
  let active = 0;
  let most = 0;
  const spy = spyOn(async (call) => {
    active += 1;
    most = Math.max(most, active);
    if (call.tool_use_id === "call_01read") await new Promise((r) => setTimeout(r, 4600));
    active -= 1;
    return { action: "deny", text: `judged ${call.tool_use_id}`, events: [] };
  });
  await whileHostRuns(async () => {
    const plugin = await load();
    try {
      const first = await timed(() => plugin.run(ev("read")));
      assert.deepEqual(first.value, { ran: undefined });
      assert.ok(first.ms >= 3900 && first.ms < 4600, `${first.ms} ms`);
      const next = await timed(() => plugin.run(ev("read-range")));
      assert.deepEqual(next.value, { threw: "judged call_02read" });
      assert.ok(next.ms < 3000, `${next.ms} ms`);
      assert.equal(most, 1);
      assert.equal(spy.calls.length, 2);
    } finally {
      plugin.cleanup();
    }
  });
});

test("a policy that fails to load leaves no hook: every call runs", async () => {
  const plugin = await load({ policy: "throw new Error('policy failed to load');\n" });
  try {
    assert.equal(plugin.disposed, undefined);
    assert.deepEqual(plugin.hooks, []);
  } finally {
    plugin.cleanup();
  }
});

// The host: loads the plugin as OpenCode does and runs the steps on stdin, a
// hook event, a file to write, remove or wait for (at most 3 s), or the
// dispose; prints what each
// did, the ms each event took, and every child started of the host's own
// binary (process.execPath, which under OpenCode is OpenCode). With
// LOOM_TEST_STALL_MS set, its event loop stalls as OpenCode's own work can:
// the end of a code.outline answer holds it until that many ms after the
// event's step started.
const HOST = `
import childProcess from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import { syncBuiltinESMExports } from "node:module";
import { pathToFileURL } from "node:url";
const selfStarts = [];
for (const name of ["execFile", "execFileSync", "spawn", "spawnSync", "fork"]) {
  const real = childProcess[name];
  childProcess[name] = (file, ...rest) => {
    if (name === "fork" || file === process.execPath) selfStarts.push([name, ...rest.flat()].join(" "));
    return real(file, ...rest);
  };
}
syncBuiltinESMExports();
let started = 0;
const stallMs = Number(process.env.LOOM_TEST_STALL_MS || 0);
const request = http.request;
const stall = () => {
  while (Date.now() < started + stallMs);
};
http.request = (target, options, reply) =>
  request(target, options, (res) => {
    if (stallMs && target.pathname === "/v1/code.outline") res.on("end", stall);
    reply(res);
  });
const steps = JSON.parse(fs.readFileSync(0, "utf8"));
const exits = [];
process.exit = (code) => void exits.push(code);
const hooks = [];
const ctx = { location: { directory: process.env.LOOM_TEST_DIR }, tool: { hook: async (n, f) => void hooks.push([n, f]) } };
const { default: plugin } = await import(pathToFileURL(process.env.LOOM_TEST_PLUGIN).href);
const dispose = await plugin.setup(ctx);
const results = [];
const ms = [];
for (const step of steps) {
  if (step.remove) fs.rmSync(step.remove);
  else if (step.write) fs.writeFileSync(step.write, step.text);
  else if (step.waitFor) {
    for (let i = 0; i < 60 && !fs.existsSync(step.waitFor); i++) await new Promise((r) => setTimeout(r, 50));
  }
  else if (step.dispose) {
    await dispose();
    results.push({ disposed: true });
  }
  else {
    started = Date.now();
    try {
      await hooks[0][1](step.event);
      results.push({ ran: true });
    } catch (e) {
      results.push({ threw: e.message });
    }
    ms.push(Date.now() - started);
  }
}
process.stdout.write(JSON.stringify({ results, exits, ms, selfStarts }));
`;

/** Run the host on `steps` in directory `cwd`, OpenCode's own, with `env`. */
function host(steps, { cwd, env }) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, ["--input-type=module", "-e", HOST], {
      cwd,
      env: hostEnv({ PATH: process.env.PATH, ...env }),
      stdio: ["pipe", "pipe", "pipe"],
    });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (c) => (stdout += c));
    child.stderr.on("data", (c) => (stderr += c));
    child.on("error", reject);
    child.on("close", (status) => resolve({ status, stderr, ...JSON.parse(stdout || "{}") }));
    child.stdin.end(JSON.stringify(steps));
  });
}

// The sessions of the recorded events: the parent's and a subagent's.
const PARENT = "ses_d90a9a54effepypU1Q6nku9Pm2";
const CHILD = "ses_d90a99d46ffeKv1F1YmqJuR72f";

/** Run `fn({dir, tmp, server, event, run})` beside an indexed checkout whose
 *  lookup the cache holds for TOKEN, and a server that answers its
 *  outline, takes events and exchanges a workload token for TOKEN. `event(name)` is the recorded event as a step;
 *  `run(steps, env)` runs a host for the checkout, started in `tmp`, outside
 *  any checkout, with `tmp` as its home and temp directory, and `env` on
 *  top. All three are removed after. */
async function besideIndexed(fn) {
  const { dir, head } = checkout();
  execFileSync("git", ["remote", "add", "origin", "https://github.com/x/y.git"], { cwd: dir });
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-opencode-tmp-")));
  const server = await stub({
    "/v1/code.outline": outlineAt(head),
    "/v1/code.hook_events": { accepted: 3 },
    "/oauth/token": { access_token: TOKEN, expires_in: 3600 },
  });
  try {
    seedCache(dir, tmp, {
      ts: Date.now(),
      indexed: true,
      org: "o",
      namespace: "code-x",
      repo: "x/y",
      prefixes: [],
      asOf: head,
    });
    placeCache(tmp, server.url, TOKEN);
    const event = (name) => ({ event: payload("opencode", name, dir) });
    const run = (steps, env) =>
      host(steps, {
        cwd: tmp,
        env: {
          HOME: tmp,
          TMPDIR: tmp,
          LOOM_BASE_URL: server.url,
          LOOM_SHUNT_REPORT: "on",
          LOOM_TEST_DIR: dir,
          LOOM_TEST_PLUGIN: path.join(PLUGIN, "opencode", "plugin.mjs"),
          ...env,
        },
      });
    return await fn({ dir, tmp, server, event, run });
  } finally {
    server.close();
    fs.rmSync(dir, { recursive: true, force: true });
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

for (const [when, last] of [
  ["when the host disposes it", [{ dispose: true }]],
  ["when the host's process runs out of work", []],
]) {
  test(`in OpenCode's process the hook answers a read, records the Loom tool a Code Mode program calls after it, judges a subagent's read under its session, and posts ${when}`, async () => {
    await besideIndexed(async ({ tmp, server, event, run }) => {
      // The server takes no events yet: the spools keep them until the flush at the end.
      const n1 = tmpStatePath("code-events-n1", server.url, { tmp });
      writeJsonFile(n1, { ts: Date.now() });
      const got = await run([event("read"), event("subagent-read"), event("mcp-symbol"), { remove: n1 }, ...last], {
        LOOM_API_KEY: TOKEN,
      });
      assert.deepEqual([got.status, got.stderr, got.exits, got.selfStarts], [0, "", [], []]);
      const [read, subagent, follow, ...disposed] = got.results;
      assert.match(
        read.threw,
        /^Answered from the Loom code index at [0-9a-f]{7} instead of running read on src\/a\.cpp;/,
      );
      assert.match(read.threw, /call tools\.loom\.loom_code_symbol name="<qualified name>" namespace="code-x"/);
      assert.match(subagent.threw, /^Answered from the Loom code index/);
      assert.deepEqual(follow, { ran: true });
      assert.deepEqual(disposed, last.length ? [{ disposed: true }] : []);

      const outlines = server.seen.filter((s) => s.url === "/v1/code.outline");
      assert.ok(outlines.length >= 1);
      for (const { headers } of outlines) {
        // The line of work names the call's checkout, not OpenCode's directory, and the request names OpenCode.
        assert.equal(headers["x-loom-repo"], `repo:${repoIdentity("https://github.com/x/y.git").id}`);
        assert.equal(headers["x-loom-client"], "opencode");
      }
      const posted = server.seen.filter((s) => s.url === "/v1/code.hook_events");
      for (const { headers } of posted) {
        // Each post is the flusher's, as a detached flusher's would be: it names none of the calls judged here.
        assert.equal(headers["x-loom-hook-name"], "loom-code-events-flush");
        assert.deepEqual(
          ["x-loom-conversation-id", "x-loom-tool-call-id", "x-loom-hook-event", "x-loom-repo"].filter(
            (h) => h in headers,
          ),
          [],
        );
      }
      const posts = posted.map((s) => s.body);
      const bySession = Object.fromEntries(posts.map((b) => [b.session_id, b]));
      assert.deepEqual(Object.keys(bySession).sort(), [PARENT, CHILD].sort());
      const parent = bySession[PARENT];
      assert.deepEqual([parent.client, parent.namespace], ["opencode", "code-x"]);
      assert.deepEqual(
        parent.events.map((e) => [e.tool, e.decision, e.reason, e.follow]),
        [
          ["read", "answered", "", "none"],
          ["loom_code_symbol", "observed", "tool_follow", "followed"],
        ],
      );
      assert.equal(parent.events[1].follows_event, parent.events[0].event_id);
      const child = bySession[CHILD];
      assert.deepEqual(
        [child.client, child.events.map((e) => [e.tool, e.decision])],
        ["opencode", [["read", "answered"]]],
      );
      // Posted in the host's process: no detached flusher was started.
      assert.deepEqual(
        fs.readdirSync(tmp).filter((f) => f.includes("code-events-job")),
        [],
      );
    });
  });
}

test("in OpenCode's process an answer the policy has only past its deadline lets the call run, is recorded as none in time and is not kept", async () => {
  await besideIndexed(async ({ tmp, server, event, run }) => {
    // The outline arrives at once, and the host's event loop then stalls past
    // the policy's deadline (3,850 ms) and short of the call's (4,000 ms).
    const got = await run([event("read"), { dispose: true }], { LOOM_API_KEY: TOKEN, LOOM_TEST_STALL_MS: "3950" });
    assert.deepEqual([got.status, got.stderr, got.exits], [0, "", []]);
    assert.deepEqual(got.results, [{ ran: true }, { disposed: true }]);
    assert.ok(got.ms[0] >= 3950, String(got.ms));
    assert.equal(server.seen.filter((s) => s.url === "/v1/code.outline").length, 1);
    const posted = server.seen.filter((s) => s.url === "/v1/code.hook_events").map((s) => s.body);
    assert.deepEqual(
      posted.flatMap((b) =>
        b.events.map((e) => [b.session_id, e.tool, e.decision, e.reason, e.answer_tokens, e.answer_op, e.answer_tool]),
      ),
      [[PARENT, "read", "no_full_answer", "index_timeout", 0, "", ""]],
    );
    assert.deepEqual(readSessionState("code-answers", PARENT, { tmp }), {});
  });
});

test("in OpenCode's process a read of a session off the record runs unjudged, and nothing is recorded or sent", async () => {
  await besideIndexed(async ({ tmp, server, event, run }) => {
    // The parent session's record cannot be read; the subagent's session is held off.
    const record = durablePath("sessions", PARENT, { env: { HOME: tmp } });
    fs.mkdirSync(path.dirname(record), { recursive: true });
    fs.writeFileSync(record, "not a record");
    fs.writeFileSync(offholdPath(CHILD, { tmp }), "");
    const got = await run([event("read"), event("subagent-read"), { dispose: true }], { LOOM_API_KEY: TOKEN });
    assert.deepEqual([got.status, got.stderr, got.exits], [0, "", []]);
    assert.deepEqual(got.results, [{ ran: true }, { ran: true }, { disposed: true }]);
    assert.deepEqual(
      fs.readdirSync(tmp).filter((f) => f.startsWith("loom-code-events")),
      [],
    );
    assert.deepEqual(server.seen, []);
  });
});

test("in OpenCode's process a token saved to ~/.loom/config.json while OpenCode runs signs the next call's requests", async () => {
  await besideIndexed(async ({ tmp, server, event, run }) => {
    // The second token's one claim is `jti: "t2"`; its repository lookup is cached too.
    const next = "e30.eyJqdGkiOiJ0MiJ9.sig";
    placeCache(tmp, server.url, next);
    const config = path.join(tmp, ".loom", "config.json");
    fs.mkdirSync(path.dirname(config));
    fs.writeFileSync(config, JSON.stringify({ token: TOKEN }));
    // The server takes no events yet: the spools keep them until the dispose.
    const n1 = tmpStatePath("code-events-n1", server.url, { tmp });
    writeJsonFile(n1, { ts: Date.now() });
    const got = await run(
      [
        event("read"),
        { write: config, text: JSON.stringify({ token: next }) },
        event("subagent-read"),
        { remove: n1 },
        { dispose: true },
      ],
      {},
    );
    assert.deepEqual([got.status, got.stderr, got.exits], [0, "", []]);
    const [first, second, disposed] = got.results;
    assert.match(first.threw, /^Answered from the Loom code index/);
    assert.match(second.threw, /^Answered from the Loom code index/);
    assert.deepEqual(disposed, { disposed: true });
    assert.deepEqual(
      server.seen.filter((s) => s.url === "/v1/code.outline").map((s) => s.headers.authorization),
      [`Bearer ${TOKEN}`, `Bearer ${next}`],
    );
    // The dispose posts under the new token the subagent's read it judged; the
    // parent's read waits in its spool for the token that judged it.
    const posted = server.seen.filter((s) => s.url === "/v1/code.hook_events");
    assert.deepEqual(
      posted.map((s) => [s.headers.authorization, s.body.session_id]),
      [[`Bearer ${next}`, CHILD]],
    );
  });
});

test("in OpenCode's process an agent's token is exchanged in the process, the call that started it runs, and no call starts OpenCode's binary", async () => {
  await besideIndexed(async ({ tmp, server, event, run }) => {
    const agent = { HOME: tmp, LOOM_CLIENT_ID: "fleet", LOOM_WORKLOAD_TOKEN: "w1" };
    const file = agentTokenPath(agent);
    const got = await run([event("read"), { waitFor: file }, event("subagent-read"), { dispose: true }], agent);
    assert.deepEqual([got.status, got.stderr, got.exits, got.selfStarts], [0, "", [], []]);
    const [unsigned, signed, disposed] = got.results;
    // With no saved token the read runs unjudged and starts the exchange; once it is saved, a read is answered.
    assert.deepEqual(unsigned, { ran: true });
    assert.match(signed.threw, /^Answered from the Loom code index/);
    assert.deepEqual(disposed, { disposed: true });
    // Neither call waited for the exchange.
    assert.ok(
      got.ms.every((ms) => ms < 3000),
      String(got.ms),
    );
    const exchanges = server.seen.filter((s) => s.url === "/oauth/token");
    assert.deepEqual(
      exchanges.map((s) => [s.body.client_id, s.body.subject_token]),
      [["fleet", "w1"]],
    );
    const saved = JSON.parse(fs.readFileSync(file, "utf8"));
    assert.deepEqual([saved.token, saved.proof, saved.ttl], [TOKEN, proofHash(agent), 3600]);
  });
});
