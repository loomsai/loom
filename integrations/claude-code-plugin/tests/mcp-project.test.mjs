import "./temp-home.mjs";
import { test } from "node:test";
import { execFileSync } from "node:child_process";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";
import {
  clientProcess,
  hostContext,
  processIdentity,
  projectReceiptKey,
  publishProject,
  removeExitedProjects,
  sessionProject,
} from "../lib/mcp-project.mjs";
import { sweepStaleStateFiles } from "../lib/tmp-state.mjs";
import { headerCarries, noteHeaderScope } from "../lib/repo-scope.mjs";

test("a scope receipt belongs to one native process, session and endpoint", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-project-test-"));
  const first = { pid: 10, parent: 1, born: "first", name: "claude" };
  const second = { ...first, pid: 20, born: "second" };
  const identity = (pid) => (pid === first.pid ? first : second);
  const endpoint = "https://loom.example/mcp?schema_profile=plugin";
  const entry = { indexed: true, org: "test", namespace: "code-loom" };
  try {
    const start = publishProject({ cwd: tmp, session_id: "same" }, { pid: first.pid, identity, tmp });
    publishProject({ cwd: tmp, session_id: "same" }, { pid: second.pid, identity, tmp });
    const project = await sessionProject({ pid: first.pid, identity, tmp, waitMs: 0 });
    const peer = await sessionProject({ pid: second.pid, identity, tmp, waitMs: 0 });
    const key = projectReceiptKey(project, endpoint);
    noteHeaderScope(key, entry, { tmp });
    assert.equal(headerCarries(projectReceiptKey(start, endpoint), entry, { tmp }), true);
    assert.equal(headerCarries(projectReceiptKey(peer, endpoint), entry, { tmp }), false);
    assert.equal(headerCarries(projectReceiptKey(start, `${endpoint}&mode=code`), entry, { tmp }), false);
    const next = publishProject({ cwd: tmp, session_id: "next" }, { pid: first.pid, identity, tmp });
    assert.equal(headerCarries(projectReceiptKey(next, endpoint), entry, { tmp }), false);
    assert.equal(projectReceiptKey(null, endpoint), null);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("a session that reads its context refreshes the file, putting off the exited-client check", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-project-test-"));
  const client = { pid: 10, parent: 1, born: "first", name: "claude" };
  try {
    publishProject({ cwd: tmp, session_id: "s" }, { pid: client.pid, identity: () => client, tmp });
    const [file] = fs.readdirSync(tmp).filter((name) => name.startsWith("loom-mcp-project-"));
    const dayAgo = new Date(Date.now() - 25 * 60 * 60 * 1000);
    fs.utimesSync(path.join(tmp, file), dayAgo, dayAgo);
    assert.equal((await sessionProject({ pid: client.pid, identity: () => client, tmp, waitMs: 0 })).session, "s");
    assert.ok(Date.now() - fs.statSync(path.join(tmp, file)).mtimeMs < 60 * 1000);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("an exited client's old context file is removed, a live one's refreshed, a recent one left unqueried", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-project-test-"));
  const live = { pid: 10, parent: 1, born: "live", name: "claude" };
  const gone = { pid: 20, parent: 1, born: "gone", name: "claude" };
  const identity = (pid) => (pid === live.pid ? live : pid === gone.pid ? { ...gone, born: "reused" } : null);
  try {
    publishProject({ cwd: tmp, session_id: "a" }, { pid: live.pid, identity: () => live, tmp });
    publishProject({ cwd: tmp, session_id: "b" }, { pid: gone.pid, identity: () => gone, tmp });
    const files = () => fs.readdirSync(tmp).filter((name) => name.startsWith("loom-mcp-project-"));
    const session = (name) => JSON.parse(fs.readFileSync(path.join(tmp, name))).session;
    const dayAgo = new Date(Date.now() - 25 * 60 * 60 * 1000);
    for (const name of files()) fs.utimesSync(path.join(tmp, name), dayAgo, dayAgo);
    // The stale-state sweep leaves the contexts to this module.
    assert.equal(sweepStaleStateFiles({ tmp }), 0);
    let queried = 0;
    const counted = (pid) => (queried++, identity(pid));
    // One call queries at most `limit` files and leaves the rest to the next.
    removeExitedProjects({ tmp, identity: counted, limit: 1 });
    assert.equal(queried, 1);
    queried = 0;
    removeExitedProjects({ tmp, identity: counted });
    assert.deepEqual(files().map(session), ["a"]);
    assert.ok(Date.now() - fs.statSync(path.join(tmp, files()[0])).mtimeMs < 60 * 1000);
    // A recently refreshed file costs no process query.
    queried = 0;
    removeExitedProjects({ tmp, identity: counted });
    assert.equal(queried, 0);
    // A query that fails (null) leaves the file; the OS saying the process is gone removes it.
    for (const name of files()) fs.utimesSync(path.join(tmp, name), dayAgo, dayAgo);
    removeExitedProjects({ tmp, identity: () => null });
    assert.equal(files().length, 1);
    // ...and is not queried again until it is old again.
    let again = 0;
    removeExitedProjects({ tmp, identity: () => (again++, null) });
    assert.equal(again, 0);
    for (const name of files()) fs.utimesSync(path.join(tmp, name), dayAgo, dayAgo);
    removeExitedProjects({ tmp, identity: (pid) => ({ pid, gone: true }) });
    assert.equal(files().length, 0);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("processIdentity tells a process the OS says is gone from a query that failed", () => {
  const failing =
    (status, stdout = "") =>
    () => {
      throw Object.assign(new Error("exit"), { status, stdout });
    };
  const missing = () => {
    throw Object.assign(new Error("missing"), { code: "ENOENT" });
  };
  const env = { SystemRoot: "C:\\Windows" };
  const gone = { pid: 42, gone: true };
  assert.deepEqual(processIdentity(42, { platform: "linux", read: missing }), gone);
  assert.equal(
    processIdentity(42, {
      platform: "linux",
      read: () => {
        throw Object.assign(new Error("denied"), { code: "EACCES" });
      },
    }),
    null,
  );
  assert.deepEqual(processIdentity(42, { platform: "darwin", run: failing(1) }), gone);
  assert.equal(processIdentity(42, { platform: "darwin", run: failing(null) }), null, "a timeout is no answer");
  assert.deepEqual(processIdentity(42, { platform: "win32", env, run: failing(2) }), gone);
  assert.equal(processIdentity(42, { platform: "win32", env, run: failing(1) }), null);
});

test("the helper walks past a Windows shell named with .exe to its client", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-project-test-"));
  const client = { pid: 10, parent: 1, born: "client", name: "claude.exe" };
  const shell = { pid: 20, parent: 10, born: "shell", name: "bash.exe" };
  const identity = (pid) => (pid === 10 ? client : pid === 20 ? shell : null);
  try {
    publishProject({ cwd: tmp, session_id: "s" }, { pid: 10, identity, tmp });
    assert.equal((await sessionProject({ pid: 20, identity, tmp, waitMs: 0 }))?.session, "s");
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("publish and lookup key the same client under a shell", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-project-test-"));
  const client = { pid: 10, parent: 1, born: "client", name: "codex" };
  const shell = { pid: 20, parent: 10, born: "shell", name: "sh" };
  const identity = (pid) => (pid === 10 ? client : pid === 20 ? shell : null);
  try {
    // A host that starts its hooks under a shell: the hook's parent is the shell.
    assert.deepEqual(clientProcess({ pid: 20, identity }), client);
    assert.equal(publishProject({ cwd: tmp, session_id: "s" }, { pid: 20, identity, tmp })?.session, "s");
    assert.equal(hostContext(client, { tmp })?.session, "s");
    assert.equal((await sessionProject({ pid: 20, identity, tmp, waitMs: 0 }))?.session, "s");
    assert.equal(hostContext({ ...client, born: "reused" }, { tmp }), null);
    assert.equal(hostContext(null, { tmp }), null);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("the native platform supplies this live process's creation identity", () => {
  const failures = [];
  const run = (...args) => {
    const started = Date.now();
    try {
      return execFileSync(...args);
    } catch (error) {
      failures.push({ code: error.code, signal: error.signal, status: error.status, elapsedMs: Date.now() - started });
      throw error;
    }
  };
  const identity = processIdentity(process.pid, { run });
  assert.equal(identity?.pid, process.pid, JSON.stringify(failures));
  assert.equal(identity?.parent, process.ppid);
  assert.ok(identity?.born);
  assert.ok(identity?.name);
  assert.deepEqual(processIdentity(process.pid), identity);
});

test("macOS and Windows process queries parse creation identities without shell interpolation", () => {
  for (const [platform, command, output, expected] of [
    [
      "darwin",
      "ps",
      "  20 Mon Nov 16 19:01:02 2026 claude\n",
      { pid: 30, parent: 20, born: "Mon Nov 16 19:01:02 2026", name: "claude" },
    ],
    [
      "win32",
      "C:\\Windows\\System32\\cscript.exe",
      "claude.exe\t20\t134129772620000000\r\n",
      { pid: 30, parent: 20, born: "134129772620000000", name: "claude.exe" },
    ],
  ]) {
    const run = (bin, args, options) => {
      assert.equal(bin, command);
      assert.equal(options.timeout, 1000);
      assert.equal(options.windowsHide, true);
      assert.equal(options.maxBuffer, 16384);
      if (platform === "darwin") assert.deepEqual(args, ["-p", "30", "-o", "ppid=", "-o", "lstart=", "-o", "ucomm="]);
      else {
        assert.deepEqual(args, [
          "//nologo",
          "//E:JScript",
          "//B",
          fileURLToPath(new URL("../assets/mcp-project-win32.js", import.meta.url)),
          "30",
        ]);
      }
      return output;
    };
    assert.deepEqual(processIdentity(30, { platform, run, env: { SystemRoot: "C:\\Windows" } }), expected);
    assert.equal(processIdentity(30, { platform, run: () => "invalid" }), null);
    assert.equal(
      processIdentity(30, {
        platform,
        run: () => {
          throw new Error("process exited");
        },
      }),
      null,
    );
    assert.equal(processIdentity("30; echo unsafe", { platform, run }), null);
  }
});

test("the Windows helper projects identity metadata and preserves its UTC creation string", () => {
  const source = fs.readFileSync(new URL("../assets/mcp-project-win32.js", import.meta.url), "utf8");
  const output = [];
  const date = "20261117190000.123456+000";
  const processRow = { Name: "客户端.exe", ParentProcessId: 20, CreationDate: date };
  let candidates = [processRow];
  const clock = {
    GetFileTime(local) {
      assert.equal(local, false);
      assert.equal(this.Value, date);
      return "134129772621234560";
    },
  };
  const context = {
    WScript: {
      Arguments: { length: 1, Item: () => "30" },
      StdOut: { WriteLine: (v) => output.push(v) },
      Quit: () => {
        throw new Error("identity unavailable");
      },
    },
    GetObject(uri) {
      assert.equal(uri, "winmgmts:\\\\.\\root\\cimv2");
      return {
        ExecQuery(query, language, flags) {
          assert.equal(query, "SELECT Name,ParentProcessId,CreationDate FROM Win32_Process WHERE ProcessId=30");
          assert.equal(language, "WQL");
          assert.equal(flags, 48);
          return candidates;
        },
      };
    },
    Enumerator: function (rows) {
      let i = 0;
      this.atEnd = () => i >= rows.length;
      this.item = () => rows[i];
      this.moveNext = () => i++;
    },
    ActiveXObject: function (name) {
      assert.equal(name, "WbemScripting.SWbemDateTime");
      return clock;
    },
  };
  vm.runInNewContext(source, context);
  assert.deepEqual(output, ["%E5%AE%A2%E6%88%B7%E7%AB%AF.exe\t20\t134129772621234560"]);
  assert.deepEqual(
    processIdentity(30, { platform: "win32", env: { SystemRoot: "C:\\Windows" }, run: () => output[0] + "\r\n" }),
    {
      pid: 30,
      parent: 20,
      born: "134129772621234560",
      name: "客户端.exe",
    },
  );
  for (const rows of [[], [processRow, processRow]]) {
    candidates = rows;
    output.length = 0;
    assert.throws(() => vm.runInNewContext(source, context), /identity unavailable/);
    assert.equal(output.length, 0);
  }
  context.WScript.Arguments.Item = () => "30; unsafe";
  assert.throws(() => vm.runInNewContext(source, context), /identity unavailable/);
  assert.equal(output.length, 0);
});

test("Windows identity rejects malformed or multiple records and out-of-range PIDs", () => {
  for (const output of [
    "",
    "node.exe\t20\t123\n\n",
    "node.exe\t20\t123\nnode.exe\t20\t123",
    "node.exe\t4294967296\t123",
    "node.exe\t-1\t123",
    "node.exe\t20\t0",
    "%FF.exe\t20\t123",
    "%ZZ.exe\t20\t123",
    "node.exe\t20\t123\textra",
  ])
    assert.equal(
      processIdentity(30, { platform: "win32", env: { SystemRoot: "C:\\Windows" }, run: () => output }),
      null,
    );
  let ran = false;
  assert.equal(
    processIdentity(4294967296, {
      platform: "win32",
      run: () => {
        ran = true;
      },
    }),
    null,
  );
  assert.equal(ran, false);
});

test("Windows identity runs only the absolute system host from the parent OS environment", () => {
  for (const SystemRoot of [undefined, "", "Windows", "C:Windows", "\\\\server\\share\\Windows", "/Windows"]) {
    let ran = false;
    assert.equal(
      processIdentity(30, {
        platform: "win32",
        env: { SystemRoot },
        run: () => {
          ran = true;
          return "node.exe\t20\t123";
        },
      }),
      null,
    );
    assert.equal(ran, false);
  }
  for (const SystemRoot of ["C:\\Windows", "D:\\OS Location"]) {
    const identity = processIdentity(30, {
      platform: "win32",
      env: { SystemRoot },
      run: (host) => {
        assert.equal(host, path.win32.join(SystemRoot, "System32", "cscript.exe"));
        return "node.exe\t20\t123";
      },
    });
    assert.equal(identity?.pid, 30);
  }
});

test("concurrent clients retain exact quote/dollar paths and separate sessions", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-project-test-"));
  try {
    const identities = new Map([
      [10, { pid: 10, parent: 1, born: "first" }],
      [11, { pid: 11, parent: 10, born: "shell1", name: "sh" }],
      [20, { pid: 20, parent: 1, born: "second" }],
      [21, { pid: 21, parent: 20, born: "shell2", name: "sh" }],
    ]);
    const identity = (pid) => identities.get(pid) || null;
    const first = path.join(tmp, 'one "quoted" $literal');
    const second = path.join(tmp, "two 'quoted' $literal");
    assert.ok(publishProject({ cwd: first, session_id: "one" }, { pid: 10, identity, tmp }));
    assert.ok(publishProject({ cwd: second, session_id: "two" }, { pid: 20, identity, tmp }));
    assert.deepEqual(
      (
        await Promise.all([
          sessionProject({ pid: 11, identity, tmp, waitMs: 0 }),
          sessionProject({ pid: 21, identity, tmp, waitMs: 0 }),
        ])
      ).map((project) => project?.cwd),
      [first, second],
    );
    if (process.platform !== "win32")
      for (const file of fs.readdirSync(tmp)) assert.equal(fs.statSync(path.join(tmp, file)).mode & 0o777, 0o600);
    identities.set(30, { pid: 30, parent: 10, born: "nested-client", name: "claude" });
    identities.set(31, { pid: 31, parent: 30, born: "nested-shell", name: "sh" });
    assert.equal(
      await sessionProject({ pid: 31, identity, tmp, waitMs: 0 }),
      null,
      "a nested client never inherits an outer client's context",
    );
    identities.set(10, { pid: 10, parent: 1, born: "reused" });
    assert.equal(await sessionProject({ pid: 11, identity, tmp, waitMs: 0 }), null);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("missing client ancestors return without scheduling a context poll", async (t) => {
  t.mock.method(globalThis, "setTimeout", () => {
    assert.fail("a context write cannot resolve a missing client identity");
  });
  for (const identity of [
    () => null,
    (pid) => ({ pid, parent: 1, born: "shell", name: "sh" }),
    (pid) => ({ pid, parent: pid - 1, born: String(pid), name: "sh" }),
  ]) {
    assert.equal(await sessionProject({ pid: 30, identity, waitMs: 1500 }), null);
  }
});

test("a later context write can complete while the helper waits", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-project-test-"));
  const identity = (pid) => ({ pid, parent: 1, born: "live" });
  try {
    const pending = sessionProject({ pid: 10, identity, tmp, waitMs: 250 });
    publishProject({ cwd: tmp, session_id: "later" }, { pid: 10, identity, tmp });
    assert.equal((await pending)?.cwd, tmp);
    assert.equal(await sessionProject({ pid: 99, identity, tmp, waitMs: 0 }), null);
    assert.equal(publishProject({ cwd: "relative", session_id: "bad" }, { pid: 10, identity, tmp }), null);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});
