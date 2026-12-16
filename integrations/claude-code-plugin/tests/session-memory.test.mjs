import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  captureTags,
  changeCommit,
  changedDefinitions,
  changedFiles,
  sessionMemoryBody,
  sessionToolEchoes,
  stopHandsOff,
  structuredPieces,
  transcriptTurns,
} from "../lib/session-memory.mjs";
import { appendRecalledStash, readRecalledStash, recalledStashPath } from "../lib/run-hook.mjs";
import { noticesPath, readNotices } from "../lib/save-report.mjs";
import { durablePath, readDurable } from "../lib/durable-state.mjs";
import { readCursor, sessionStatePath } from "../lib/tmp-state.mjs";
import { appendTurn, journalTurns, parseJournal } from "../lib/turn-journal.mjs";
import { hostEnv } from "./host-env.mjs";
import { entryKey } from "../lib/capture-review.mjs";
import { tokenId } from "../lib/loom-client.mjs";
import { compose } from "../lib/attention.mjs";
import { userCorrectionsAttention } from "../lib/user-corrections.mjs";

const scope = { org: "o", namespace: "coding", agent: "claude-code", project: "loom", tags: ["project:loom"] };
const objs = [
  { type: "user", timestamp: "2026-09-12T10:00:00Z", message: { content: "<command-name>/goal</command-name>" } },
  { type: "user", timestamp: "2026-09-12T10:00:01Z", message: { content: "Fix the flaky test in ingest." } },
  { type: "assistant", message: { content: [{ type: "tool_use", name: "Read" }] } },
  { type: "assistant", isSidechain: true, message: { content: [{ type: "text", text: "side" }] } },
  { type: "user", message: { content: [{ type: "tool_result", content: "…" }] } },
  {
    type: "assistant",
    timestamp: "2026-09-12T10:05:00Z",
    message: {
      content: [
        { type: "text", text: "The test raced the queue; " },
        { type: "text", text: "pinned the order." },
      ],
    },
  },
];

test("transcriptTurns keeps real prompts and replies only", () => {
  const t = transcriptTurns(objs);
  assert.deepEqual(
    t.map((x) => x.role),
    ["user", "assistant"],
  );
  assert.equal(t[0].content, "Fix the flaky test in ingest.");
  assert.equal(t[1].content, "The test raced the queue;\npinned the order.");
  assert.equal(t[1].timestamp, "2026-09-12T10:05:00Z");
});

test("transcriptTurns leaves out a hook's feedback and keeps a slash command's body", () => {
  // A hook's feedback is stored as a user row marked isMeta: the user did not say it.
  const turns = transcriptTurns([
    ...objs,
    {
      type: "user",
      isMeta: true,
      timestamp: "2026-09-12T10:05:01Z",
      message: { content: "Stop hook feedback:\nrun: pytest tests/test_ingest.py" },
    },
    { type: "assistant", message: { content: [{ type: "text", text: "Ran it: 4 passed." }] } },
  ]);
  assert.deepEqual(
    turns.map((x) => x.role),
    ["user", "assistant", "assistant"],
  );
  assert.ok(!turns.some((x) => x.content.includes("Stop hook feedback")));
  // A session driven by a slash command alone: the row that names the command starts
  // with "<" and is no turn, and its body, also marked isMeta, is the only prompt.
  const command = transcriptTurns([
    {
      type: "user",
      message: { content: "<command-message>fix-header</command-message>\n<command-name>/fix-header</command-name>" },
    },
    {
      type: "user",
      isMeta: true,
      message: { content: [{ type: "text", text: "Fix the empty-header crash. Never mock the database." }] },
    },
    { type: "assistant", message: { content: [{ type: "text", text: "Fixed in parse_header." }] } },
  ]);
  assert.deepEqual(
    command.map((x) => [x.role, x.content]),
    [
      ["user", "Fix the empty-header crash. Never mock the database."],
      ["assistant", "Fixed in parse_header."],
    ],
  );
});

test("sessionMemoryBody is a deferred set_from_messages for the session", () => {
  const b = sessionMemoryBody(scope, { session_id: "s1", cwd: "/repo" }, transcriptTurns(objs), {
    now: "2026-09-12T11:00:00Z",
  });
  assert.equal(b.org, "o");
  assert.equal(b.session_id, "s1");
  assert.equal(b.run_id, "cc-s1");
  assert.equal(b.defer, true);
  assert.equal(b.observation_date, "2026-09-12");
  assert.deepEqual(b.extra_tags, ["source:claude-code", "project:loom"]);
  assert.equal(b.messages.length, 2);
  assert.equal(b.messages[0].timestamp, "2026-09-12T10:00:01Z");
});

test("sessionMemoryBody tags the capture with its line of work", () => {
  const body = (line) =>
    sessionMemoryBody(scope, { session_id: "S2", cwd: "/repo" }, transcriptTurns(objs), {
      now: "2026-09-12T11:00:00Z",
      line,
    }).extra_tags;
  const line = { repo: "repo:0a1b2c3d4e", branch: "feat/x", lineage: "s1", session: "s2" };
  assert.deepEqual(body(line), ["source:claude-code", "project:loom", "branch:feat/x", "lineage:s1"]);
  // On the default branch no branch, and a session that continues none carries no lineage.
  assert.deepEqual(body({ ...line, branch: "", lineage: "s2" }), ["source:claude-code", "project:loom"]);
  // The scope's own tags never hold the line: a later capture of the scope does not inherit it.
  assert.deepEqual(scope.tags, ["project:loom"]);
});

test("a transcript row's uuid rides as the msg_id of its message and context turn", () => {
  const rows = [
    { type: "user", uuid: "u-0", message: { content: "Earlier: the cache key holds the tenant." } },
    { type: "assistant", uuid: "a-1", message: { content: [{ type: "text", text: "Noted." }] } },
    { type: "user", uuid: "u-2", message: { content: "Fix the flaky test in ingest." } },
    { type: "user", message: { content: "A row with no uuid gets no msg_id." } },
    { type: "assistant", uuid: "a-4", message: { content: [{ type: "text", text: "Pinned the order." }] } },
  ];
  const turns = transcriptTurns(rows);
  assert.deepEqual(
    turns.map((t) => t.msg_id),
    ["u-0", "a-1", "u-2", undefined, "a-4"],
  );
  const b = sessionMemoryBody(scope, { session_id: "s1" }, turns.slice(2), { before: turns.slice(0, 2) });
  assert.deepEqual(
    b.messages.map((m) => m.msg_id),
    ["u-2", undefined, "a-4"],
  );
  assert.ok(!("msg_id" in b.messages[1]));
  assert.deepEqual(
    b.last_messages.map((m) => m.msg_id),
    ["u-0", "a-1"],
  );
});

test("a journal capture's turns carry the msg_id the conversation hook records them under", () => {
  const rows = parseJournal(
    [
      JSON.stringify({ role: "user", content: "Fix the flaky test in ingest, it races the queue.", at: "t1" }),
      JSON.stringify({ role: "assistant", content: "Pinned the order of the two writes.", at: "t2" }),
    ].join("\n"),
  );
  const b = sessionMemoryBody(scope, { session_id: "s1" }, journalTurns(rows, "s1"));
  assert.deepEqual(
    b.messages.map((m) => m.msg_id),
    ["s1-j0", "s1-j1"],
  );
});

test("a msg_id longer than the server takes is left off, and the capture is still sent", () => {
  const turns = [
    { role: "user", content: "Fix the flaky test in ingest.", msg_id: "x".repeat(200) },
    { role: "assistant", content: "Pinned the order of the two writes.", msg_id: "x".repeat(201) },
  ];
  const b = sessionMemoryBody(scope, { session_id: "s1" }, turns);
  assert.equal(b.messages[0].msg_id.length, 200);
  assert.ok(!("msg_id" in b.messages[1]));
});

test("too little to remember is null; the tail is kept under the bound", () => {
  assert.equal(sessionMemoryBody(scope, { session_id: "s1" }, [{ role: "user", content: "hi" }]), null);
  assert.equal(
    sessionMemoryBody(scope, { session_id: "s1" }, [
      { role: "assistant", content: "a" },
      { role: "assistant", content: "b" },
    ]),
    null,
  );
  assert.equal(sessionMemoryBody(scope, {}, transcriptTurns(objs)), null);
  const turns = [];
  for (let i = 0; i < 300; i++)
    turns.push({ role: i % 2 ? "assistant" : "user", content: `turn ${i} ` + "x".repeat(900) });
  const b = sessionMemoryBody(scope, { session_id: "s1" }, turns, { maxTotalChars: 20000 });
  assert.ok(b.messages.length < 200);
  assert.ok(b.messages[b.messages.length - 1].content.startsWith("turn 299"));
  assert.ok(b.messages.reduce((n, m) => n + m.content.length, 0) <= 20000);
  const long = sessionMemoryBody(scope, { session_id: "s1" }, [
    { role: "user", content: "y".repeat(10000) },
    { role: "assistant", content: "ok" },
  ]);
  assert.ok(long.messages[0].content.length <= 6000 && long.messages[0].content.endsWith("[truncated]"));
});

test("a session with under 40 bytes of user and assistant text is not sent", () => {
  const body = (user, reply, ...more) =>
    sessionMemoryBody(scope, { session_id: "s1" }, [
      { role: "user", content: user },
      { role: "assistant", content: reply },
      ...more,
    ]);
  assert.equal(body("Reply with the single word ok.", "ok"), null);
  assert.equal(body("x".repeat(38), "y"), null);
  assert.equal(body("x".repeat(39), "y").messages.length, 2);
  assert.equal(body("Use pnpm here, never npm.", "Understood: pnpm for installs.").messages.length, 2);
  // 38 characters, 100 bytes.
  assert.equal(body("今後このリポジトリではnpmではなくpnpmを使ってください。", "了解しました。").messages.length, 2);
  // An image placeholder is not text the user or the assistant wrote, whether a
  // tool's turn or a pasted image's line. A body that is sent keeps it.
  assert.equal(
    body("what is this?", "A red bar.", { role: "tool", content: "[image: 1 image result returned by a tool]" }),
    null,
  );
  assert.equal(body("ok?\n[image: image/png]\n[image: image/png https://example.com/a.png]", "ok"), null);
  assert.equal(body("ok?\n[image: image/png http://[::1]/a.png]", "ok"), null);
  assert.equal(body("x".repeat(37) + "\n[image: image/png]", "y"), null);
  assert.ok(body("x".repeat(39) + "\n[image: image/png]", "y").messages[0].content.endsWith("[image: image/png]"));
});

test("transcriptTurns keeps the pointer to a pasted image and to an image a tool returned", () => {
  const png = { type: "image", source: { type: "base64", media_type: "image/png", data: "AAAA" } };
  const turns = transcriptTurns([
    { type: "user", timestamp: "t1", message: { content: [{ type: "text", text: "why is this red?" }, png] } },
    { type: "assistant", message: { content: [{ type: "tool_use", name: "Read" }] } },
    {
      type: "user",
      timestamp: "t2",
      message: { content: [{ type: "tool_result", tool_use_id: "x", content: [png] }] },
    },
    { type: "user", message: { content: [{ type: "tool_result", content: "plain text result" }] } },
    {
      type: "assistant",
      timestamp: "t3",
      message: { content: [{ type: "text", text: "The bar is a failing check." }] },
    },
  ]);
  assert.deepEqual(turns, [
    { role: "user", content: "why is this red?\n[image: image/png]", timestamp: "t1" },
    { role: "tool", content: "[image: 1 image result returned by a tool]", timestamp: "t2" },
    { role: "assistant", content: "The bar is a failing check.", timestamp: "t3" },
  ]);
  assert.ok(!JSON.stringify(turns).includes("AAAA"));
});

// What the session's own Loom tool calls carried rides to the
// extractor, so a fact restating it is dropped as an echo.
const loomSession = [
  { type: "user", message: { content: "save my merge preference" } },
  {
    type: "assistant",
    message: {
      content: [
        {
          type: "tool_use",
          id: "t1",
          name: "mcp__loom__loom_memory_set",
          input: { memory_key: "test/loomcheck/pref", value: "I prefer squash merges for small PRs" },
        },
      ],
    },
  },
  {
    type: "user",
    message: {
      content: [
        { type: "tool_result", tool_use_id: "t1", content: '{"memory_key":"test/loomcheck/pref","version":"1"}' },
      ],
    },
  },
  {
    type: "assistant",
    message: {
      content: [
        {
          type: "tool_use",
          id: "t2",
          name: "mcp__plugin_clickhouse-loom_loom__loom_search",
          input: { query: "what merge style do I prefer?" },
        },
        { type: "tool_use", id: "t3", name: "Bash", input: { command: "ls -la /some/where/long" } },
      ],
    },
  },
  {
    type: "user",
    message: {
      content: [
        {
          type: "tool_result",
          tool_use_id: "t2",
          content:
            '{"memory":{"results":[{"memory_key":"user_merge","content_excerpt":"User prefers rebase merges"},{"memory_key":"chunk:9:1"}]}}',
        },
        { type: "tool_result", tool_use_id: "t3", content: "total 0 drwxr-xr-x files" },
      ],
    },
  },
  { type: "attachment", attachment: { type: "hook_success", content: "# Loom memory primer — project: hooktest" } },
  { type: "assistant", message: { content: [{ type: "text", text: "Saved. You prefer squash merges." }] } },
];

test("sessionToolEchoes: loom tool args and results ride, asks and other tools do not", () => {
  const e = sessionToolEchoes(loomSession);
  assert.ok(e.values.includes("I prefer squash merges for small PRs"), "the written value");
  assert.ok(
    e.values.some((v) => v.includes("User prefers rebase merges")),
    "the search result",
  );
  assert.ok(!e.values.includes("what merge style do I prefer?"), "a query is the user's own words, not an echo");
  assert.ok(
    !e.values.some((v) => v.includes("drwxr-xr-x") || v.includes("/some/where")),
    "a non-loom tool is not an echo",
  );
});

test("sessionToolEchoes reads a Codex rollout's McpToolCall items", () => {
  const rollout = [
    { type: "session_meta", payload: { id: "01a0" } },
    {
      type: "event_msg",
      payload: {
        type: "item_completed",
        item: {
          type: "McpToolCall",
          server: "loom",
          tool: "loom_memory_set",
          arguments: { memory_key: "test/loomcheck-cx/pref", value: "I prefer squash merges for small PRs" },
          result: {
            content: [
              { type: "text", text: '{"memory_key": "test/loomcheck-cx/pref", "version": "1790324409380744712"}' },
            ],
          },
        },
      },
    },
    {
      type: "event_msg",
      payload: {
        type: "item_completed",
        item: {
          type: "McpToolCall",
          server: "loom",
          tool: "loom_inbox_list",
          arguments: { mine_everywhere: true },
          result:
            "{'content': [{'type': 'text', 'text': '{\"inboxes\": [{\"inbox\": \"loomcheck\", \"owner_namespace\": \"jdoe-ns\"}]}'}]}",
        },
      },
    },
    {
      type: "event_msg",
      payload: {
        type: "item_completed",
        item: {
          type: "McpToolCall",
          server: "github",
          tool: "search_issues",
          arguments: { q: "drwxr-xr-x something long" },
          result: "nothing here at all",
        },
      },
    },
    {
      type: "event_msg",
      payload: { type: "item_completed", item: { type: "CommandExecution", command: "ls -la /some/where" } },
    },
  ];
  const e = sessionToolEchoes(rollout);
  assert.ok(e.values.includes("I prefer squash merges for small PRs"), "the written value");
  assert.ok(
    e.values.some((v) => v.includes('"version": "1790324409380744712"')),
    "the structured result",
  );
  assert.ok(
    e.values.some((v) => v.includes("owner_namespace")),
    "a result stored as a string",
  );
  assert.ok(
    !e.values.some((v) => v.includes("drwxr-xr-x") || v.includes("nothing here")),
    "another server is not an echo",
  );
});

test("the primer attachment never becomes a turn the extractor reads", () => {
  const turns = transcriptTurns(loomSession);
  assert.ok(turns.every((t) => !t.content.includes("Loom memory primer")));
  assert.deepEqual(
    turns.map((t) => t.role),
    ["user", "assistant"],
  );
});

test("the session-memory body carries session_values and no recalled keys", () => {
  const scope = { org: "o", namespace: "n", agent: "claude-code", tags: [] };
  const turns = transcriptTurns(loomSession);
  const b = sessionMemoryBody(scope, { session_id: "s1" }, turns, { echoes: sessionToolEchoes(loomSession) });
  assert.ok(b.session_values.includes("I prefer squash merges for small PRs"));
  assert.equal(b.recalled_keys, undefined);
  const none = sessionMemoryBody(scope, { session_id: "s1" }, turns, {});
  assert.equal(none.session_values, undefined);
});

test("sessionToolEchoes is bounded", () => {
  const big = [];
  for (let i = 0; i < 200; i += 1) {
    big.push({
      type: "assistant",
      message: {
        content: [
          {
            type: "tool_use",
            id: `x${i}`,
            name: "mcp__loom__loom_memory_set",
            input: { memory_key: `k${i}`, value: `value number ${i} `.repeat(800) },
          },
        ],
      },
    });
  }
  const e = sessionToolEchoes(big);
  assert.ok(e.values.length <= 80 && e.values.join("").length <= 80000 && e.values.every((v) => v.length <= 8000));
});

// A Codex result whose text is a pointer to a stored result is read
// from structuredContent, split into parseable rows when it is large.
test("sessionToolEchoes: a Codex pointer result is read from structuredContent", () => {
  const item = (result) => ({
    type: "event_msg",
    payload: {
      type: "item_completed",
      item: {
        type: "McpToolCall",
        server: "loom",
        tool: "loom_code_search",
        arguments: { query: "dup check" },
        result,
      },
    },
  });
  const small = sessionToolEchoes([
    item({
      content: [{ type: "text", text: "Result in structuredContent." }],
      structuredContent: {
        results: [{ path: "server/handlers/tracker_dupcheck.py", body: "The legs are tracker.similar's" }],
      },
    }),
  ]);
  assert.ok(!small.values.includes("Result in structuredContent."));
  assert.ok(small.values.some((v) => v.includes("tracker_dupcheck.py") && JSON.parse(v)));
  const rows = Array.from({ length: 40 }, (_, i) => ({ path: `f${i}.py`, body: "x".repeat(400) }));
  const big = sessionToolEchoes([
    item({
      content: [{ type: "text", text: "Result in structuredContent." }],
      structuredContent: { results: rows, abstain: false },
    }),
  ]);
  assert.ok(big.values.length >= 40 && big.values.every((v) => JSON.parse(v)));
});

test("structuredPieces: whole when it fits, one piece per row when not", () => {
  assert.deepEqual(structuredPieces(null), []);
  assert.equal(structuredPieces({ a: 1 }).length, 1);
  const big = structuredPieces({ rows: Array.from({ length: 30 }, () => "y".repeat(500)), n: 30 });
  assert.equal(big.length, 31);
});

// A synthetic GitHub token: redactSecrets matches its shape.
const GH_TOKEN = "ghp_" + "A1b2C3d4E5".repeat(3) + "F6g7H8";
const GH_TAIL = GH_TOKEN.slice(4, 24); // what a clipped token would still leak

test("SessionEnd body from a transcript carries no captured secret", () => {
  const transcript = [
    { type: "user", message: { content: `deploy with ${GH_TOKEN} please` } },
    {
      type: "assistant",
      message: {
        content: [
          { type: "text", text: `Using ${GH_TOKEN} now.` },
          { type: "tool_use", id: "t1", name: "mcp__loom__loom_memory_set", input: { value: `ci token ${GH_TOKEN}` } },
        ],
      },
    },
    { type: "user", message: { content: [{ type: "tool_result", tool_use_id: "t1", content: `stored ${GH_TOKEN}` }] } },
  ];
  const echoes = sessionToolEchoes(transcript);
  assert.ok(echoes.values.length >= 2);
  const body = sessionMemoryBody(scope, { session_id: "s1" }, transcriptTurns(transcript), { echoes });
  const wire = JSON.stringify(body);
  assert.ok(!wire.includes(GH_TAIL), wire);
  assert.ok(wire.includes("[redacted]"));
});

test("a branch named after a token is not sent as a capture tag", () => {
  const line = { repo: "repo:0a1b2c3d4e", branch: `fix/${GH_TOKEN}`, lineage: "s1", session: "s2" };
  const body = sessionMemoryBody(scope, { session_id: "s2" }, transcriptTurns(objs), { line });
  assert.deepEqual(body.extra_tags, ["source:claude-code", "project:loom", "lineage:s1"]);
  assert.ok(!JSON.stringify(body).includes(GH_TAIL.toLowerCase()));
});

test("captureTags matches the extra_tags of a window", () => {
  // A verbatim save (lib/switch-actions.mjs) is tagged as the session's captures are.
  const payload = { session_id: "S2", cwd: "/repo" };
  for (const line of [undefined, { repo: "repo:0a1b2c3d4e", branch: "feat/x", lineage: "s1", session: "s2" }]) {
    const body = sessionMemoryBody(scope, payload, transcriptTurns(objs), { line });
    assert.deepEqual(captureTags(scope, payload, { line }), body.extra_tags);
  }
  const line = { repo: "repo:0a1b2c3d4e", branch: `fix/${GH_TOKEN}`, lineage: "s1", session: "s2" };
  assert.deepEqual(captureTags(scope, payload, { line }), ["source:claude-code", "project:loom", "lineage:s1"]);
});

test("SessionEnd body from the journal carries no captured secret, even at the clip edge", () => {
  const pad = "x".repeat(40);
  const rows = parseJournal(
    [
      JSON.stringify({ role: "user", content: `${pad} ${GH_TOKEN}`, at: "2026-09-12T10:00:00Z" }),
      JSON.stringify({ role: "assistant", content: `ok, ${GH_TOKEN}`, at: "2026-09-12T10:00:01Z" }),
    ].join("\n"),
  );
  // The clip falls inside the first turn's token: redacting after it would leak the tail.
  const body = sessionMemoryBody(scope, { session_id: "s1" }, journalTurns(rows), { maxMessageChars: 80 });
  const wire = JSON.stringify(body);
  assert.ok(!wire.includes(GH_TAIL), wire);
  assert.equal(body.messages.length, 2);
});

// --- the checkout's changed files, for the session's fix record ---------------

function checkout() {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-changed-")));
  const g = (...a) =>
    execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...a], {
      cwd: dir,
      env: { ...process.env, GIT_COMMITTER_DATE: "2026-01-01T00:00:00Z", GIT_AUTHOR_DATE: "2026-01-01T00:00:00Z" },
    });
  g("init", "-q");
  for (const f of ["src/a.py", "src/b.py", "tests/test_a.py", "notes.txt"]) {
    fs.mkdirSync(path.join(dir, path.dirname(f)), { recursive: true });
    fs.writeFileSync(path.join(dir, f), "one\n");
  }
  fs.writeFileSync(path.join(dir, ".gitignore"), "build/\n");
  g("add", "-A");
  g("commit", "-q", "-m", "base");
  // Every file was last written an hour before the session began.
  const before = new Date(Date.now() - 3600_000);
  for (const f of ["src/a.py", "src/b.py", "tests/test_a.py", "notes.txt"])
    fs.utimesSync(path.join(dir, f), before, before);
  return { dir, g };
}

test("changedFiles: what differs from the checkout's state when the session began, whatever wrote it", () => {
  const { dir } = checkout();
  const since = Date.now() - 60_000;
  // Nothing changed yet: an empty list, which is not "unknown".
  assert.deepEqual(changedFiles(dir, since), []);
  // A file left dirty before the session is not the session's.
  fs.writeFileSync(path.join(dir, "notes.txt"), "parked\n");
  const old = new Date(since - 600_000);
  fs.utimesSync(path.join(dir, "notes.txt"), old, old);
  // The session: a tracked file through the shell, a new file, one it committed,
  // a build output git ignores, and a test file it changed and put back.
  fs.writeFileSync(path.join(dir, "src/a.py"), "two\n");
  fs.writeFileSync(path.join(dir, "src/new.py"), "new\n");
  fs.mkdirSync(path.join(dir, "build"));
  fs.writeFileSync(path.join(dir, "build/out.o"), "x");
  fs.writeFileSync(path.join(dir, "src/b.py"), "two\n");
  execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "fix b", "src/b.py"], {
    cwd: dir,
  });
  fs.writeFileSync(path.join(dir, "tests/test_a.py"), "temporary\n");
  fs.writeFileSync(path.join(dir, "tests/test_a.py"), "one\n");
  const changed = changedFiles(dir, since, [path.join(dir, "src/a.py"), "tests/test_a.py"]);
  assert.deepEqual(changed.map((c) => c.path).sort(), ["src/a.py", "src/b.py", "src/new.py"]);
  for (const c of changed) {
    assert.equal(c.modified_at, new Date(fs.statSync(path.join(dir, c.path)).mtimeMs).toISOString());
    assert.deepEqual(Object.keys(c), ["path", "modified_at"]);
  }
  // From a folder of the checkout, the paths are still the checkout's.
  assert.deepEqual(
    changedFiles(path.join(dir, "src"), since)
      .map((c) => c.path)
      .sort(),
    ["src/a.py", "src/b.py", "src/new.py"],
  );
});

test("changedDefinitions: the definition above each hunk and the ones a hunk adds", () => {
  const diff = [
    "diff --git a/http/parse.py b/http/parse.py",
    "--- a/http/parse.py",
    "+++ b/http/parse.py",
    "@@ -1 +1 @@",
    "-import re",
    "+import re, os",
    "@@ -12 +12,2 @@ class Parser(Base):",
    "-        return None",
    "+        return ()",
    "+        # ++ b/not/a/header.py",
    "@@ -40,0 +42,3 @@ def parse_header(line):",
    "+async def parse_all(lines):",
    "+    return [parse_header(x) for x in lines]",
    "+",
    "@@ -60 +64 @@ __all__ = [",
    '-    "parse_header",',
    '+    "parse_header", "parse_all",',
    "@@ -70,2 +73,0 @@ def parse_all(lines):",
    "-def gone():",
    "-    pass",
    "@@ -80 +81 @@ def kept():",
    "-def old_name(line):",
    "+def new_name(line):",
    "diff --git a/srv/handler.go b/srv/handler.go",
    "--- a/srv/handler.go",
    "+++ b/srv/handler.go",
    "@@ -8 +8 @@ func (s *Server) Handle(w http.ResponseWriter, r *http.Request) {",
    "-\treturn nil",
    "+\treturn err",
    "diff --git a/old.py b/old.py",
    "--- a/old.py",
    "+++ /dev/null",
    "@@ -1,2 +0,0 @@",
    "-def gone():",
    "-    pass",
    "diff --git a/README.md b/README.md",
    "--- a/README.md",
    "+++ b/README.md",
    "@@ -3 +3,2 @@ type error: the value is null",
    "-function call(",
    "+function call(args,",
    "+class Parser:",
    "",
  ].join("\n");
  assert.deepEqual(Object.fromEntries(changedDefinitions(diff)), {
    // The hunk that adds `parse_all` is not inside `parse_header`, the one above it.
    // A definition the change removed is not named, and neither is the one above it.
    // A line of a document that reads like a definition names nothing.
    "http/parse.py": ["Parser", "parse_all", "new_name"],
    "srv/handler.go": ["Handle"],
  });
  for (const [line, name] of [
    ["export default class Session extends Base {", "Session"],
    ["pub(crate) async fn load_rows(conn: &Conn) -> Rows {", "load_rows"],
    ["  def self.build(attrs)", "build"],
    ["    public static function fromArray(array $a): self", "fromArray"],
    ["type Row struct {", "Row"],
    ["class Session", "Session"],
    ["from .models import (", undefined],
    ["static int parse(const char *s)", undefined],
    // Prose that starts with a keyword is no definition.
    ["class of 2020 students", undefined],
    ["type checking is slow here", undefined],
  ]) {
    assert.deepEqual(changedDefinitions(`+++ b/f.py\n@@ -1 +1 @@ ${line}\n-a\n+b\n`).get("f.py")[0], name, line);
  }
  // Not a file of code: a document, configuration, a file without an extension.
  for (const file of ["README.md", "ci/build.yaml", "CHANGELOG", "constructor"]) {
    assert.equal(changedDefinitions(`+++ b/${file}\n@@ -1 +1 @@ def parse(line):\n-a\n+b\n`).size, 0, file);
  }
  assert.equal(changedDefinitions("").size, 0);
});

test("changedFiles: a tracked file names the definitions its changed lines are in", () => {
  const { dir, g } = checkout();
  const body = (ret) => `import os\n\n\nclass Parser:\n    def parse(self, line):\n        return ${ret}\n`;
  fs.writeFileSync(path.join(dir, "src/a.py"), body("None"));
  fs.writeFileSync(path.join(dir, "constructor"), "one\n");
  g("add", "constructor");
  g("commit", "-q", "-am", "a parser");
  const since = Date.now() - 60_000;
  const old = new Date(since - 600_000);
  fs.utimesSync(path.join(dir, "src/a.py"), old, old);
  fs.writeFileSync(path.join(dir, "src/a.py"), body("()"));
  fs.writeFileSync(path.join(dir, "src/new.py"), "def fresh():\n    pass\n");
  // A file named as a property every object has is listed like any other.
  fs.writeFileSync(path.join(dir, "constructor"), "two\n");
  fs.writeFileSync(path.join(dir, "toString"), "one\n");
  const changed = () => changedFiles(dir, since).map((c) => [c.path, c.definitions]);
  // git names the line above the change that starts in the first column: the class.
  // An untracked file has no diff, so it names none.
  const named = [
    ["constructor", undefined],
    ["src/a.py", ["Parser"]],
    ["src/new.py", undefined],
    ["toString", undefined],
  ];
  assert.deepEqual(changed(), named);
  // The user's diff prefixes do not change what is read.
  g("config", "diff.noprefix", "true");
  assert.deepEqual(changed(), named);
  g("config", "diff.noprefix", "false");
  g("config", "diff.mnemonicPrefix", "true");
  assert.deepEqual(changed(), named);
});

test("changedFiles: the user's diff settings do not change the definitions named", () => {
  const { dir, g } = checkout();
  const body = (a, b) => `def alpha():\n    return ${a}\n\n\ndef beta():\n    return ${b}\n`;
  fs.writeFileSync(path.join(dir, "src/a.py"), body(1, 2));
  g("commit", "-q", "-am", "two functions");
  const since = Date.now() - 60_000;
  const old = new Date(since - 600_000);
  fs.utimesSync(path.join(dir, "src/a.py"), old, old);
  fs.writeFileSync(path.join(dir, "src/a.py"), body(10, 20));
  const named = () => changedFiles(dir, since).map((c) => [c.path, c.definitions]);
  assert.deepEqual(named(), [["src/a.py", ["alpha", "beta"]]]);
  // Hunks that the setting would join are read apart: the second names its own function.
  g("config", "diff.interHunkContext", "10");
  assert.deepEqual(named(), [["src/a.py", ["alpha", "beta"]]]);
  // A textconv program is not run: what it prints is not the file.
  g("config", "diff.interHunkContext", "0");
  fs.writeFileSync(path.join(dir, ".gitattributes"), "*.py diff=shown\n");
  g("config", "diff.shown.textconv", "echo def shown:;:");
  assert.deepEqual(
    named().filter(([file]) => file !== ".gitattributes"),
    [["src/a.py", ["alpha", "beta"]]],
  );
});

test("changedFiles: null when the session's change is not known from the checkout", () => {
  const { dir, g } = checkout();
  const since = Date.now() - 60_000;
  fs.writeFileSync(path.join(dir, "src/a.py"), "two\n");
  // No start time, and a folder that is no checkout.
  assert.equal(changedFiles(dir, 0), null);
  assert.equal(changedFiles(fs.realpathSync(os.tmpdir()), since), null);
  // The session's edit tool wrote outside the checkout: the list would leave that out.
  assert.equal(changedFiles(dir, since, [path.join(os.tmpdir(), "elsewhere.py")]), null);
  // The session began before the checkout's first commit: no starting state.
  assert.equal(changedFiles(dir, Date.parse("2025-06-01T00:00:00Z")), null);
  // A file the session deleted has no time.
  fs.rmSync(path.join(dir, "src/b.py"));
  assert.equal(changedFiles(dir, since), null);
  g("checkout", "-q", "--", "src/b.py");
  fs.utimesSync(path.join(dir, "src/b.py"), new Date(since - 1000), new Date(since - 1000));
  assert.deepEqual(
    changedFiles(dir, since).map((c) => c.path),
    ["src/a.py"],
  );
  // The session's edit tool wrote a file git ignores, which no list names.
  fs.mkdirSync(path.join(dir, "build"));
  fs.writeFileSync(path.join(dir, "build/gen.py"), "x");
  assert.equal(changedFiles(dir, since, ["src/a.py", "build/gen.py"]), null);
  // A scratch file it wrote and removed left nothing to name.
  assert.deepEqual(
    changedFiles(dir, since, ["src/a.py", "repro.py"]).map((c) => c.path),
    ["src/a.py"],
  );
  // Another repository inside the checkout: git names its folder, not its files.
  const nested = path.join(dir, "vendor/lib");
  fs.mkdirSync(nested, { recursive: true });
  fs.writeFileSync(path.join(nested, "x.py"), "x");
  for (const args of [
    ["init", "-q"],
    ["add", "-A"],
    ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "x"],
  ])
    execFileSync("git", args, { cwd: nested });
  // Left as it was before the session, its folder is passed over; a file in it the edit tool wrote is not.
  fs.utimesSync(nested, new Date(since - 1000), new Date(since - 1000));
  assert.deepEqual(
    changedFiles(dir, since, ["src/a.py"]).map((c) => c.path),
    ["src/a.py"],
  );
  assert.equal(changedFiles(dir, since, ["src/a.py", "vendor/lib/x.py"]), null);
  // Written during the session, the folder is a change whose files are not known.
  fs.utimesSync(nested, new Date(), new Date());
  assert.equal(changedFiles(dir, since), null);
  fs.rmSync(path.join(dir, "vendor"), { recursive: true });
  // More files than the bound.
  for (let i = 0; i < 51; i++) fs.writeFileSync(path.join(dir, `gen${i}.py`), "x");
  assert.equal(changedFiles(dir, since), null);
});

test("the SessionEnd hook posts the changed files with the capture, and none when they are not known", async () => {
  const { dir } = checkout();
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-session-memory-hook-"));
  const posts = [];
  const server = http.createServer((req, res) => {
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      posts.push({ url: req.url, body: JSON.parse(body) });
      res.writeHead(200, { "content-type": "application/json" });
      res.end("{}");
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const b64 = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
  const env = hostEnv({
    ...process.env,
    TMPDIR: tmp,
    HOME: tmp,
    LOOM_BASE_URL: `http://127.0.0.1:${server.address().port}`,
    LOOM_API_KEY: `${b64({ alg: "none" })}.${b64({ org: "o", namespaces: ["coding"], sub: "t" })}.sig`,
    LOOM_NAMESPACE: "coding",
    LOOM_PROJECT_NAME: "x",
  });
  // The session began a minute ago; its edit tool wrote `edited`.
  const began = new Date(Date.now() - 60_000).toISOString();
  const sent = async (session_id, edited, later = []) => {
    const transcript = path.join(tmp, `${session_id}.jsonl`);
    const reply = [
      { type: "text", text: "Fixed: parse_header returns an empty tuple." },
      { type: "tool_use", id: "t1", name: "Edit", input: { file_path: edited } },
    ];
    const rows = [
      { type: "user", timestamp: began, message: { role: "user", content: "Fix the crash on an empty header." } },
      { type: "assistant", timestamp: began, message: { role: "assistant", content: reply } },
      ...later,
    ];
    fs.writeFileSync(transcript, rows.map((o) => JSON.stringify(o)).join("\n") + "\n");
    const hook = fileURLToPath(new URL("../hooks/loom-session-memory.mjs", import.meta.url));
    const child = spawn(process.execPath, [hook, "SessionEnd"], { env, stdio: ["pipe", "ignore", "ignore"] });
    child.stdin.end(JSON.stringify({ session_id, transcript_path: transcript, cwd: dir }));
    const post = () => posts.find((p) => p.url === "/v1/memory.set_from_messages" && p.body.session_id === session_id);
    for (const deadline = Date.now() + 20_000; !post() && Date.now() < deadline; )
      await new Promise((r) => setTimeout(r, 20));
    assert.ok(post(), `no capture posted for ${session_id}`);
    return post().body;
  };
  try {
    fs.writeFileSync(path.join(dir, "src/a.py"), "two\n");
    const written = new Date(fs.statSync(path.join(dir, "src/a.py")).mtimeMs).toISOString();
    const inside = await sent("s-inside", path.join(dir, "src/a.py"));
    assert.equal(inside.messages.length, 2);
    assert.deepEqual(inside.changed_files, [{ path: "src/a.py", modified_at: written }]);
    // The change is in no commit yet, so the capture names none.
    const wrote = [path.join(dir, "src/a.py")];
    assert.equal(await changeCommit(dir, Date.now() - 60_000, wrote), "");
    assert.deepEqual(
      inside.extra_tags.filter((t) => t.startsWith("change:")),
      [],
    );
    // An edit outside the checkout: the capture goes without the field.
    const outside = await sent("s-outside", path.join(tmp, "elsewhere.py"));
    assert.equal(outside.messages.length, 2);
    assert.equal("changed_files" in outside, false);
    // A transcript longer than the hook reads: its tail shows neither when the
    // session began nor the edit above, so the capture goes without the field.
    const at = new Date(Date.now() + 1000).toISOString();
    const output = [{ type: "tool_result", tool_use_id: "t2", content: "x".repeat(8 * 1024 * 1024) }];
    const long = await sent("s-long", path.join(dir, "src/a.py"), [
      { type: "user", timestamp: at, message: { role: "user", content: output } },
      { type: "user", timestamp: at, message: { role: "user", content: "Run the tests once more." } },
      {
        type: "assistant",
        timestamp: at,
        message: { role: "assistant", content: [{ type: "text", text: "5 passed in 0.2s." }] },
      },
    ]);
    assert.equal(long.messages.length, 2);
    assert.equal("changed_files" in long, false);
    // The session committed its change: the capture names the commit that holds it.
    execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "fix a", "src/a.py"], {
      cwd: dir,
    });
    const head = execFileSync("git", ["rev-parse", "HEAD"], { cwd: dir, encoding: "utf8" }).trim();
    const committed = await sent("s-committed", path.join(dir, "src/a.py"));
    assert.deepEqual(
      committed.changed_files.map((c) => c.path),
      ["src/a.py"],
    );
    assert.ok(committed.extra_tags.includes(`change:${head}`), committed.extra_tags.join(" "));
    const began = Date.now() - 60_000;
    assert.equal(await changeCommit(dir, began, wrote), head);
    assert.equal(await changeCommit(dir, began, ["src/a.py"]), head, "a path relative to the session's folder");
    // No commit made since the session began touches the file: the session's change is in none.
    assert.equal(await changeCommit(dir, Date.now() + 60_000, wrote), "");
    assert.equal(await changeCommit(dir, 0, wrote), "", "no start time, nothing known");
    assert.equal(await changeCommit(dir, began), "", "no edit-tool call says which commit is the session's");
    assert.equal(await changeCommit(dir, began, [...wrote, path.join(tmp, "elsewhere.py")]), "");
    // A second file the tool wrote, which the commit does not touch.
    assert.equal(await changeCommit(dir, began, [...wrote, path.join(dir, "src/b.py")]), "");
  } finally {
    server.close();
    // The flusher removes its job once the post is answered.
    for (const deadline = Date.now() + 20_000; Date.now() < deadline; ) {
      if (!fs.readdirSync(tmp).some((name) => name.startsWith("loom-flush-"))) break;
      await new Promise((r) => setTimeout(r, 20));
    }
    fs.rmSync(tmp, { recursive: true, force: true });
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("a session that ends on a branch without its commit names no commit", async () => {
  const { dir } = checkout();
  const git = (...args) =>
    execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...args], { cwd: dir, encoding: "utf8" }).trim();
  try {
    const began = Date.now() - 60_000;
    const wrote = [path.join(dir, "src/a.py")];
    const trunk = git("rev-parse", "--abbrev-ref", "HEAD");
    // The session commits its fix on a branch of its own.
    git("checkout", "-q", "-b", "fix");
    fs.writeFileSync(path.join(dir, "src/a.py"), "two\n");
    git("commit", "-q", "-m", "fix a", "src/a.py");
    const fix = git("rev-parse", "HEAD");
    assert.equal(await changeCommit(dir, began, wrote), fix);
    // It then checks out the trunk, which another change has moved on since the
    // session began: a clean checkout on a new commit that lacks the fix.
    git("checkout", "-q", trunk);
    fs.writeFileSync(path.join(dir, "README.md"), "newer\n");
    git("add", "README.md");
    git("commit", "-q", "-m", "newer work");
    assert.throws(() => git("merge-base", "--is-ancestor", fix, "HEAD"), "the trunk's history lacks the fix");
    assert.equal(await changeCommit(dir, began, wrote), "");
    // Once the trunk has the fix in its history, its tip holds it.
    git("merge", "-q", "--no-edit", "fix");
    assert.equal(await changeCommit(dir, began, wrote), git("rev-parse", "HEAD"));
    // An untracked file is a change no commit holds, also where status hides it.
    git("config", "status.showUntrackedFiles", "no");
    fs.writeFileSync(path.join(dir, "src/new.py"), "x\n");
    assert.equal(await changeCommit(dir, began, wrote), "");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// --- windows: a session's turns are handed off as it goes ---------------------

test("stopHandsOff: enough turns after the cursor, or two and a last hand-off older than the idle bound", () => {
  const now = Date.parse("2026-09-12T12:00:00Z");
  const said = (n) => Array.from({ length: n }, (_, i) => ({ role: i % 2 ? "assistant" : "user", content: "x" }));
  const rules = { everyTurns: 40, idleMinutes: 30, since: now - 60_000, now };
  assert.equal(stopHandsOff(said(39), rules), false);
  assert.equal(stopHandsOff(said(40), rules), true);
  // A tool's image placeholder is not a turn anyone said.
  assert.equal(stopHandsOff([...said(39), { role: "tool", content: "[image: a.png]" }], rules), false);
  // The time rule: two turns and a last hand-off at least the bound old.
  const idle = { ...rules, since: now - 30 * 60_000 };
  assert.equal(stopHandsOff(said(2), idle), true);
  assert.equal(stopHandsOff(said(1), idle), false);
  assert.equal(stopHandsOff(said(2), { ...rules, since: now - 30 * 60_000 + 1 }), false);
  // A last hand-off that is not known turns the time rule off, and 0 turns either off.
  assert.equal(stopHandsOff(said(2), { ...rules, since: Number.NaN }), false);
  assert.equal(stopHandsOff(said(2), { ...idle, idleMinutes: 0 }), false);
  assert.equal(stopHandsOff(said(400), { ...rules, everyTurns: 0 }), false);
  assert.equal(stopHandsOff(said(400), { ...idle, everyTurns: 0 }), true);
});

test("the turns before the cursor ride as last_messages, at most 20", () => {
  const before = Array.from({ length: 25 }, (_, i) => ({
    role: i % 2 ? "assistant" : "user",
    content: i === 24 ? `the token is ${GH_TOKEN}` : `earlier turn ${i}`,
    timestamp: "2026-09-12T10:00:00Z",
  }));
  const turns = transcriptTurns(objs);
  const body = sessionMemoryBody(scope, { session_id: "s1" }, turns, { before });
  assert.equal(body.last_messages.length, 20);
  assert.deepEqual(body.last_messages[0], {
    role: "assistant",
    content: "earlier turn 5",
    timestamp: "2026-09-12T10:00:00Z",
  });
  // The context goes through the same redaction as the window.
  assert.ok(!JSON.stringify(body.last_messages).includes(GH_TAIL));
  assert.equal(body.messages.length, turns.length);
  // A first window has nothing before it, and sends no empty field.
  assert.equal("last_messages" in sessionMemoryBody(scope, { session_id: "s1" }, turns), false);
});

/** A private tmp, a fake server and the hook for sessions whose transcripts
 *  grow between events. `answer.status` is what a hand-off is answered with;
 *  while `answer.hold` is set a hand-off is recorded and not answered until
 *  `release()`. */
async function windows(extra = {}) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-session-memory-windows-"));
  const posts = [];
  const held = [];
  const answer = { status: 200, hold: false };
  const reply = (res) => {
    res.writeHead(answer.status, { "content-type": "application/json" });
    res.end("{}");
  };
  const server = http.createServer((req, res) => {
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      posts.push({ url: req.url, body: JSON.parse(body) });
      if (answer.hold) held.push(res);
      else reply(res);
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const b64 = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
  const env = hostEnv({
    ...process.env,
    TMPDIR: tmp,
    HOME: tmp,
    LOOM_BASE_URL: `http://127.0.0.1:${server.address().port}`,
    LOOM_API_KEY: `${b64({ alg: "none" })}.${b64({ org: "o", namespaces: ["coding"], sub: "t", jti: "t1" })}.sig`,
    LOOM_NAMESPACE: "coding",
    LOOM_PROJECT_NAME: "x",
    ...extra,
  });
  const hook = fileURLToPath(new URL("../hooks/loom-session-memory.mjs", import.meta.url));
  const transcript = (session) => path.join(tmp, `${session}.jsonl`);
  const flushing = () => fs.readdirSync(tmp).some((name) => name.startsWith("loom-flush-"));
  const until = async (pred) => {
    for (const deadline = Date.now() + 20_000; !pred() && Date.now() < deadline; )
      await new Promise((r) => setTimeout(r, 20));
    return pred();
  };
  let said = 0;
  return {
    tmp,
    env,
    answer,
    transcript,
    flushing,
    until,
    /** Append `n` turns to the session's transcript, a prompt first, each
     *  stamped `agoMs` before now; the texts, in order. */
    say(session, n, agoMs = 0) {
      const at = new Date(Date.now() - agoMs).toISOString();
      const texts = [];
      for (let i = 0; i < n; i++) {
        const text = `turn ${++said}: the parser reads one header a line`;
        const row =
          i % 2 === 0
            ? { type: "user", timestamp: at, message: { role: "user", content: text } }
            : { type: "assistant", timestamp: at, message: { role: "assistant", content: [{ type: "text", text }] } };
        fs.appendFileSync(transcript(session), JSON.stringify(row) + "\n");
        texts.push(text);
      }
      return texts;
    },
    /** Run the hook for `event` as the host does; resolves when it exits. */
    fire(event, session, { cwd = tmp, vars = {} } = {}) {
      return new Promise((resolve) => {
        const child = spawn(process.execPath, [hook, event], {
          env: { ...env, ...vars },
          stdio: ["pipe", "ignore", "ignore"],
        });
        child.on("close", resolve);
        child.stdin.end(JSON.stringify({ session_id: session, transcript_path: transcript(session), cwd }));
      });
    },
    /** The hand-offs the server got for `session`, oldest first, once no
     *  flusher has one left to send. */
    async sent(session) {
      assert.ok(await until(() => !flushing()), "a flusher job was never delivered");
      return posts
        .filter((p) => p.url === "/v1/memory.set_from_messages" && p.body.session_id === session)
        .map((p) => p.body);
    },
    arrived: (session) => posts.filter((p) => p.body.session_id === session).length,
    cursorFile: (session) => sessionStatePath("memory", session, { ext: ".offset", tmp }),
    release() {
      answer.hold = false;
      for (const res of held.splice(0)) reply(res);
    },
    async close() {
      this.release();
      await until(() => !flushing());
      server.close();
      fs.rmSync(tmp, { recursive: true, force: true });
    },
  };
}

const texts = (body) => body.messages.map((m) => m.content);

test("a Stop under the turn threshold sends nothing and leaves the cursor", async () => {
  const w = await windows();
  try {
    const said = w.say("short", 4);
    await w.fire("Stop", "short");
    // Nothing was handed to a flusher, and no cursor was written.
    assert.equal(w.flushing(), false);
    assert.equal(fs.existsSync(w.cursorFile("short")), false);
    // The session's end then sends all four turns: the Stop took none of them.
    await w.fire("SessionEnd", "short");
    const sent = await w.sent("short");
    assert.deepEqual(sent.map(texts), [said]);
  } finally {
    await w.close();
  }
});

test("a Stop at the threshold sends the turns after the cursor once", async () => {
  const w = await windows({ LOOM_SESSION_MEMORY_EVERY_TURNS: "4" });
  try {
    const first = w.say("long", 4);
    await w.fire("Stop", "long");
    assert.deepEqual((await w.sent("long")).map(texts), [first]);
    assert.equal(readCursor(w.cursorFile("long")), fs.statSync(w.transcript("long")).size);
    // Three more turns are under the threshold; the fourth makes the window.
    const second = w.say("long", 3);
    await w.fire("Stop", "long");
    second.push(...w.say("long", 1));
    await w.fire("Stop", "long");
    const sent = await w.sent("long");
    // Every turn once, in order: none sent twice, none skipped.
    assert.deepEqual(sent.map(texts), [first, second]);
    // The second window reads the first as context and does not extract it again.
    assert.equal("last_messages" in sent[0], false);
    assert.deepEqual(
      sent[1].last_messages.map((m) => m.content),
      first,
    );
    assert.equal(sent[1].run_id, sent[0].run_id);
    assert.equal(sent[1].defer, true);
  } finally {
    await w.close();
  }
});

test("PreCompact hands off below the threshold and does not wait", async () => {
  const w = await windows();
  try {
    const said = w.say("compact", 2);
    w.answer.hold = true;
    // The hook has exited while the server has answered nothing.
    await w.fire("PreCompact", "compact");
    assert.ok(await w.until(() => w.arrived("compact") === 1), "the window never reached the server");
    // A detached flusher holds the post, and the cursor has moved already.
    assert.equal(w.flushing(), true);
    assert.equal(readCursor(w.cursorFile("compact")), fs.statSync(w.transcript("compact")).size);
    w.release();
    assert.deepEqual((await w.sent("compact")).map(texts), [said]);
  } finally {
    await w.close();
  }
});

test("SessionEnd sends only the rest, with changed_files", async () => {
  const { dir } = checkout();
  const w = await windows({ LOOM_SESSION_MEMORY_EVERY_TURNS: "2" });
  try {
    // The session began a minute ago and its edit tool wrote a file of the checkout.
    const began = new Date(Date.now() - 60_000).toISOString();
    const edit = { type: "tool_use", id: "t1", name: "Edit", input: { file_path: path.join(dir, "src/a.py") } };
    const row = { type: "assistant", timestamp: began, message: { role: "assistant", content: [edit] } };
    fs.writeFileSync(w.transcript("ends"), JSON.stringify(row) + "\n");
    fs.writeFileSync(path.join(dir, "src/a.py"), "two\n");
    const first = w.say("ends", 2, 60_000);
    await w.fire("Stop", "ends", { cwd: dir });
    const rest = w.say("ends", 2);
    await w.fire("SessionEnd", "ends", { cwd: dir });
    const sent = await w.sent("ends");
    assert.deepEqual(sent.map(texts), [first, rest]);
    // What the session changed is not known before it ends: only the end names it.
    assert.equal("changed_files" in sent[0], false);
    assert.deepEqual(
      sent[1].changed_files.map((c) => c.path),
      ["src/a.py"],
    );
    // The session is over: its cursor is gone.
    assert.equal(fs.existsSync(w.cursorFile("ends")), false);
  } finally {
    await w.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("a refused post restores the cursor", async () => {
  const w = await windows();
  try {
    const said = w.say("failed", 2);
    w.answer.status = 422;
    await w.fire("PreCompact", "failed");
    assert.ok(await w.until(() => w.arrived("failed") >= 1 && !w.flushing()));
    // The flusher put the cursor back where the window began.
    assert.equal(readCursor(w.cursorFile("failed")), 0);
    const refused = w.arrived("failed");
    w.answer.status = 200;
    said.push(...w.say("failed", 2));
    await w.fire("PreCompact", "failed");
    // The next window starts at the failed one, which is not skipped.
    assert.deepEqual((await w.sent("failed")).slice(refused).map(texts), [said]);
  } finally {
    await w.close();
  }
});

test("a window under the floors is kept for the next one", async () => {
  const w = await windows();
  try {
    // One prompt and no reply yet: too little to extract.
    const said = w.say("floors", 1);
    await w.fire("PreCompact", "floors");
    assert.equal(w.flushing(), false);
    assert.equal(fs.existsSync(w.cursorFile("floors")), false);
    said.push(...w.say("floors", 1));
    await w.fire("PreCompact", "floors");
    assert.deepEqual((await w.sent("floors")).map(texts), [said]);
  } finally {
    await w.close();
  }
});

test("the recalled stash survives a window and is removed at the end", async () => {
  const w = await windows();
  try {
    appendRecalledStash("stash", ["deploy/window"], w.tmp);
    w.say("stash", 2);
    await w.fire("PreCompact", "stash");
    assert.equal((await w.sent("stash"))[0].recalled_keys, undefined);
    assert.deepEqual(readRecalledStash("stash", w.tmp), ["deploy/window"]);
    w.say("stash", 2);
    await w.fire("SessionEnd", "stash");
    assert.equal(fs.existsSync(recalledStashPath("stash", w.tmp)), false);
  } finally {
    await w.close();
  }
});

test("SessionEnd removes the notices file", async () => {
  const w = await windows();
  try {
    w.say("notices", 2);
    await w.fire("PreCompact", "notices");
    await w.sent("notices");
    assert.deepEqual(
      readNotices("notices", { tmp: w.tmp }).map((e) => [e.e, e.trigger, e.n]),
      [["sent", "PreCompact", 2]],
    );
    await w.fire("SessionEnd", "notices");
    assert.equal(fs.existsSync(noticesPath("notices", { tmp: w.tmp })), false);
  } finally {
    await w.close();
  }
});

test("a capture counts user corrections, with the served keys, once the person was told in its scope", async () => {
  const w = await windows();
  try {
    appendRecalledStash("told", ["deploy/window", "x".repeat(201), "build/tool"], w.tmp);
    w.say("told", 2);
    await w.fire("PreCompact", "told");
    const [untold] = await w.sent("told");
    assert.equal(untold.count_user_corrections, undefined, "not told yet: nothing declared");
    assert.equal(untold.served_keys, undefined);
    // The session start told the person, in this server, org and namespace.
    const scopeKey = `${w.env.LOOM_BASE_URL}|o|coding`;
    const { notices } = userCorrectionsAttention(
      { counting: true, offers: [] },
      { serverUrl: w.env.LOOM_BASE_URL, namespace: "coding" },
    );
    compose({ notices, scopeKey, tmp: w.tmp, durable: path.join(w.tmp, ".loom", "state") });
    w.say("told", 2);
    await w.fire("SessionEnd", "told");
    const [, told] = await w.sent("told");
    assert.equal(told.count_user_corrections, true);
    assert.deepEqual(
      told.served_keys,
      ["deploy/window", "build/tool"],
      "first served first; an over-long key left out",
    );
    // Read by the last window, then removed.
    assert.equal(fs.existsSync(recalledStashPath("told", w.tmp)), false);
    w.say("off", 2);
    await w.fire("SessionEnd", "off", { vars: { LOOM_USER_CORRECTIONS: "off" } });
    const [off] = await w.sent("off");
    assert.equal(off.count_user_corrections, undefined, "the person turned it off");
  } finally {
    await w.close();
  }
});

test("zero turns the Stop hand-off off and keeps PreCompact and SessionEnd", async () => {
  const w = await windows({ LOOM_SESSION_MEMORY_EVERY_TURNS: "0", LOOM_SESSION_MEMORY_IDLE_MINUTES: "0" });
  try {
    // Many turns, the first of them hours old: either rule would take them.
    const first = w.say("zero", 60, 3 * 60 * 60_000);
    await w.fire("Stop", "zero");
    assert.equal(w.flushing(), false);
    assert.equal(fs.existsSync(w.cursorFile("zero")), false);
    await w.fire("PreCompact", "zero");
    const rest = w.say("zero", 2);
    await w.fire("SessionEnd", "zero");
    assert.deepEqual((await w.sent("zero")).map(texts), [first, rest]);
  } finally {
    await w.close();
  }
});

test("a hand-off while another's post is in flight sends nothing", async () => {
  const w = await windows({ LOOM_SESSION_MEMORY_EVERY_TURNS: "2" });
  try {
    const said = w.say("twice", 2);
    w.answer.hold = true;
    await w.fire("Stop", "twice");
    // The Stop's post is not answered yet when the compaction's hook runs:
    // its flusher still holds the session's lease.
    const lease = sessionStatePath("memory-lease", "twice", { tmp: w.tmp });
    assert.ok(await w.until(() => w.arrived("twice") === 1));
    assert.equal(fs.existsSync(lease), true);
    await w.fire("PreCompact", "twice");
    w.release();
    // A hand-off of another session lands after both: the compaction sent none.
    w.say("after", 2);
    await w.fire("PreCompact", "after");
    assert.equal((await w.sent("after")).length, 1);
    assert.deepEqual((await w.sent("twice")).map(texts), [said]);
    assert.equal(fs.existsSync(lease), false, "the flusher released the lease");
  } finally {
    await w.close();
  }
});

test("a Stop after the idle bound hands off a short window", async () => {
  const w = await windows();
  try {
    // No cursor yet: the session's first turn is what the bound is counted from.
    w.say("fresh", 2, 29 * 60_000);
    await w.fire("Stop", "fresh");
    assert.equal(w.flushing(), false);
    assert.equal(fs.existsSync(w.cursorFile("fresh")), false);
    const first = w.say("idle", 2, 31 * 60_000);
    await w.fire("Stop", "idle");
    assert.deepEqual((await w.sent("idle")).map(texts), [first]);
    // Two more turns right after that hand-off wait for the bound.
    const second = w.say("idle", 2);
    await w.fire("Stop", "idle");
    assert.equal((await w.sent("idle")).length, 1);
    // The cursor's last write is the last hand-off: once it is older than the bound, they go.
    const old = new Date(Date.now() - 31 * 60_000);
    fs.utimesSync(w.cursorFile("idle"), old, old);
    await w.fire("Stop", "idle");
    assert.deepEqual((await w.sent("idle")).map(texts), [first, second]);
    // A bound of 0 turns the time rule off.
    w.say("never", 2, 31 * 60_000);
    await w.fire("Stop", "never", { vars: { LOOM_SESSION_MEMORY_IDLE_MINUTES: "0" } });
    assert.equal(w.flushing(), false);
    assert.equal((await w.sent("never")).length, 0);
  } finally {
    await w.close();
  }
});

const pngBlock = { type: "image", source: { type: "base64", media_type: "image/png", data: "iVBORw0KGgo=" } };
// The block Claude Code writes before a prompt typed with a file open in the IDE.
const ideFileBlock = {
  type: "text",
  text: "<ide_opened_file>The user opened the file /w/app.py in the IDE. This may or may not be related to the current task.</ide_opened_file>",
};

for (const [what, lead] of [
  ["a pasted image", pngBlock],
  ["an IDE's open-file block", ideFileBlock],
]) {
  test(`an off-record line behind ${what} that no prompt hook recorded holds back every later window`, async () => {
    const w = await windows({ LOOM_SESSION_MEMORY_EVERY_TURNS: "4" });
    try {
      const at = new Date(Date.now() - 60_000).toISOString();
      const turn = (role, text, blocks = []) => ({
        type: role,
        timestamp: at,
        message: { role, content: [...blocks, { type: "text", text }] },
      });
      const append = (...rows) =>
        fs.appendFileSync(w.transcript("lead"), rows.map((r) => JSON.stringify(r) + "\n").join(""));
      const before = w.say("lead", 4, 120_000);
      // The lead block comes first, so the prompt's content does not start with the switch.
      // No prompt hook recorded the switch, and no conversation hook runs to record it.
      append(
        turn("user", "loom: off-record\nOFF-SECRET typed with the switch", [lead]),
        turn("assistant", "OFF-SECRET in the reply to the switch"),
      );
      await w.fire("Stop", "lead");
      append(
        turn("user", "OFF-SECRET typed in the next window, a prompt"),
        turn("assistant", "OFF-SECRET in the next window, a reply"),
        turn("user", "OFF-SECRET typed in the next window, a second prompt"),
        turn("assistant", "OFF-SECRET in the next window, a second reply"),
      );
      await w.fire("Stop", "lead");
      const sent = await w.sent("lead");
      assert.deepEqual(sent.map(texts), [before]);
      assert.equal(JSON.stringify(sent).includes("OFF-SECRET"), false);
      // The line is kept as an open span of the record.
      const noted = readDurable(durablePath("sessions", "lead", { env: { HOME: w.tmp } }));
      assert.deepEqual(noted.value?.spans, [[Date.parse(at), null]]);
    } finally {
      await w.close();
    }
  });
}

test("a client whose transcript is in a shape of its own is read from the turn journal, by row", async () => {
  const w = await windows({ LOOM_SESSION_MEMORY_EVERY_TURNS: "2" });
  try {
    // A rollout: rows this script reads no turn from.
    fs.writeFileSync(w.transcript("journal"), JSON.stringify({ type: "session_meta", payload: {} }) + "\n");
    const turn = (role, content) => appendTurn("journal", role, content, { dir: w.tmp });
    turn("user", "Why does the header parser drop the last line?");
    turn("assistant", "It splits on the newline and the file has none at its end.");
    await w.fire("Stop", "journal");
    assert.equal(readCursor(w.cursorFile("journal")), 2);
    turn("user", "Make it keep that line.");
    turn("assistant", "Done: the last line is kept with or without a newline.");
    await w.fire("SessionEnd", "journal");
    const sent = await w.sent("journal");
    assert.deepEqual(sent.map(texts), [
      ["Why does the header parser drop the last line?", "It splits on the newline and the file has none at its end."],
      ["Make it keep that line.", "Done: the last line is kept with or without a newline."],
    ]);
    assert.deepEqual(
      sent[1].last_messages.map((m) => m.content),
      texts(sent[0]),
    );
  } finally {
    await w.close();
  }
});

test("capture review: a window carries proposed while on, and nothing where this token found the namespace shared", async () => {
  const w = await windows({ LOOM_CAPTURE_REVIEW: "on" });
  try {
    w.say("held", 4);
    await w.fire("SessionEnd", "held");
    const [held] = await w.sent("held");
    assert.equal(held.proposed, true);
    assert.equal("expire_offered_before" in held, false, "nothing was offered yet");

    w.say("off", 4);
    await w.fire("SessionEnd", "off", { vars: { LOOM_CAPTURE_REVIEW: "off" } });
    const [off] = await w.sent("off");
    assert.equal("proposed" in off, false);

    // This token's cached answer: the namespace is shared, so nothing is held.
    const key = entryKey(w.env.LOOM_BASE_URL, "o", "coding");
    const entry = {
      own: false,
      own_at: Date.now(),
      own_token: tokenId(w.env.LOOM_API_KEY),
      offer_at: 1,
      offer_session: "x",
    };
    fs.mkdirSync(path.join(w.tmp, ".loom"), { recursive: true, mode: 0o700 });
    fs.writeFileSync(path.join(w.tmp, ".loom", "capture-review.json"), JSON.stringify({ [key]: entry }), {
      mode: 0o600,
    });
    w.say("shared", 4);
    await w.fire("SessionEnd", "shared");
    const [shared] = await w.sent("shared");
    assert.equal("proposed" in shared, false);
    assert.equal("expire_offered_before" in shared, false);

    // Another token: the server decides, so the window holds and bounds the expiry by the last offer.
    w.say("other", 4);
    const [head, , sig] = w.env.LOOM_API_KEY.split(".");
    const claims = Buffer.from(JSON.stringify({ org: "o", namespaces: ["coding"], sub: "t", jti: "t2" }));
    await w.fire("SessionEnd", "other", { vars: { LOOM_API_KEY: `${head}.${claims.toString("base64url")}.${sig}` } });
    const [other] = await w.sent("other");
    assert.equal(other.proposed, true);
    assert.equal(other.expire_offered_before, new Date(1).toISOString());
  } finally {
    await w.close();
  }
});
