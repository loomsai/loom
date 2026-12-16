import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  MAX_SPANS,
  durablePath,
  durableRootState,
  readDurable,
  sweepDurable,
  updateDurable,
  writeDurable,
} from "../lib/durable-state.mjs";
import { newRecord } from "../lib/session-lineage.mjs";
import { OFF_RECORD_KEEP_MS } from "../lib/tmp-state.mjs";
import { assertMode } from "./host-env.mjs";

const FIXTURE = fileURLToPath(new URL("./fixtures/session-record.json", import.meta.url));
const WINDOWS = process.platform === "win32";
const ROOT = typeof process.getuid === "function" && process.getuid() === 0;
const DAY = 24 * 3600 * 1000;

function home(t) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-durable-")));
  t.after(() => {
    for (const sub of ["", "sessions"]) {
      try {
        fs.chmodSync(path.join(dir, ".loom", "state", sub), 0o700);
      } catch {
        /* not made */
      }
    }
    fs.rmSync(dir, { recursive: true, force: true });
  });
  return { HOME: dir };
}

const record = (sid, extra = {}) => ({ ...newRecord({ session_id: sid }, 1000, "claude-code"), ...extra });

test("fixture session id maps to its pinned record file name", () => {
  const fixture = JSON.parse(fs.readFileSync(FIXTURE, "utf8"));
  const file = durablePath("sessions", fixture.session, { env: { HOME: "/h" } });
  // Other readers (the importers) find a session's record by this name: the
  // first 12 hex of sha1 of the lowercased id.
  assert.equal(file, path.join("/h", ".loom", "state", "sessions", "e8de08be81ea.json"));
  assert.equal(durablePath("sessions", fixture.session.toLowerCase(), { env: { HOME: "/h" } }), file);
  assert.equal(durablePath("hooks", "codex-loom-run.mjs", { env: { HOME: "/h" } }).endsWith(".json"), false);
  assert.throws(() => durablePath("other", "x"), /unknown durable state kind/);
});

test("the fixture is a readable session record: off, two spans, a copied-history bound, no closes, a main root", (t) => {
  const env = home(t);
  const fixture = JSON.parse(fs.readFileSync(FIXTURE, "utf8"));
  const file = durablePath("sessions", fixture.session, { env });
  assert.equal(writeDurable(file, fixture), true);
  const got = readDurable(file);
  assert.equal(got.state, "ok");
  assert.deepEqual(got.value, fixture);
  assert.equal(got.value.off, true);
  assert.equal(got.value.spans.length, 2);
  assert.ok(got.value.inherited_before_ms > 0);
  assert.deepEqual(got.value.closes, []);
  assert.equal(got.value.main_root, "/home/u/acme");
});

test("a non-string main_root is unreadable; a record without one, or with an unknown key, reads", (t) => {
  const env = home(t);
  const file = durablePath("sessions", "s1", { env });
  for (const bad of [null, 1, ["/w"], { path: "/w" }]) {
    assert.equal(writeDurable(file, { ...record("s1"), main_root: bad }), true);
    assert.equal(readDurable(file).state, "unreadable", JSON.stringify(bad));
  }
  assert.equal(writeDurable(file, record("s1")), true);
  assert.equal(readDurable(file).state, "ok");
  assert.equal(writeDurable(file, { ...record("s1"), main_root: "", later_field: { x: 1 } }), true);
  assert.equal(readDurable(file).state, "ok");
});

test("a record with a malformed work value stays readable", (t) => {
  const env = home(t);
  const file = durablePath("sessions", "s1", { env });
  for (const work of [5, "x", null, { name: 1 }]) {
    assert.equal(writeDurable(file, { ...record("s1"), work }), true);
    assert.equal(readDurable(file).state, "ok", JSON.stringify(work));
  }
});

test("a missing record reads missing; torn JSON or a wrong shape reads unreadable", (t) => {
  const env = home(t);
  const file = durablePath("sessions", "s1", { env });
  assert.deepEqual(readDurable(file), { state: "missing" });
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, '{"v":1,"session":', { mode: 0o600 });
  assert.equal(readDurable(file).state, "unreadable");
  for (const bad of [
    { ...record("s1"), v: 2 },
    { ...record("s1"), off: "yes" },
    {
      ...record("s1"),
      spans: [
        [5, null],
        [1, 2],
      ],
    },
    { ...record("s1"), spans: Array.from({ length: MAX_SPANS + 1 }, (_, i) => [i, i]) },
    { ...record("s1"), closes: [[1, 2]] },
    { ...record("s1"), no_recall: null },
  ]) {
    fs.writeFileSync(file, JSON.stringify(bad), { mode: 0o600 });
    assert.equal(readDurable(file).state, "unreadable", JSON.stringify(bad).slice(0, 80));
  }
  // An unknown key is kept and ignored; a missing `closes` reads as none.
  const { closes: _, ...older } = record("s1");
  fs.writeFileSync(file, JSON.stringify({ ...older, main_root: "/w" }), { mode: 0o600 });
  assert.equal(readDurable(file).state, "ok");
  assert.equal(readDurable(file).value.main_root, "/w");
});

test("planted symlink reads unreadable, and so does a hard link", { skip: WINDOWS }, (t) => {
  const env = home(t);
  const file = durablePath("sessions", "s1", { env });
  const real = path.join(env.HOME, "real.json");
  fs.writeFileSync(real, JSON.stringify(record("s1")), { mode: 0o600 });
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.symlinkSync(real, file);
  assert.equal(readDurable(file).state, "unreadable");
  fs.unlinkSync(file);
  fs.linkSync(real, file);
  assert.equal(readDurable(file).state, "unreadable");
  // An update never writes over a record it cannot read.
  assert.deepEqual(
    updateDurable(file, () => record("s1", { off: true })),
    { ok: false, value: null },
  );
  assert.equal(JSON.parse(fs.readFileSync(real, "utf8")).off, false);
});

test("a write is a private file renamed into place, retried on a sharing violation", (t) => {
  const env = home(t);
  const file = durablePath("sessions", "s1", { env });
  assert.equal(writeDurable(file, record("s1")), true);
  assertMode(file, 0o600);
  assertMode(path.dirname(file), 0o700);
  let calls = 0;
  const busy = (n) => (from, to) => {
    calls += 1;
    if (calls <= n) throw Object.assign(new Error("busy"), { code: "EPERM" });
    fs.renameSync(from, to);
  };
  assert.equal(writeDurable(file, record("s1", { off: true }), { rename: busy(2) }), true);
  assert.equal(readDurable(file).value.off, true);
  calls = 0;
  assert.equal(writeDurable(file, record("s1", { off: false }), { rename: busy(9) }), false);
  assert.equal(calls, 4, "three retries after the first try");
  assert.equal(readDurable(file).value.off, true, "the record stays as it was");
  assert.deepEqual(
    fs.readdirSync(path.dirname(file)).filter((n) => n.endsWith(".tmp")),
    [],
    "no temporary file is left",
  );
  calls = 0;
  const other = () => {
    calls += 1;
    throw Object.assign(new Error("no"), { code: "ENOSPC" });
  };
  assert.equal(writeDurable(file, record("s1"), { rename: other }), false);
  assert.equal(calls, 1, "another error is not retried");
});

test("an unlistable sessions directory reads unreadable; a missing one reads ok", { skip: WINDOWS || ROOT }, (t) => {
  const env = home(t);
  assert.equal(durableRootState({ env }), "ok");
  const dir = path.dirname(durablePath("sessions", "s1", { env }));
  fs.mkdirSync(dir, { recursive: true });
  assert.equal(durableRootState({ env }), "ok");
  fs.chmodSync(dir, 0o000);
  assert.equal(durableRootState({ env }), "unreadable");
  assert.equal(readDurable(durablePath("sessions", "s1", { env })).state, "unreadable");
});

function aged(file, value, now, ageMs) {
  writeDurable(file, value);
  const at = new Date(now - ageMs);
  fs.utimesSync(file, at, at);
}

test("the sweep keeps an ever-off record whatever its age", (t) => {
  const env = home(t);
  const now = Date.now();
  const t0 = now - 101 * DAY;
  const off = durablePath("sessions", "off", { env });
  const plain = durablePath("sessions", "plain", { env });
  const young = durablePath("sessions", "young", { env });
  aged(
    off,
    record("off", {
      ever_off: true,
      spans: [[t0, t0 + 2 * 3600 * 1000]],
      transcript: path.join(env.HOME, "gone.jsonl"),
    }),
    now,
    100 * DAY,
  );
  const before = fs.readFileSync(off);
  aged(plain, record("plain"), now, 100 * DAY);
  aged(young, record("young"), now, OFF_RECORD_KEEP_MS - DAY);
  const tmp = `${plain}.1.abc.tmp`;
  fs.writeFileSync(tmp, "{}");
  fs.utimesSync(tmp, new Date(now - 2 * 3600 * 1000), new Date(now - 2 * 3600 * 1000));
  const result = sweepDurable({ env, now });
  assert.equal(result.removed, 2);
  assert.deepEqual(fs.readFileSync(off), before, "byte for byte");
  assert.equal(fs.existsSync(plain), false);
  assert.equal(fs.existsSync(tmp), false);
  assert.equal(fs.existsSync(young), true);
});

test("kept files never stall the sweep", (t) => {
  const env = home(t);
  const now = Date.now();
  for (const sid of ["a", "b", "c", "d"]) {
    aged(durablePath("sessions", sid, { env }), record(sid, { ever_off: true, spans: [[1, 2]] }), now, 100 * DAY);
  }
  const plain = durablePath("sessions", "plain", { env });
  aged(plain, record("plain"), now, 100 * DAY);
  for (let k = 0; k < 5; k++) sweepDurable({ env, now: now + k, limit: 3 });
  assert.equal(fs.existsSync(plain), false);
  assert.equal(fs.readdirSync(path.dirname(plain)).length, 4);
});

test("hook markers are never swept", (t) => {
  const env = home(t);
  const now = Date.now();
  const marker = durablePath("hooks", "codex-loom-run.mjs", { env });
  fs.mkdirSync(path.dirname(marker), { recursive: true });
  fs.writeFileSync(marker, "");
  fs.utimesSync(marker, new Date(now - 400 * DAY), new Date(now - 400 * DAY));
  sweepDurable({ env, now });
  assert.equal(fs.existsSync(marker), true);
});
