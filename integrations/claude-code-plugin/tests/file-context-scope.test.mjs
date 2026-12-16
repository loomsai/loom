// loom-file-context asks for a file's memory by the repository, not by the
// checkout's folder name: the real hook, started as the host starts it, in
// real checkouts, against a server that filters rows by tag the way
// memory.for_file does (any-of).
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { checkoutRepoIds, forFileBody } from "../lib/file-context.mjs";
import { repoIdentity, resolveScope } from "../lib/loom-client.mjs";
import { placeCache, seedCache } from "./seeded-cache.mjs";
import { hostEnv, withTmpdir } from "./host-env.mjs";

const HOOK = fileURLToPath(new URL("../hooks/loom-file-context.mjs", import.meta.url));
const ACME = "https://github.com/acme/app.git";
const OTHER = "https://github.com/other/app.git";
const FORK = "https://github.com/someone/app.git";
const tagOf = (remote) => `repo:${repoIdentity(remote).id}`;

/** A folder `<base>/<name>` holding README.md: a checkout with one commit when
 *  `remote` is not null (and that remote as `remoteName` when it is a URL). */
function folder(base, name, remote, remoteName = "origin") {
  const dir = path.join(base, name);
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, "README.md"), "# app\n");
  if (remote === null) return dir;
  const git = (...a) => execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...a], { cwd: dir });
  git("init", "-q");
  git("add", ".");
  git("commit", "-qm", "c");
  if (remote) git("remote", "add", remoteName, remote);
  return dir;
}

/** A fake Loom holding `rows` ({path, tags}) in the caller's namespace: a row
 *  is served when the request's tag list is empty or shares a tag with it.
 *  `bodies` lists the memory.for_file requests; `beforeAnswer` runs when one
 *  has arrived and is not answered yet. */
async function loom(rows, beforeAnswer = () => {}) {
  const bodies = [];
  const srv = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      const body = raw ? JSON.parse(raw) : {};
      if (req.url === "/v1/memory.for_file") {
        bodies.push(body);
        beforeAnswer();
      }
      const tags = body.tags || [];
      const hits = rows.filter((r) => r.path === body.path && (!tags.length || tags.some((t) => r.tags.includes(t))));
      const rendered = hits.length ? `Loom: 1 memory anchored to ${body.path} — read before editing:\n- k: v` : "";
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify({ total: hits.length, rendered }));
    });
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  return { bodies, url: `http://127.0.0.1:${srv.address().port}`, close: () => srv.close() };
}

/** The text the hook adds for `payload` in `dir` ("" for none). */
function hook(dir, tmp, url, event, payload, env = {}) {
  placeCache(tmp, url, "t");
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [HOOK, event], {
      cwd: dir,
      env: hostEnv({
        PATH: process.env.PATH,
        HOME: tmp,
        TMPDIR: tmp,
        LOOM_BASE_URL: url,
        LOOM_API_KEY: "t",
        LOOM_ORG: "o",
        LOOM_NAMESPACE: "me",
        ...env,
      }),
    });
    let out = "";
    child.stdout.on("data", (c) => (out += c));
    child.on("close", (code) => {
      assert.equal(code, 0);
      resolve(out.trim() ? JSON.parse(out).hookSpecificOutput.additionalContext : "");
    });
    child.stdin.end(JSON.stringify({ session_id: "s", cwd: dir, ...payload }));
  });
}

const edit = (dir) => ({ tool_name: "Edit", tool_input: { file_path: path.join(dir, "README.md") } });
const read = (dir) => ({ tool_name: "Read", tool_input: { file_path: path.join(dir, "README.md") } });

/** Run `fn(base, tmp)` in two fresh directories, removed afterwards. */
async function withDirs(fn) {
  const base = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-fc-scope-")));
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-fc-scope-tmp-")));
  try {
    await fn(base, tmp);
  } finally {
    for (const d of [base, tmp]) fs.rmSync(d, { recursive: true, force: true });
  }
}

test("forFileBody: the checkout's repository tags when it has any, else the scope's tags", () => {
  const scope = { org: "o", namespace: "me", tags: ["project:app", "repo:abc"], repo: { id: "abc" } };
  assert.deepEqual(forFileBody(scope, "a.py", 300, null, ["abc", "def"]).tags, ["repo:abc", "repo:def"]);
  assert.deepEqual(forFileBody({ ...scope, tags: ["project:app"], repo: null }, "a.py", 300, null, []).tags, [
    "project:app",
  ]);
  // LOOM_PROJECT_SCOPE=namespace: the folder is the namespace and never a tag.
  assert.deepEqual(forFileBody({ ...scope, tags: [], repo: null }, "a.py", 300, null, []).tags, []);
});

test("checkoutRepoIds: the scope's id and each remote's, the scope's first; none without a repository", async () => {
  await withDirs(async (base) => {
    const dir = folder(base, "app", FORK);
    execFileSync("git", ["remote", "add", "acme", ACME], { cwd: dir });
    execFileSync("git", ["remote", "add", "mirror", "git@github.com:Acme/App.git"], { cwd: dir });
    const id = (remote) => repoIdentity(remote).id;
    assert.deepEqual(checkoutRepoIds({ repo: repoIdentity(ACME) }, dir), [id(ACME), id(FORK)]);
    assert.deepEqual(checkoutRepoIds({ repo: repoIdentity(FORK) }, dir), [id(FORK), id(ACME)]);
    assert.deepEqual(checkoutRepoIds({ repo: null }, dir), []);
    process.env.LOOM_REPO_REMOTE = OTHER;
    try {
      assert.deepEqual(checkoutRepoIds({ repo: repoIdentity(OTHER) }, dir), [id(OTHER)], "the one remote it names");
    } finally {
      delete process.env.LOOM_REPO_REMOTE;
    }
    for (let i = 0; i < 16; i++) {
      execFileSync("git", ["remote", "add", `r${i}`, `https://github.com/r${i}/app.git`], { cwd: dir });
    }
    // 19 remotes name 18 repositories (`mirror` is acme's): two more ids than the op's 16 tags.
    assert.equal(checkoutRepoIds({ repo: repoIdentity(FORK) }, dir).length, 16, "18 ids cut to the op's 16 tags");
  });
});

test("two repositories checked out under one folder name do not share file memory", async () => {
  await withDirs(async (base, tmp) => {
    const acme = folder(base, "one/app", ACME);
    const other = folder(base, "two/app", OTHER);
    // What a session in acme/app wrote: the folder's tag and the repository's.
    const srv = await loom([{ path: "README.md", tags: ["project:app", tagOf(ACME)] }]);
    try {
      assert.match(await hook(acme, tmp, srv.url, "PreToolUse", edit(acme)), /anchored to README\.md/);
      assert.equal(await hook(other, tmp, srv.url, "PreToolUse", edit(other)), "", "another repository's row");
      assert.deepEqual(
        srv.bodies.map((b) => b.tags),
        [[tagOf(ACME)], [tagOf(OTHER)]],
      );
    } finally {
      srv.close();
    }
  });
});

test("a worktree of the repository under another folder name gets its file memory", async () => {
  await withDirs(async (base, tmp) => {
    const acme = folder(base, "app", ACME);
    const tree = path.join(base, "app-review");
    execFileSync("git", ["worktree", "add", "-q", tree], { cwd: acme, stdio: "ignore" });
    const srv = await loom([{ path: "README.md", tags: ["project:app", tagOf(ACME)] }]);
    try {
      assert.match(await hook(tree, tmp, srv.url, "PostToolUse", read(tree)), /anchored to README\.md/);
      assert.deepEqual(srv.bodies[0].tags, [tagOf(ACME)]);
    } finally {
      srv.close();
    }
  });
});

test("with no repository identity the folder's tag is what the hook asks by", async () => {
  await withDirs(async (base, tmp) => {
    const local = folder(base, "local/app", ""); // a checkout with no remote
    const plain = folder(base, "plain/app", null); // not a git checkout
    const srv = await loom([{ path: "README.md", tags: ["project:app"] }]);
    try {
      assert.match(await hook(local, tmp, srv.url, "PostToolUse", read(local)), /anchored to README\.md/);
      // Outside git a read starts no lookup; an edit asks by the bare file name.
      assert.equal(await hook(plain, tmp, srv.url, "PostToolUse", read(plain)), "");
      assert.match(await hook(plain, tmp, srv.url, "PreToolUse", edit(plain)), /anchored to README\.md/);
      assert.deepEqual(
        srv.bodies.map((b) => [b.path, b.tags]),
        [
          ["README.md", ["project:app"]],
          ["README.md", ["project:app"]],
        ],
      );
      // A row a checkout with a remote wrote is not this folder's.
      const tagged = await loom([{ path: "README.md", tags: ["project:other", tagOf(ACME)] }]);
      try {
        assert.equal(await hook(local, tmp, tagged.url, "PreToolUse", edit(local)), "");
      } finally {
        tagged.close();
      }
    } finally {
      srv.close();
    }
  });
});

/** Write the checkout's shared repository cache entry, as a hook's index lookup does. */
function cacheEntry(dir, tmp, entry) {
  seedCache(dir, tmp, { ts: Date.now(), ...entry });
}
const UNANSWERED = { indexed: false, unresolved: true };

test("the repository id moving with the cached index match does not hide the checkout's rows", async () => {
  await withDirs(async (base, tmp) => {
    // The scope's id is acme's while the index match is cached and the other remote's
    // once a lookup the server did not answer replaces the entry: the index matched a
    // third remote, or matched origin beside an `upstream` remote. A row carries the id
    // of the moment it was written.
    const third = folder(base, "third/app", FORK);
    execFileSync("git", ["remote", "add", "acme", ACME], { cwd: third });
    const both = folder(base, "both/app", ACME);
    execFileSync("git", ["remote", "add", "upstream", FORK], { cwd: both });
    const cases = [
      [third, { indexed: true, repo: "acme/app", matchedVia: "remote:acme" }, [tagOf(ACME), tagOf(FORK)]],
      [both, { indexed: true, repo: "acme/app", matchedVia: "origin" }, [tagOf(ACME), tagOf(FORK)]],
    ];
    for (const [dir, indexed, cachedTags] of cases) {
      for (const written of [tagOf(ACME), tagOf(FORK)]) {
        const srv = await loom([{ path: "README.md", tags: ["project:app", written] }]);
        try {
          cacheEntry(dir, tmp, indexed);
          const cached = await hook(dir, tmp, srv.url, "PreToolUse", { ...edit(dir), session_id: `c${written}` });
          cacheEntry(dir, tmp, UNANSWERED);
          const after = await hook(dir, tmp, srv.url, "PreToolUse", { ...edit(dir), session_id: `u${written}` });
          assert.match(cached, /anchored to README\.md/);
          assert.match(after, /anchored to README\.md/);
          assert.deepEqual(
            srv.bodies.map((b) => b.tags),
            [cachedTags, [tagOf(FORK), tagOf(ACME)]],
          );
        } finally {
          srv.close();
        }
      }
    }
  });
});

test("a checkout whose remotes are named neither origin nor upstream is asked for by its repository", async () => {
  await withDirs(async (base, tmp) => {
    const acme = folder(base, "one/app", ACME, "github");
    const other = folder(base, "two/app", OTHER, "github");
    // What a session in one/app writes: the scope's tags.
    const written = withTmpdir(tmp, () => resolveScope(acme).tags);
    assert.deepEqual(written, ["project:app", tagOf(ACME)]);
    const srv = await loom([{ path: "README.md", tags: written }]);
    try {
      assert.match(await hook(acme, tmp, srv.url, "PreToolUse", edit(acme)), /anchored to README\.md/);
      assert.equal(await hook(other, tmp, srv.url, "PreToolUse", edit(other)), "", "another repository's row");
      assert.deepEqual(
        srv.bodies.map((b) => b.tags),
        [[tagOf(ACME)], [tagOf(OTHER)]],
      );
    } finally {
      srv.close();
    }
    // With several such remotes the scope's is the first in `git remote` order,
    // the order the index lookup tries them in, and the request names each.
    execFileSync("git", ["remote", "add", "backup", FORK], { cwd: acme });
    assert.deepEqual(
      withTmpdir(tmp, () => resolveScope(acme).tags),
      ["project:app", tagOf(FORK)],
    );
    const both = await loom([{ path: "README.md", tags: written }]);
    try {
      const call = { ...edit(acme), session_id: "two-remotes" };
      assert.match(await hook(acme, tmp, both.url, "PreToolUse", call), /anchored to README\.md/);
      assert.deepEqual(both.bodies[0].tags, [tagOf(FORK), tagOf(ACME)]);
    } finally {
      both.close();
    }
  });
});

test("a row written while the lookup of an index matched by another remote was unanswered is served once it answers", async () => {
  await withDirs(async (base, tmp) => {
    const dir = folder(base, "app", ACME, "github");
    cacheEntry(dir, tmp, UNANSWERED);
    const written = withTmpdir(tmp, () => resolveScope(dir).tags);
    assert.deepEqual(written, ["project:app", tagOf(ACME)], "the repository's id in every cache state");
    const srv = await loom([{ path: "README.md", tags: written }]);
    try {
      cacheEntry(dir, tmp, { indexed: true, repo: "acme/app", matchedVia: "remote:github" });
      assert.match(await hook(dir, tmp, srv.url, "PreToolUse", edit(dir)), /anchored to README\.md/);
      assert.deepEqual(srv.bodies[0].tags, [tagOf(ACME)]);
    } finally {
      srv.close();
    }
  });
});

test("a fork whose parent only the server names is asked about again once a repository lookup answers", async () => {
  await withDirs(async (base, tmp) => {
    const fork = folder(base, "app", FORK);
    // What a session wrote under the cached match: the parent's id, which no remote of the fork has.
    const srv = await loom([{ path: "README.md", tags: ["project:app", tagOf(ACME)] }]);
    const matched = { indexed: true, repo: "acme/app", matchedVia: "fork_of" };
    // The scope's id is read from the entry at any age, so one past its minute counts too.
    const old = { ...UNANSWERED, ts: Date.now() - 5 * 60 * 1000 };
    const cases = [
      ["PostToolUse", read(fork), UNANSWERED],
      ["PreToolUse", edit(fork), UNANSWERED],
      ["PreToolUse", edit(fork), old],
    ];
    try {
      for (const [i, [event, payload, unanswered]] of cases.entries()) {
        const call = { ...payload, session_id: `s${i}` };
        cacheEntry(fork, tmp, unanswered);
        assert.equal(await hook(fork, tmp, srv.url, event, call), "", "the request cannot carry the parent's id");
        cacheEntry(fork, tmp, matched);
        assert.match(await hook(fork, tmp, srv.url, event, call), /anchored to README\.md/, "asked again");
        assert.equal(await hook(fork, tmp, srv.url, event, call), "", "shown once");
      }
      assert.deepEqual(
        srv.bodies.map((b) => b.tags),
        cases.flatMap(() => [[tagOf(FORK)], [tagOf(ACME), tagOf(FORK)]]),
      );
    } finally {
      srv.close();
    }
  });
});

test("a repository lookup answered while a file's request waits does not make its empty answer count", async () => {
  await withDirs(async (base, tmp) => {
    const fork = folder(base, "app", FORK);
    const matched = { indexed: true, repo: "acme/app", matchedVia: "fork_of" };
    const cases = [
      ["PostToolUse", read(fork)],
      ["PreToolUse", edit(fork)],
    ];
    for (const [i, [event, payload]] of cases.entries()) {
      // Another hook's lookup is answered after this request was sent and before its answer.
      const srv = await loom([{ path: "README.md", tags: [tagOf(ACME)] }], () => cacheEntry(fork, tmp, matched));
      try {
        const call = { ...payload, session_id: `w${i}` };
        cacheEntry(fork, tmp, UNANSWERED);
        assert.equal(await hook(fork, tmp, srv.url, event, call), "", "the request carried the fork's id alone");
        assert.match(await hook(fork, tmp, srv.url, event, call), /anchored to README\.md/, "asked again");
        assert.deepEqual(
          srv.bodies.map((b) => b.tags),
          [[tagOf(FORK)], [tagOf(ACME), tagOf(FORK)]],
        );
      } finally {
        srv.close();
      }
    }
  });
});

test("an empty answer under an unanswered repository lookup is no answer, and ends no session's reads", async () => {
  await withDirs(async (base, tmp) => {
    const dir = folder(base, "app", ACME);
    const srv = await loom([]);
    try {
      cacheEntry(dir, tmp, UNANSWERED);
      // More than the three unanswered lookups that end a session's reads: the server answered these.
      for (let i = 0; i < 4; i++) assert.equal(await hook(dir, tmp, srv.url, "PostToolUse", read(dir)), "");
      assert.equal(srv.bodies.length, 4, "each read asks");
      cacheEntry(dir, tmp, { indexed: false });
      for (let i = 0; i < 2; i++) assert.equal(await hook(dir, tmp, srv.url, "PostToolUse", read(dir)), "");
      assert.equal(srv.bodies.length, 5, "an empty answer once a lookup answered is the session's answer");
    } finally {
      srv.close();
    }
  });
});

test("LOOM_REPO_REMOTE names the one repository the hook asks by, whatever the checkout's remotes are", async () => {
  await withDirs(async (base, tmp) => {
    const dir = folder(base, "app", FORK);
    execFileSync("git", ["remote", "add", "acme", ACME], { cwd: dir });
    // A row written before the override was set carries a remote's id.
    const srv = await loom([{ path: "README.md", tags: ["project:app", tagOf(FORK)] }]);
    try {
      const named = await hook(dir, tmp, srv.url, "PreToolUse", edit(dir), { LOOM_REPO_REMOTE: OTHER });
      assert.equal(named, "", "file memory follows the override");
      const unset = await hook(dir, tmp, srv.url, "PreToolUse", { ...edit(dir), session_id: "unset" });
      assert.match(unset, /anchored to README\.md/);
      assert.deepEqual(
        srv.bodies.map((b) => b.tags),
        [[tagOf(OTHER)], [tagOf(FORK), tagOf(ACME)]],
      );
    } finally {
      srv.close();
    }
  });
});
