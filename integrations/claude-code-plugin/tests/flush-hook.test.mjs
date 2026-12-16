// The detached flusher keeps its cursor in a shared tmp dir: a symlink planted
// at the cursor path is refused, and the file it points to stays as it was.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { takeLease } from "../lib/cursor-lease.mjs";
import { hostEnv } from "./host-env.mjs";

const HOOK = fileURLToPath(new URL("../hooks/loom-flush.mjs", import.meta.url));

/** A fake Loom answering `status` `delayMs` after each request; `appended`
 *  holds the conversation.append msg_ids in arrival order. */
async function server(status = 200, { delayMs = 0 } = {}) {
  const appended = [];
  const srv = http.createServer((req, res) => {
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      if (req.url === "/v1/conversation.append") appended.push(JSON.parse(body).msg_id);
      setTimeout(() => {
        res.writeHead(status, { "content-type": "application/json" });
        res.end(JSON.stringify({ ok: true }));
      }, delayMs);
    });
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  return { srv, url: `http://127.0.0.1:${srv.address().port}`, appended };
}

function flush(dir, url, job, env = {}) {
  const jobPath = path.join(dir, "loom-flush-1700000000000-1.json");
  fs.writeFileSync(jobPath, JSON.stringify(job), { mode: 0o600 });
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [HOOK, jobPath], {
      env: hostEnv({
        PATH: process.env.PATH,
        HOME: dir,
        TMPDIR: dir,
        LOOM_BASE_URL: url,
        LOOM_API_KEY: "t.tok",
        ...env,
      }),
    });
    child.on("close", () => resolve(jobPath));
  });
}

const append = { org: "o", namespace: "n", session_id: "s", turns: [{ role: "user", content: "hi" }] };

const posix = process.platform !== "win32";

test("the flusher advances a cursor it owns and never follows a symlink at the cursor path", {
  skip: !posix,
}, async () => {
  const { srv, url } = await server();
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-flushhook-"));
  try {
    const own = path.join(dir, "loom-conv-a.offset");
    const jobPath = await flush(dir, url, { appends: [append], cursorPath: own, advanceTo: 42 });
    assert.equal(fs.readFileSync(own, "utf8"), "42");
    assert.equal(fs.existsSync(jobPath), false);

    const victim = path.join(dir, "victim.txt");
    fs.writeFileSync(victim, "keep");
    const planted = path.join(dir, "loom-conv-b.offset");
    fs.symlinkSync(victim, planted);
    const plantedJob = await flush(dir, url, { appends: [append], cursorPath: planted, advanceTo: 42 });
    assert.equal(fs.readFileSync(victim, "utf8"), "keep");
    assert.equal(fs.existsSync(plantedJob), false);
    assert.ok(fs.lstatSync(planted).isSymbolicLink());
  } finally {
    srv.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("a refused post rolls back a cursor it owns and never a symlink at the cursor path", {
  skip: !posix,
}, async () => {
  const { srv, url } = await server(422);
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-flushhook-"));
  const job = (cursorPath) => ({
    posts: [{ op: "memory.set", body: { k: 1 } }],
    cursorPath,
    advanceTo: 42,
    rollbackTo: 7,
  });
  try {
    const own = path.join(dir, "loom-brief-a.offset");
    fs.writeFileSync(own, "42", { mode: 0o600 });
    await flush(dir, url, job(own));
    assert.equal(fs.readFileSync(own, "utf8"), "7");

    const victim = path.join(dir, "victim.txt");
    fs.writeFileSync(victim, "42");
    const planted = path.join(dir, "loom-brief-b.offset");
    fs.symlinkSync(victim, planted);
    const jobPath = await flush(dir, url, job(planted));
    assert.equal(fs.readFileSync(victim, "utf8"), "42");
    assert.ok(fs.lstatSync(planted).isSymbolicLink());
    assert.equal(fs.existsSync(jobPath), false);
  } finally {
    srv.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("fifty appends that together outlast one request bound all land, and the cursor moves", {
  skip: !posix,
}, async () => {
  // Each append takes longer than a fiftieth of the bound, as one awaiting its
  // embedding does: sent one at a time, the batch outlasts a single bound.
  const bound = 1000;
  const { srv, url, appended } = await server(200, { delayMs: bound / 40 });
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-flushhook-"));
  try {
    const own = path.join(dir, "loom-conv-c.offset");
    const appends = Array.from({ length: 50 }, (_, i) => ({ ...append, msg_id: `m${i}` }));
    await flush(dir, url, { appends, cursorPath: own, advanceTo: 42 }, { LOOM_HOOK_TIMEOUT_MS: String(bound) });
    assert.deepEqual(
      appended,
      appends.map((a) => a.msg_id),
    );
    assert.equal(fs.readFileSync(own, "utf8"), "42");
  } finally {
    srv.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("a post with no answer in time keeps the moved cursor, and the flusher releases its lease", {
  skip: !posix,
}, async () => {
  const { srv, url } = await server(200, { delayMs: 1500 });
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-flushhook-"));
  try {
    const own = path.join(dir, "loom-memory-a.offset");
    fs.writeFileSync(own, "42", { mode: 0o600 });
    const lease = takeLease("memory", "s", { trigger: "Stop", holdMs: 60_000, tmp: dir });
    const job = {
      posts: [{ op: "memory.set_from_messages", body: { k: 1 } }],
      cursorPath: own,
      advanceTo: 42,
      rollbackTo: 7,
      lease: { path: lease.path, id: lease.lease.id },
    };
    await flush(dir, url, job, { LOOM_HOOK_TIMEOUT_MS: "300" });
    // The server may have kept it: the window is not sent again.
    assert.equal(fs.readFileSync(own, "utf8"), "42");
    assert.equal(fs.existsSync(lease.path), false, "the lease is released once the outcome is known");
  } finally {
    srv.closeAllConnections();
    srv.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("a report job outlives five bounds plus 5 s and writes what a deferred save kept", {
  skip: !posix,
}, async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-flushhook-"));
  const jobPath = path.join(dir, "loom-flush-1700000000000-1.json");
  const answers = {
    "/v1/memory.set_from_messages": { deferred: true, queue_id: "q1", written: [] },
    "/v1/memory.extraction_status_mine": { batches: [{ queue_id: "q1", status: "done" }] },
    "/v1/memory.list": { entries: [{ memory_key: "k1", value: "One header a line", status: "active" }] },
  };
  const calls = [];
  const srv = http.createServer((req, res) => {
    req.resume();
    req.on("end", () => {
      calls.push({ url: req.url, at: Date.now(), hook: req.headers["x-loom-hook-name"], job: fs.existsSync(jobPath) });
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify(answers[req.url]));
    });
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  try {
    const identity = { org: "o", namespace: "n", agent: "claude-code", session_id: "s" };
    const notices = path.join(dir, "loom-notices-0123456789ab.jsonl");
    const job = {
      posts: [{ op: "memory.set_from_messages", body: identity, headers: { "x-loom-hook-name": "loom-save" } }],
      notice: { path: notices, id: "abcabcabcabc" },
      report: { id: "abcabcabcabc", ...identity },
    };
    const started = Date.now();
    await flush(dir, `http://127.0.0.1:${srv.address().port}`, job, { LOOM_HOOK_TIMEOUT_MS: "300" });
    assert.deepEqual(
      calls.map((c) => [c.url, c.hook]),
      Object.keys(answers).map((url) => [url, "loom-save"]),
    );
    // The status poll comes 15 s in, past every other job's exit (5 bounds plus 5 s),
    // and after the job file, which holds the session's turns, is gone.
    assert.ok(calls[1].at - started >= 15_000);
    assert.deepEqual(
      calls.map((c) => c.job),
      [true, false, false],
    );
    const events = fs
      .readFileSync(notices, "utf8")
      .trim()
      .split("\n")
      .map((l) => JSON.parse(l));
    assert.deepEqual(
      events.map(({ at, ...e }) => e),
      [
        { e: "queued", id: "abcabcabcabc", queue_id: "q1" },
        {
          e: "done",
          id: "abcabcabcabc",
          n: 1,
          proposed: 0,
          titles: [{ t: "One header a line", scope: "" }],
          keys: ["k1"],
        },
      ],
    );
  } finally {
    srv.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
