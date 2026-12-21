import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { ensureLite } from "./install.mjs";

const { version } = JSON.parse(readFileSync(new URL("./package.json", import.meta.url)));
const platform = process.platform + "-" + process.arch;

function fixture(t) {
  const home = mkdtempSync(join(tmpdir(), "loom lite "));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  const release = join(home, ".loom", "runtimes", platform, version);
  const launch = (...args) =>
    spawnSync(process.execPath, [join(import.meta.dirname, "loom-lite.mjs"), ...args], {
      encoding: "utf8",
      env: { ...process.env, HOME: home, USERPROFILE: home },
    });
  return { home, release, launch };
}

test("--version works before the first download", (t) => {
  const { home, launch } = fixture(t);
  const result = launch("--version");
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout.trim(), version);
  assert.deepEqual(readdirSync(home), []);
});

test("a bad download never reaches the installer or leaves a partial executable", async (t) => {
  const { home, release } = fixture(t);
  const download = t.mock.method(globalThis, "fetch", async () => new Response("wrong bytes"));
  await assert.rejects(ensureLite(home, version), /SHA-256 mismatch/);
  assert.deepEqual(readdirSync(release), []);
  download.mock.mockImplementation(async () => new Response(null, { status: 503 }));
  await assert.rejects(ensureLite(home, version), /HTTP 503/);
  assert.deepEqual(readdirSync(release), []);
});

test("the cached supervisor gets the arguments and owns the exit status", {
  skip: process.platform === "win32", // This stand-in uses a Unix shebang.
}, (t) => {
  const { home, release, launch } = fixture(t);
  const bin = join(release, "bin");
  mkdirSync(bin, { recursive: true });
  writeFileSync(
    join(bin, "clickhouse-loom-lite"),
    "#!/usr/bin/env node\nconsole.log(JSON.stringify([process.env.HOME, ...process.argv.slice(2)])); process.exitCode = 42;\n",
    { mode: 0o755 },
  );
  for (const args of [[], ["service", "install", "--path", "my store % $HOME", "--port", "7654"]]) {
    const result = launch(...args);
    assert.equal(result.status, 42, result.stderr);
    assert.deepEqual(JSON.parse(result.stdout), [home, ...args]);
  }
});
