// The cursor lease: one hand-off per session cursor holds it, only its holder
// removes it, and a holder that died is taken over.
import "./temp-home.mjs";
import { mock, test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { UNREADABLE_LEASE_MS, leasePath, readLease, releaseLease, takeLease, waitLease } from "../lib/cursor-lease.mjs";
import { assertMode } from "./host-env.mjs";

// One directory per test, all under one that this process removes on exit.
const ROOT = fs.mkdtempSync(path.join(os.tmpdir(), "loom-lease-"));
process.on("exit", () => fs.rmSync(ROOT, { recursive: true, force: true }));
const tmp = () => fs.mkdtempSync(path.join(ROOT, "t-"));
const posix = process.platform !== "win32";

test("a free lease is taken and a live one is refused with the holder", () => {
  const dir = tmp();
  const now = Date.now();
  const first = takeLease("memory", "s1", { trigger: "Stop", holdMs: 25_000, now, tmp: dir, pid: 7 });
  assert.equal(first.ok, true);
  assert.equal(first.path, leasePath("memory", "s1", { tmp: dir }));
  assert.match(path.basename(first.path), /^loom-memory-lease-[0-9a-f]{12}\.json$/);
  assertMode(first.path, 0o600);
  assert.deepEqual(readLease(first.path), first.lease);
  assert.deepEqual({ ...first.lease, id: "" }, { v: 1, id: "", pid: 7, trigger: "Stop", at: now, until: now + 25_000 });
  assert.match(first.lease.id, /^[0-9a-f]{12}$/);
  const second = takeLease("memory", "s1", { trigger: "PreCompact", holdMs: 25_000, now, tmp: dir });
  assert.deepEqual(second, { ok: false, held: first.lease });
  // Another session, or the same session's brief cursor, has a lease of its own.
  assert.equal(takeLease("memory", "s2", { holdMs: 1, now, tmp: dir }).ok, true);
  assert.equal(takeLease("brief", "s1", { holdMs: 1, now, tmp: dir }).ok, true);
});

test("a take without a positive holdMs throws and writes no lease", () => {
  const dir = tmp();
  for (const holdMs of [undefined, 0, -1, Number.NaN, Infinity]) {
    assert.throws(() => takeLease("memory", "s", { holdMs, tmp: dir }), TypeError);
  }
  assert.equal(fs.existsSync(leasePath("memory", "s", { tmp: dir })), false);
});

test("a lease past its until is taken over", () => {
  const dir = tmp();
  const now = Date.now();
  const dead = takeLease("memory", "s", { trigger: "Stop", holdMs: 1000, now, tmp: dir });
  assert.equal(takeLease("memory", "s", { holdMs: 1000, now: now + 1000, tmp: dir }).ok, false);
  const next = takeLease("memory", "s", { trigger: "PreCompact", holdMs: 25_000, now: now + 1001, tmp: dir });
  assert.equal(next.ok, true);
  assert.notEqual(next.lease.id, dead.lease.id);
  assert.equal(readLease(next.path).trigger, "PreCompact");
});

test("an unreadable lease is taken over 10 s after its mtime and not before", () => {
  const dir = tmp();
  const file = leasePath("memory", "s", { tmp: dir });
  fs.writeFileSync(file, '{"v":1,"id":', { mode: 0o600 });
  const mtime = fs.statSync(file).mtimeMs;
  assert.equal(readLease(file), null);
  const early = takeLease("memory", "s", { holdMs: 60_000, now: mtime + UNREADABLE_LEASE_MS, tmp: dir });
  assert.deepEqual(early, { ok: false, held: null });
  const late = takeLease("memory", "s", { holdMs: 60_000, now: mtime + UNREADABLE_LEASE_MS + 1, tmp: dir });
  assert.equal(late.ok, true);
  assert.deepEqual(readLease(file), late.lease);
});

test("a lease whose write fails is removed, so the next hand-off takes it", () => {
  const dir = tmp();
  const now = Date.now();
  const full = mock.method(fs, "writeSync", () => {
    throw Object.assign(new Error("no space left on device"), { code: "ENOSPC" });
  });
  try {
    assert.deepEqual(takeLease("memory", "s", { holdMs: 25_000, now, tmp: dir }), { ok: false, held: null });
  } finally {
    full.mock.restore();
  }
  assert.equal(fs.existsSync(leasePath("memory", "s", { tmp: dir })), false);
  assert.equal(takeLease("memory", "s", { holdMs: 25_000, now, tmp: dir }).ok, true);
});

test("release removes only the lease whose id matches", () => {
  const dir = tmp();
  const now = Date.now();
  const held = takeLease("brief", "s", { holdMs: 25_000, now, tmp: dir });
  assert.equal(releaseLease(held.path, "000000000000"), false);
  assert.ok(fs.existsSync(held.path));
  assert.equal(releaseLease(held.path, held.lease.id), true);
  assert.equal(fs.existsSync(held.path), false);
  // Gone already, or taken over by another hand-off since: nothing to remove.
  assert.equal(releaseLease(held.path, held.lease.id), false);
  const successor = takeLease("brief", "s", { holdMs: 25_000, now, tmp: dir });
  assert.equal(releaseLease(held.path, held.lease.id), false);
  assert.deepEqual(readLease(successor.path), successor.lease);
});

test("a symlink at the lease path is never taken or removed", { skip: !posix }, () => {
  const dir = tmp();
  const victim = path.join(dir, "victim.json");
  fs.writeFileSync(victim, "keep");
  const file = leasePath("memory", "s", { tmp: dir });
  fs.symlinkSync(victim, file);
  // However old the link: it is never taken over.
  const far = Date.now() + 365 * 24 * 3600_000;
  assert.deepEqual(takeLease("memory", "s", { holdMs: 1, now: far, tmp: dir }), { ok: false, held: null });
  assert.equal(releaseLease(file, "anything"), false);
  assert.ok(fs.lstatSync(file).isSymbolicLink());
  assert.equal(fs.readFileSync(victim, "utf8"), "keep");
});

test("waitLease polls until the holder releases, within the wait, and holds for holdMs from its take", async () => {
  const dir = tmp();
  const held = takeLease("memory", "s", { holdMs: 25_000, tmp: dir });
  const t0 = Date.now();
  const missed = await waitLease("memory", "s", { waitMs: 250, holdMs: 25_000, tmp: dir });
  assert.deepEqual(missed, { ok: false, held: held.lease });
  assert.ok(Date.now() - t0 >= 200, "it waited");
  let releasedAt = Infinity;
  setTimeout(() => {
    releasedAt = Date.now();
    releaseLease(held.path, held.lease.id);
  }, 150);
  const got = await waitLease("memory", "s", { waitMs: 2000, trigger: "save", holdMs: 25_000, tmp: dir });
  assert.equal(got.ok, true);
  assert.equal(got.lease.trigger, "save");
  assert.ok(got.lease.at >= releasedAt, "taken after the release");
  assert.equal(got.lease.until, got.lease.at + 25_000);
  // No wait: one try.
  assert.equal((await waitLease("memory", "s", { holdMs: 25_000, tmp: dir })).ok, false);
});

test("waitLease reads the clock at each try, whatever now a caller passes", async () => {
  const dir = tmp();
  const t0 = Date.now();
  const got = await waitLease("memory", "s", { now: 0, holdMs: 25_000, tmp: dir });
  assert.ok(got.lease.at >= t0);
  assert.equal(got.lease.until, got.lease.at + 25_000);
});
