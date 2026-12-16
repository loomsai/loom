import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { RECORDERS, WAITED, matchesTool, waitedScripts } from "../hooks/loom-record.mjs";
import { READ_LOOKUP_TIMEOUT_MS } from "../lib/file-context.mjs";
import { isLoomTool } from "../lib/mentor-hint.mjs";
import { OFFER_BUDGET_MS } from "../lib/pr-offer.mjs";
import { parsePayload } from "../lib/loom-client.mjs";
import { ghIssueSearchInCommand, parseBashBulkSegments } from "../lib/shell-command.mjs";
import { hostStarts } from "./hook-if.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const manifest = JSON.parse(fs.readFileSync(path.join(here, "..", "hooks", "hooks.json"), "utf8"));

/** The script names hooks.json wires under `event`, for `tool` when it names
 *  one, and of those the ones the host starts for `input` when it is given. */
function wired(event, tool, input) {
  return (
    manifest.hooks[event]
      .filter((g) => tool === undefined || !g.matcher || g.matcher === "*" || matchesTool(g.matcher, tool))
      .flatMap((g) => g.hooks)
      // With no input, the handlers every call starts: one with an `if` starts
      // for the commands its rule takes.
      .filter((h) => (input === undefined ? !h.if : hostStarts(h, tool, input)))
      .map((h) => h.args[0].match(/hooks\/(loom-[a-z-]+)\.mjs$/)[1])
  );
}

const TOOLS = [
  "Read",
  "Grep",
  "Glob",
  "Bash",
  "PowerShell",
  "Edit",
  "Write",
  "MultiEdit",
  "NotebookEdit",
  "Task",
  "WebFetch",
  "AskUserQuestion",
  "mcp__plugin_clickhouse-loom_loom__loom_search",
  "mcp__other__tool",
];

test("the host starts at most one process per event", () => {
  // Hooks of one event run side by side, each a node process the host waits
  // for: a second one costs a session a process start whatever it does. The
  // person's SessionStart notice is the primer hook's systemMessage.
  for (const event of Object.keys(manifest.hooks)) {
    const perTool = /ToolUse/.test(event);
    for (const tool of perTool ? TOOLS : [undefined]) {
      // A handler with an `if` is counted by the next test.
      const always = wired(event, tool);
      assert.ok(always.length <= 1, `${event} ${tool || ""}: ${always}`);
    }
  }
  assert.deepEqual(wired("SessionStart"), ["loom-session-start"]);
  for (const event of ["UserPromptSubmit", "PostToolUseFailure", "PreCompact", "Stop", "SessionEnd"]) {
    assert.deepEqual(wired(event), ["loom-record"], event);
  }
  for (const tool of TOOLS) assert.deepEqual(wired("PostToolUse", tool), ["loom-record"], tool);
});

// The programs whose shell reads and searches the code hook judges under
// Claude Code, one `if` handler each: a read (`cat` … `tac`, a `head`, `tail`
// or `sed -n` slice), a search (`grep`, `rg`), an issue search (`gh`).
const SHELL_PROGRAMS = ["cat", "bat", "less", "more", "nl", "tac", "head", "tail", "sed", "grep", "rg", "gh"];

/** The handlers of the Bash group that start the code hook. */
const shellShunts = () =>
  manifest.hooks.PreToolUse.filter((g) => g.matcher === "Bash")
    .flatMap((g) => g.hooks)
    .filter((h) => h.args[0].endsWith("/hooks/loom-code-shunt.mjs"));

test("the code hook has one Bash handler per program it judges, each the same command under a one-word if", () => {
  const shunts = shellShunts();
  // One program word per rule: a rule naming more than the command (`git grep *`)
  // starts the hook for every command with `$()` or backticks.
  assert.deepEqual(
    shunts.map((h) => h.if),
    SHELL_PROGRAMS.map((p) => `Bash(${p} *)`),
  );
  // Identical command, arguments and timeout: whichever starts, the same entry
  // runs, ends by its 4 s deadline, and the host's 5 s stops a stuck one.
  // Claude Code starts each handler whose `if` takes the call, identical or
  // not: a pipe of two listed programs starts two (tests/e2e/agent-session.mjs).
  const [{ if: _first, ...first }] = shunts;
  assert.deepEqual(first, {
    type: "command",
    command: "node",
    args: ["${CLAUDE_PLUGIN_ROOT}/hooks/loom-code-shunt.mjs", "PreToolUse"],
    timeout: 5,
  });
  for (const { if: _rule, ...rest } of shunts) assert.deepEqual(rest, first);
  const readGrep = manifest.hooks.PreToolUse.find((g) => g.matcher === "Read|Grep").hooks;
  assert.deepEqual(readGrep, [first]);
  // Each program has a call the shell parser judges, so no handler is wired
  // for a program the hook can never judge.
  const reads = {
    cat: "cat a.py",
    bat: "bat a.py",
    less: "less a.py",
    more: "more a.py",
    nl: "nl a.py",
    tac: "tac a.py",
    head: "head -n 40 a.py",
    tail: "tail -n +40 a.py",
    sed: "sed -n '1,40p' a.py",
    grep: "grep -n renameTempPartAndAdd a.py",
    rg: "rg renameTempPartAndAdd src",
    gh: 'gh issue list --search "merge hangs"',
  };
  for (const program of SHELL_PROGRAMS) {
    const command = reads[program];
    assert.ok(
      program === "gh" ? ghIssueSearchInCommand(command) : parseBashBulkSegments(command).length === 1,
      command,
    );
  }
});

test("before a shell command the host starts the code hook only for a listed program, and the test limit for pytest", () => {
  const before = (command) => wired("PreToolUse", "Bash", { command });
  // Thirty commands of a session that read no file through a listed program:
  // none starts the code hook, so none waits for a process.
  const quiet = [
    "ls",
    "ls -la src",
    "git status",
    "git status --short",
    "git diff --stat",
    "git log --oneline -20",
    "git add -A",
    'git commit -m "fix parser"',
    "git checkout -b fix/parser",
    "git grep -n renameTempPartAndAdd",
    "npm test",
    "npm run build",
    "npm ci",
    "make lint",
    "make test-unit",
    "cargo build",
    "go test ./...",
    "python -m mypy --no-incremental src/app.py",
    "python3 scripts/check.py",
    "node tests/run.mjs",
    "pwd",
    "echo done",
    "mkdir -p build/out",
    "rm -rf build",
    "cp src/a.py /tmp/a.py",
    "mv old.py new.py",
    "find . -name '*.py'",
    "wc -l src/app.py",
    "awk 'NR>=1 && NR<=40' src/app.py",
    "cd /work/app && git diff --stat; ls",
  ];
  assert.equal(quiet.length, 30);
  for (const command of quiet) assert.deepEqual(before(command), [], command);
  // A listed program anywhere in the command starts its handler: once per
  // program, so a command running two starts two, and the call's claim makes
  // one of them judge it.
  for (const [command, shunts] of [
    ['grep -n "SerializedInstances" tests/db/test_writer.py', 1],
    ["sed -n '120,160p' app/db/models/base.py", 1],
    ["cat src/app.py", 1],
    ["cd /work/app && head -40 src/app.py", 1],
    ["FOO=1 rg needle src", 1],
    ["sed -i s/a/b/ src/app.py", 1],
    ['gh issue list --search "crash on startup"', 1],
    ["cd /repo && gh search issues crash --repo acme/app", 1],
    ["GH_PAGER=cat gh issue list --search crash | head", 2],
    ["cat src/app.py | grep -n parse", 2],
  ]) {
    assert.deepEqual(before(command), Array(shunts).fill("loom-code-shunt"), command);
  }
  // A program's name inside another word or an argument starts nothing.
  for (const command of ["echo gh issue list", "catalog --list", "git log --grep fix", "less_is_more"]) {
    assert.deepEqual(before(command), [], command);
  }
  // A command that names pytest starts the test limit, and the code hook too
  // for each listed program it runs (`tail`, `sed`).
  for (const [command, scripts] of [
    ["python -m pytest tests/test_app.py -q", ["loom-test-limit"]],
    ["cd /work/app && TZ=UTC .venv/bin/pytest -q tests 2>&1 | tail -3", ["loom-code-shunt", "loom-test-limit"]],
    [
      "sed -i s/a/b/ src/app.py; python -m pytest -q -n8 tests/test_big.py tests/test_app.py",
      ["loom-code-shunt", "loom-test-limit"],
    ],
  ]) {
    assert.deepEqual(before(command), scripts, command);
  }
  // A command that does both starts both.
  assert.deepEqual(before("gh pr checks; python -m pytest tests/test_app.py"), ["loom-code-shunt", "loom-test-limit"]);
  // The Read and Grep tools start it for every call: no `if` narrows them.
  assert.deepEqual(wired("PreToolUse", "Read", { file_path: "/repo/src/app.py" }), ["loom-code-shunt"]);
  assert.deepEqual(wired("PreToolUse", "Grep", { pattern: "x", path: "/repo" }), ["loom-code-shunt"]);
  // Every `if` in the wiring is one permission rule, of the two shapes the host reads.
  const narrowed = Object.values(manifest.hooks)
    .flat()
    .flatMap((g) => g.hooks.map((h) => [g.matcher, h.if]))
    .filter(([, rule]) => rule !== undefined);
  assert.deepEqual(narrowed, [...SHELL_PROGRAMS.map((p) => ["Bash", `Bash(${p} *)`]), ["Bash", "Bash(*pytest*)"]]);
});

test("a script the launcher runs is never wired beside it", () => {
  // The launcher runs an event's recording scripts in one process (a
  // detached one, or its own at SessionEnd and before a compaction) and the
  // scripts the host waits for in its own; one wired directly as well would
  // run twice and hold the host for its request.
  for (const event of new Set([...Object.keys(RECORDERS), ...Object.keys(WAITED)])) {
    const names = wired(event);
    const run = [...(RECORDERS[event] || []), ...(WAITED[event] || []).map((row) => row.script)];
    assert.equal(names.filter((n) => n === "loom-record").length, 1, `${event}: the launcher is wired once`);
    assert.deepEqual(
      names.filter((n) => run.includes(n)),
      [],
      `${event}: wired beside the launcher`,
    );
  }
});

test("the events that report a run's turn and wait start the launcher alone, which prints nothing for them", () => {
  for (const event of ["PermissionRequest", "Notification", "Interrupt"]) {
    assert.deepEqual(wired(event), ["loom-record"], event);
    assert.deepEqual(RECORDERS[event], ["loom-run"], event);
    // A PermissionRequest hook that printed would answer the prompt for the person.
    assert.equal(Object.hasOwn(WAITED, event), false, event);
  }
  // Only the notifications that mean a wait or a turn's end.
  assert.deepEqual(
    manifest.hooks.Notification.map((g) => g.matcher),
    ["permission_prompt|idle_prompt|agent_needs_input"],
  );
  // Before a tool call only an in-session question reports a wait.
  assert.deepEqual(wired("PreToolUse", "AskUserQuestion"), ["loom-record"]);
  for (const tool of TOOLS.filter((t) => t !== "AskUserQuestion")) {
    assert.equal(wired("PreToolUse", tool).includes("loom-record"), false, tool);
  }
  assert.equal(Object.hasOwn(WAITED, "PreToolUse"), false);
});

test("a prompt starts one process, which opens the session's run", () => {
  assert.deepEqual(wired("UserPromptSubmit"), ["loom-record"]);
  assert.ok(RECORDERS.UserPromptSubmit.includes("loom-run"));
});

test("the launcher runs each waited script for the tools it is for, in a mode that has its plane", () => {
  const after = (tool, mode) => waitedScripts("PostToolUse", { tool_name: tool }, { LOOM_MODE: mode });
  // One script names a changed file's tests per tool: the blast radius after an
  // edit tool, the test gate after a shell. A tool that ran both would get the
  // test line twice.
  assert.deepEqual(after("Edit", "both"), ["loom-blast-radius"]);
  assert.deepEqual(after("Write", "both"), ["loom-blast-radius"]);
  assert.deepEqual(after("MultiEdit", "both"), ["loom-blast-radius"]);
  assert.deepEqual(after("NotebookEdit", "both"), []);
  assert.deepEqual(after("PowerShell", "both"), ["loom-test-gate"]);
  // After a read the file context adds the file's memory to the tool result:
  // the Read and Grep tools the shunt judges, and a shell command's reads.
  const shunt = manifest.hooks.PreToolUse.find(
    (g) => g.hooks.some((h) => h.args[0].endsWith("loom-code-shunt.mjs")) && g.hooks.every((h) => !h.if),
  );
  const fileContext = WAITED.PostToolUse.find((row) => row.script === "loom-file-context");
  assert.equal(shunt.matcher, "Read|Grep");
  assert.equal(fileContext.tools, `${shunt.matcher}|Bash`);
  // The launcher waits for its answer as long as the script, started alone, holds a read's result.
  assert.equal(fileContext.waitMs, 2 * READ_LOOKUP_TIMEOUT_MS);
  assert.deepEqual(after("Bash", "both"), ["loom-file-context", "loom-test-gate"]);
  // The test line is for a file the command changed: a command that only reads
  // loads no test gate, and in code mode no script at all.
  const shell = (command, mode, env = {}) =>
    waitedScripts("PostToolUse", { tool_name: "Bash", tool_input: { command } }, { LOOM_MODE: mode, ...env });
  for (const reads of ['grep -n "f1" src/app.py', "sed -n '1,40p' src/app.py | head", "cd src && git diff --stat"]) {
    assert.deepEqual(shell(reads, "code"), [], reads);
    assert.deepEqual(shell(reads, "both"), ["loom-file-context"], reads);
  }
  for (const writes of ["sed -i s/1/2/ src/app.py", "python - <<'E'\nopen('a.py','w').write('x')\nE"]) {
    assert.deepEqual(shell(writes, "code"), ["loom-test-gate"], writes);
    assert.deepEqual(shell(writes, "both"), ["loom-file-context", "loom-test-gate"], writes);
  }
  // A command that starts a test runner also loads the test report, which is no one plane's.
  assert.deepEqual(shell("pytest -q", "code"), ["loom-test-gate", "loom-test-report"]);
  assert.deepEqual(shell("pytest -q", "both"), ["loom-file-context", "loom-test-gate", "loom-test-report"]);
  assert.deepEqual(shell("pytest -q", "memory"), ["loom-file-context", "loom-test-report"]);
  assert.deepEqual(shell("pytest -q", "both", { LOOM_TEST_REPORT: "off" }), ["loom-file-context", "loom-test-gate"]);
  // A test command that exits non-zero is a failed call: the report is read after it too, and nothing else is waited for.
  const failed = (command, mode) =>
    waitedScripts("PostToolUseFailure", { tool_name: "Bash", tool_input: { command } }, { LOOM_MODE: mode });
  for (const mode of ["both", "memory", "code"]) {
    assert.deepEqual(failed("pytest -q", mode), ["loom-test-report"], mode);
    assert.deepEqual(failed("sed -i s/1/2/ src/app.py", mode), [], mode);
  }
  assert.deepEqual(waitedScripts("PostToolUseFailure", { tool_name: "Edit" }, { LOOM_MODE: "both" }), []);
  // A `gh pr create` or `gh pr edit` that ran loads the PR offer in every mode (the
  // ledger's), and the launcher waits for it past the offer's own budget.
  for (const mode of ["both", "memory", "code"]) {
    for (const command of ["gh pr create --fill", "cd sub && gh pr edit 5 --title x"]) {
      assert.ok(shell(command, mode).includes("loom-pr-offer"), `${command} ${mode}`);
      assert.deepEqual(failed(command, mode), [], `${command} ${mode}`);
    }
    assert.ok(!shell("gh pr view 5", mode).includes("loom-pr-offer"), mode);
    const powershell = { tool_name: "PowerShell", tool_input: { command: "gh pr create --fill" } };
    assert.ok(waitedScripts("PostToolUse", powershell, { LOOM_MODE: mode }).includes("loom-pr-offer"), mode);
  }
  const offer = WAITED.PostToolUse.find((row) => row.script === "loom-pr-offer");
  assert.equal(offer.waitMs, OFFER_BUDGET_MS + 1000);
  assert.deepEqual(after("Read", "both"), ["loom-file-context"]);
  assert.deepEqual(after("Grep", "both"), ["loom-file-context"]);
  assert.deepEqual(after("mcp__plugin_clickhouse-loom_loom__loom_search", "both"), ["loom-mentor-hint"]);
  assert.deepEqual(after("mcp__other__tool", "both"), []);
  assert.deepEqual(after("Glob", "both"), []);
  // A mode loads its own plane's scripts alone.
  assert.deepEqual(after("Bash", "code"), ["loom-test-gate"]);
  assert.deepEqual(after("Read", "code"), []);
  assert.deepEqual(after("Edit", "code"), ["loom-blast-radius"]);
  assert.deepEqual(after("mcp__plugin_clickhouse-loom_loom__loom_code_grep", "code"), []);
  assert.deepEqual(after("Bash", "memory"), ["loom-file-context"]);
  assert.deepEqual(after("Edit", "memory"), []);
  const at = (event, mode, env = {}) => waitedScripts(event, {}, { LOOM_MODE: mode, ...env });
  // No stop is the test gate's unless the install asks for it: in code mode a Stop loads no script.
  assert.deepEqual(at("Stop", "both"), ["loom-validate-gate", "loom-namespace-health"]);
  assert.deepEqual(at("Stop", "code"), []);
  assert.deepEqual(at("Stop", "memory"), ["loom-validate-gate", "loom-namespace-health"]);
  for (const asked of [
    { CLAUDE_PLUGIN_OPTION_STOP_TEST_GATE: "true" },
    { LOOM_TEST_GATE: "stop" },
    { LOOM_TEST_GATE: "block" },
  ]) {
    assert.deepEqual(at("Stop", "both", asked), ["loom-test-gate", "loom-validate-gate", "loom-namespace-health"]);
    assert.deepEqual(at("Stop", "code", asked), ["loom-test-gate"]);
    assert.deepEqual(at("Stop", "memory", asked), ["loom-validate-gate", "loom-namespace-health"]);
  }
  assert.deepEqual(at("Stop", "code", { CLAUDE_PLUGIN_OPTION_STOP_TEST_GATE: "true", LOOM_TEST_GATE: "off" }), []);
  // A payload that names no tool starts no script wired for one.
  assert.deepEqual(waitedScripts("PostToolUse", parsePayload("not json"), { LOOM_MODE: "both" }), []);
  assert.deepEqual(at("SessionEnd", "both"), []);
});

test("at a prompt the launcher loads a lookup's script, and loom-prompt-rows, only where its options leave it on", () => {
  const at = (env) => waitedScripts("UserPromptSubmit", {}, env);
  const PACK = { CLAUDE_PLUGIN_OPTION_PROMPT_PACK: "true" };
  // The default install: the code pointers' script, which sends them where the
  // checkout is indexed, in a mode with the code plane; loom-prompt-rows and
  // the recall, in a mode with the memory plane.
  assert.deepEqual(at({}), ["loom-prompt-pack", "loom-prompt-rows", "loom-prompt-recall"]);
  assert.deepEqual(at({ LOOM_MODE: "code" }), ["loom-prompt-pack"]);
  assert.deepEqual(at({ LOOM_MODE: "memory" }), ["loom-prompt-rows", "loom-prompt-recall"]);
  // The pointers turned on, by the option or the variable.
  assert.deepEqual(at(PACK), ["loom-prompt-pack", "loom-prompt-rows", "loom-prompt-recall"]);
  assert.deepEqual(at({ LOOM_PROMPT_PACK: "on", LOOM_MODE: "code" }), ["loom-prompt-pack"]);
  assert.deepEqual(at({ ...PACK, LOOM_MODE: "memory" }), ["loom-prompt-rows", "loom-prompt-recall"]);
  // Turned off, by the option, the variable or a value that names no setting: loom-prompt-rows stays.
  assert.deepEqual(at({ CLAUDE_PLUGIN_OPTION_PROMPT_PACK: "false" }), ["loom-prompt-rows", "loom-prompt-recall"]);
  assert.deepEqual(at({ LOOM_PROMPT_PACK: "off", LOOM_MODE: "code" }), []);
  assert.deepEqual(at({ ...PACK, LOOM_PROMPT_PACK: "off" }), ["loom-prompt-rows", "loom-prompt-recall"]);
  assert.deepEqual(at({ CLAUDE_PLUGIN_OPTION_PROMPT_PACK: "sometimes" }), ["loom-prompt-rows", "loom-prompt-recall"]);
  // The recall turned off, or set to a value that names no mode.
  assert.deepEqual(at({ LOOM_PROMPT_RECALL: "off" }), ["loom-prompt-pack", "loom-prompt-rows"]);
  assert.deepEqual(at({ CLAUDE_PLUGIN_OPTION_PROMPT_RECALL: "always" }), ["loom-prompt-pack", "loom-prompt-rows"]);
  assert.deepEqual(at({ ...PACK, CLAUDE_PLUGIN_OPTION_PROMPT_RECALL: "off" }), [
    "loom-prompt-pack",
    "loom-prompt-rows",
  ]);
  // The lines loom-prompt-rows prints are the test report's: its switch leaves the script unloaded, and the
  // lookups as they are.
  for (const off of [{ LOOM_TEST_REPORT: "off" }, { CLAUDE_PLUGIN_OPTION_TEST_REPORT: "false" }]) {
    assert.deepEqual(at(off), ["loom-prompt-pack", "loom-prompt-recall"]);
    assert.deepEqual(at({ ...off, LOOM_PROMPT_PACK: "off", LOOM_PROMPT_RECALL: "off" }), []);
  }
  // With both lookups off loom-prompt-rows is the one loaded.
  assert.deepEqual(at({ LOOM_PROMPT_PACK: "off", LOOM_PROMPT_RECALL: "off" }), ["loom-prompt-rows"]);
  // Everything a prompt gets turned off: no script is loaded, whatever the others say.
  for (const silenced of [{ LOOM_PROMPT_CONTEXT: "off" }, { CLAUDE_PLUGIN_OPTION_PROMPT_CONTEXT: "false" }]) {
    assert.deepEqual(at({ ...PACK, LOOM_PROMPT_RECALL: "on", ...silenced }), []);
    assert.deepEqual(at(silenced), []);
  }
});

test("the file context is wired before an edit and forgets its files at a compaction", () => {
  // A compaction drops the blocks, so the script forgets which files it showed.
  const groups = manifest.hooks.PreToolUse.filter((g) =>
    g.hooks.some((h) => h.args[0].endsWith("/hooks/loom-file-context.mjs")),
  );
  assert.deepEqual(
    groups.map((g) => g.matcher),
    ["Edit|Write|MultiEdit|NotebookEdit"],
  );
  assert.equal(groups[0].hooks[0].args[1], "PreToolUse", "the script reads its event from this argument");
  assert.ok(RECORDERS.PreCompact.includes("loom-file-context"));
});

test("the launcher's event is the one it is wired under: its scripts read theirs from the same argument", () => {
  for (const [event, groups] of Object.entries(manifest.hooks)) {
    for (const h of groups.flatMap((g) => g.hooks)) assert.equal(h.args[1], event, h.args[0]);
  }
});

test("the SessionEnd hook asks for no longer budget: it hands the event off and exits", () => {
  // Claude Code gives the event's hooks 1.5 s between them and ends the ones
  // still running, whatever a plugin's entry asks for. The launcher starts one
  // detached process and returns, so it needs no more, and what that process
  // sends is not the host's to end; a host that ends with the client has the
  // records sent in the hook instead (tests/record-hook.test.mjs).
  const hooks = manifest.hooks.SessionEnd.flatMap((g) => g.hooks);
  assert.equal(hooks.length, 1);
  assert.equal(hooks[0].timeout, undefined);
  assert.deepEqual(waitedScripts("SessionEnd", {}, {}), []);
});

test("the Codex hooks.json carries only the fields Codex's strict parser accepts", () => {
  // Codex 0.154: `failed to parse plugin hooks config …/hooks.json: unknown
  // field \`_comment\`, expected \`description\` or \`hooks\`` — and with that
  // one error NO hook loads. Claude Code
  // only warns; Codex refuses the file.
  const codex = JSON.parse(fs.readFileSync(path.join(here, "..", "..", "codex-plugin", "hooks", "hooks.json"), "utf8"));
  assert.deepEqual(
    Object.keys(codex).filter((k) => !["description", "hooks"].includes(k)),
    [],
  );
  for (const [event, groups] of Object.entries(codex.hooks)) {
    for (const g of groups) {
      assert.deepEqual(
        Object.keys(g).filter((k) => !["hooks", "matcher"].includes(k)),
        [],
        event,
      );
      for (const h of g.hooks) {
        assert.deepEqual(
          // commandWindows: what Codex 0.131+ runs on Windows, through cmd.exe;
          // earlier builds ignore an unknown handler key (only top-level keys are strict)
          Object.keys(h).filter((k) => !["type", "command", "commandWindows", "timeout", "statusMessage"].includes(k)),
          [],
          `${event}: ${h.command}`,
        );
        assert.match(h.command, / codex$/, "every Codex hook names its client as the third argument");
      }
    }
  }
});

test("a rename plan starts the code hook, which fills its changed files, beside the hold", () => {
  const groups = manifest.hooks.PreToolUse.filter((g) => /loom_code_rename_plan/.test(g.matcher || ""));
  assert.equal(groups.length, 1);
  assert.deepEqual(groups[0].hooks, [
    {
      type: "command",
      command: "node",
      args: ["${CLAUDE_PLUGIN_ROOT}/hooks/loom-code-shunt.mjs", "PreToolUse"],
      timeout: 5,
    },
  ]);
  for (const tool of [
    "mcp__plugin_clickhouse-loom_loom__loom_code_rename_plan",
    "mcp__loom__loom_code_rename_plan",
    "mcp__loom-prod__loom_code_rename_plan",
  ]) {
    // A rare call: the hold's process and the code hook's both start for it.
    assert.deepEqual(wired("PreToolUse", tool).sort(), ["loom-code-shunt", "loom-tool-hold"], tool);
  }
  // Claude Code's MCP calls carry the session: no other Loom tool starts the code hook.
  for (const tool of ["mcp__loom__loom_code_symbol", "mcp__loom__loom_code_callers", "mcp__github__rename_plan"]) {
    assert.equal(wired("PreToolUse", tool).includes("loom-code-shunt"), false, tool);
  }
  // Under Codex one group takes the rename plan and the two tools a refusal names.
  const codex = JSON.parse(fs.readFileSync(path.join(here, "..", "..", "codex-plugin", "hooks", "hooks.json"), "utf8"));
  const codexShunts = (tool) =>
    codex.hooks.PreToolUse.filter((g) => matchesTool(g.matcher, tool))
      .flatMap((g) => g.hooks)
      .filter((h) => h.command.includes("/hooks/loom-code-shunt.mjs"));
  for (const tool of [
    "mcp__loom__loom_code_rename_plan",
    "mcp__loom__loom_code_symbol",
    "mcp__plugin_loom_loom__loom_code_callers",
    "shell",
    "exec_command",
  ]) {
    const [shunt, ...more] = codexShunts(tool);
    assert.deepEqual(more, [], tool);
    assert.equal(shunt?.timeout, 5, tool);
  }
  assert.deepEqual(codexShunts("mcp__loom__loom_code_read"), []);
});

test("Loom MCP tools are matched by the hold", () => {
  // Every server isLoomTool takes, also one registered under another name.
  for (const tool of [
    "mcp__plugin_clickhouse-loom_loom__loom_memory_set",
    "mcp__loom__loom_search",
    "mcp__loom-prod__loom_search",
  ]) {
    assert.ok(isLoomTool(tool), tool);
    assert.deepEqual(wired("PreToolUse", tool), ["loom-tool-hold"], tool);
  }
  for (const tool of ["mcp__github__create_issue", "mcp__bloomy__get_quote", "mcp__heirloom__x", "Read", "Bash"]) {
    assert.equal(isLoomTool(tool), false, tool);
    assert.equal(wired("PreToolUse", tool).includes("loom-tool-hold"), false, tool);
  }
  // Codex runs PreToolUse for an MCP tool and honours its deny
  // (e2e/agent-session.mjs --switch); its wiring holds the same tools.
  const codex = JSON.parse(fs.readFileSync(path.join(here, "..", "..", "codex-plugin", "hooks", "hooks.json"), "utf8"));
  const codexWired = (tool) =>
    codex.hooks.PreToolUse.filter((g) => matchesTool(g.matcher, tool))
      .flatMap((g) => g.hooks)
      .map((h) => h.command.match(/hooks\/(loom-[a-z-]+)\.mjs/)[1]);
  for (const tool of ["mcp__loom__loom_search", "mcp__loom-prod__loom_memory_set"]) {
    assert.deepEqual(codexWired(tool), ["loom-tool-hold"], tool);
  }
  for (const tool of ["mcp__github__create_issue", "mcp__bloomy__get_quote", "shell", "apply_patch"]) {
    assert.equal(codexWired(tool).includes("loom-tool-hold"), false, tool);
  }
});
