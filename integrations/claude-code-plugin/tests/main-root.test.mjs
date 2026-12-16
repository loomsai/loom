import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { mainRootOf, recordRoot } from "../lib/main-root.mjs";

const WINDOWS = process.platform === "win32";

/** A fresh real directory, removed after the test, in the spelling realPath
 *  gives (Windows' long names, not a temp path's 8.3 ones). */
function dir(t) {
  const d = fs.realpathSync.native(fs.mkdtempSync(path.join(os.tmpdir(), "loom-main-root-")));
  t.after(() => fs.rmSync(d, { recursive: true, force: true }));
  return d;
}

/** A fake git that answers `out` (null: no answer) and counts its calls. */
function fakeGit(out) {
  const run = (args, cwd, { fallback }) => {
    run.calls.push({ args, cwd });
    return out === null ? fallback : out;
  };
  run.calls = [];
  return run;
}

test("worktree resolves to the main checkout", (t) => {
  const d = dir(t);
  const run = fakeGit(`${d}/main/.git\n${d}/tree`);
  assert.deepEqual(mainRootOf(`${d}/tree/src`, { run }), { root: `${d}/main`, known: true });
  assert.deepEqual(run.calls[0].args, ["rev-parse", "--git-common-dir", "--show-toplevel"]);
});

test("subdirectory resolves to the top", (t) => {
  const d = dir(t);
  fs.mkdirSync(path.join(d, ".git"));
  fs.mkdirSync(path.join(d, "src"));
  // git 2.13+ prints the common dir relative to its working directory.
  assert.deepEqual(mainRootOf(path.join(d, "src"), { run: fakeGit(`../.git\n${d}`) }), { root: d, known: true });
});

test("submodule resolves to its top", (t) => {
  const d = dir(t);
  const run = fakeGit(`${d}/super/.git/modules/lib\n${d}/super/lib`);
  assert.deepEqual(mainRootOf(`${d}/super/lib`, { run }), { root: `${d}/super/lib`, known: true });
});

test("no .git ancestor is known as start", (t) => {
  const d = dir(t);
  assert.deepEqual(mainRootOf(d, { run: fakeGit(null) }), { root: d, known: true });
});

test("git without an answer inside a checkout is not known", (t) => {
  const d = dir(t);
  fs.mkdirSync(path.join(d, ".git"));
  fs.mkdirSync(path.join(d, "src"));
  const start = path.join(d, "src");
  assert.deepEqual(mainRootOf(start, { run: fakeGit(null) }), { root: start, known: false });
  // A worktree's .git is a file.
  const tree = dir(t);
  fs.writeFileSync(path.join(tree, ".git"), "gitdir: /elsewhere\n");
  assert.deepEqual(mainRootOf(tree, { run: fakeGit(null) }), { root: tree, known: false });
});

test("symlinked start inside a checkout, git without an answer, is not known", { skip: WINDOWS }, (t) => {
  const d = dir(t);
  fs.mkdirSync(path.join(d, "repo", ".git"), { recursive: true });
  fs.mkdirSync(path.join(d, "repo", "src"));
  const outside = dir(t);
  const link = path.join(outside, "link");
  fs.symlinkSync(path.join(d, "repo", "src"), link);
  assert.deepEqual(mainRootOf(link, { run: fakeGit(null) }), { root: link, known: false });
});

test("relative common dir is joined on the real start", { skip: WINDOWS }, (t) => {
  const d = dir(t);
  fs.mkdirSync(path.join(d, "repo", ".git"), { recursive: true });
  fs.mkdirSync(path.join(d, "repo", "src"));
  const outside = dir(t);
  const link = path.join(outside, "link");
  fs.symlinkSync(path.join(d, "repo", "src"), link);
  const run = fakeGit(`../.git\n${d}/repo`);
  assert.deepEqual(mainRootOf(link, { run }), { root: path.join(d, "repo"), known: true });
});

test("relative common dir that does not exist is not known", (t) => {
  const d = dir(t);
  fs.mkdirSync(path.join(d, ".git"));
  fs.mkdirSync(path.join(d, "sub"));
  const start = path.join(d, "sub");
  // git 2.5-2.12 in a subdirectory prints `sub/.git`; older ones echo the flag.
  for (const common of ["sub/.git", "--git-common-dir"]) {
    assert.deepEqual(mainRootOf(start, { run: fakeGit(`${common}\n${d}`) }), { root: start, known: false }, common);
  }
});

test("output with U+FFFD is not known", (t) => {
  const d = dir(t);
  fs.mkdirSync(path.join(d, ".git"));
  assert.deepEqual(mainRootOf(d, { run: fakeGit(`${d}/\uFFFD/.git\n${d}/\uFFFD`) }), { root: d, known: false });
});

test("output that is not two lines with an absolute toplevel is not known", (t) => {
  const d = dir(t);
  fs.mkdirSync(path.join(d, ".git"));
  for (const out of [`${d}/.git`, `${d}/.git\nrelative/top`, `${d}/.git\n${d}\nextra`, ""]) {
    assert.deepEqual(mainRootOf(d, { run: fakeGit(out) }), { root: d, known: false }, JSON.stringify(out));
  }
});

test("one git call per start", (t) => {
  const d = dir(t);
  const run = fakeGit(`${d}/.git\n${d}`);
  mainRootOf(d, { run });
  mainRootOf(d, { run });
  assert.equal(recordRoot(d, "claude-code", { run }), d);
  assert.equal(run.calls.length, 1);
  mainRootOf(path.join(d, "x"), { run });
  assert.equal(run.calls.length, 2);
});

test("codex gets an empty record root without git", (t) => {
  const d = dir(t);
  const run = fakeGit(`${d}/.git\n${d}`);
  assert.equal(recordRoot(d, "codex", { run }), "");
  assert.equal(run.calls.length, 0);
});

test("a root git did not give is an empty record root", (t) => {
  const d = dir(t);
  fs.mkdirSync(path.join(d, ".git"));
  assert.equal(recordRoot(d, "claude-code", { run: fakeGit(null) }), "");
  const plain = dir(t);
  assert.equal(recordRoot(plain, "claude-code", { run: fakeGit(null) }), plain, "outside any checkout: the start");
});
