// OpenCode's adapter: recorded `execute.before` events as the policy's calls
// (a subagent's under its own session, a Code Mode program's call of a Loom
// tool as the tool call it is), and each verdict as what the plugin does with
// it: a deny is the refusal it throws, which the model gets whole.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import path from "node:path";
import { ALLOW_BY_CLIENT } from "../lib/allow-output.mjs";
import { ALLOW_OUTPUT, CLIENT, READ_CAPS, SHELL_PREFIX, mcpTool, parse, reply } from "../lib/adapters/opencode.mjs";
import { CLIENT_IDS } from "../lib/code-contract.mjs";
import { estimateTokensRead } from "../lib/code-events.mjs";
import { MAX_REFUSAL_CHARS, readAnswer, refusalText } from "../lib/code-shunt.mjs";
import { clientRefusal, clientShellOutputs, clientTools, payload } from "./code-hook-entry.mjs";

// As the fixtures carry it: with forward slashes on Windows too.
const CWD = path.resolve("/work/repo").replace(/\\/g, "/");
const SESSION = "ses_d90a9a54effepypU1Q6nku9Pm2";
const event = (name) => ({ event: payload("opencode", name, CWD), directory: CWD });

test("an OpenCode read is the policy's read, in the plugin's directory, its id OpenCode's call id", () => {
  assert.deepEqual(parse(event("read")), {
    client: "opencode",
    session_id: SESSION,
    tool_use_id: "call_01read",
    prompt_id: "",
    cwd: CWD,
    tool: "read",
    enforce: true,
    kind: "read",
    read: { path: "src/a.cpp", offset: undefined, limit: undefined },
  });
  // OpenCode's offset is 1-based, as the policy's.
  assert.deepEqual(parse(event("read-range")).read, { path: `${CWD}/src/a.cpp`, offset: 10, limit: 40 });
});

test("an OpenCode grep is the policy's grep of lines; a shell command runs in its workdir", () => {
  assert.deepEqual(parse(event("grep")).grep, {
    pattern: "renameTempPartAndAdd",
    path: "src",
    glob: "*.cpp",
    output_mode: "content",
    wants_lines: false,
  });
  const src = path.join(CWD, "src");
  const shell = parse(event("shell"));
  assert.deepEqual(
    [shell.tool, shell.tool_use_id, shell.cwd, shell.kind, shell.shell],
    ["shell", "call_04shell", src, "shell", { command: "cat a.cpp", cwd: src }],
  );
  const bare = parse({ event: { ...payload("opencode", "shell", CWD), input: { command: "ls" } }, directory: CWD });
  assert.equal(bare.shell.cwd, CWD);
});

test("a subagent's OpenCode call is judged under the child session; a call a Code Mode program makes is only observed", () => {
  const child = parse(event("subagent-read"));
  assert.deepEqual(
    [child.session_id, child.tool_use_id, child.enforce, child.kind, child.read.path],
    ["ses_d90a99d46ffeKv1F1YmqJuR72f", "call_09subread", true, "read", "src/a.cpp"],
  );
  // OpenCode's own read is no Code Mode tool: a program's call of one would be marked as its Loom tool call is.
  const program = parse({ event: { ...payload("opencode", "read", CWD), codemode: true }, directory: CWD });
  assert.deepEqual([program.enforce, program.kind], [false, "read"]);
});

test("an OpenCode call of a Loom tool an answer names is a tool_call, from a Code Mode program or listed; other tools are not judged", () => {
  const symbol = parse(event("mcp-symbol"));
  assert.deepEqual(
    [symbol.tool, symbol.kind, symbol.tool_call, symbol.session_id, symbol.tool_use_id, symbol.enforce],
    ["loom_code_symbol", "tool_call", { op: "code.symbol" }, SESSION, "call_26f5661d7002pW2R2LApsk99pw", false],
  );
  // With the server's entry at `codemode: false` the model calls the tool itself.
  const listed = parse({ event: payload("opencode", "mcp-symbol-direct", CWD), directory: CWD });
  assert.deepEqual([listed.tool, listed.tool_call, listed.enforce], ["loom_code_symbol", { op: "code.symbol" }, true]);
  const base = payload("opencode", "read", CWD);
  assert.deepEqual(parse({ event: { ...base, tool: "loom_loom_code_callers" }, directory: CWD }).tool_call, {
    op: "code.callers",
  });
  for (const tool of ["loom_loom_code_read", "glob", "edit", "subagent", "Read", ""]) {
    assert.equal(parse({ event: { ...base, tool }, directory: CWD }), null, tool);
  }
  for (const nothing of [undefined, {}, { event: null }, { event: "read" }]) assert.equal(parse(nothing), null);
  // With no directory the call runs in the process's.
  assert.equal(parse({ event: base }).cwd, process.cwd());
});

test("OpenCode's deny is the error the plugin throws; anything else lets the call run", () => {
  assert.equal(CLIENT, "opencode");
  assert.ok(CLIENT_IDS.includes(CLIENT));
  assert.equal(ALLOW_OUTPUT, ALLOW_BY_CLIENT[CLIENT]);
  assert.equal(ALLOW_OUTPUT, "");
  assert.deepEqual(reply({ action: "allow", events: [] }), { stdout: "", exitCode: 0 });
  assert.deepEqual(reply({ action: "rewrite", input: {}, events: [] }), { stdout: "", exitCode: 0 });
  assert.deepEqual(reply({ action: "deny", text: "use the index", events: [] }), {
    stdout: "",
    exitCode: 0,
    throw: "use the index",
  });
  assert.equal(SHELL_PREFIX, "Shell");
});

test("what OpenCode shows of one read or shell command: 2,000 lines and 50 KiB", () => {
  const shown = { lines: 2000, tokens: 12_800 };
  assert.deepEqual(READ_CAPS, { read: shown, shell: shown });
  assert.ok(Object.isFrozen(READ_CAPS) && Object.isFrozen(READ_CAPS.read) && Object.isFrozen(READ_CAPS.shell));
  const cap = READ_CAPS.read;
  // A 300 KiB file shows its first 50 KiB however it is read.
  assert.equal(estimateTokensRead({ bytes: 300 * 1024, lineCount: 1000, cap }), 12800);
  assert.equal(estimateTokensRead({ bytes: 300 * 1024, lineCount: 3000, offset: 1, limit: 2500, cap }), 12800);
  // Short lines meet the line cap first: 2,000 of the 10,000 lines of an 80 KiB file.
  assert.equal(estimateTokensRead({ bytes: 80 * 1024, lineCount: 10000, cap }), 4096);
  // A shell `cat` is counted at what the recorded ones showed: the output's first and last
  // lines, 2,000 lines or 50 KiB in all, within 1%.
  for (const { file, model_sees } of clientShellOutputs("opencode")) {
    const tokens = estimateTokensRead({ bytes: file.bytes, lineCount: file.lines, cap: READ_CAPS.shell });
    assert.ok(Math.abs(tokens - model_sees.bytes / 4) <= tokens / 100, `${tokens} for ${model_sees.bytes} bytes`);
  }
});

test("OpenCode gives the model the refusal the plugin throws, whole, as the call's error", () => {
  const got = clientRefusal("opencode");
  const { message } = JSON.parse(got.content).error;
  assert.deepEqual([got.role, got.tool_call_id], ["tool", "call_01read"]);
  assert.match(message, /^Answered from the Loom code index at [0-9a-f]{7} instead of running read on src\/a\.cpp;/);
  assert.match(message, /call tools\.loom\.loom_code_symbol name="<qualified name>" namespace="code-x"/);
  assert.match(message, /repeat the identical call once\.$/);
  assert.equal(reply({ action: "deny", text: message, events: [] }).throw, message);
});

test("a refusal of the maximum size reaches OpenCode's model whole, naming tools its model sees", () => {
  const tools = clientTools("opencode");
  for (const tool of ["read", "grep", "shell", "execute"]) assert.ok(tools.includes(tool), tool);
  for (const op of ["code.symbol", "code.callers", "code.outline"]) assert.ok(tools.includes(mcpTool(op)), op);
  // Under Code Mode, the model calls a Loom tool inside `execute` by its path.
  assert.equal(mcpTool("code.symbol"), "tools.loom.loom_code_symbol");
  const declarations = Array.from({ length: 400 }, (_, i) => ({
    qualified_name: `pkg.module.Class.method_${i}`,
    signature: `def method_${i}(self, context, limit)`,
    start_line: i * 10 + 1,
    end_line: i * 10 + 9,
  }));
  const answer = readAnswer({ path: "a.py", lineCount: 4000, sha: "abc", namespace: "n", declarations, mcpTool });
  const text = refusalText({ sha: "abc", tool: "read", path: "a.py", answer });
  assert.ok(text.length <= MAX_REFUSAL_CHARS, String(text.length));
  assert.match(text, /call tools\.loom\.loom_code_outline path="a\.py" namespace="n" for all\n/);
  assert.equal(reply({ action: "deny", text, events: [] }).throw, text);
});
