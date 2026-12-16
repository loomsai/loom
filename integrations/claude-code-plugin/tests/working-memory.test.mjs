import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  BLOCK_CHAR_LIMIT,
  noteBranch,
  BOOKMARK_FRAME,
  blockKeyFor,
  buildSessionState,
  OPEN_TURN_WINDOW_MS,
  editedFiles,
  endedInsideTurn,
  firstUserPrompt,
  parseGitStatus,
  setBody,
  stateFingerprint,
} from "../lib/working-memory.mjs";
import { durablePath, readDurable } from "../lib/durable-state.mjs";
import { TAIL_BYTES } from "../lib/transcript.mjs";
import { appendTurn } from "../lib/turn-journal.mjs";
import { hostEnv } from "./host-env.mjs";

const scope = { org: "o", namespace: "coding", agent: "claude-code", project: "loom", tags: ["project:loom"] };

const transcript = [
  { type: "user", message: { role: "user", content: "Fix the fold-back worker so recall_count moves" } },
  {
    type: "assistant",
    message: {
      content: [
        { type: "text", text: "Looking at the worker." },
        { type: "tool_use", name: "Read", input: { file_path: "/repo/server/workers/usage_fold.py" } },
      ],
    },
  },
  { type: "user", message: { content: [{ type: "tool_result", tool_use_id: "t1", content: "…" }] } },
  {
    type: "assistant",
    message: {
      content: [
        { type: "tool_use", name: "Edit", input: { file_path: "/repo/server/workers/usage_fold.py" } },
        { type: "tool_use", name: "Write", input: { file_path: "/repo/tests/unit/test_sql_alias_shadow.py" } },
        { type: "tool_use", name: "Edit", input: { file_path: "/repo/server/workers/usage_fold.py" } },
      ],
    },
  },
  {
    type: "assistant",
    isSidechain: true,
    message: { content: [{ type: "tool_use", name: "Write", input: { file_path: "/repo/side.py" } }] },
  },
  { type: "assistant", message: { content: [{ type: "text", text: "Renamed the alias; tests green." }] } },
];

test("blockKeyFor is one note per project and safe as a key", () => {
  assert.equal(blockKeyFor("loom"), "session:loom");
  assert.equal(blockKeyFor("my repo/with spaces"), "session:my_repo_with_spaces");
  assert.equal(blockKeyFor(""), "session:project");
});

test("firstUserPrompt skips tool_result rows and sidechains", () => {
  assert.equal(firstUserPrompt(transcript), "Fix the fold-back worker so recall_count moves");
  assert.equal(firstUserPrompt([{ type: "user", message: { content: [{ type: "tool_result" }] } }]), "");
  assert.equal(firstUserPrompt([]), "");
});

test("firstUserPrompt skips the local-command caveat and the echo of a command run with no arguments", () => {
  const caveat = {
    type: "user",
    isMeta: true,
    message: { role: "user", content: "<local-command-caveat>Caveat: ...</local-command-caveat>" },
  };
  const echo = {
    type: "user",
    message: {
      role: "user",
      content:
        "<command-name>/clear</command-name>\n<command-message>clear</command-message>\n<command-args></command-args>",
    },
  };
  const stdout = {
    type: "user",
    message: { role: "user", content: "<local-command-stdout>Set model to opus</local-command-stdout>" },
  };
  const stderr = {
    type: "user",
    message: { role: "user", content: "<local-command-stderr>Unknown command: /modle</local-command-stderr>" },
  };
  const request = { type: "user", message: { role: "user", content: "fix the failing search test" } };
  assert.equal(firstUserPrompt([caveat, echo, request]), "fix the failing search test");
  // The error output is the one local-command block `userRowText` leaves in place.
  assert.equal(firstUserPrompt([stderr, request]), "fix the failing search test");
  assert.equal(firstUserPrompt([echo, request]), "fix the failing search test");
  assert.equal(firstUserPrompt([caveat, echo, stdout, request]), "fix the failing search test");
  const messageFirst = {
    type: "user",
    message: { role: "user", content: "<command-message>model</command-message>\n<command-name>/model</command-name>" },
  };
  assert.equal(firstUserPrompt([messageFirst, request]), "fix the failing search test");
  // Only client rows: no typed request, so no goal (the caller falls back to the journal).
  assert.equal(firstUserPrompt([caveat, echo, stdout]), "");
});

test("firstUserPrompt keeps a slash command run with arguments as the goal", () => {
  const skill =
    "<command-name>/review</command-name>\n<command-message>review</command-message>\n<command-args>the search PR</command-args>";
  assert.equal(firstUserPrompt([{ type: "user", message: { role: "user", content: skill } }]), skill);
});

test("a prompt typed after an IDE's open-file block is the goal and an open turn, without the block", () => {
  const ide = "<ide_opened_file>The user opened the file /w/a.py in the IDE.</ide_opened_file>";
  const at = new Date(Date.now() - 1000).toISOString();
  const row = (content) => ({ type: "user", timestamp: at, message: { role: "user", content } });
  for (const prompt of [
    row([
      { type: "text", text: ide },
      { type: "text", text: "fix the bug" },
    ]),
    row(`${ide}\nfix the bug`),
  ]) {
    assert.equal(firstUserPrompt([prompt]), "fix the bug");
    assert.equal(endedInsideTurn([prompt]), true);
  }
  // The block alone is no request: no goal, and no turn.
  assert.equal(firstUserPrompt([row(ide)]), "");
  assert.equal(endedInsideTurn([row(ide)]), false);
});

test("editedFiles lists edit tools only, first-touch order, deduped, sidechains skipped", () => {
  assert.deepEqual(editedFiles(transcript), [
    "/repo/server/workers/usage_fold.py",
    "/repo/tests/unit/test_sql_alias_shadow.py",
  ]);
});

test("parseGitStatus reads the branch header and the change lines", () => {
  const st = parseGitStatus("## fix/alias...origin/fix/alias [ahead 1]\n M server/a.py\n?? tests/new.py\n");
  assert.equal(st.branch, "fix/alias");
  assert.deepEqual(st.changed, [" M server/a.py", "?? tests/new.py"]);
  assert.deepEqual(parseGitStatus(""), { branch: "", changed: [] });
});

test("buildSessionState renders goal, tree, edits and last text, paths relative to cwd", () => {
  const body = buildSessionState({
    goal: "Fix the fold-back worker",
    files: editedFiles(transcript),
    git: { branch: "main", changed: [" M server/workers/usage_fold.py"] },
    lastText: "Renamed the alias;\n  tests green.",
    cwd: "/repo",
    writtenAt: "2026-09-12T08:00:00Z",
    reason: "PreCompact",
  });
  assert.match(body, /^# Session state — written by the PreCompact hook at 2026-09-12T08:00:00Z\n/);
  assert.match(body, /\ngoal: Fix the fold-back worker\n/);
  assert.match(body, /\ngoal: Fix the fold-back worker\nbranch: main — 1 uncommitted change\n/);
  assert.match(body, /\nuncommitted:\n {3}M server\/workers\/usage_fold\.py\n/);
  assert.match(body, /\nedited this session: server\/workers\/usage_fold\.py, tests\/unit\/test_sql_alias_shadow\.py$/);
  assert.match(body, /\nlast reply \(the previous turn's words, not a fact\): Renamed the alias; tests green\.\n/);
  assert.equal(body.split("\n")[1], BOOKMARK_FRAME, "the frame is the line under the title");
});

test("buildSessionState names the last check after the goal, with the last reply before the files", () => {
  const body = buildSessionState({
    goal: "g",
    files: ["/repo/a.py"],
    check: "pytest -q — 1 failed, 1 passed in 0.24s",
    lastText: "One test still fails.",
    cwd: "/repo",
    writtenAt: "t",
    reason: "SessionEnd",
  });
  assert.deepEqual(body.split("\n"), [
    "# Session state — written by the SessionEnd hook at t",
    BOOKMARK_FRAME,
    "goal: g",
    "last check: pytest -q — 1 failed, 1 passed in 0.24s",
    "last reply (the previous turn's words, not a fact): One test still fails.",
    "edited this session: a.py",
  ]);
  assert.match(BOOKMARK_FRAME, /goal, branch, last check, last reply, tree, files/);
});

test("buildSessionState keeps the start and the end of a long last reply", () => {
  const label = "last reply (the previous turn's words, not a fact): ";
  const reply = (text) =>
    buildSessionState({ goal: "g", lastText: text, writtenAt: "t" }).split("\n").at(-1).slice(label.length);
  const whole = "Fixed the parser. " + "w".repeat(482);
  assert.equal(whole.length, 500);
  assert.equal(reply(whole), whole, "a reply within the cap is kept whole");
  const long = "Fixed add_totals in calc.py. " + "detail ".repeat(200) + "Not done: safe_divide still raises.";
  const kept = reply(long);
  assert.ok(kept.length <= 500, String(kept.length));
  assert.match(kept, /^Fixed add_totals in calc\.py\. .* … .*Not done: safe_divide still raises\.$/);
  // Past the scan margin the two ends come from separate scans of the text.
  const huge = "Start of it. " + "x ".repeat(20000) + "End of it.";
  assert.match(reply(huge), /^Start of it\. .* … .*End of it\.$/);
  assert.ok(reply(huge).length <= 500);
  // Two ends that read alike are still two ends of a longer text.
  assert.match(reply("x".repeat(20000)), /^x+ … x+$/);
  // A text is whole by what is left of it on one line, not by its length as written.
  const padded = ("word" + " ".repeat(20)).repeat(80);
  assert.equal(reply(padded), Array(80).fill("word").join(" "));
});

test("a cut in the last reply leaves no half of a surrogate pair", () => {
  const label = "last reply (the previous turn's words, not a fact): ";
  const reply = (text) =>
    buildSessionState({ goal: "g", lastText: text, writtenAt: "t" }).split("\n").at(-1).slice(label.length);
  const lone = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;
  // The pair sits across the start's cut (248 chars), then across the end's.
  const atHead = reply("a".repeat(247) + "😀" + "b".repeat(600));
  const atTail = reply("a".repeat(400) + "😀" + "b".repeat(247));
  for (const kept of [atHead, atTail]) assert.doesNotMatch(kept, lone, kept);
  assert.match(atHead, /^a{247} … b{248}$/);
  assert.match(atTail, /^a{248} … b{247}$/);
});

test("a last reply whose end is redacted away keeps its start alone", () => {
  // The end's scan holds little but the key: nothing of it is left to show.
  // Each marker is joined from parts: the repository's secrets scan reads one written whole as a key.
  const marker = (edge) => [`-----${edge}`, "PRIVATE KEY-----"].join(" ");
  const key = `${marker("BEGIN")}\n${"A".repeat(3000)}\n${marker("END")}`;
  const note = buildSessionState({ goal: "g", lastText: "Start of it. " + "w ".repeat(9000) + key, writtenAt: "t" });
  const kept = note.split("\n").at(-1);
  assert.match(kept, /: Start of it\. (w )+w?…$/);
  assert.ok(!kept.includes(" … ") && !kept.includes("AAAA"), kept);
  assert.ok(kept.length <= 552, String(kept.length));
});

test("a note over its limit sheds tree lines and file names, never the check or the reply's end", () => {
  const long = (i) => `src/${"deep/".repeat(45)}module_${i}.py`;
  const check = `pytest ${"tests/integration/test_feature.py ".repeat(6)}— 1 failed, 9 passed in 61.02s (0:01:01)`;
  const reply = "Fixed the first nine. " + "detail ".repeat(200) + "Not done: test_feature_ten still fails.";
  const body = buildSessionState({
    goal: "x".repeat(400),
    files: Array.from({ length: 14 }, (_, i) => `/repo/${long(i)}`),
    git: { branch: "fix/feature", changed: Array.from({ length: 12 }, (_, i) => ` M ${long(i)}`) },
    check,
    lastText: reply,
    cwd: "/repo",
    writtenAt: "t",
  });
  assert.ok(body.length <= BLOCK_CHAR_LIMIT, String(body.length));
  const lines = body.split("\n");
  assert.equal(lines[4], `last check: ${check}`);
  assert.match(lines[5], /Not done: test_feature_ten still fails\.$/);
  // What was shed is counted: every tree line here, and most of the names.
  assert.ok(lines.includes("branch: fix/feature — 12 uncommitted changes"));
  assert.ok(lines.includes("  … 12 more"), body);
  assert.match(body, /\nedited this session: (src\/[^,]+, )*… \d+ more$/);
  // A note within the limit lists as before.
  const small = buildSessionState({
    goal: "g",
    files: Array.from({ length: 14 }, (_, i) => `/repo/f${i}.py`),
    git: { branch: "main", changed: Array.from({ length: 12 }, (_, i) => ` M f${i}.py`) },
    cwd: "/repo",
    writtenAt: "t",
  });
  assert.ok(small.includes("\n   M f9.py\n  … 2 more\n"), small);
  assert.match(small, /\nedited this session: f0\.py, .*f11\.py, … 2 more$/);
});

test("endedInsideTurn reads the last prompt, tool result or reply row of the main thread", () => {
  const now = Date.parse("2026-12-12T10:00:00Z");
  const at = (minutes) => new Date(now - minutes * 60000).toISOString();
  const stamp = (rows, minutes = 0.1) => rows.map((r) => ({ ...r, timestamp: at(minutes) }));
  const open = (rows, minutes) => endedInsideTurn(stamp(rows, minutes), now);
  const prompt = { type: "user", message: { role: "user", content: "fix the parser" } };
  const row = (blocks, stop) => ({
    type: "assistant",
    message: { role: "assistant", content: blocks, stop_reason: stop },
  });
  const call = row([{ type: "tool_use", id: "t1", name: "Bash", input: { command: "pytest" } }], "tool_use");
  const output = { type: "user", message: { content: [{ type: "tool_result", tool_use_id: "t1", content: "ok" }] } };
  const reply = row([{ type: "text", text: "Fixed." }], "end_turn");
  // What the client writes around a turn: none of it is a prompt or a reply.
  const after = [
    { type: "system", subtype: "stop_hook_summary" },
    { type: "last-prompt" },
    { type: "api-request-blob", message: { content: [{ type: "tool_result", tool_use_id: "t9", content: "" }] } },
    { type: "cost-state" },
  ];
  const finished = [prompt, call, output, reply];
  assert.equal(open([...finished, ...after]), false, "a reply the model ended");
  assert.equal(open([prompt, { type: "assistant", message: { content: "Fixed." } }]), false, "a reply as text");
  assert.equal(open([prompt, row([{ type: "text", text: "Fixed." }])]), false, "no stop reason recorded");
  assert.equal(
    open([prompt, row([{ type: "thinking", thinking: "…" }], "end_turn")]),
    false,
    "ended, whatever the row holds",
  );
  // A turn limit and a signal both leave a tool result last; a kill may leave less.
  assert.equal(open([prompt, call, output, ...after]), true, "a tool result with no reply");
  assert.equal(open([prompt, call, ...after]), true, "a call with no result");
  assert.equal(open([prompt, ...after]), true, "a prompt with no reply");
  assert.equal(open([...finished, { type: "user", message: { content: "and the lexer" } }]), true);
  assert.equal(open([prompt, row([{ type: "text", text: "Reading it." }], "tool_use")]), true, "words before a call");
  assert.equal(open([prompt, row([{ type: "thinking", thinking: "…" }], "tool_use")]), true, "no text yet");
  // A request that failed: the client's report of it is not a reply, and the row before it decides.
  const failed = {
    ...row([{ type: "text", text: "API Error: 529 Overloaded" }], "stop_sequence"),
    isApiErrorMessage: true,
  };
  assert.equal(open([prompt, call, output, failed, ...after]), true, "a request that failed after a tool result");
  assert.equal(open([...finished, failed]), false, "the reply before the failure still ended the turn");
  // Rows that are not the main thread's turn do not reopen a finished one.
  const tagged = (text) => ({ type: "user", message: { content: text } });
  const aside = [
    { ...call, isSidechain: true },
    { type: "user", isMeta: true, message: { content: "Caveat: the messages below were generated by the user" } },
    tagged("<command-name>/exit</command-name><command-args></command-args>"),
    tagged(
      "<command-name>/model</command-name><command-message>model</command-message><command-args>opus</command-args>",
    ),
    tagged(
      "<command-message>rename</command-message><command-name>/rename</command-name><command-args>x</command-args>",
    ),
    tagged("<local-command-stdout>Set model to opus</local-command-stdout>"),
    tagged("<bash-input>git status</bash-input>"),
    tagged("<bash-stdout>nothing to commit</bash-stdout><bash-stderr></bash-stderr>"),
    { type: "user", isCompactSummary: true, message: { content: "This session is being continued…" } },
  ];
  assert.equal(open([...finished, ...aside, ...after]), false);
  for (const one of aside) assert.equal(open([...finished, one]), false, JSON.stringify(one));
  // An open turn left longer ago than the window is not this SessionEnd's: a newer session may have written since.
  const minutes = OPEN_TURN_WINDOW_MS / 60000;
  assert.equal(open([prompt, call, output], minutes - 1), true);
  assert.equal(open([prompt, call, output], minutes + 1), false);
  assert.equal(endedInsideTurn([prompt, call, output], now), false, "no timestamp");
  assert.equal(endedInsideTurn([{ ...output, timestamp: "yesterday" }], now), false, "none that parses");
  // No transcript, or one in another client's shape: nothing to read a turn from.
  assert.equal(endedInsideTurn([]), false);
  assert.equal(endedInsideTurn(null), false);
  const rollout = {
    type: "response_item",
    timestamp: at(0),
    payload: { type: "function_call", call_id: "c1", name: "exec" },
  };
  assert.equal(endedInsideTurn([rollout], now), false);
});

test("buildSessionState shortens a Windows payload path under the cwd", { skip: process.platform !== "win32" }, () => {
  const body = buildSessionState({
    goal: "g",
    files: ["C:\\repo\\src\\a.py"],
    git: null,
    lastText: "",
    cwd: "C:/repo",
    writtenAt: "t",
    reason: "Stop",
  });
  assert.match(body, /\nedited this session: src\/a\.py$/m);
});

test("buildSessionState is bounded and omits empty sections", () => {
  const body = buildSessionState({
    goal: "x".repeat(5000),
    files: [],
    git: null,
    lastText: "y".repeat(5000),
    writtenAt: "t",
  });
  assert.ok(body.length <= BLOCK_CHAR_LIMIT);
  assert.ok(!body.includes("branch:"));
  assert.ok(!body.includes("edited this session"));
  assert.match(body, /goal: x{300}…/);
});

test("setBody is agent-scoped so context.pack loads it at the next SessionStart", () => {
  const b = setBody(scope, "loom", "note");
  assert.deepEqual(b, {
    org: "o",
    namespace: "coding",
    agent: "claude-code",
    block_key: "session:loom",
    content: "note",
    char_limit: BLOCK_CHAR_LIMIT,
  });
  assert.equal(b.session_id, undefined);
});

test("stateFingerprint ignores the timestamp line so an unchanged turn writes nothing", () => {
  const a = buildSessionState({ goal: "g", lastText: "l", writtenAt: "t1" });
  const b = buildSessionState({ goal: "g", lastText: "l", writtenAt: "t2" });
  assert.notEqual(a, b);
  assert.equal(stateFingerprint(a), stateFingerprint(b));
  const c = buildSessionState({ goal: "g", lastText: "changed", writtenAt: "t2" });
  assert.notEqual(stateFingerprint(a), stateFingerprint(c));
});

// --- run scratchpad -----------------------------------------
import { SCRATCHPAD_BLOCK, SCRATCHPAD_LINE_MAX, scratchpadAppendBody, turnConclusion } from "../lib/working-memory.mjs";

test("turnConclusion collapses whitespace and stops at the first sentence past 40 chars", () => {
  const text = "Fixed the flaky retry test by pinning the clock.\n\nNext I will look at the\tcache. Then more.";
  assert.equal(turnConclusion(text), "Fixed the flaky retry test by pinning the clock.");
  assert.equal(turnConclusion("Done."), "Done.");
  assert.equal(turnConclusion("   "), "");
});

test("turnConclusion caps a sentence-less wall of text with an ellipsis", () => {
  const out = turnConclusion("x".repeat(1000));
  assert.equal(out.length, SCRATCHPAD_LINE_MAX);
  assert.ok(out.endsWith("…"));
});

test("scratchpadAppendBody appends one timestamped line at run scope", () => {
  const scope = { org: "o", namespace: "coding", agent: "claude-code", project: "loom" };
  const body = scratchpadAppendBody(scope, "cc-abc", "picked RRF over semantic", "2026-09-12T10:02:33.000Z");
  assert.deepEqual(body, {
    org: "o",
    namespace: "coding",
    agent: "claude-code",
    run_id: "cc-abc",
    block_key: SCRATCHPAD_BLOCK,
    addition: "- 10:02Z picked RRF over semantic",
    separator: "\n",
  });
  assert.equal(scratchpadAppendBody(scope, "", "x", "2026-09-12T10:02:33.000Z").run_id, "-");
  assert.ok(!("session_id" in body), "session axis stays '-' like the session note");
});

test("firstUserPrompt keeps a pasted image as a placeholder beside its text", () => {
  const png = { type: "image", source: { type: "base64", media_type: "image/png", data: "AAAA" } };
  const objs = [{ type: "user", message: { content: [{ type: "text", text: "what does this show?" }, png] } }];
  assert.equal(firstUserPrompt(objs), "what does this show?\n[image: image/png]");
});

test("the session-state note carries no secret from the goal or the last reply", () => {
  const secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8";
  const note = buildSessionState({ goal: `deploy with ${secret}`, lastText: `used ${secret} to push` });
  const tail = buildSessionState({ goal: "g", lastText: "pushed. " + "w ".repeat(400) + `the key was ${secret}` });
  const line = scratchpadAppendBody({ org: "o", namespace: "n", agent: "a" }, "r", `pushed with ${secret}`).addition;
  for (const text of [note, tail, line]) {
    assert.ok(!text.includes(secret.slice(4)), text);
    assert.ok(text.includes("[redacted]"), text);
  }
});

test("the longest note keeps its branch line under the goal, and its check and reply before the lists", () => {
  const note = buildSessionState({
    goal: "g".repeat(400),
    files: Array.from({ length: 20 }, (_, i) => `/repo/src/package/module_${i}/a_long_file_name_${i}.py`),
    git: {
      branch: "feature/a-long-branch-name",
      changed: Array.from({ length: 20 }, (_, i) => ` M src/package/module_${i}/a_long_file_name_${i}.py`),
    },
    check: "c".repeat(386),
    lastText: "r".repeat(4000),
    cwd: "/repo",
    writtenAt: "2026-01-01T00:00:00.000Z",
    reason: "SessionEnd",
  });
  const lines = note.split("\n");
  // The primer shows the start of the block and cuts it after about 2,000
  // characters, less when another block is served before this one: the branch
  // line, which decides whether a session on another branch is handed the
  // note, sits in its first 700, and the check and the reply before the lists.
  assert.equal(lines[2].slice(0, 6), "goal: ");
  assert.equal(lines[3], "branch: feature/a-long-branch-name — 20 uncommitted changes");
  assert.ok(lines.slice(0, 4).join("\n").length <= 700);
  assert.equal(noteBranch(note), "feature/a-long-branch-name");
  assert.match(lines[4], /^last check: /);
  assert.match(lines[5], /^last reply /);
  assert.equal(lines[6], "uncommitted:");
  assert.ok(lines.slice(0, 6).join("\n").length <= 1700);
});

const HOOK = fileURLToPath(new URL("../hooks/loom-working-memory.mjs", import.meta.url));

/** The `working_memory.set` bodies the hook sends at a Stop with `payload`,
 *  in a fresh home and temp directory that `setup(dir)` fills first. */
async function notesAtStop(payload, setup = () => {}) {
  return notesAtStops(async (dir, stop) => {
    setup(dir);
    await stop(payload(dir));
  });
}

/** The `working_memory.set` bodies the hook sends while `run(dir, stop)`
 *  runs, in a fresh home and temp directory `dir`; `stop(payload)` runs the
 *  hook's Stop with `payload` and resolves once it exits. */
async function notesAtStops(run) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-wm-hook-")));
  const notes = [];
  const server = http.createServer((req, res) => {
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      if (req.url === "/v1/working_memory.set") notes.push(body);
      res.writeHead(200, { "content-type": "application/json" });
      res.end("{}");
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  try {
    const b64 = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
    const env = hostEnv({
      PATH: process.env.PATH,
      HOME: dir,
      TMPDIR: dir,
      LOOM_BASE_URL: `http://127.0.0.1:${server.address().port}`,
      LOOM_API_KEY: `${b64({ alg: "none" })}.${b64({ org: "o", namespaces: ["coding"], sub: "t" })}.sig`,
    });
    const stop = (payload) =>
      new Promise((resolve) => {
        const child = spawn(process.execPath, [HOOK, "Stop"], { cwd: dir, env, stdio: ["pipe", "ignore", "ignore"] });
        child.on("exit", resolve);
        child.stdin.end(JSON.stringify({ cwd: dir, ...payload }));
      });
    await run(dir, stop);
  } finally {
    server.closeAllConnections();
    server.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
  return notes;
}

test("an off-record line no prompt hook recorded leaves no note, whatever sits before it", async () => {
  const at = new Date(Date.now() - 60_000).toISOString();
  const row = (type, content) => ({ type, timestamp: at, message: { role: type, content } });
  const png = { type: "image", source: { type: "base64", media_type: "image/png", data: "iVBORw0KGgo=" } };
  const ide = {
    type: "text",
    text: "<ide_opened_file>The user opened the file /w/app.py in the IDE.</ide_opened_file>",
  };
  const transcript = (rows) => (dir) => {
    const file = path.join(dir, "t.jsonl");
    fs.writeFileSync(file, rows.map((r) => JSON.stringify(r) + "\n").join(""));
    return { session_id: "wm-off", transcript_path: file };
  };
  const before = [row("user", "fix the parser"), row("assistant", "The parser is fixed.")];
  // The hooks that keep the line as a span run beside this one, so the
  // record holds no span when it reads it.
  for (const [what, lead] of [
    ["nothing", []],
    ["a pasted image", [png]],
    ["an IDE's open-file block", [ide]],
  ]) {
    const off = [
      row("user", [...lead, { type: "text", text: "loom: off-record\nOFF-SECRET typed with the switch" }]),
      row("assistant", "OFF-SECRET in the reply to the switch"),
    ];
    assert.deepEqual(await notesAtStop(transcript(off)), [], `${what}: the switch opens the session`);
    assert.deepEqual(await notesAtStop(transcript([...before, ...off])), [], `${what}: the switch follows a turn`);
  }
  // The turn journal of a client that names no transcript, as loom-run writes
  // it: the switch line alone, never the text typed with it; the Stop payload
  // carries the reply.
  const reply = "OFF-SECRET in the reply to the switch";
  const journaled = await notesAtStop(
    () => ({ session_id: "wm-off", last_assistant_message: reply }),
    (dir) => {
      appendTurn("wm-off", "user", "loom: off-record", { dir, at });
      appendTurn("wm-off", "assistant", reply, { dir, at });
    },
  );
  assert.deepEqual(journaled, [], "journal");
  // A session with no switch keeps its note.
  const [note] = await notesAtStop(transcript(before));
  assert.match(JSON.parse(note).content, /\ngoal: fix the parser\n/);
});

test("an off-record line the hook kept as a span leaves no note once it is out of what the hook reads", async () => {
  // Neither the conversation hook nor session memory runs to keep the line.
  const t0 = Date.now() - 3_600_000;
  const row = (i, type, text) => ({
    type,
    timestamp: new Date(t0 + i * 1000).toISOString(),
    message: { role: type, content: [{ type: "text", text }] },
  });
  const filler = (from, n, what) =>
    Array.from({ length: n }, (_, k) => [
      row(from + 2 * k, "user", `${what} ${k}`),
      row(from + 2 * k + 1, "assistant", `${what} reply ${k} ${"x".repeat(4000)}`),
    ]).flat();
  // Past the 256 KiB head the hook reads.
  const before = filler(0, 80, "fix the parser");
  const off = [
    row(200, "user", "loom: off-record\nOFF-SECRET typed with the switch"),
    row(201, "assistant", "OFF-SECRET in the reply to the switch"),
  ];
  // More than the 1 MiB tail the hook reads.
  const after = filler(202, 300, "OFF-SECRET later turn");
  const notes = await notesAtStops(async (dir, stop) => {
    const file = path.join(dir, "t.jsonl");
    const write = (rows) => fs.writeFileSync(file, rows.map((r) => JSON.stringify(r) + "\n").join(""));
    const payload = { session_id: "wm-off-out", transcript_path: file };
    write([...before, ...off]);
    await stop(payload);
    write([...before, ...off, ...after]);
    const text = fs.readFileSync(file, "utf8");
    assert.ok(text.indexOf("loom: off-record") > 256 * 1024 && !text.slice(-TAIL_BYTES).includes("loom: off-record"));
    await stop(payload);
  });
  assert.deepEqual(notes, []);
});

test("an off-record line in the head ends at an on-record in the middle the hook does not read", async () => {
  // No prompt hook recorded either line, and the hooks that read whole windows have not run.
  const t0 = Date.now() - 3_600_000;
  const row = (i, type, text) => ({
    type,
    timestamp: new Date(t0 + i * 1000).toISOString(),
    message: { role: type, content: [{ type: "text", text }] },
  });
  const filler = (from, n, what) =>
    Array.from({ length: n }, (_, k) => [
      row(from + 2 * k, "user", `${what} ${k}`),
      row(from + 2 * k + 1, "assistant", `${what} reply ${k} ${"x".repeat(4000)}`),
    ]).flat();
  const rows = [
    row(0, "user", "loom: off-record\nOFF-SECRET typed with the switch"),
    ...filler(1, 80, "OFF-SECRET turn"),
    row(200, "user", "loom: on-record\nfix the parser"),
    ...filler(201, 300, "fix the parser"),
  ];
  let record;
  await notesAtStops(async (dir, stop) => {
    const file = path.join(dir, "t.jsonl");
    const text = rows.map((r) => JSON.stringify(r) + "\n").join("");
    fs.writeFileSync(file, text);
    const on = text.indexOf("loom: on-record");
    assert.ok(on > 256 * 1024 && on < text.length - TAIL_BYTES, "the on-record is in the middle");
    await stop({ session_id: "wm-mid", transcript_path: file });
    record = readDurable(durablePath("sessions", "wm-mid", { env: { HOME: dir } })).value;
  });
  assert.deepEqual(record.spans, [[t0, t0 + 200_000]]);
  assert.equal(record.off, false, "the session is back on the record");
});
