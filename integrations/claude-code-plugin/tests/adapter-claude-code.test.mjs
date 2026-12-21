// Claude Code's adapter: payload fixtures in Claude Code's documented shape as
// the policy's calls, each verdict as the exact bytes Claude Code reads, and
// the entry, started as Claude Code starts it, printing the allow output and
// exiting 0 whatever fails or hangs.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { ALLOW_BY_CLIENT } from "../lib/allow-output.mjs";
import {
  ALLOW_OUTPUT,
  CLIENT,
  READ_CAPS,
  SHELL_PREFIX,
  foreignHost,
  mcpTool,
  parse,
  reply,
  sessionOf,
} from "../lib/adapters/claude-code.mjs";
import { MAX_REFUSAL_CHARS, readAnswer, refusalText } from "../lib/code-shunt.mjs";
import { CLIENT_IDS } from "../lib/code-contract.mjs";
import { DENYING_POLICY, PLUGIN, STALLING_MODULE, payload, pluginCopy, runEntry } from "./code-hook-entry.mjs";
import { withEnv } from "./host-env.mjs";

const CWD = "/work/repo";
const posix = process.platform !== "win32";

test("Claude Code's Read, Grep and Bash payloads are the policy's calls; any other tool is not judged", () => {
  const base = { client: "claude-code", session_id: "0b9d3c1e-cc01", cwd: CWD, prompt_id: "", enforce: true };
  assert.deepEqual(parse(payload("claude-code", "read", CWD)), {
    ...base,
    tool_use_id: "toolu_01read",
    tool: "Read",
    kind: "read",
    read: { path: `${CWD}/src/a.cpp`, offset: 10, limit: 40 },
  });
  const grep = payload("claude-code", "grep-lines", CWD);
  assert.deepEqual(parse(grep), {
    ...base,
    tool_use_id: "toolu_02grep",
    tool: "Grep",
    kind: "grep",
    grep: {
      pattern: "f1",
      path: "src/a.cpp",
      glob: undefined,
      output_mode: undefined,
      input: grep.tool_input,
      wants_lines: true,
    },
  });
  // The glob is part of the call: the same pattern over other files is another call.
  assert.equal(parse({ ...grep, tool_input: { ...grep.tool_input, glob: "*.h" } }).grep.glob, "*.h");
  // Asking for an output mode is not asking for lines.
  const listed = { ...grep, tool_input: { ...grep.tool_input, output_mode: "files_with_matches" } };
  assert.equal(parse(listed).grep.wants_lines, false);
  assert.deepEqual(parse(payload("claude-code", "bash-gh", CWD)), {
    ...base,
    tool_use_id: "toolu_03bash",
    tool: "Bash",
    kind: "shell",
    shell: { command: 'gh issue list --search "merge hangs"', cwd: CWD },
  });
  assert.deepEqual(parse(payload("claude-code", "bash-read", CWD)), {
    ...base,
    tool_use_id: "toolu_04cat",
    tool: "Bash",
    kind: "shell",
    shell: { command: "cat src/a.cpp", cwd: CWD },
  });
  // Only Claude Code's own field names are read: another client's spelling of a call is no call.
  const others = [
    { tool_name: "Edit", tool_input: { file_path: "a" } },
    { tool_name: "" },
    {},
    { toolName: "Read", toolInput: { file_path: "a" } },
    { tool: "Grep", input: { pattern: "x" } },
    { sessionId: "s", toolName: "Bash", toolInput: { command: "cat a" } },
  ];
  for (const other of others) {
    assert.equal(parse(other), null, JSON.stringify(other));
  }
});

test("a payload from another host running this plugin's hooks is not judged", () => {
  const read = payload("claude-code", "read", CWD);
  assert.equal(foreignHost(read), false);
  assert.ok(parse(read));
  // Cursor's agent CLI and Copilot CLI add fields Claude Code never sends.
  for (const extra of [
    { cursor_version: "1.7" },
    { conversation_id: "c1" },
    { workspace_roots: [CWD] },
    { toolName: "Read" },
    { toolArgs: {} },
  ]) {
    assert.equal(foreignHost({ ...read, ...extra }), true, Object.keys(extra)[0]);
    assert.equal(parse({ ...read, ...extra }), null, Object.keys(extra)[0]);
  }
  assert.equal(parse({ ...read, tool_name: "Shell", tool_input: { command: "cat a" } }), null, "Cursor's shell tool");
  // Cursor's and Copilot CLI's own payloads, as their adapters read them.
  for (const [client, name] of [
    ["cursor", "read"],
    ["cursor", "shell"],
    ["copilot", "view"],
    ["copilot", "bash"],
  ]) {
    assert.equal(parse(payload(client, name, CWD)), null, `${client} ${name}`);
  }
});

test("Claude Code's MCP calls carry the session: a call of the Loom tool an answer names is not judged here", () => {
  for (const tool_name of ["mcp__plugin_clickhouse-loom_loom__loom_code_symbol", "mcp__loom__loom_code_callers"]) {
    assert.equal(parse({ tool_name, session_id: "s", cwd: CWD, tool_input: {} }), null, tool_name);
  }
});

test("a call of the Loom rename-plan tool is a rename_plan, its input whole, under any MCP prefix", () => {
  const input = { name: "Store.put", new_name: "Store.save", changed_paths: ["a.py"] };
  for (const tool_name of [
    "mcp__plugin_clickhouse-loom_loom__loom_code_rename_plan",
    "mcp__loom__loom_code_rename_plan",
    "loom_code_rename_plan",
  ]) {
    assert.deepEqual(parse({ tool_name, session_id: "s", cwd: CWD, tool_use_id: "toolu_09", tool_input: input }), {
      client: "claude-code",
      session_id: "s",
      tool_use_id: "toolu_09",
      prompt_id: "",
      cwd: CWD,
      enforce: true,
      tool: tool_name,
      kind: "rename_plan",
      rename_plan: { input },
    });
  }
  for (const tool_name of ["mcp__loom__loom_code_rename_plans", "mcp__loom__xloom_code_rename_plan"]) {
    assert.equal(parse({ tool_name, session_id: "s", cwd: CWD, tool_input: input }), null, tool_name);
  }
});

test("a rewrite with a decision runs with it: the exact output Claude Code reads", () => {
  const input = { name: "f", new_name: "g", changed_paths: ["a.py"] };
  assert.deepEqual(reply({ action: "rewrite", input, events: [], decision: "allow" }), {
    stdout:
      '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow",' +
      '"updatedInput":{"name":"f","new_name":"g","changed_paths":["a.py"]}}}',
    exitCode: 0,
  });
});

test("what Claude Code shows of one call: a Read to 25,000 tokens, a refused Read of over 256 KB, a Bash output to 30,000 characters", () => {
  assert.deepEqual(READ_CAPS, {
    Read: { tokens: 25_000, refuseBytes: 256 * 1024, refusedTokens: 100 },
    Bash: { inlineChars: 30_000 },
  });
  assert.ok(Object.isFrozen(READ_CAPS) && Object.isFrozen(READ_CAPS.Read));
});

test("a session or prompt id is read as text, and a prompt and turn that disagree name no prompt", () => {
  const call = parse({ tool_name: "Read", session_id: 42, prompt_id: "p1", turn_id: "p1", tool_input: [] });
  assert.deepEqual([call.session_id, call.prompt_id, call.read.path], ["42", "p1", ""]);
  assert.equal(parse({ tool_name: "Read", prompt_id: "p1", turn_id: "t2" }).prompt_id, "");
  assert.equal(parse({ tool_name: "Read" }).cwd, process.cwd());
});

test("each verdict is the exact output Claude Code reads", () => {
  assert.equal(CLIENT, "claude-code");
  assert.ok(CLIENT_IDS.includes(CLIENT));
  assert.equal(ALLOW_OUTPUT, ALLOW_BY_CLIENT[CLIENT]);
  assert.equal(SHELL_PREFIX, "Bash");
  assert.equal(sessionOf(payload("claude-code", "read", CWD)), "0b9d3c1e-cc01");
  assert.deepEqual(reply({ action: "allow", events: [] }), { stdout: ALLOW_OUTPUT, exitCode: 0 });
  assert.deepEqual(reply({ action: "deny", text: "no", events: [] }), {
    stdout:
      '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"no"}}',
    exitCode: 0,
  });
  assert.deepEqual(reply({ action: "rewrite", input: { pattern: "x", output_mode: "content" }, events: [] }), {
    stdout:
      '{"hookSpecificOutput":{"hookEventName":"PreToolUse","updatedInput":{"pattern":"x","output_mode":"content"}}}',
    exitCode: 0,
  });
});

test("a refusal names each Loom tool as Claude Code's model sees it: the plugin's full name under the plugin", () => {
  withEnv({ CLAUDE_PLUGIN_ROOT: PLUGIN }, () => {
    assert.equal(mcpTool("code.symbol"), "mcp__plugin_clickhouse-loom_loom__loom_code_symbol");
    assert.equal(mcpTool("code.outline"), "mcp__plugin_clickhouse-loom_loom__loom_code_outline");
  });
  withEnv({ CLAUDE_PLUGIN_ROOT: undefined }, () => assert.equal(mcpTool("code.symbol"), "loom_code_symbol"));
});

test("a refusal of the maximum size reaches the model whole", () => {
  const declarations = Array.from({ length: 400 }, (_, i) => ({
    qualified_name: `DB::Namespace::Class::method_${i}`,
    signature: `void method_${i}(const Context & context, size_t limit)`,
    start_line: i * 10 + 1,
    end_line: i * 10 + 9,
  }));
  const args = { path: 'src/a b/"x".cpp', sha: "0123456789ab", namespace: "code-x" };
  const text = withEnv({ CLAUDE_PLUGIN_ROOT: PLUGIN }, () => {
    const answer = readAnswer({ ...args, lineCount: 4000, declarations, mcpTool });
    return refusalText({ sha: args.sha, tool: "Read", path: args.path, answer });
  });
  assert.ok(text.length <= MAX_REFUSAL_CHARS && text.length > MAX_REFUSAL_CHARS - 200, String(text.length));
  assert.match(
    text,
    /\n\d+ more declarations omitted; call mcp__plugin_clickhouse-loom_loom__loom_code_outline path="src\/a b\/\\"x\\".cpp" namespace="code-x" for all\n/,
  );
  const { stdout } = reply({ action: "deny", text, events: [] });
  assert.equal(JSON.parse(stdout).hookSpecificOutput.permissionDecisionReason, text);
});

test("no adapter writes an allow literal of its own", () => {
  const dir = path.join(PLUGIN, "lib", "adapters");
  for (const name of fs.readdirSync(dir)) {
    const src = fs.readFileSync(path.join(dir, name), "utf8");
    assert.match(src, /^export const ALLOW_OUTPUT = ALLOW_BY_CLIENT\[CLIENT\];$/m, name);
    assert.doesNotMatch(src, /ALLOW_OUTPUT\s*=\s*["'`{]/, name);
  }
});

// A static `import` or `export … from` at the start of a line; a dynamic import() is not one.
const STATIC_IMPORT = /^(?:import|export)\s+(?:[\w$*{},\s]+?\s+from\s+)?["']([^"']+)["']/gm;

// Static imports load before main().catch and the deadline timer exist: a
// throw or a hang in one of them would leave the client with no allow output.
test("the entry's static imports reach only Node's built-in modules", () => {
  const closure = new Set();
  const visit = (file) => {
    for (const [, spec] of fs.readFileSync(file, "utf8").matchAll(STATIC_IMPORT)) {
      if (!spec.startsWith(".")) {
        assert.match(spec, /^node:/, `${path.relative(PLUGIN, file)} imports ${spec}`);
        continue;
      }
      const dep = path.resolve(path.dirname(file), spec);
      if (closure.has(dep)) continue;
      closure.add(dep);
      visit(dep);
    }
  };
  visit(path.join(PLUGIN, "hooks", "loom-code-shunt.mjs"));
  const expected = ["allow-output", "code-contract", "end-strip", "hook-client", "hook-stdin", "shell-command"];
  assert.deepEqual(
    [...closure].map((file) => path.relative(PLUGIN, file)).sort(),
    expected.map((name) => path.join("lib", `${name}.mjs`)),
  );
});

test("the entry prints the policy's verdict, and the allow output for a payload it cannot read", async () => {
  const copy = pluginCopy({ "lib/code-policy.mjs": DENYING_POLICY });
  try {
    const judged = await runEntry(copy.entry, ["PreToolUse"], payload("claude-code", "read", CWD));
    assert.equal(judged.status, 0);
    assert.equal(
      judged.stdout,
      '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"judged claude-code read"}}\n',
    );
    // An unknown client name is read as Claude Code; a prototype key selects no adapter.
    for (const name of ["constructor", "__proto__", "nobody"]) {
      const r = await runEntry(copy.entry, ["PreToolUse", name], payload("claude-code", "read", CWD));
      assert.match(r.stdout, /judged claude-code read/, name);
    }
    const unread = [
      "",
      "not json",
      "[1,2]",
      '"text"',
      JSON.stringify({ tool_name: "Edit" }),
      JSON.stringify({ toolName: "Read", toolInput: { file_path: "a" } }),
    ];
    for (const input of unread) {
      const r = await runEntry(copy.entry, ["PreToolUse"], input);
      assert.deepEqual([r.status, r.stdout, r.stderr], [0, ALLOW_BY_CLIENT["claude-code"], ""], input);
    }
  } finally {
    copy.cleanup();
  }
});

test("a shell command with no read or search ends before the policy loads, and one process judges a call", async () => {
  const copy = pluginCopy({ "lib/code-policy.mjs": DENYING_POLICY });
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-code-claim-"));
  try {
    const read = payload("claude-code", "bash-read", CWD);
    // A listed program started the hook, but the command reads and searches
    // nothing the parser can name: the allow output, with no policy loaded.
    for (const command of ["ps aux | grep node", "head -1 <(git log)", "cat src/a.cpp | head -5", "gh pr view 12"]) {
      const r = await runEntry(copy.entry, ["PreToolUse"], { ...read, tool_input: { command } });
      assert.deepEqual([r.status, r.stdout, r.stderr], [0, ALLOW_OUTPUT, ""], command);
    }
    // Every handler started for one call: the first to claim it prints the
    // policy's verdict, the others the allow output.
    const env = { TMPDIR: tmp };
    const runs = await Promise.all(
      Array.from({ length: 12 }, () => runEntry(copy.entry, ["PreToolUse"], read, { env })),
    );
    assert.deepEqual(
      runs.map((r) => [r.status, r.stderr]),
      Array(12).fill([0, ""]),
    );
    const outputs = runs.map((r) => r.stdout).sort();
    assert.deepEqual(outputs.slice(0, 11), Array(11).fill(ALLOW_OUTPUT));
    assert.match(outputs[11], /"permissionDecisionReason":"judged claude-code shell"/);
    // A call with no id has nothing to claim it by: each process judges it.
    const anonymous = { ...read, tool_use_id: undefined };
    for (let i = 0; i < 2; i++) {
      const r = await runEntry(copy.entry, ["PreToolUse"], anonymous, { env });
      assert.match(r.stdout, /judged claude-code shell/);
    }
  } finally {
    copy.cleanup();
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("an adapter or policy that throws, and one that never finishes, give the allow output and exit 0", async () => {
  const cases = [
    [{ "lib/adapters/claude-code.mjs": "throw new Error('adapter failed to load');\n" }, false],
    [{ "lib/code-policy.mjs": "export async function judge() { throw new Error('policy failed'); }\n" }, false],
    // The module that writes a refusal's text: a policy that refuses, and no refusal printed.
    [
      { "lib/host-text.mjs": "throw new Error('host text failed to load');\n", "lib/code-policy.mjs": DENYING_POLICY },
      false,
    ],
    [{ "lib/code-policy.mjs": STALLING_MODULE }, true],
    [{ "lib/adapters/claude-code.mjs": `${STALLING_MODULE}await new Promise(() => {});\n` }, true],
  ];
  for (const [replaced, stalls] of cases) {
    const copy = pluginCopy(replaced);
    try {
      const r = await runEntry(copy.entry, ["PreToolUse"], payload("claude-code", "read", CWD));
      const what = Object.keys(replaced)[0];
      assert.deepEqual([r.status, r.stdout, r.stderr], [0, ALLOW_BY_CLIENT["claude-code"], ""], what);
      // A stall ends at the 4 s deadline, before the 5 s timeout hooks.json gives the handler.
      if (stalls) assert.ok(r.ms >= 3900 && r.ms < 5000, `${what}: ${r.ms} ms`);
    } finally {
      copy.cleanup();
    }
  }
});

test("a closed stdout ends the hook with exit 0", { skip: !posix }, async () => {
  const copy = pluginCopy({ "lib/code-policy.mjs": DENYING_POLICY });
  try {
    const r = await runEntry(copy.entry, ["PreToolUse"], payload("claude-code", "read", CWD), { closeStdout: true });
    assert.deepEqual([r.status, r.stderr], [0, ""]);
  } finally {
    copy.cleanup();
  }
});
