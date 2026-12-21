import "./temp-home.mjs";
import { test } from "node:test";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import assert from "node:assert/strict";
import {
  boundMs,
  derivedBoundMs,
  rttCachePath,
  DEFAULT_BOUND_MS,
  MAX_BOUND_MS,
  MIN_BOUND_MS,
} from "../lib/hook-bounds.mjs";
import { hostEnv } from "./host-env.mjs";

test("a measured round trip derives the bound, clamped to the band", () => {
  assert.equal(derivedBoundMs(100), MIN_BOUND_MS); // a LAN client keeps the floor
  assert.equal(derivedBoundMs(1200), 6000); // a tailnet laptop gets room
  assert.equal(derivedBoundMs(5000), MAX_BOUND_MS); // never past the ceiling
  assert.equal(derivedBoundMs(0), DEFAULT_BOUND_MS);
  assert.equal(derivedBoundMs("nope"), DEFAULT_BOUND_MS);
});

test("env wins, then a fresh cache, then the default", () => {
  const now = 1_000_000;
  assert.deepEqual(boundMs({ envValue: "8000", cache: { rtt_ms: 100, ts: now }, now }), { ms: 8000, source: "env" });
  assert.deepEqual(boundMs({ envValue: "", cache: { rtt_ms: 900, ts: now - 1000 }, now }), { ms: 4500, source: "rtt" });
  assert.deepEqual(
    boundMs({ envValue: undefined, cache: { rtt_ms: 900, ts: now - 7 * 3600 * 1000 }, now }),
    { ms: DEFAULT_BOUND_MS, source: "default" },
    "a stale measurement is not trusted",
  );
  assert.deepEqual(boundMs({ envValue: "0", cache: null, now }), { ms: DEFAULT_BOUND_MS, source: "default" });
});

test("the cache is one file per server", () => {
  const a = rttCachePath("/tmp", "https://loom.example");
  const b = rttCachePath("/tmp", "https://other.example");
  assert.equal(path.dirname(a), path.normalize("/tmp"));
  assert.match(path.basename(a), /^loom-rtt-[0-9a-f]{12}\.json$/);
  assert.notEqual(a, b);
  assert.equal(a, rttCachePath("/tmp", "https://loom.example"));
});

// exitGraceMs reads process.env and a module-level cache, so each case runs in a child.
const CLIENT_URL = new URL("../lib/loom-client.mjs", import.meta.url).href;
const SERVER = "http://127.0.0.1:9";
const THIS_DIR = path.dirname(fileURLToPath(import.meta.url));

function exitGraceIn({ exit, timeout, rttMs }) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-exit-grace-"));
  try {
    if (rttMs !== undefined) {
      fs.writeFileSync(rttCachePath(dir, SERVER), JSON.stringify({ rtt_ms: rttMs, ts: Date.now() }));
    }
    const env = { PATH: process.env.PATH, HOME: dir, TMPDIR: dir, LOOM_BASE_URL: SERVER };
    if (exit !== undefined) env.LOOM_HOOK_EXIT_MS = exit;
    if (timeout !== undefined) env.LOOM_HOOK_TIMEOUT_MS = timeout;
    const run = spawnSync(
      process.execPath,
      [
        "--input-type=module",
        "-e",
        `import { exitGraceMs } from ${JSON.stringify(CLIENT_URL)}; console.log(exitGraceMs());`,
      ],
      { env: hostEnv(env), cwd: THIS_DIR, encoding: "utf8" },
    );
    assert.equal(run.status, 0, run.stderr);
    return Number(run.stdout.trim());
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test("the exit grace follows the request bound unless LOOM_HOOK_EXIT_MS is a positive number", () => {
  assert.equal(exitGraceIn({}), DEFAULT_BOUND_MS);
  assert.equal(exitGraceIn({ timeout: "20000" }), 20000);
  assert.equal(exitGraceIn({ exit: "250", timeout: "20000" }), 250);
  assert.equal(exitGraceIn({ exit: "abc", timeout: "xyz" }), DEFAULT_BOUND_MS);
  assert.equal(exitGraceIn({ exit: "abc" }), DEFAULT_BOUND_MS);
  assert.equal(exitGraceIn({ exit: "abc", rttMs: 1000 }), 5000, "the cached round trip still applies");
});

test("a timeout at the floor pins the grace below a measured bound that removing it restores", () => {
  assert.equal(exitGraceIn({ timeout: "0xbb8", rttMs: 1000 }), DEFAULT_BOUND_MS);
  assert.equal(exitGraceIn({ rttMs: 1000 }), 5000);
});

test("an unusable LOOM_HOOK_EXIT_MS does not hide LOOM_HOOK_TIMEOUT_MS", () => {
  for (const exit of ["abc", "0", "-5", "Infinity", "  "]) {
    assert.equal(exitGraceIn({ exit, timeout: "20000" }), 20000, JSON.stringify(exit));
  }
});
