// What a tool call leaves for the capture hook to record: the answer the
// launcher exits on before it loads the client, so each case here is one the
// capture hook (hooks/loom-capture.mjs) records, or records nothing of.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { hostEnv } from "./host-env.mjs";
import {
  codeStashPath,
  followsCodeAnswer,
  observesCall,
  recordsToolCall,
  runsPluginListing,
  shouldObserve,
} from "../lib/after-tool.mjs";
import { readRecalledStash } from "../lib/run-hook.mjs";

const SESSION = "after-tool-1";
const LOOM = "mcp__plugin_clickhouse-loom_loom__";
const call = (tool_name, tool_input = {}) => ({ session_id: SESSION, tool_name, tool_input });
const read = call("Read", { file_path: "/work/parser.py" });
const grep = call("Bash", { command: "grep -n combine parser.py | head -5" });
const slice = call("Bash", { command: "sed -n 1,40p parser.py" });

/** `fn(tmp)` with an empty temp directory, removed afterwards. */
function withTmp(fn) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-after-tool-"));
  try {
    return fn(tmp);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

/** A temp directory in which the session holds a code answer. */
function withTrace(fn) {
  return withTmp((tmp) => {
    fs.writeFileSync(codeStashPath(SESSION, tmp), JSON.stringify([{ ts: Date.now(), traceId: "t1", paths: [] }]));
    return fn(tmp);
  });
}

test("with the memory plane every tool the capture hook observes is recorded, and a meta tool is not", () => {
  withTmp((tmp) => {
    for (const LOOM_MODE of ["memory", "both"]) {
      for (const c of [read, grep, slice, call("Glob"), call("Edit"), call("WebFetch"), call("mcp__other__query")]) {
        assert.equal(recordsToolCall(c, { LOOM_MODE }, tmp), true, `${LOOM_MODE} ${c.tool_name}`);
      }
      // A call with no tool name is observed as `unknown`.
      assert.equal(recordsToolCall({ session_id: SESSION }, { LOOM_MODE }, tmp), true);
    }
    for (const tool of ["ToolSearch", "TodoWrite", "Skill", "AskUserQuestion", "ExitPlanMode"]) {
      assert.equal(recordsToolCall(call(tool), { LOOM_MODE: "memory" }, tmp), false, tool);
      assert.equal(recordsToolCall(call(tool), { LOOM_MODE: "both" }, tmp), false, tool);
    }
  });
});

test("the skip list the capture hook reads decides: LOOM_OBSERVE_SKIP_TOOLS overrides it", () => {
  withTmp((tmp) => {
    const env = { LOOM_MODE: "memory", LOOM_OBSERVE_SKIP_TOOLS: "Read,mcp__other__*" };
    assert.equal(recordsToolCall(read, env, tmp), false);
    assert.equal(recordsToolCall(call("mcp__other__query"), env, tmp), false);
    assert.equal(recordsToolCall(call("TodoWrite"), env, tmp), true);
  });
});

test("a Loom memory read is recorded for its served keys, whatever the skip list says", () => {
  withTmp((tmp) => {
    const env = { LOOM_MODE: "memory", LOOM_OBSERVE_SKIP_TOOLS: `${LOOM}*` };
    for (const tool of ["loom_search", "loom_memory_get"]) {
      assert.equal(recordsToolCall(call(LOOM + tool), env, tmp), true, tool);
    }
    assert.equal(recordsToolCall(call(`${LOOM}loom_memory_set`), env, tmp), false);
    assert.equal(recordsToolCall(call(`${LOOM}loom_search`), { LOOM_MODE: "code" }, tmp), false);
  });
});

// The loom-runs skill's call: its helper line, then the script's command.
const LISTING =
  'LR="${CLAUDE_PLUGIN_ROOT:-$(ls -d ~/.codex/plugins/cache/loom/loom/*/ 2>/dev/null | sort -V | tail -1)}"; ' +
  'LU="${LR%/}/bin/loom-runs.mjs"; LN="${LR%/}/bin/loom-node"; sh "$LN" "$LU" list';

test("runsPluginListing: a shell call that runs the listing script, as a string or Codex's argv", () => {
  assert.equal(runsPluginListing({ command: LISTING }), true);
  assert.equal(runsPluginListing({ command: ["bash", "-lc", LISTING] }), true);
  assert.equal(runsPluginListing({ command: "node /x/bin/loom-runs.mjs questions" }), true);
  assert.equal(runsPluginListing({ command: "node C:\\Users\\me\\plugin\\bin\\loom-runs.mjs list" }), true);
  for (const command of ["cat notes.txt", "loom runs", "node my-loom-runs.mjs", "cp loom-runs.mjs.bak /tmp"]) {
    assert.equal(runsPluginListing({ command }), false, command);
  }
  assert.equal(runsPluginListing(undefined), false);
});

test("the listing script's call is never observed, whatever the skip list names", () => {
  const listing = call("Bash", { command: LISTING });
  for (const skip of [undefined, "", "Read,mcp__other__*"]) {
    assert.equal(observesCall(listing, skip), false, String(skip));
    assert.equal(observesCall(grep, skip), true, String(skip));
  }
  withTmp((tmp) => {
    for (const LOOM_MODE of ["memory", "both"]) {
      assert.equal(recordsToolCall(listing, { LOOM_MODE }, tmp), false, LOOM_MODE);
      assert.equal(recordsToolCall(call("Bash", { command: "npm test" }), { LOOM_MODE }, tmp), true, LOOM_MODE);
    }
  });
});

const CAPTURE = fileURLToPath(new URL("../hooks/loom-capture.mjs", import.meta.url));
const claims = (value) => Buffer.from(JSON.stringify(value)).toString("base64url");
const TOKEN = `${claims({ alg: "none" })}.${claims({ org: "o", namespaces: ["coding"], sub: "sa:t" })}.sig`;
const SERVED_KEY = "repo/decision/parser";

/** Run the capture hook after the tool call `c` in memory mode, with `tmp` as
 *  its home and temp directory; resolves when it exits. */
function capture(url, tmp, c) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [CAPTURE, "PostToolUse"], {
      env: hostEnv({
        PATH: process.env.PATH,
        HOME: tmp,
        TMPDIR: tmp,
        LOOM_BASE_URL: url,
        LOOM_API_KEY: TOKEN,
        LOOM_MODE: "memory",
      }),
      stdio: ["pipe", "ignore", "ignore"],
    });
    child.on("close", resolve);
    child.stdin.end(JSON.stringify({ hook_event_name: "PostToolUse", cwd: tmp, ...c }));
  });
}

/** What the capture hook leaves of a memory search on the plugin-installed
 *  server, under the default skip list: the tool of each observation the
 *  server was sent, and the keys stashed for the session. A Read follows the
 *  search and its observation is waited for, so one of the search has had its
 *  time to arrive. */
async function afterPluginSearch(t) {
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-after-tool-")));
  const observed = [];
  const srv = http.createServer((req, res) => {
    let sent = "";
    req.on("data", (chunk) => (sent += chunk));
    req.on("end", () => {
      if (req.url === "/v1/observe.record") observed.push(JSON.parse(sent).tool_name);
      res.writeHead(200, { "content-type": "application/json" });
      res.end("{}");
    });
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  t.after(() => {
    srv.closeAllConnections();
    srv.close();
    fs.rmSync(tmp, { recursive: true, force: true });
  });
  const url = `http://127.0.0.1:${srv.address().port}`;
  await capture(url, tmp, {
    ...call(`${LOOM}loom_search`, { query: "parser" }),
    tool_response: { structuredContent: { memory: { results: [{ memory_key: SERVED_KEY }] } } },
  });
  await capture(url, tmp, call("Read", { file_path: path.join(tmp, "parser.py") }));
  for (let waited = 0; waited < 10000 && !observed.includes("Read"); waited += 20) {
    await new Promise((r) => setTimeout(r, 20));
  }
  return { observed, stashed: readRecalledStash(SESSION, tmp) };
}

test("a tool of the plugin-installed server is not observed", async (t) => {
  // The server stores an observation of one with no content (its
  // `observe_skip_tools` default), so the request carries nothing a session reads.
  assert.deepEqual((await afterPluginSearch(t)).observed, ["Read"]);
  for (const tool of ["loom_search", "loom_memory_set", "loom_code_search", "loom_op"]) {
    assert.equal(shouldObserve(LOOM + tool, ""), false, tool);
  }
  // A client that names the server's tools without a prefix: the document fetch is one.
  for (const tool of ["loom_search", "loom_fetch", "loom_memory_set"]) {
    assert.equal(shouldObserve(tool, ""), false, tool);
  }
  // A call that serves no keys either is handed to no copy of the hook.
  withTmp((tmp) => {
    for (const LOOM_MODE of ["memory", "both"]) {
      for (const tool of ["loom_memory_set", "loom_op"]) {
        assert.equal(recordsToolCall(call(LOOM + tool), { LOOM_MODE }, tmp), false, `${LOOM_MODE} ${tool}`);
      }
    }
  });
});

test("its served keys are still stashed", async (t) => {
  // Skipping the observation must not skip the hook: the run's close reports
  // the keys a memory read served from this stash.
  withTmp((tmp) => {
    for (const LOOM_MODE of ["memory", "both"]) {
      for (const tool of ["loom_search", "loom_memory_get"]) {
        assert.equal(recordsToolCall(call(LOOM + tool), { LOOM_MODE }, tmp), true, `${LOOM_MODE} ${tool}`);
      }
    }
  });
  assert.deepEqual((await afterPluginSearch(t)).stashed, [SERVED_KEY]);
});

test("in code mode a session that asked the index nothing records no tool call", () => {
  withTmp((tmp) => {
    const env = { LOOM_MODE: "code" };
    const calls = [read, grep, slice, call("Grep", { pattern: "x" }), call("Glob"), call("Edit"), call("WebFetch")];
    for (const c of [...calls, call("ToolSearch"), call("Bash", { command: "python3 -m pytest -q" })]) {
      assert.equal(recordsToolCall(c, env, tmp), false, `${c.tool_name} ${c.tool_input.command || ""}`);
    }
  });
});

test("in code mode a Loom code answer is recorded, and while one is held so are the read and the grep after it", () => {
  withTmp((tmp) => {
    for (const tool of ["loom_code_search", "loom_code_symbol", "loom_code_grep", "loom_code_edit_context"]) {
      assert.equal(recordsToolCall(call(LOOM + tool), { LOOM_MODE: "code" }, tmp), true, tool);
      assert.equal(recordsToolCall(call(LOOM + tool), { LOOM_MODE: "both" }, tmp), true, tool);
      // Memory mode reports no outcome: the call is an observation, which this skip list leaves out.
      const skipped = { LOOM_MODE: "memory", LOOM_OBSERVE_SKIP_TOOLS: `${LOOM}*` };
      assert.equal(recordsToolCall(call(LOOM + tool), skipped, tmp), false, tool);
    }
  });
  withTrace((tmp) => {
    const env = { LOOM_MODE: "code" };
    for (const c of [read, grep, call("Grep", { pattern: "x" }), call("Bash", { command: "rg -n combine src" })]) {
      assert.equal(recordsToolCall(c, env, tmp), true, `${c.tool_name} ${c.tool_input.command || ""}`);
    }
    // Neither a read nor a grep: the trace says nothing about it.
    for (const c of [slice, call("Glob"), call("Edit"), call("Bash", { command: "python3 -m pytest -q" })]) {
      assert.equal(recordsToolCall(c, env, tmp), false, `${c.tool_name} ${c.tool_input.command || ""}`);
    }
    // Another session's trace is not this one's.
    assert.equal(recordsToolCall({ ...read, session_id: "another" }, env, tmp), false);
  });
});

test("followsCodeAnswer: a Read of a file, the Grep tool and a shell rg or grep; nothing else", () => {
  assert.equal(followsCodeAnswer("Read", { file_path: "/work/a.py" }), "read");
  assert.equal(followsCodeAnswer("Read", {}), "");
  assert.equal(followsCodeAnswer("Grep", { pattern: "x" }), "grep");
  assert.equal(followsCodeAnswer("Bash", { command: "grep -rn x src" }), "grep");
  assert.equal(followsCodeAnswer("Bash", { command: "cd src; rg x" }), "grep");
  assert.equal(followsCodeAnswer("Bash", { command: "cat a.py | grep x" }), "grep");
  // An argv array, as Codex's shell tool sends one.
  assert.equal(followsCodeAnswer("Bash", { command: ["bash", "-lc", "grep -n x a.py"] }), "grep");
  assert.equal(followsCodeAnswer("Bash", { command: "sed -n 1,5p a.py" }), "");
  assert.equal(followsCodeAnswer("Bash", { command: "pgrep node" }), "");
  assert.equal(followsCodeAnswer("Edit", { file_path: "/work/a.py" }), "");
});
