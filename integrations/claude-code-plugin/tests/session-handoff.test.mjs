// The session hand-off: one window per session cursor in flight, each turn
// sent once, and a window whose post had no answer in time not sent again.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { leasePath, readLease, releaseLease, takeLease } from "../lib/cursor-lease.mjs";
import { durablePath } from "../lib/durable-state.mjs";
import { reportFor, runFlushJob } from "../lib/flush-job.mjs";
import { REPORT_REQUEST_MS, noticesPath, readNotices, reportExitMs } from "../lib/save-report.mjs";
import { offView } from "../lib/session-switches.mjs";
import { readCursor, writeCursor } from "../lib/tmp-state.mjs";

// Every state file goes to this process's own temp directory.
const TMP = fs.mkdtempSync(path.join(os.tmpdir(), "loom-handoff-"));
process.on("exit", () => fs.rmSync(TMP, { recursive: true, force: true }));
const b64 = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
Object.assign(process.env, {
  TMPDIR: TMP,
  TEMP: TMP,
  TMP,
  LOOM_BASE_URL: "http://127.0.0.1:9",
  LOOM_API_KEY: `${b64({ alg: "none" })}.${b64({ org: "o", namespaces: ["coding"], sub: "t" })}.sig`,
  LOOM_NAMESPACE: "coding",
  LOOM_PROJECT_NAME: "x",
  LOOM_HOOK_TIMEOUT_MS: "500",
  // Read at import: a Stop hands off once four turns follow the cursor.
  LOOM_SESSION_MEMORY_EVERY_TURNS: "4",
  LOOM_SESSION_MEMORY_IDLE_MINUTES: "30",
});
const { briefCursorPath, briefHandOff, handedOffAt, memoryCursorPath, memoryHandOff } = await import(
  "../lib/session-handoff.mjs"
);
const { autoBriefKey } = await import("../lib/session-brief.mjs");

let said = 0;
let sessions = 0;

/** A fresh session: its id, its transcript and the hook payload naming them. */
function session() {
  const sid = `handoff-${++sessions}`;
  const transcript = path.join(TMP, `${sid}.jsonl`);
  fs.writeFileSync(transcript, "");
  return { sid, transcript, payload: { session_id: sid, transcript_path: transcript, cwd: TMP } };
}

/** Append `n` turns, a prompt first, stamped `at` (epoch ms); the texts, in order. */
function say(s, n, at = Date.now()) {
  const texts = [];
  for (let i = 0; i < n; i++) {
    const text = `turn ${++said}: the parser reads one header a line`;
    const timestamp = new Date(at + i).toISOString();
    const row =
      i % 2 === 0
        ? { type: "user", timestamp, message: { role: "user", content: text } }
        : { type: "assistant", timestamp, message: { role: "assistant", content: [{ type: "text", text }] } };
    fs.appendFileSync(s.transcript, `${JSON.stringify(row)}\n`);
    texts.push(text);
  }
  return texts;
}

/** A dispatch that records each job and answers `ok`, as a started or failed spawn. */
function flusher(ok = true) {
  const jobs = [];
  return { jobs, dispatch: (job, opts) => (jobs.push({ ...job, timeoutMs: opts?.timeoutMs }), ok) };
}

/** Deliver `job` as the flusher does, every post answered `res`. */
const deliver = (job, res) =>
  runFlushJob(job, { post: async () => res, cursor: { read: (p) => fs.readFileSync(p, "utf8"), write: writeCursor } });

const texts = (job) => job.posts[0].body.messages.map((m) => m.content);
const memoryLease = (sid) => leasePath("memory", sid);
const NOTHING = { status: "nothing", turns: 0, offLeftOut: false, lastAt: null, busySince: null, id: "" };

test("a Stop with no hand-off configured answers nothing", async () => {
  process.env.LOOM_SESSION_MEMORY_EVERY_TURNS = "0";
  process.env.LOOM_SESSION_MEMORY_IDLE_MINUTES = "0";
  const off = await import("../lib/session-handoff.mjs?no-stop-rule");
  process.env.LOOM_SESSION_MEMORY_EVERY_TURNS = "4";
  process.env.LOOM_SESSION_MEMORY_IDLE_MINUTES = "30";
  const s = session();
  say(s, 60, Date.now() - 3 * 3600_000);
  const f = flusher();
  const r = await off.memoryHandOff("Stop", s.payload, { view: offView(s.payload), dispatch: f.dispatch });
  assert.deepEqual(r, NOTHING);
  assert.deepEqual(f.jobs, []);
  assert.equal(fs.existsSync(memoryLease(s.sid)), false, "no lease taken");
});

test("a Stop below the due rules sends nothing, keeps the cursor and releases the lease", async () => {
  const s = session();
  say(s, 2);
  const f = flusher();
  const r = await memoryHandOff("Stop", s.payload, { view: offView(s.payload), dispatch: f.dispatch });
  assert.deepEqual(r, NOTHING);
  assert.deepEqual(f.jobs, []);
  assert.equal(fs.existsSync(memoryCursorPath(s.sid)), false);
  assert.equal(fs.existsSync(memoryLease(s.sid)), false);
});

test("a Stop while another hand-off holds the lease answers busy and sends nothing", async () => {
  const s = session();
  say(s, 4);
  const at = Date.now() - 5000;
  takeLease("memory", s.sid, { trigger: "PreCompact", holdMs: 30_000, now: at });
  const f = flusher();
  const r = await memoryHandOff("Stop", s.payload, { view: offView(s.payload), dispatch: f.dispatch });
  assert.deepEqual(r, { ...NOTHING, status: "busy", busySince: at });
  assert.deepEqual(f.jobs, []);
  assert.equal(fs.existsSync(memoryCursorPath(s.sid)), false);
});

test("two hand-offs racing one window send each turn once", async () => {
  const s = session();
  const first = say(s, 4);
  const f = flusher();
  const view = offView(s.payload);
  const a = await memoryHandOff("Stop", s.payload, { view, dispatch: f.dispatch });
  assert.equal(a.status, "sent");
  assert.equal(a.turns, 4);
  assert.match(a.id, /^[0-9a-f]{12}$/);
  // The first job's flusher has not answered: the compaction finds its lease.
  const [job] = f.jobs;
  assert.deepEqual(job.lease, { path: memoryLease(s.sid), id: job.lease.id });
  assert.equal(job.timeoutMs, 15_000);
  const b = await memoryHandOff("PreCompact", s.payload, { view, dispatch: f.dispatch });
  assert.equal(b.status, "busy");
  assert.equal(f.jobs.length, 1);
  await deliver(job, { status: 200, body: { stored: true } });
  assert.equal(fs.existsSync(memoryLease(s.sid)), false, "the flusher released it");
  const later = say(s, 2);
  const c = await memoryHandOff("PreCompact", s.payload, { view, dispatch: f.dispatch });
  assert.equal(c.status, "sent");
  assert.deepEqual(f.jobs.map(texts), [first, later]);
  assert.deepEqual(
    f.jobs[1].posts[0].body.last_messages.map((m) => m.content),
    first,
  );
});

test("a save sends a window the Stop rules hold, with the caller's tags, defer, headers and id", async () => {
  const s = session();
  const window = say(s, 3);
  // A hand-off just now and three turns: neither Stop rule is due.
  writeCursor(memoryCursorPath(s.sid), 0);
  const view = offView(s.payload);
  const f = flusher();
  assert.equal((await memoryHandOff("Stop", s.payload, { view, dispatch: f.dispatch })).status, "nothing");
  const headers = { "x-loom-hook-name": "loom-save" };
  const r = await memoryHandOff("save", s.payload, {
    view,
    dispatch: f.dispatch,
    extraTags: ["save:abc"],
    defer: false,
    headers,
    id: "abcabcabcabc",
  });
  assert.deepEqual([r.status, r.turns, r.id], ["sent", 3, "abcabcabcabc"]);
  const [post] = f.jobs[0].posts;
  assert.deepEqual(texts(f.jobs[0]), window);
  assert.ok(post.body.extra_tags.includes("save:abc"));
  assert.equal(post.body.defer, false);
  assert.deepEqual(post.headers, headers);
});

const WORK = { name: "ledger-move", org: "o", namespace: "coding", at_ms: 1 };

test("a bound session's window carries work:<name>", async () => {
  const tags = async (work) => {
    const s = session();
    say(s, 2);
    const f = flusher();
    await memoryHandOff("PreCompact", s.payload, { view: { ...offView(s.payload), work }, dispatch: f.dispatch });
    return f.jobs[0].posts[0].body.extra_tags.filter((t) => t.startsWith("work:"));
  };
  assert.deepEqual(await tags(WORK), ["work:ledger-move"]);
  // A binding made in another namespace, and none, tag nothing.
  assert.deepEqual(await tags({ ...WORK, namespace: "other" }), []);
  assert.deepEqual(await tags(null), []);
});

test("a dispatched hand-off writes sent, with exit_at only for a save", async () => {
  const s = session();
  say(s, 2);
  const view = offView(s.payload);
  const f = flusher();
  const before = Date.now();
  const r = await memoryHandOff("PreCompact", s.payload, { view, dispatch: f.dispatch });
  const [sent] = readNotices(s.sid);
  assert.deepEqual(sent, { e: "sent", id: r.id, trigger: "PreCompact", n: 2, at: sent.at });
  assert.ok(sent.at >= before && sent.at <= Date.now());
  assert.deepEqual(f.jobs[0].notice, { path: noticesPath(s.sid), id: r.id });
  assert.equal("report" in f.jobs[0], false, "only a save is reported on");
  await deliver(f.jobs[0], { status: 200, body: {} });
  say(s, 3);
  const saved = await memoryHandOff("save", s.payload, {
    view,
    dispatch: f.dispatch,
    timeoutMs: 120_000,
    id: "abcabcabcabc",
  });
  const saveSent = readNotices(s.sid)[1];
  assert.deepEqual(saveSent, {
    e: "sent",
    id: "abcabcabcabc",
    trigger: "save",
    n: saved.turns,
    at: saveSent.at,
    exit_at: saveSent.at + reportExitMs(120_000),
  });
  // A window no flusher took, and the session's last, write none.
  say(s, 2);
  await memoryHandOff("PreCompact", s.payload, { view, dispatch: flusher(false).dispatch });
  const end = flusher();
  await memoryHandOff("SessionEnd", s.payload, { view, dispatch: end.dispatch });
  assert.equal(readNotices(s.sid).length, 2);
  assert.equal("notice" in end.jobs[0], false);
});

test("the job's report copies the posted body's identity, user_id only when the body has one", async () => {
  const s = session();
  say(s, 3);
  const f = flusher();
  await memoryHandOff("save", s.payload, { view: offView(s.payload), dispatch: f.dispatch, id: "abcabcabcabc" });
  const [job] = f.jobs;
  const { body } = job.posts[0];
  assert.deepEqual(job.report, {
    id: "abcabcabcabc",
    org: body.org,
    namespace: body.namespace,
    agent: body.agent,
    session_id: s.sid,
  });
  assert.deepEqual(job.report, reportFor("abcabcabcabc", body));
  assert.equal("user_id" in body, false, "a window sends no user_id today");
  assert.equal(reportFor("abcabcabcabc", { ...body, user_id: "u1" }).user_id, "u1");
});

test("a hand-off waits leaseWaitMs for a held lease and answers busy past it", async () => {
  const s = session();
  say(s, 2);
  const view = offView(s.payload);
  const holder = takeLease("memory", s.sid, { trigger: "Stop", holdMs: 25_000 });
  const f = flusher();
  const t0 = Date.now();
  const busy = await memoryHandOff("save", s.payload, { view, dispatch: f.dispatch, leaseWaitMs: 250 });
  assert.deepEqual([busy.status, busy.busySince], ["busy", holder.lease.at]);
  assert.ok(Date.now() - t0 >= 200, "it waited");
  assert.deepEqual(f.jobs, []);
  let releasedAt = Infinity;
  setTimeout(() => {
    releasedAt = Date.now();
    releaseLease(holder.path, holder.lease.id);
  }, 150);
  const r = await memoryHandOff("save", s.payload, { view, dispatch: f.dispatch, leaseWaitMs: 2000, timeoutMs: 1000 });
  assert.equal(r.status, "sent");
  const lease = JSON.parse(fs.readFileSync(memoryLease(s.sid), "utf8"));
  assert.equal(f.jobs[0].lease.id, lease.id);
  // The wait does not shorten the lease: from its take, it lasts a save's order
  // check (a report request), the post's bound and slack.
  assert.ok(lease.at >= releasedAt, "taken after the release");
  assert.equal(lease.until, lease.at + REPORT_REQUEST_MS + 1000 + 10_000);
});

test("a save yields to no timer while it holds the lease, so none sees it held without a flusher", async () => {
  const s = session();
  say(s, 2);
  const holder = takeLease("memory", s.sid, { trigger: "Stop", holdMs: 25_000 });
  setTimeout(() => releaseLease(holder.path, holder.lease.id), 150);
  // The spawn fails, so the save releases the lease: a timer that sees it saw it held across a wait.
  let seen = false;
  const watch = setInterval(() => {
    seen ||= readLease(memoryLease(s.sid))?.trigger === "save";
  }, 1);
  const view = offView(s.payload);
  let r;
  try {
    r = await memoryHandOff("save", s.payload, { view, dispatch: flusher(false).dispatch, leaseWaitMs: 2000 });
  } finally {
    clearInterval(watch);
  }
  assert.deepEqual([r.status, seen, fs.existsSync(memoryLease(s.sid))], ["failed", false, false]);
});

test("the lease lasts the request bound plus slack", async () => {
  const s = session();
  say(s, 2);
  const f = flusher();
  await memoryHandOff("PreCompact", s.payload, { view: offView(s.payload), dispatch: f.dispatch, timeoutMs: 1000 });
  const lease = JSON.parse(fs.readFileSync(memoryLease(s.sid), "utf8"));
  const size = fs.statSync(s.transcript).size;
  assert.deepEqual([lease.trigger, lease.until], ["PreCompact", lease.at + 1000 + 10_000]);
  assert.equal(f.jobs[0].timeoutMs, 1000);
  assert.deepEqual([f.jobs[0].advanceTo, f.jobs[0].rollbackTo, readCursor(memoryCursorPath(s.sid))], [size, 0, size]);
});

test("SessionEnd proceeds past a live lease, removes the cursor and sends extra posts with or without a window", async () => {
  const s = session();
  const rest = say(s, 2);
  writeCursor(memoryCursorPath(s.sid), 0);
  const holder = takeLease("memory", s.sid, { trigger: "Stop", holdMs: 25_000 });
  const extra = { op: "memory.set", body: { key: "repo/test-cost" } };
  const f = flusher();
  const r = await memoryHandOff("SessionEnd", s.payload, {
    view: offView(s.payload),
    dispatch: f.dispatch,
    extraPosts: [extra],
  });
  assert.equal(r.status, "sent");
  assert.deepEqual(
    f.jobs[0].posts.map((p) => p.op),
    ["memory.set_from_messages", "memory.set"],
  );
  assert.deepEqual(texts(f.jobs[0]), rest);
  assert.equal("cursorPath" in f.jobs[0], false, "nothing is left to roll back to");
  assert.equal(fs.existsSync(memoryCursorPath(s.sid)), false);
  assert.ok(fs.existsSync(holder.path), "the holder's lease stays its own");
  const empty = session();
  const g = flusher();
  const none = await memoryHandOff("SessionEnd", empty.payload, {
    view: offView(empty.payload),
    dispatch: g.dispatch,
    extraPosts: [extra],
  });
  assert.equal(none.status, "nothing");
  assert.deepEqual(
    g.jobs.map((j) => j.posts),
    [[extra]],
  );
});

test("a window that reaches an off span counts offLeftOut and leaves those turns out", async () => {
  const t0 = Date.now() - 60_000;
  const rows = [
    ["user", "Fix the flaky test in the ingest queue.", t0],
    ["assistant", "The test raced the queue; pinned the order.", t0 + 100],
    ["user", "loom: help", t0 + 200],
    ["user", "OFF-SECRET: the staging password rotates daily.", t0 + 300],
    ["assistant", "Noted the rotation schedule for staging.", t0 + 400],
  ];
  /** The hand-off of a session holding `rows`, read with `spans` off the record. */
  const handOff = async (spans, view = {}) => {
    const s = session();
    for (const [role, text, at] of rows) {
      const content = role === "user" ? text : [{ type: "text", text }];
      const row = { type: role, timestamp: new Date(at).toISOString(), message: { role, content } };
      fs.appendFileSync(s.transcript, `${JSON.stringify(row)}\n`);
    }
    const f = flusher();
    const read = { ...offView(s.payload), everOff: spans.length > 0, spans, ...view };
    return {
      r: await memoryHandOff("PreCompact", s.payload, { view: read, dispatch: f.dispatch }),
      body: f.jobs[0].posts[0].body,
    };
  };
  // A span over the switch row alone leaves no turn out.
  assert.equal((await handOff([[t0 + 150, t0 + 250]])).r.offLeftOut, false);
  const { r, body } = await handOff([[t0 + 250, t0 + 350]]);
  assert.deepEqual([r.status, r.offLeftOut, r.turns], ["sent", true, 3]);
  const sent = JSON.stringify(body);
  assert.equal(sent.includes("OFF-SECRET"), false);
  assert.equal(sent.includes("loom: help"), false);
  // A fork that never went off: the turns copied from its parent are left
  // out, as the parent holds them, but none is off the record.
  const fork = await handOff([], { inheritedBeforeMs: t0 + 150 });
  assert.deepEqual([fork.r.status, fork.r.offLeftOut, fork.r.turns], ["sent", false, 2]);
  const forked = JSON.stringify(fork.body.messages);
  assert.equal(forked.includes("Fix the flaky test"), false);
  assert.ok(forked.includes("OFF-SECRET"));
});

test("an off-record line the prompt hook did not record counts offLeftOut", async () => {
  const s = session();
  const t0 = Date.now() - 60_000;
  const rows = [
    ["user", "Fix the flaky test in the ingest queue.", t0],
    ["assistant", "The test raced the queue; pinned the order.", t0 + 100],
    ["user", "loom: off-record\nOFF-SECRET: the staging password rotates daily.", t0 + 200],
    ["assistant", "Noted the rotation schedule for staging.", t0 + 300],
  ];
  for (const [role, text, at] of rows) {
    const content = role === "user" ? text : [{ type: "text", text }];
    const row = { type: role, timestamp: new Date(at).toISOString(), message: { role, content } };
    fs.appendFileSync(s.transcript, `${JSON.stringify(row)}\n`);
  }
  const f = flusher();
  const r = await memoryHandOff("PreCompact", s.payload, { view: offView(s.payload), dispatch: f.dispatch });
  assert.deepEqual([r.status, r.offLeftOut, r.turns], ["sent", true, 2]);
  const sent = JSON.stringify(f.jobs[0].posts[0].body);
  assert.equal(sent.includes("OFF-SECRET"), false);
  assert.equal(sent.includes("rotation"), false);
});

test("a window too small for a body releases the lease and keeps the cursor", async () => {
  const s = session();
  say(s, 1);
  const f = flusher();
  const r = await memoryHandOff("PreCompact", s.payload, { view: offView(s.payload), dispatch: f.dispatch });
  assert.deepEqual(r, NOTHING);
  assert.deepEqual(f.jobs, []);
  assert.equal(fs.existsSync(memoryCursorPath(s.sid)), false);
  assert.equal(fs.existsSync(memoryLease(s.sid)), false);
});

test("a spawn failure rolls the cursor back and releases the lease", async () => {
  const s = session();
  say(s, 2);
  const f = flusher(false);
  const r = await memoryHandOff("PreCompact", s.payload, { view: offView(s.payload), dispatch: f.dispatch });
  assert.equal(r.status, "failed");
  assert.equal(f.jobs.length, 1);
  assert.equal(readCursor(memoryCursorPath(s.sid)), 0);
  assert.equal(fs.existsSync(memoryLease(s.sid)), false);
});

test("handedOffAt is the cursor file's mtime and null without one", async () => {
  const s = session();
  assert.equal(handedOffAt(s.sid), null);
  writeCursor(memoryCursorPath(s.sid), 0);
  const then = new Date(Date.now() - 31 * 60_000);
  fs.utimesSync(memoryCursorPath(s.sid), then, then);
  assert.equal(handedOffAt(s.sid), fs.statSync(memoryCursorPath(s.sid)).mtimeMs);
  // A hand-off answers the time it found, and a Stop counts the idle rule from it.
  const before = handedOffAt(s.sid);
  say(s, 2);
  const f = flusher();
  const r = await memoryHandOff("Stop", s.payload, { view: offView(s.payload), dispatch: f.dispatch });
  assert.deepEqual([r.status, r.lastAt], ["sent", before]);
  assert.ok(handedOffAt(s.sid) > before, "the hand-off moved the cursor");
});

/** A Claude Code transcript of one ask and one reply, stamped `at`. */
function ask(s, text, at = Date.now()) {
  const ts = (ms) => new Date(ms).toISOString();
  fs.appendFileSync(
    s.transcript,
    `${JSON.stringify({ type: "user", timestamp: ts(at), message: { role: "user", content: text } })}\n` +
      `${JSON.stringify({ type: "assistant", timestamp: ts(at + 1), message: { role: "assistant", content: [{ type: "text", text: `Done: ${text}` }] } })}\n`,
  );
}

test("briefHandOff maps save to stop and uses the later-save bar", async () => {
  const s = session();
  ask(s, "Rename the parser's header field.");
  const view = offView(s.payload);
  const f = flusher();
  // One ask and no edit is under a first save's bar.
  assert.equal((await briefHandOff("PreCompact", s.payload, { view, dispatch: f.dispatch })).status, "nothing");
  assert.equal(fs.existsSync(leasePath("brief", s.sid)), false);
  const headers = { "x-loom-hook-name": "loom-save" };
  const r = await briefHandOff("save", s.payload, { view, dispatch: f.dispatch, headers });
  assert.deepEqual([r.status, r.turns, r.id], ["sent", 0, ""]);
  const [job] = f.jobs;
  assert.equal(job.posts[0].op, "session.brief_save");
  assert.equal(job.posts[0].body.trigger, "stop");
  assert.deepEqual(job.posts[0].headers, headers);
  assert.equal(job.timeoutMs, 90_000);
  const size = fs.statSync(s.transcript).size;
  assert.deepEqual(
    [job.cursorPath, job.advanceTo, job.rollbackTo, job.lease.path],
    [briefCursorPath(s.sid), size, 0, leasePath("brief", s.sid)],
  );
  // The brief's lease is held apart from the memory cursor's.
  assert.equal((await briefHandOff("PreCompact", s.payload, { view, dispatch: f.dispatch })).status, "busy");
  assert.equal(fs.existsSync(memoryLease(s.sid)), false);
});

test("briefHandOff saves to the explicit key", async () => {
  const key = async (opts) => {
    const s = session();
    ask(s, "Rename the parser's header field.");
    const f = flusher();
    await briefHandOff("save", s.payload, {
      view: { ...offView(s.payload), work: WORK },
      dispatch: f.dispatch,
      ...opts,
    });
    return f.jobs[0].posts[0].body;
  };
  assert.equal((await key({ key: "work/before-the-switch" })).brief_key, "work/before-the-switch");
  // Else the resolved key: the workstream, and with another namespace's binding the branch's.
  assert.equal((await key({})).brief_key, "work/ledger-move");
  const auto = await key({ view: { ...offView({}), work: { ...WORK, namespace: "other" } } });
  assert.equal(auto.brief_key, autoBriefKey("x", auto.branch));
});

test("briefHandOff passes over a window that touches an off span and moves its cursor", async () => {
  const s = session();
  const t0 = Date.now() - 60_000;
  ask(s, "Fix the parser. OFF-SECRET", t0);
  const view = { ...offView(s.payload), everOff: true, spans: [[t0 - 1, t0 + 10]] };
  const f = flusher();
  const r = await briefHandOff("save", s.payload, { view, dispatch: f.dispatch });
  assert.equal(r.status, "nothing");
  assert.deepEqual(f.jobs, []);
  assert.equal(readCursor(briefCursorPath(s.sid)), fs.statSync(s.transcript).size);
  assert.equal(fs.existsSync(leasePath("brief", s.sid)), false);
});

test("a brief window whose post timed out is not sent again", async () => {
  const s = session();
  ask(s, "First: rename the parser's header field.");
  const view = offView(s.payload);
  const f = flusher();
  assert.equal((await briefHandOff("save", s.payload, { view, dispatch: f.dispatch })).status, "sent");
  await deliver(f.jobs[0], { status: 0, body: null, code: "TIMEOUT" });
  // The server may have kept it: the cursor stays past it and the lease is free.
  assert.equal(readCursor(briefCursorPath(s.sid)), fs.statSync(s.transcript).size);
  assert.equal(fs.existsSync(leasePath("brief", s.sid)), false);
  ask(s, "Second: add the header test.");
  assert.equal((await briefHandOff("PreCompact", s.payload, { view, dispatch: f.dispatch })).status, "sent");
  const events = JSON.stringify(f.jobs[1].posts[0].body.events);
  assert.equal(events.includes("First:"), false);
  assert.ok(events.includes("Second:"));
  assert.equal(f.jobs[1].posts[0].body.trigger, "precompact");
});

test("briefHandOff with rollback false sends no rollbackTo and keeps the cursor on a spawn failure", async () => {
  const s = session();
  ask(s, "Rename the parser's header field.");
  const view = offView(s.payload);
  const size = fs.statSync(s.transcript).size;
  const failed = flusher(false);
  const r = await briefHandOff("save", s.payload, { view, dispatch: failed.dispatch, rollback: false });
  assert.equal(r.status, "failed");
  assert.equal("rollbackTo" in failed.jobs[0], false);
  assert.equal(readCursor(briefCursorPath(s.sid)), size, "the turns before a switch stay passed");
  assert.equal(fs.existsSync(leasePath("brief", s.sid)), false);
  // A refused post moves no cursor back either.
  const t = session();
  ask(t, "Rename the parser's header field.");
  const f = flusher();
  await briefHandOff("save", t.payload, { view: offView(t.payload), dispatch: f.dispatch, rollback: false });
  await deliver(f.jobs[0], { status: 403, body: { detail: { code: "FORBIDDEN", message: "no" } } });
  assert.equal(readCursor(briefCursorPath(t.sid)), fs.statSync(t.transcript).size);
});

test("briefHandOff with rollback false moves the cursor past a window below the bar or with no events, and holds it on an unrecorded line", async () => {
  // Below a first save's bar: one ask and no edit.
  const s = session();
  ask(s, "Rename the parser's header field.");
  const f = flusher();
  const below = await briefHandOff("PreCompact", s.payload, {
    view: offView(s.payload),
    dispatch: f.dispatch,
    rollback: false,
  });
  assert.equal(below.status, "nothing");
  assert.equal(readCursor(briefCursorPath(s.sid)), fs.statSync(s.transcript).size);
  // The default keeps the cursor before it, so the window grows.
  const d = session();
  ask(d, "Rename the parser's header field.");
  await briefHandOff("PreCompact", d.payload, { view: offView(d.payload), dispatch: f.dispatch });
  assert.equal(fs.existsSync(briefCursorPath(d.sid)), false);
  // No events: a window of switch lines alone.
  const e = session();
  fs.appendFileSync(
    e.transcript,
    `${JSON.stringify({ type: "user", timestamp: new Date().toISOString(), message: { role: "user", content: "loom: help" } })}\n`,
  );
  await briefHandOff("save", e.payload, { view: offView(e.payload), dispatch: f.dispatch, rollback: false });
  assert.equal(readCursor(briefCursorPath(e.sid)), fs.statSync(e.transcript).size);
  // An off-record line that cannot be kept holds the cursor, whatever rollback says.
  const u = session();
  const view = offView(u.payload);
  fs.appendFileSync(
    u.transcript,
    `${JSON.stringify({ type: "user", timestamp: new Date().toISOString(), message: { role: "user", content: "loom: off-record\nOFF-SECRET" } })}\n`,
  );
  ask(u, "Rename the parser's header field.");
  fs.mkdirSync(durablePath("sessions", u.sid), { recursive: true });
  const held = await briefHandOff("save", u.payload, { view, dispatch: f.dispatch, rollback: false });
  assert.equal(held.status, "nothing");
  assert.equal(fs.existsSync(briefCursorPath(u.sid)), false);
  assert.deepEqual(f.jobs, []);
});

test("a refused Stop brief post still rolls back", async () => {
  const s = session();
  // Over a first save's bar: an ask and a dozen events.
  for (let i = 0; i < 6; i++) ask(s, `Step ${i}: rename the parser's header field.`);
  const f = flusher();
  assert.equal(
    (await briefHandOff("Stop", s.payload, { view: offView(s.payload), dispatch: f.dispatch })).status,
    "sent",
  );
  assert.equal(f.jobs[0].rollbackTo, 0);
  await deliver(f.jobs[0], { status: 403, body: { detail: { code: "FORBIDDEN", message: "no" } } });
  assert.equal(readCursor(briefCursorPath(s.sid)), 0);
});

test("a hand-off that throws before its flusher starts releases the lease and keeps the cursor", async () => {
  // Under Claude Code an origin-only server_url is no MCP endpoint: resolveServerUrl throws.
  process.env.CLAUDE_PLUGIN_OPTION_SERVER_URL = process.env.LOOM_BASE_URL;
  try {
    const s = session();
    say(s, 2);
    ask(s, "Rename the parser's header field.");
    const view = offView(s.payload);
    const f = flusher();
    await assert.rejects(memoryHandOff("PreCompact", s.payload, { view, dispatch: f.dispatch }));
    await assert.rejects(briefHandOff("save", s.payload, { view, dispatch: f.dispatch }));
    assert.deepEqual(f.jobs, []);
    for (const kind of ["memory", "brief"]) assert.equal(fs.existsSync(leasePath(kind, s.sid)), false, kind);
    assert.equal(fs.existsSync(memoryCursorPath(s.sid)), false);
    assert.equal(fs.existsSync(briefCursorPath(s.sid)), false);
  } finally {
    delete process.env.CLAUDE_PLUGIN_OPTION_SERVER_URL;
  }
});
