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
  completeLines,
  parseLines,
  readAllLines,
  readHeadTail,
  readLinesFrom,
  readRange,
  readTail,
} from "../lib/transcript.mjs";
import { repoIdentity } from "../lib/loom-client.mjs";
import { durablePath, readDurable, writeDurable } from "../lib/durable-state.mjs";
import { newRecord } from "../lib/session-lineage.mjs";
import { restKey } from "../lib/session-switches.mjs";
import { hostEnv } from "./host-env.mjs";

const tmpFile = (text) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-transcript-"));
  const file = path.join(dir, "t.jsonl");
  fs.writeFileSync(file, text);
  return file;
};

test("readAllLines reads every object, and nothing past the cap", () => {
  const f = tmpFile('{"type":"assistant"}\nnot json\n\n{"type":"user"}\n');
  assert.deepEqual(readAllLines(f), [{ type: "assistant" }, { type: "user" }]);
  assert.deepEqual(readAllLines(f, 10), [], "over the cap");
  assert.deepEqual(readAllLines(path.join(path.dirname(f), "none.jsonl")), []);
  assert.deepEqual(readAllLines(""), []);
});

test("parseLines tolerates partial and foreign lines", () => {
  assert.equal(parseLines(`{"a":1}\n{broken\n\n{"b":2}\n`).length, 2);
  assert.deepEqual(parseLines(undefined), []);
});

test("completeLines leaves out a last line without its newline, and a partial head on request", () => {
  const buf = Buffer.from("aa\nbbb\ncc");
  assert.deepEqual(completeLines(buf, 100), [
    { text: "aa", start: 100, end: 103 },
    { text: "bbb", start: 103, end: 107 },
  ]);
  assert.deepEqual(
    completeLines(buf, 0, { partialHead: true }).map((l) => l.text),
    ["bbb"],
  );
  assert.deepEqual(completeLines(Buffer.from("no newline"), 0), []);
});

test("readTail and readHeadTail cut at line boundaries and read small files whole", () => {
  const file = tmpFile("line-one\nline-two\nline-three\n");
  assert.equal(readTail(file, 1000), "line-one\nline-two\nline-three\n");
  assert.equal(readTail(file, 15), "line-three\n", "the partial line the window began in is dropped");
  assert.equal(readHeadTail(file, 12, 12), "line-one\nline-three\n");
  assert.equal(readHeadTail(file, 1000, 1000), "line-one\nline-two\nline-three\n");
  assert.equal(readTail("/nonexistent/loom/transcript", 10), "");
  assert.equal(readRange("/nonexistent/loom/transcript", 0, 10).length, 0);
});

test("readLinesFrom reads a bounded window of complete lines from a byte cursor", () => {
  const file = tmpFile('{"n":1}\n{"n":2}\n{"n":3}\n{"n":');
  const all = readLinesFrom(file, 0, 1 << 20);
  assert.deepEqual(parseLines(all.lines.map((l) => l.text).join("\n")), [{ n: 1 }, { n: 2 }, { n: 3 }]);
  assert.equal(all.next, 24, "the half-written last line is left for the next read");
  const window = readLinesFrom(file, 0, 17);
  assert.equal(window.lines.length, 2);
  assert.equal(window.next, 16);
  assert.equal(readLinesFrom(file, 16, 1 << 20).lines.length, 1);
  assert.equal(readLinesFrom(file, 24, 1 << 20).next, 24, "no complete line yet: the cursor stays");
  assert.equal(readLinesFrom(file, 9999, 1 << 20).lines.length, 3, "a cursor past the end reads from 0");
});

test("readLinesFrom steps over one line longer than its window", () => {
  const file = tmpFile(`${"x".repeat(100)}\n{"n":2}\n`);
  const first = readLinesFrom(file, 0, 16);
  assert.deepEqual(first.lines, []);
  assert.equal(first.next, 101);
  assert.deepEqual(
    readLinesFrom(file, first.next, 16).lines.map((l) => l.text),
    ['{"n":2}'],
  );
});

// ---- the conversation hook's cursor over a real transcript ----

const HOOK = fileURLToPath(new URL("../hooks/loom-conversation.mjs", import.meta.url));

function fakeToken() {
  const b64 = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
  return `${b64({ alg: "none" })}.${b64({ org: "o", namespaces: ["coding"], sub: "t" })}.sig`;
}

const turn = (i) =>
  JSON.stringify(
    i % 2
      ? { type: "assistant", uuid: `a${i}`, message: { content: [{ type: "text", text: `reply ${i}` }] } }
      : { type: "user", uuid: `u${i}`, message: { content: `prompt ${i}` } },
  );

/** A fake Loom that answers `replyDelayMs` after each request; `appended`
 *  holds the msg_ids in arrival order, their bodies, and the most appends
 *  that were open at once. */
async function withLoom(fn, { replyDelayMs = 0 } = {}) {
  const appended = [];
  appended.bodies = [];
  appended.mostOpen = 0;
  let open = 0;
  const server = http.createServer((req, res) => {
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      const append = req.url === "/v1/conversation.append";
      if (append) {
        appended.push(JSON.parse(body).msg_id);
        appended.bodies.push(body);
        appended.mostOpen = Math.max(appended.mostOpen, ++open);
      }
      setTimeout(() => {
        if (append) open -= 1;
        res.writeHead(200, { "content-type": "application/json" });
        res.end(JSON.stringify({ stored: true }));
      }, replyDelayMs);
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  try {
    return await fn(`http://127.0.0.1:${server.address().port}`, appended);
  } finally {
    server.close();
  }
}

function stop(env, payload) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [HOOK, "Stop"], { env, stdio: ["pipe", "ignore", "ignore"] });
    child.on("exit", resolve);
    child.stdin.end(JSON.stringify(payload));
  });
}

// The detached flusher may still be writing its job file here when a test
// ends, so the temp dir is removed best-effort.
function removeTmp(dir) {
  try {
    fs.rmSync(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 });
  } catch {
    /* left for the OS to clear */
  }
}

async function until(pred, ms = 8000) {
  const t0 = Date.now();
  while (Date.now() - t0 < ms) {
    if (pred()) return true;
    await new Promise((r) => setTimeout(r, 50));
  }
  return false;
}

test("a Stop with more than fifty new turns sends fifty and leaves the rest for the next Stop", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-conv-cursor-"));
  const transcript = path.join(dir, "t.jsonl");
  fs.writeFileSync(transcript, Array.from({ length: 60 }, (_, i) => turn(i)).join("\n") + "\n");
  await withLoom(async (url, appended) => {
    const env = hostEnv({
      PATH: process.env.PATH,
      HOME: dir,
      TMPDIR: dir,
      LOOM_BASE_URL: url,
      LOOM_API_KEY: fakeToken(),
    });
    env.LOOM_CONV_SETTLE_MS = "0";
    const payload = { session_id: "conv-1", transcript_path: transcript, cwd: dir };
    await stop(env, payload);
    assert.ok(await until(() => appended.length === 50), `first Stop sent ${appended.length}`);
    const cursor = path.join(dir, "loom-conv-conv-1.offset");
    assert.ok(await until(() => fs.existsSync(cursor)), "the flusher moved the cursor");
    await stop(env, payload);
    assert.ok(await until(() => appended.length === 60), `after two Stops: ${appended.length}`);
    assert.deepEqual(new Set(appended).size, 60, "no turn sent twice, none skipped");
  });
  removeTmp(dir);
});

test("a Stop's turns reach the server one at a time, in transcript order", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-conv-order-"));
  const transcript = path.join(dir, "t.jsonl");
  fs.writeFileSync(transcript, Array.from({ length: 6 }, (_, i) => turn(i)).join("\n") + "\n");
  // The server stamps a turn as its append arrives and answers 5 ms later:
  // a second append arriving before that answer was sent side by side.
  await withLoom(
    async (url, appended) => {
      const env = hostEnv({
        PATH: process.env.PATH,
        HOME: dir,
        TMPDIR: dir,
        LOOM_BASE_URL: url,
        LOOM_API_KEY: fakeToken(),
      });
      env.LOOM_CONV_SETTLE_MS = "0";
      await stop(env, { session_id: "conv-order", transcript_path: transcript, cwd: dir });
      assert.ok(await until(() => appended.length === 6), `sent ${appended.length}`);
      assert.deepEqual([...appended], ["u0", "a1", "u2", "a3", "u4", "a5"]);
      assert.equal(appended.mostOpen, 1, "one append at a time");
    },
    { replyDelayMs: 5 },
  );
  removeTmp(dir);
});

test("a turn still being written when Stop fires is sent by the next Stop", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-conv-partial-"));
  const transcript = path.join(dir, "t.jsonl");
  const last = turn(3);
  fs.writeFileSync(transcript, [turn(0), turn(1), turn(2)].join("\n") + "\n" + last.slice(0, 20));
  await withLoom(async (url, appended) => {
    const env = hostEnv({
      PATH: process.env.PATH,
      HOME: dir,
      TMPDIR: dir,
      LOOM_BASE_URL: url,
      LOOM_API_KEY: fakeToken(),
    });
    env.LOOM_CONV_SETTLE_MS = "0";
    const payload = { session_id: "conv-2", transcript_path: transcript, cwd: dir };
    await stop(env, payload);
    assert.ok(await until(() => appended.length === 3));
    assert.ok(await until(() => fs.existsSync(path.join(dir, "loom-conv-conv-2.offset"))));
    fs.appendFileSync(transcript, last.slice(20) + "\n");
    await stop(env, payload);
    assert.ok(await until(() => appended.includes("a3")), `sent: ${appended.join(",")}`);
  });
  removeTmp(dir);
});

test("a Stop in a checkout with a remote names its repository on every turn it sends, and none outside one", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-conv-repo-"));
  const transcript = path.join(dir, "t.jsonl");
  fs.writeFileSync(transcript, [turn(0), turn(1)].join("\n") + "\n");
  const remote = "https://git.example/acme/widgets.git";
  await withLoom(async (url, appended) => {
    // git looks for no checkout above the folder.
    const base = {
      PATH: process.env.PATH,
      HOME: dir,
      TMPDIR: dir,
      LOOM_BASE_URL: url,
      LOOM_API_KEY: fakeToken(),
      LOOM_CONV_SETTLE_MS: "0",
      GIT_CEILING_DIRECTORIES: path.dirname(dir),
    };
    const sent = (i) => JSON.parse(appended.bodies[i]);
    const inRepo = hostEnv({ ...base, LOOM_REPO_REMOTE: remote });
    await stop(inRepo, { session_id: "conv-repo", transcript_path: transcript, cwd: dir });
    await stop(inRepo, { session_id: "conv-repo-events", last_assistant_message: "done", cwd: dir });
    assert.ok(await until(() => appended.length === 3), `sent ${appended.length}`);
    for (let i = 0; i < 3; i++) assert.deepEqual(sent(i).metadata, { repo: repoIdentity(remote).id });
    await stop(hostEnv(base), { session_id: "conv-no-repo", transcript_path: transcript, cwd: dir });
    assert.ok(await until(() => appended.length === 5), `sent ${appended.length}`);
    assert.equal("metadata" in sent(3) || "metadata" in sent(4), false);
  });
  removeTmp(dir);
});

test("a Stop redacts a secret in each turn it sends, from the transcript and from the event", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-conv-redact-"));
  const secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8";
  const transcript = path.join(dir, "t.jsonl");
  const said = { type: "user", uuid: "u0", message: { content: `my token is ${secret}` } };
  fs.writeFileSync(transcript, JSON.stringify(said) + "\n");
  await withLoom(async (url, appended) => {
    const env = hostEnv({
      PATH: process.env.PATH,
      HOME: dir,
      TMPDIR: dir,
      LOOM_BASE_URL: url,
      LOOM_API_KEY: fakeToken(),
    });
    env.LOOM_CONV_SETTLE_MS = "0";
    await stop(env, { session_id: "conv-r1", transcript_path: transcript, cwd: dir });
    await stop(env, { session_id: "conv-r2", last_assistant_message: `use ${secret} here`, cwd: dir });
    assert.ok(await until(() => appended.length === 2), `sent ${appended.length}`);
    for (const body of appended.bodies) {
      assert.ok(!body.includes(secret.slice(4)), body);
      assert.ok(body.includes("[redacted]"), body);
    }
  });
  removeTmp(dir);
});

test("a Stop sends a prompt typed after an IDE's open-file block without the block, and nothing for the block alone", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-conv-ide-"));
  const transcript = path.join(dir, "t.jsonl");
  const ide = "<ide_opened_file>The user opened the file /w/a.py in the IDE.</ide_opened_file>";
  const rows = [
    {
      type: "user",
      uuid: "u0",
      message: {
        content: [
          { type: "text", text: ide },
          { type: "text", text: "fix the bug" },
        ],
      },
    },
    { type: "assistant", uuid: "a1", message: { content: [{ type: "text", text: "fixed" }] } },
    { type: "user", uuid: "u2", message: { content: `${ide}\nnow the test` } },
    { type: "user", uuid: "u3", message: { content: ide } },
  ];
  fs.writeFileSync(transcript, rows.map((r) => JSON.stringify(r)).join("\n") + "\n");
  await withLoom(async (url, appended) => {
    const env = hostEnv({
      PATH: process.env.PATH,
      HOME: dir,
      TMPDIR: dir,
      LOOM_BASE_URL: url,
      LOOM_API_KEY: fakeToken(),
    });
    env.LOOM_CONV_SETTLE_MS = "0";
    await stop(env, { session_id: "conv-ide", transcript_path: transcript, cwd: dir });
    // The flusher writes the cursor once every append landed.
    assert.ok(
      await until(() => fs.existsSync(path.join(dir, "loom-conv-conv-ide.offset"))),
      "the flusher moved the cursor",
    );
    const sent = appended.bodies.map((b) => JSON.parse(b)).map((b) => [b.msg_id, b.content]);
    assert.deepEqual(sent, [
      ["u0", "fix the bug"],
      ["a1", "fixed"],
      ["u2", "now the test"],
    ]);
  });
  removeTmp(dir);
});

test("a subagent's loom: off-record row sets no span and holds back no turn after it", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-conv-sidechain-"));
  const transcript = path.join(dir, "t.jsonl");
  const at = (s) => new Date(Date.UTC(2026, 0, 1, 0, 0, s)).toISOString();
  const rows = [
    { type: "user", uuid: "u0", timestamp: at(0), message: { content: "prompt 0" } },
    {
      type: "user",
      uuid: "s1",
      timestamp: at(1),
      isSidechain: true,
      message: { content: "loom: off-record\nlook for the deploy key" },
    },
    { type: "assistant", uuid: "a2", timestamp: at(2), message: { content: [{ type: "text", text: "reply 2" }] } },
  ];
  fs.writeFileSync(transcript, rows.map((r) => JSON.stringify(r)).join("\n") + "\n");
  await withLoom(async (url, appended) => {
    const env = hostEnv({
      PATH: process.env.PATH,
      HOME: dir,
      TMPDIR: dir,
      LOOM_BASE_URL: url,
      LOOM_API_KEY: fakeToken(),
    });
    env.LOOM_CONV_SETTLE_MS = "0";
    await stop(env, { session_id: "conv-side", transcript_path: transcript, cwd: dir });
    assert.ok(await until(() => appended.length === 2), `sent: ${appended.join(",")}`);
    assert.deepEqual([...appended].sort(), ["a2", "u0"]);
    assert.equal(readDurable(durablePath("sessions", "conv-side", { env: { HOME: dir } })).state, "missing");
  });
  removeTmp(dir);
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
  test(`an off-record line after ${what} holds off the prompt and what follows it`, async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-conv-lead-"));
    const transcript = path.join(dir, "t.jsonl");
    const ms = (s) => Date.UTC(2026, 0, 1, 0, 0, s);
    const at = (s) => new Date(ms(s)).toISOString();
    const back = "back: why does <bash-stdout>x</bash-stdout> repeat";
    // The lead block comes first, so the prompt's content does not start with its text.
    const user = (uuid, s, blocks) => ({ type: "user", uuid, timestamp: at(s), message: { content: blocks } });
    const said = (uuid, s, text) => ({
      type: "assistant",
      uuid,
      timestamp: at(s),
      message: { content: [{ type: "text", text }] },
    });
    const rows = [
      // A prompt with an image and no switch keeps the image's line.
      user("u0", 0, [pngBlock, { type: "text", text: "prompt 0" }]),
      said("a1", 1, "reply 1"),
      user("u2", 2, [lead, { type: "text", text: "loom: off-record\nOFF-SECRET in the prompt" }]),
      said("a3", 3, "OFF-SECRET in the reply"),
      { type: "user", uuid: "u4", timestamp: at(4), message: { content: "OFF-SECRET typed later" } },
      // A tag pair typed after the switch stays: the prompt hook keyed the text as typed.
      user("u5", 5, [lead, { type: "text", text: `loom: on-record\n${back}` }]),
      said("a6", 6, "welcome"),
    ];
    fs.writeFileSync(transcript, rows.map((r) => JSON.stringify(r)).join("\n") + "\n");
    const home = { env: { HOME: dir } };
    // The prompt hook stamps its span and its end a moment after each switch row.
    const end = ms(5) + 300;
    writeDurable(durablePath("sessions", "conv-lead-hook", home), {
      ...newRecord({ session_id: "conv-lead-hook" }, ms(0), "claude-code"),
      ever_off: true,
      spans: [[ms(2) + 300, end]],
      closes: [[end, restKey(back)]],
    });
    await withLoom(async (url, appended) => {
      const env = hostEnv({
        PATH: process.env.PATH,
        HOME: dir,
        TMPDIR: dir,
        LOOM_BASE_URL: url,
        LOOM_API_KEY: fakeToken(),
      });
      env.LOOM_CONV_SETTLE_MS = "0";
      // With the span the prompt hook recorded, and with none (its hook did not run).
      for (const sid of ["conv-lead-hook", "conv-lead-no-hook"]) {
        await stop(env, { session_id: sid, transcript_path: transcript, cwd: dir });
        // The flusher writes the cursor once every append landed.
        assert.ok(await until(() => fs.existsSync(path.join(dir, `loom-conv-${sid}.offset`))), sid);
        const sent = appended.bodies
          .map((b) => JSON.parse(b))
          .filter((b) => b.thread_id === sid)
          .map((b) => [b.msg_id, b.content])
          .sort();
        assert.deepEqual(
          sent,
          [
            ["a1", "reply 1"],
            ["a6", "welcome"],
            ["u0", "[image: image/png]\nprompt 0"],
            ["u5", back],
          ],
          sid,
        );
      }
      assert.equal(
        appended.bodies.some((b) => b.includes("OFF-SECRET")),
        false,
      );
      // The line the prompt hook did not see is kept as a span of the record.
      const noted = readDurable(durablePath("sessions", "conv-lead-no-hook", home));
      assert.deepEqual(noted.value?.spans, [[ms(2), ms(5)]]);
    });
    removeTmp(dir);
  });
}
