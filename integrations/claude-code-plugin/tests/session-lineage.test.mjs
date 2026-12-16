import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { durablePath, readDurable, updateDurable, writeDurable } from "../lib/durable-state.mjs";
import {
  capSpans,
  forkParent,
  lineageOf,
  newRecord,
  normalizeWorkName,
  offholdPath,
  sessionView,
  setSessionWork,
  startSession,
  workOf,
  writeOffhold,
} from "../lib/session-lineage.mjs";
import { withTmpdir } from "./host-env.mjs";

const WINDOWS = process.platform === "win32";
const ROOT = typeof process.getuid === "function" && process.getuid() === 0;
const NOW = 1_800_000_000_000;

/** A home and a temp directory, removed after the test; `run(fn)` runs `fn`
 *  with this temp directory as the process's. */
function box(t) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-lineage-")));
  const env = { HOME: path.join(dir, "home") };
  const tmp = path.join(dir, "tmp");
  fs.mkdirSync(env.HOME);
  fs.mkdirSync(tmp);
  t.after(() => {
    for (const d of [tmp, path.join(env.HOME, ".loom", "state", "sessions")]) {
      try {
        fs.chmodSync(d, 0o700);
      } catch {
        /* not made */
      }
    }
    fs.rmSync(dir, { recursive: true, force: true });
  });
  const run = (fn) => withTmpdir(tmp, fn);
  const put = (sid, extra) =>
    writeDurable(durablePath("sessions", sid, { env }), {
      ...newRecord({ session_id: sid }, 1, "claude-code"),
      ...extra,
    });
  const read = (sid) => readDurable(durablePath("sessions", sid, { env }));
  /** A transcript whose first rows are `rows`. */
  const transcript = (name, rows) => {
    const file = path.join(dir, `${name}.jsonl`);
    fs.writeFileSync(file, rows.map((r) => JSON.stringify(r)).join("\n") + "\n");
    return file;
  };
  return { dir, env, tmp, run, put, read, transcript };
}

const start = (b, payload, opts = {}) => b.run(() => startSession(payload, { now: NOW, env: b.env, ...opts }));

test("newRecord stores a string client when none is passed", () => {
  const rec = newRecord({ session_id: "AbC" }, 5);
  assert.equal(rec.client, "");
  assert.equal(rec.lineage, "abc");
  assert.equal(rec.session, "AbC");
  assert.deepEqual(rec.closes, []);
});

test("a fresh session gets an on record of its own lineage (rule 6)", (t) => {
  const b = box(t);
  const view = start(b, { session_id: "S1", source: "startup" }, { client: "codex" });
  assert.equal(view.off, false);
  assert.equal(view.startWriteLost, false);
  assert.equal(view.forked, false);
  assert.equal(view.lineage, "s1");
  const got = b.read("S1");
  assert.equal(got.state, "ok");
  assert.equal(got.value.client, "codex");
  assert.equal(got.value.started_ms, NOW);
  assert.equal(lineageOf("S1", { env: b.env }), "s1");
});

test("startSession stamps main_root only from a git answer", (t) => {
  const b = box(t);
  start(b, { session_id: "s1", source: "startup" }, { client: "claude-code", mainRoot: "/w/acme" });
  assert.equal(b.read("s1").value.main_root, "/w/acme", "a record this start creates keeps the root");
  start(b, { session_id: "s2", source: "startup" }, { client: "claude-code" });
  assert.equal(b.read("s2").value.main_root, "", "no root given: empty, which counts for every folder");
  start(b, { session_id: "s1", source: "resume" }, { client: "claude-code", mainRoot: "/elsewhere" });
  assert.equal(b.read("s1").value.main_root, "/w/acme", "rule 1 keeps the value it read");
  b.put("s3");
  start(b, { session_id: "s3", source: "resume" }, { client: "claude-code", mainRoot: "/w/acme" });
  assert.equal("main_root" in b.read("s3").value, false, "rule 1 adds none to an older record");
});

test("resume after reboot keeps off (rule 1)", (t) => {
  const b = box(t);
  b.put("s1", { off: true, ever_off: true, spans: [[10, null]] });
  // A reboot clears the temp directory; the record stands.
  fs.rmSync(b.tmp, { recursive: true });
  fs.mkdirSync(b.tmp);
  const view = start(b, { session_id: "s1", source: "resume" });
  assert.equal(view.off, true);
  assert.deepEqual(view.spans, [[10, null]]);
  assert.equal(b.read("s1").value.started_ms, 1, "a resume keeps its record");
});

test("an unreadable record is off and never written (rule 2)", (t) => {
  const b = box(t);
  const file = durablePath("sessions", "s1", { env: b.env });
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, "{torn", { mode: 0o600 });
  const view = start(b, { session_id: "s1", source: "resume" });
  assert.equal(view.off, true);
  assert.equal(view.unreadable, true);
  assert.equal(fs.readFileSync(file, "utf8"), "{torn");
});

test("fork inherits spans and off (rule 3)", (t) => {
  const b = box(t);
  b.put("parent", {
    lineage: "root",
    off: true,
    ever_off: true,
    spans: [
      [10, 20],
      [30, null],
    ],
    inherited_before_ms: 5,
  });
  const tp = b.transcript("child", [
    { type: "user", sessionId: "PARENT" },
    { type: "user", sessionId: "child" },
  ]);
  const view = start(b, { session_id: "child", source: "startup", transcript_path: tp });
  assert.equal(view.off, true);
  assert.equal(view.lineage, "root");
  assert.deepEqual(view.spans, [
    [10, 20],
    [30, NOW],
    [NOW, null],
  ]);
  assert.equal(view.inheritedBeforeMs, 5);
  assert.equal(view.forked, true);
  assert.equal(b.read("child").value.parent, "parent");
  // The fork's own resume finds its record: a session that continues.
  assert.equal(start(b, { session_id: "child", source: "resume", transcript_path: tp }).forked, false);
});

test("unknown fork parent never sends copied turns (rule 4)", (t) => {
  const b = box(t);
  // Codex names the session it copied in its session_meta row.
  const tp = b.transcript("child", [{ type: "session_meta", payload: { id: "elsewhere" } }]);
  const view = start(b, { session_id: "child", source: "startup", transcript_path: tp });
  assert.equal(view.off, false);
  assert.equal(view.inheritedBeforeMs, NOW);
  assert.equal(view.lineage, "child");
  // A fork the host reports without a transcript to read is unknown too.
  const bare = start(b, { session_id: "bare", source: "fork" });
  assert.equal(bare.inheritedBeforeMs, NOW);
  assert.deepEqual([view.forked, bare.forked], [true, true]);
});

test("fork of an offhold-only parent starts off with its spans", (t) => {
  const b = box(t);
  b.put("parent", { lineage: "parent" });
  b.run(() => writeOffhold({ session_id: "parent" }, 40));
  const tp = b.transcript("child", [{ type: "user", sessionId: "parent" }]);
  const view = start(b, { session_id: "child", source: "startup", transcript_path: tp });
  assert.equal(view.off, true);
  assert.deepEqual(view.spans, [
    [40, NOW],
    [NOW, null],
  ]);
  assert.equal(view.lineage, "parent");
  assert.equal(b.read("child").value.off, true, "the child's own record holds it");
});

test("fork of a recordless offhold parent starts off", (t) => {
  const b = box(t);
  b.run(() => writeOffhold({ session_id: "parent" }, 40, []));
  const tp = b.transcript("child", [{ type: "user", sessionId: "parent" }]);
  const view = start(b, { session_id: "child", source: "startup", transcript_path: tp });
  assert.equal(view.off, true);
  assert.equal(view.inheritedBeforeMs, NOW);
  assert.deepEqual(view.spans, [[NOW, null]]);
  assert.equal(view.lineage, "child");
});

test("/clear of an off session stays off; of an on one, starts fresh (rule 5)", (t) => {
  const b = box(t);
  b.put("old", { off: true, ever_off: true, spans: [[10, null]] });
  const view = start(b, { session_id: "new", source: "clear" }, { priorHost: "OLD" });
  assert.equal(view.off, true);
  assert.equal(view.carried, "clear");
  assert.deepEqual(view.spans, [[NOW, null]]);
  b.put("on", {});
  assert.equal(start(b, { session_id: "new2", source: "clear" }, { priorHost: "on" }).off, false);
  // Only a /clear carries: a new session of the same client starts on.
  assert.equal(start(b, { session_id: "new3", source: "startup" }, { priorHost: "old" }).off, false);
});

test("/clear of a session off only through its offhold stays off", (t) => {
  const b = box(t);
  b.put("old", {});
  b.run(() => writeOffhold({ session_id: "old" }, 40));
  const view = start(b, { session_id: "new", source: "clear" }, { priorHost: "old" });
  assert.equal(view.off, true);
  assert.equal(view.carried, "clear");
});

test("an unwritable fork child keeps its copied spans off", { skip: WINDOWS || ROOT }, (t) => {
  const b = box(t);
  b.put("parent", { ever_off: true, spans: [[10, 20]] });
  fs.chmodSync(path.dirname(durablePath("sessions", "parent", { env: b.env })), 0o500);
  const tp = b.transcript("child", [{ type: "user", sessionId: "parent" }]);
  const view = start(b, { session_id: "child", source: "startup", transcript_path: tp });
  assert.equal(b.read("child").state, "missing");
  assert.equal(view.off, true, "the offhold holds the whole session off");
  assert.equal(view.durableFail, true);
  assert.equal(view.startWriteLost, false);
  assert.deepEqual(view.spans, [[0, null]]);
  // A plain new session with nothing to keep needs no offhold.
  const plain = start(b, { session_id: "plain", source: "startup" });
  assert.equal(plain.off, false);
  assert.equal(fs.existsSync(offholdPath("plain", { tmp: b.tmp })), false);
});

test("a lost start write is reported", { skip: WINDOWS || ROOT }, (t) => {
  const b = box(t);
  b.put("parent", { off: true, ever_off: true, spans: [[10, null]] });
  fs.chmodSync(path.dirname(durablePath("sessions", "parent", { env: b.env })), 0o500);
  fs.chmodSync(b.tmp, 0o500);
  const tp = b.transcript("child", [{ type: "user", sessionId: "parent" }]);
  const view = start(b, { session_id: "child", source: "startup", transcript_path: tp });
  assert.equal(view.startWriteLost, true);
  assert.equal(view.off, false, "with nowhere to hold it, the session reads on");
});

test("a start offhold stores an empty transcript when the file is not written yet", (t) => {
  const b = box(t);
  const missing = path.join(b.dir, "later.jsonl");
  assert.equal(
    b.run(() => writeOffhold({ session_id: "s1", transcript_path: missing }, 7, [[0, null]])),
    true,
  );
  const hold = JSON.parse(fs.readFileSync(offholdPath("s1", { tmp: b.tmp }), "utf8"));
  assert.deepEqual(hold, { v: 1, session: "s1", transcript: "", spans: [[0, null]], at_ms: 7 });
  const there = b.transcript("there", [{}]);
  b.run(() => writeOffhold({ session_id: "s2", transcript_path: there }, 7));
  assert.equal(JSON.parse(fs.readFileSync(offholdPath("s2", { tmp: b.tmp }), "utf8")).transcript, there);
  // Written whole, through a temporary file renamed over the hold: none is left.
  b.run(() => writeOffhold({ session_id: "s2", transcript_path: there }, 9));
  assert.equal(JSON.parse(fs.readFileSync(offholdPath("s2", { tmp: b.tmp }), "utf8")).at_ms, 9);
  assert.deepEqual(
    fs.readdirSync(b.tmp).sort(),
    [offholdPath("s1", { tmp: b.tmp }), offholdPath("s2", { tmp: b.tmp })].map((f) => path.basename(f)).sort(),
  );
});

test("an offhold reads off whatever the record says; one torn or empty holds the whole session", (t) => {
  const b = box(t);
  b.put("s1", { spans: [[1, 2]] });
  const hold = offholdPath("s1", { tmp: b.tmp });
  fs.writeFileSync(hold, JSON.stringify({ v: 1, session: "s1", transcript: "", spans: [[5, null]], at_ms: 5 }), {
    mode: 0o600,
  });
  const read = () => b.run(() => sessionView("s1", { env: b.env }));
  assert.deepEqual(read().spans, [
    [1, 2],
    [5, null],
  ]);
  for (const text of ["nonsense", "", '{"v":1,"spans":[[5,']) {
    fs.writeFileSync(hold, text, { mode: 0o600 });
    const view = read();
    assert.equal(view.off, true);
    assert.equal(view.durableFail, true);
    assert.deepEqual(
      view.spans,
      [
        [0, null],
        [1, 2],
      ],
      JSON.stringify(text),
    );
  }
});

test("forkParent reads the first session id that is not the session's own", (t) => {
  const b = box(t);
  const tp = b.transcript("t", [{ type: "summary" }, { sessionId: "Own" }, { sessionId: "Other" }]);
  assert.equal(forkParent(tp, "own"), "other");
  assert.equal(forkParent(tp, "other"), "own");
  assert.equal(forkParent(path.join(b.dir, "none.jsonl"), "own"), "");
  assert.equal(forkParent("", "own"), "");
  // Rows that name no session or only its own are read past, to the end of a session's own transcript.
  const own = b.transcript(
    "own",
    Array.from({ length: 2000 }, () => ({ sessionId: "own", pad: "x".repeat(1024) })),
  );
  assert.equal(forkParent(own, "own"), "");
  fs.appendFileSync(
    own,
    `${JSON.stringify({ pad: "y".repeat(70 * 1024) })}\n${JSON.stringify({ sessionId: "late" })}\n`,
  );
  assert.equal(forkParent(own, "own"), "late");
});

test("forkParent reads rows whole, so a fork of an off session with a pasted image starts off", (t) => {
  const b = box(t);
  // A first prompt with a pasted screenshot runs to megabytes, and Claude
  // Code writes the row's `sessionId` after its `message`.
  const image = { type: "image", source: { type: "base64", media_type: "image/png", data: "A".repeat(3 << 20) } };
  const prompt = { parentUuid: null, type: "user", message: { role: "user", content: [image] }, sessionId: "Parent-1" };
  const tp = b.transcript("fork", [prompt, { type: "assistant", sessionId: "Parent-1" }]);
  assert.equal(forkParent(tp, "own"), "parent-1");
  assert.equal(forkParent(tp, "parent-1"), "", "its own transcript");
  // Codex: the fork's own `session_meta` comes first, the copied one after
  // it, and both hold the checkout's instructions.
  const meta = (id, text) => ({ type: "session_meta", payload: { id, instructions: text } });
  const long = "x".repeat(80 * 1024);
  for (const first of ["short", long]) {
    const codex = b.transcript("codex", [meta("own", first), meta("Parent-2", long)]);
    assert.equal(forkParent(codex, "own"), "parent-2", first.length);
  }
  b.put("parent-1", { off: true, ever_off: true, spans: [[10, null]] });
  const view = start(b, { session_id: "fork-1", source: "resume", transcript_path: tp });
  assert.deepEqual([view.off, view.forked], [true, true]);
});

test("a transcript that runs past 32 MiB before a row names another session starts as a fork of an unknown session (rule 4)", (t) => {
  const b = box(t);
  // Past what forkParent reads, a row may still name the parent: its copied history is never sent.
  const image = { type: "image", source: { type: "base64", media_type: "image/png", data: "A".repeat(33 << 20) } };
  const tp = b.transcript("fork", [{ type: "user", message: { content: [image] }, sessionId: "parent-1" }]);
  assert.equal(forkParent(tp, "own"), null);
  b.put("parent-1", { off: true, ever_off: true, spans: [[10, null]] });
  const view = start(b, { session_id: "own", source: "resume", transcript_path: tp });
  assert.deepEqual([view.off, view.forked, view.inheritedBeforeMs, view.lineage], [false, true, NOW, "own"]);
  assert.equal(b.read("own").value.parent, "");
});

test("a transcript that ends at 32 MiB or whose read fails also starts as a fork of an unknown session (rule 4)", (t) => {
  const b = box(t);
  // The file fills what forkParent reads with the session's own rows: it never reaches the end.
  const row = `${JSON.stringify({ sessionId: "own", pad: "x".repeat(1000) })}\n`;
  const own = path.join(b.dir, "own.jsonl");
  fs.writeFileSync(own, row.repeat((32 << 20) / row.length));
  fs.appendFileSync(own, "x".repeat((32 << 20) - fs.statSync(own).size));
  assert.equal(forkParent(own, "own"), null);
  if (WINDOWS) return; // a directory does not open there
  // A directory opens and its read fails: what it holds is never known.
  assert.equal(forkParent(b.dir, "own"), null);
  const view = start(b, { session_id: "own", source: "resume", transcript_path: b.dir });
  assert.deepEqual([view.off, view.forked, view.inheritedBeforeMs], [false, true, NOW]);
});

test("capSpans merges the two oldest past 50, so the off range only widens", () => {
  const spans = Array.from({ length: 52 }, (_, i) => [i * 10, i * 10 + 5]);
  spans[1] = [10, null];
  const capped = capSpans(spans);
  assert.equal(capped.length, 50);
  assert.deepEqual(capped[0], [0, null], "an open span stays open");
  assert.deepEqual(
    capSpans([
      [30, 40],
      [10, 20],
    ]),
    [
      [10, 20],
      [30, 40],
    ],
  );
});

const WORK = { name: "ledger-move", org: "o", namespace: "coding", at_ms: 7 };

test("normalizeWorkName strips trailing punctuation and lowercases; new and close are no names", () => {
  assert.equal(normalizeWorkName("Ledger-Move."), "ledger-move");
  assert.equal(normalizeWorkName("v1.2_fix!?"), "v1.2_fix");
  assert.equal(normalizeWorkName("a".repeat(60)), "a".repeat(60));
  for (const bad of ["", "-x", "x-", "two words", "a".repeat(61), "naïve", "new", "Close.", null]) {
    assert.equal(normalizeWorkName(bad), null, String(bad));
  }
});

test("a resumed and a compacted session keep their workstream", (t) => {
  const b = box(t);
  b.put("s1", { work: WORK });
  for (const source of ["resume", "compact"]) {
    assert.deepEqual(start(b, { session_id: "s1", source }).work, WORK, source);
  }
});

test("a fork copies the parent's workstream", (t) => {
  const b = box(t);
  b.put("parent", { work: WORK });
  const tp = b.transcript("child", [{ type: "user", sessionId: "parent" }]);
  assert.deepEqual(start(b, { session_id: "child", source: "startup", transcript_path: tp }).work, WORK);
  assert.deepEqual(b.read("child").value.work, WORK, "the child's own record holds it");
  // A fork of an unknown session has none.
  const lost = b.transcript("lost", [{ type: "user", sessionId: "elsewhere" }]);
  assert.equal(start(b, { session_id: "lost", source: "startup", transcript_path: lost }).work, null);
});

test("a clear starts with none", (t) => {
  const b = box(t);
  b.put("old", { work: WORK });
  assert.equal(start(b, { session_id: "new", source: "clear" }, { priorHost: "old" }).work, null);
  assert.equal(b.read("new").value.work, null);
});

test("a malformed work value reads as none and keeps the record readable", (t) => {
  const b = box(t);
  for (const work of [
    5,
    "ledger-move",
    [],
    { ...WORK, name: "Two Words" },
    { ...WORK, org: "" },
    { ...WORK, at_ms: "7" },
  ]) {
    b.put("s1", { off: true, ever_off: true, spans: [[1, null]], work });
    assert.equal(b.read("s1").state, "ok", JSON.stringify(work));
    const view = b.run(() => sessionView("s1", { env: b.env }));
    assert.deepEqual([view.work, view.off, view.unreadable], [null, true, false], JSON.stringify(work));
  }
  assert.deepEqual(workOf({ ...WORK, extra: 1 }), WORK);
});

test("setSessionWork keeps every other field", (t) => {
  const b = box(t);
  b.put("s1", { lineage: "root", off: true, ever_off: true, spans: [[1, null]], main_root: "/r", later: "kept" });
  const before = b.read("s1").value;
  assert.equal(setSessionWork({ session_id: "s1" }, WORK, { env: b.env }), true);
  assert.deepEqual(b.read("s1").value, { ...before, work: WORK });
  assert.equal(setSessionWork({ session_id: "s1" }, null, { env: b.env }), true);
  assert.deepEqual(b.read("s1").value, { ...before, work: null });
  // A session with no record gets a fresh one holding the binding.
  assert.equal(setSessionWork({ session_id: "s2" }, WORK, { env: b.env, now: NOW, client: "codex" }), true);
  assert.deepEqual(b.read("s2").value, { ...newRecord({ session_id: "s2" }, NOW, "codex"), work: WORK });
  assert.equal(setSessionWork({}, WORK, { env: b.env }), false);
});

/** An `update` that writes, then rewrites the record without `work` (another
 *  writer that read it before) on the first `drops` calls. */
function droppingUpdate(drops) {
  let calls = 0;
  return (file, change) => {
    const got = updateDurable(file, change);
    if (calls++ < drops) {
      const { work: _dropped, ...rest } = readDurable(file).value;
      writeDurable(file, rest);
    }
    return got;
  };
}

test("setSessionWork writes again when an interleaved write dropped the binding", (t) => {
  const b = box(t);
  b.put("s1", {});
  assert.equal(setSessionWork({ session_id: "s1" }, WORK, { env: b.env, update: droppingUpdate(1) }), true);
  assert.deepEqual(b.read("s1").value.work, WORK);
});

test("setSessionWork returns false when the second write is dropped too", (t) => {
  const b = box(t);
  b.put("s1", {});
  assert.equal(setSessionWork({ session_id: "s1" }, WORK, { env: b.env, update: droppingUpdate(2) }), false);
  assert.equal(b.read("s1").value.work, undefined);
});
