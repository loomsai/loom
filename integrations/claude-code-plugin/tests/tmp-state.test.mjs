import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { offholdPath } from "../lib/session-lineage.mjs";
import {
  OFF_RECORD_KEEP_MS,
  readCursor,
  readJsonFile,
  readSessionState,
  sessionStatePath,
  sweepStaleStateFiles,
  tmpStatePath,
  touchPrivateFile,
  writeCursor,
  writeJsonFile,
  writeSessionState,
} from "../lib/tmp-state.mjs";

const sha12 = (s) => crypto.createHash("sha1").update(s).digest("hex").slice(0, 12);

test("state files keep the names hooks have always used (state survives an upgrade)", () => {
  assert.equal(sessionStatePath("run", "abc", { tmp: "/t" }), path.join("/t", `loom-run-${sha12("abc")}.json`));
  assert.equal(sessionStatePath("wm", "", { tmp: "/t" }), path.join("/t", `loom-wm-${sha12("nosession")}.json`));
  assert.equal(
    sessionStatePath("prompt-recall-first", "abc", { tmp: "/t", ext: "" }),
    path.join("/t", `loom-prompt-recall-first-${sha12("abc")}`),
  );
  assert.equal(
    tmpStatePath("taskq", "https://x|o|n", { tmp: "/t" }),
    path.join("/t", `loom-taskq-${sha12("https://x|o|n")}.json`),
  );
  assert.ok(!sessionStatePath("x", "../../etc/passwd", { tmp: "/t" }).includes(".."), "the id is hashed, never a path");
});

test("JSON and cursor files read their fallback when missing or malformed", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-tmpstate-"));
  const f = path.join(dir, "s.json");
  assert.deepEqual(readJsonFile(f), {});
  assert.equal(readJsonFile(f, null), null);
  fs.writeFileSync(f, "{nope");
  assert.deepEqual(readJsonFile(f, []), []);
  assert.equal(writeJsonFile(f, { a: 1 }), true);
  assert.deepEqual(readJsonFile(f), { a: 1 });
  assert.equal(writeJsonFile(path.join(dir, "missing", "x.json"), {}), false);
  const c = path.join(dir, "c.offset");
  assert.equal(readCursor(c), 0);
  writeCursor(c, 42);
  assert.equal(readCursor(c), 42);
  fs.writeFileSync(c, "garbage");
  assert.equal(readCursor(c), 0);
  fs.writeFileSync(c, "-5");
  assert.equal(readCursor(c), 0);
});

test("one session-state file per (hook, session); missing, garbage and non-objects read as {}", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-tmpstate-"));
  assert.match(path.basename(sessionStatePath("testgate", "s-1", { tmp })), /^loom-testgate-[0-9a-f]{12}\.json$/);
  assert.notEqual(sessionStatePath("testgate", "s-1", { tmp }), sessionStatePath("blast", "s-1", { tmp }));
  assert.deepEqual(readSessionState("blast", "s", { tmp }), {});
  assert.equal(writeSessionState("blast", "s", { sig: { "a.cpp": "x" } }, { tmp }), true);
  assert.deepEqual(readSessionState("blast", "s", { tmp }), { sig: { "a.cpp": "x" } });
  for (const junk of ["{not json", "[1,2]", "null", "7"]) {
    fs.writeFileSync(sessionStatePath("blast", "s", { tmp }), junk);
    assert.deepEqual(readSessionState("blast", "s", { tmp }), {}, junk);
  }
  assert.equal(writeSessionState("blast", "s", { ok: 1 }, { tmp: path.join(tmp, "missing-dir") }), false);
});

// Windows sets a file's times only through a handle that may write.
test("touchPrivateFile moves a state file's mtime to now, on every OS", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-tmpstate-"));
  const f = path.join(dir, "s.json");
  assert.equal(writeJsonFile(f, { a: 1 }), true);
  const old = new Date(Date.now() - 3_600_000);
  fs.utimesSync(f, old, old);
  assert.equal(touchPrivateFile(f), true);
  assert.ok(fs.statSync(f).mtimeMs > old.getTime() + 3_000_000);
  assert.equal(touchPrivateFile(path.join(dir, "missing.json")), false);
  // A hard link planted at a state name is not ours to keep alive.
  fs.linkSync(f, path.join(dir, "linked.json"));
  assert.equal(touchPrivateFile(f), false);
});

test("no sweep of other state, an older plugin's included, takes an offhold file or a code event file", () => {
  // The stale-state sweep's pattern for every other kind of state: older plugins
  // remove what it takes after a day, whatever the file holds.
  const others = [
    /^loom-(?!mcp-project-|code-events)(?:[a-z0-9-]+-[0-9a-f]{12}(?:\.[a-z]+)?|(?:recalled|code-trace)-[\w-]+\.json)$/,
    /^loom-(?!shunt-log-|mcp-project-)(?:[a-z0-9-]+-[0-9a-f]{12}(?:\.[a-z]+)?|(?:recalled|code-trace)-[\w-]+\.json)$/,
    /^loom-(?:[a-z0-9-]+-[0-9a-f]{12}(?:\.[a-z]+)?|(?:recalled|code-trace)-[\w-]+\.json)$/,
  ];
  const hold = path.basename(offholdPath("s1", { tmp: os.tmpdir() }));
  assert.match(hold, /^loom-offhold-[0-9a-f]{12}\.hold\.json$/);
  // lib/code-events.mjs's spool, claim and retry files: their lines wait for a server that may answer 404 for days.
  const events = [
    "loom-code-events-0123456789ab.events.jsonl",
    "loom-code-events-claim-0123456789ab.events.jsonl",
    "loom-code-events-retry-0123456789abcdef.jsonl",
  ];
  for (const re of others) {
    assert.doesNotMatch(hold, re);
    assert.doesNotMatch(`${hold}.4242.a1b2c3.tmp`, re);
    for (const name of events) assert.doesNotMatch(name, re);
  }
});

test("the offhold file outlives the stale sweep while its transcript exists", (t) => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-offhold-sweep-"));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const now = Date.now();
  const transcript = path.join(tmp, "session.jsonl");
  fs.writeFileSync(transcript, "{}\n");
  const hold = offholdPath("s1", { tmp });
  writeJsonFile(hold, { v: 1, session: "s1", transcript, spans: [[1, null]], at_ms: 1 });
  const old = new Date(now - 30 * 24 * 3600 * 1000);
  fs.utimesSync(hold, old, old);
  sweepStaleStateFiles({ tmp, now });
  assert.equal(fs.existsSync(hold), true, "its transcript is still there");
  fs.rmSync(transcript);
  sweepStaleStateFiles({ tmp, now });
  assert.equal(fs.existsSync(hold), false, "an offhold over 24 h whose transcript is gone is swept");
});

test("a fresh offhold that names a transcript not yet written survives a sweep", (t) => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-offhold-sweep-"));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const now = Date.now();
  const fresh = offholdPath("fresh", { tmp });
  writeJsonFile(fresh, { v: 1, session: "fresh", transcript: path.join(tmp, "later.jsonl"), spans: [], at_ms: now });
  // Written before its transcript existed: no transcript named, kept until the long bound.
  const empty = offholdPath("empty", { tmp });
  writeJsonFile(empty, { v: 1, session: "empty", transcript: "", spans: [], at_ms: 1 });
  const month = new Date(now - 30 * 24 * 3600 * 1000);
  fs.utimesSync(empty, month, month);
  const torn = offholdPath("torn", { tmp });
  fs.writeFileSync(torn, "{", { mode: 0o600 });
  fs.utimesSync(torn, month, month);
  sweepStaleStateFiles({ tmp, now });
  assert.equal(fs.existsSync(fresh), true);
  assert.equal(fs.existsSync(empty), true);
  assert.equal(fs.existsSync(torn), true);
  const old = new Date(now - OFF_RECORD_KEEP_MS - 1000);
  for (const file of [empty, torn]) fs.utimesSync(file, old, old);
  sweepStaleStateFiles({ tmp, now });
  assert.equal(fs.existsSync(empty), false);
  assert.equal(fs.existsSync(torn), false);
});

test("an offhold's temporary file left by a stopped write is swept after a day", (t) => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-offhold-sweep-"));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const now = Date.now();
  const left = `${offholdPath("s1", { tmp })}.4242.a1b2c3.tmp`;
  fs.writeFileSync(left, "{", { mode: 0o600 });
  sweepStaleStateFiles({ tmp, now });
  assert.equal(fs.existsSync(left), true, "a fresh one may be a write in flight");
  const old = new Date(now - 2 * 24 * 3600 * 1000);
  fs.utimesSync(left, old, old);
  sweepStaleStateFiles({ tmp, now });
  assert.equal(fs.existsSync(left), false);
});
