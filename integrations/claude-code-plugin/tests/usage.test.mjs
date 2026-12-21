import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { parseLines } from "../lib/transcript.mjs";
import { extractTurns, recordBody } from "../lib/usage.mjs";
import { hostEnv } from "./host-env.mjs";

const LINE = (id, extra = {}) =>
  JSON.stringify({
    type: "assistant",
    uuid: `u-${id}`,
    timestamp: "2026-09-11T17:00:00.000Z",
    isSidechain: false,
    message: {
      id,
      model: "claude-fable-5-1",
      usage: {
        input_tokens: 2,
        cache_creation_input_tokens: 16146,
        cache_read_input_tokens: 29592,
        output_tokens: 292,
        cache_creation: { ephemeral_1h_input_tokens: 16146, ephemeral_5m_input_tokens: 0 },
      },
    },
    ...extra,
  });

test("extractTurns dedupes by message id, skips sidechains and non-assistant, splits cache writes by TTL", () => {
  const objs = parseLines(
    [
      LINE("m1"),
      LINE("m1"), // streamed twice
      LINE("m2", { isSidechain: true }), // subagent: skipped
      JSON.stringify({ type: "user", message: { content: "hi" } }),
      JSON.stringify({ type: "assistant", message: { id: "m3", model: "claude-opus-5" } }), // no usage: not a row
      LINE("m4"),
    ].join("\n"),
  );
  const { turns, next } = extractTurns(objs);
  assert.deepEqual(
    turns.map((t) => t.message_id),
    ["m1", "m4"],
  );
  assert.equal(turns[0].cache_creation_1h_tokens, 16146);
  assert.equal(turns[0].cache_creation_5m_tokens, 0);
  assert.equal(turns[0].cache_read_tokens, 29592);
  assert.equal(turns[0].output_tokens, 292);
  assert.equal(turns[0].turn_at, "2026-09-11T17:00:00.000Z");
  assert.ok(next.has("m1") && next.has("m4") && !next.has("m2"));
  const again = extractTurns(objs, next);
  assert.equal(again.turns.length, 0, "already posted turns are not re-sent");
});

test("missing TTL split treats the whole write as 5-minute", () => {
  const o = {
    type: "assistant",
    message: {
      id: "x",
      model: "claude-sonnet-5",
      usage: { input_tokens: 10, cache_creation_input_tokens: 500, cache_read_input_tokens: 0, output_tokens: 5 },
    },
  };
  const { turns } = extractTurns([o]);
  assert.equal(turns[0].cache_creation_5m_tokens, 500);
  assert.equal(turns[0].cache_creation_1h_tokens, 0);
});

test("recordBody carries the identity tuple and the consumer", () => {
  const b = recordBody({ org: "o", namespace: "n", agent: "claude" }, "s1", [{ message_id: "m" }]);
  assert.equal(b.org, "o");
  assert.equal(b.session_id, "s1");
  assert.equal(b.agent, "claude");
  assert.equal(b.user_id, "-");
  assert.equal(b.consumer, "claude-code");
  assert.equal(b.turns.length, 1);
});

for (const usage of [
  {},
  { input_tokens: 9 },
  { output_tokens: 2 },
  { input_tokens: -1, output_tokens: 2 },
  { input_tokens: 1.5, output_tokens: 2 },
  { input_tokens: "9", output_tokens: 2 },
]) {
  test(`input or output tokens missing or not a count is not a usage row: ${JSON.stringify(usage)}`, () => {
    const { turns, next } = extractTurns([{ type: "assistant", message: { id: "unknown", model: "model", usage } }]);
    assert.deepEqual(turns, []);
    assert.equal(next.has("unknown"), false);
  });
}

test("measured zero token counts are a usage row", () => {
  const { turns, next } = extractTurns([
    {
      type: "assistant",
      message: { id: "zero", model: "model", usage: { input_tokens: 0, output_tokens: 0 } },
    },
  ]);
  assert.equal(turns.length, 1);
  assert.equal(turns[0].input_tokens, 0);
  assert.equal(turns[0].output_tokens, 0);
  assert.equal(next.has("zero"), true);
});

test("an incomplete usage record does not hide a later measured record", () => {
  const message = { id: "eventual", model: "model" };
  const { turns } = extractTurns([
    { type: "assistant", message: { ...message, usage: {} } },
    { type: "assistant", message: { ...message, usage: { input_tokens: 9, output_tokens: 2 } } },
  ]);
  assert.equal(turns.length, 1);
  assert.equal(turns[0].input_tokens, 9);
  assert.equal(turns[0].output_tokens, 2);
});

test("an incomplete record stays unposted until a later Stop reads the measured one", () => {
  const message = { id: "eventual", model: "model" };
  const first = extractTurns([{ type: "assistant", message: { ...message, usage: { input_tokens: 9 } } }]);
  assert.deepEqual(first.turns, []);
  const second = extractTurns(
    [{ type: "assistant", message: { ...message, usage: { input_tokens: 9, output_tokens: 2 } } }],
    first.next,
  );
  assert.equal(second.turns.length, 1);
  assert.equal(second.turns[0].output_tokens, 2);
});

const PROMPT = (extra = {}) => ({ type: "user", message: { content: "fix the export job" }, ...extra });
const TURN = (id, extra = {}) => JSON.parse(LINE(id, extra));
const promptIds = (turns) => turns.map((t) => [t.message_id, t.prompt_id]);

test("each turn takes the prompt id of the prompt row before it", () => {
  const { turns } = extractTurns(
    [PROMPT({ promptId: "p-1" }), TURN("m1"), TURN("m2"), PROMPT({ promptId: "p-2" }), TURN("m3")],
    new Set(),
    { promptId: "p-stop" },
  );
  assert.deepEqual(promptIds(turns), [
    ["m1", "p-1"],
    ["m2", "p-1"],
    ["m3", "p-2"],
  ]);
});

test("without ids on prompt rows, only turns after the last prompt row take the Stop payload's id", () => {
  const { turns } = extractTurns([TURN("m0"), PROMPT(), TURN("m1"), PROMPT(), TURN("m2"), TURN("m3")], new Set(), {
    promptId: "p-stop",
  });
  assert.deepEqual(promptIds(turns), [
    ["m0", undefined],
    ["m1", undefined],
    ["m2", "p-stop"],
    ["m3", "p-stop"],
  ]);
  assert.equal("prompt_id" in turns[0], false, "a turn with no known prompt sends no field");
  // A tail with no prompt row is all the current prompt's.
  assert.deepEqual(promptIds(extractTurns([TURN("m4")], new Set(), { promptId: "p-stop" }).turns), [["m4", "p-stop"]]);
});

test("a malformed prompt id is not sent", () => {
  const { turns } = extractTurns([PROMPT({ promptId: "a b" }), TURN("m1"), TURN("m2", { promptId: 7 })], new Set(), {
    promptId: "a b",
  });
  assert.deepEqual(promptIds(turns), [
    ["m1", undefined],
    ["m2", undefined],
  ]);
});

const SUMMARY = (extra = {}) => ({
  type: "user",
  isCompactSummary: true,
  message: { content: "This session is being continued from an earlier conversation." },
  ...extra,
});

test("sidechain, meta, compaction summary and tool result rows never set the current prompt", () => {
  const { turns } = extractTurns(
    [
      PROMPT({ promptId: "p-1" }),
      PROMPT({ promptId: "p-side", isSidechain: true }),
      PROMPT({ promptId: "p-meta", isMeta: true }),
      SUMMARY({ promptId: "p-summary" }),
      { type: "user", promptId: "p-tool", message: { content: [{ type: "tool_result", content: "ok" }] } },
      TURN("m1"),
    ],
    new Set(),
    { promptId: "p-stop" },
  );
  assert.deepEqual(promptIds(turns), [["m1", "p-1"]]);
});

test("a compaction summary inside one prompt leaves the turns before it on the Stop payload's id", () => {
  const { turns } = extractTurns([PROMPT(), TURN("m1"), SUMMARY(), TURN("m2")], new Set(), { promptId: "p-stop" });
  assert.deepEqual(promptIds(turns), [
    ["m1", "p-stop"],
    ["m2", "p-stop"],
  ]);
});

test("a turn's own prompt id wins, and a turn already posted is still skipped", () => {
  const { turns } = extractTurns(
    [PROMPT({ promptId: "p-1" }), TURN("m1"), TURN("m2", { prompt_id: "p-own" })],
    new Set(["m1"]),
    { promptId: "p-stop" },
  );
  assert.deepEqual(promptIds(turns), [["m2", "p-own"]]);
});

const HOOK = fileURLToPath(new URL("../hooks/loom-usage.mjs", import.meta.url));
const STOP = fileURLToPath(new URL("./fixtures/hook-payloads/claude-code/stop.json", import.meta.url));
const claims = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
const TOKEN = `${claims({ alg: "none" })}.${claims({ org: "acme", namespaces: ["dev"], sub: "dev" })}.sig`;

/** The requests (url and body) the usage hook sends for the Stop fixture over `transcript`. */
async function stopPosts(t, transcript) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-usage-hook-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const transcriptPath = path.join(dir, "transcript.jsonl");
  fs.writeFileSync(transcriptPath, transcript.map((o) => JSON.stringify(o)).join("\n"));
  const payload = { ...JSON.parse(fs.readFileSync(STOP, "utf8")), cwd: dir, transcript_path: transcriptPath };
  const posts = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      posts.push({ url: req.url, body: JSON.parse(raw) });
      res.writeHead(200, { "content-type": "application/json" });
      res.end("{}");
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  t.after(() => {
    server.closeAllConnections();
    server.close();
  });
  const url = `http://127.0.0.1:${server.address().port}`;
  const env = hostEnv({ PATH: process.env.PATH, HOME: dir, TMPDIR: dir, LOOM_BASE_URL: url, LOOM_API_KEY: TOKEN });
  const child = spawn(process.execPath, [HOOK], { cwd: dir, env });
  await new Promise((r) => {
    child.on("close", r);
    child.stdin.end(JSON.stringify(payload));
  });
  return posts;
}

test("the Stop hook posts the payload's prompt id on the turns after the last prompt row", async (t) => {
  const posts = await stopPosts(t, [PROMPT(), TURN("m0"), PROMPT(), TURN("m1"), TURN("m2")]);
  assert.deepEqual(
    posts.map((p) => p.url),
    ["/v1/cost.record_turns"],
  );
  // m0 answered an earlier prompt, whose Stop did not post it.
  assert.deepEqual(promptIds(posts[0].body.turns), [
    ["m0", undefined],
    ["m1", "5d1f0c2a-p001"],
    ["m2", "5d1f0c2a-p001"],
  ]);
});
