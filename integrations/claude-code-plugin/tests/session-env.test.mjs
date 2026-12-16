// The session's shell file (CLAUDE_ENV_FILE): the line that sets the
// session's run id for the commit trailer hook (lib/session-env.mjs), and the
// append both it and the test report's line go through (lib/env-file.mjs).
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { durablePath, writeDurable } from "../lib/durable-state.mjs";
import { writeRunBegun } from "../lib/run-hook.mjs";
import { newRecord } from "../lib/session-lineage.mjs";
import { appendEnvLine } from "../lib/env-file.mjs";
import { exportRunId, runIdEnvLine } from "../lib/session-env.mjs";
import { sessionStatePath, writeJsonFile } from "../lib/tmp-state.mjs";
import { hostEnv, withTmpdir } from "./host-env.mjs";

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const WINDOWS = process.platform === "win32";
const SESSION = "6f1c2a9e-0d4b-4c3a-9e1f-2b7d8c5a4e10";

/** A folder removed after the test, as the file system names it. */
function folder(t) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-session-env-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

/** exportRunId for `sessionId` with the shell file `envFile` on Linux under
 *  Claude Code, with the session's run state in `tmp`: what it returned and
 *  the file's text after. */
function exported(tmp, envFile, sessionId = SESSION, opts = {}) {
  const env = { CLAUDE_ENV_FILE: envFile, ...opts.env };
  const done = withTmpdir(tmp, () =>
    exportRunId({ session_id: sessionId }, { platform: "linux", client: "claude-code", ...opts, env }),
  );
  return { done, text: fs.existsSync(envFile) ? fs.readFileSync(envFile, "utf8") : null };
}

/** What a POSIX shell that reads `envFile`, as Claude Code's shell tool does,
 *  holds in LOOM_RUN_ID. */
function sourced(envFile) {
  return new Promise((resolve) => {
    const child = spawn("sh", ["-c", `. "${envFile}"; echo "run=$LOOM_RUN_ID"`], { env: { PATH: process.env.PATH } });
    let out = "";
    child.stdout.on("data", (c) => (out += c));
    child.on("close", (code) => resolve({ code, out: out.trim() }));
  });
}

test("the run id line quotes the id and is marked as Loom's", () => {
  assert.equal(runIdEnvLine("cc-1234"), "export LOOM_RUN_ID='cc-1234'  # loom: session run id");
});

test("a session's run id is set once in its shell, also across a resume and a compaction", (t) => {
  const tmp = folder(t);
  const envFile = path.join(tmp, "session-env.sh");
  const line = runIdEnvLine(`cc-${SESSION}`);
  assert.deepEqual(exported(tmp, envFile), { done: true, text: `${line}\n` });
  // A resume and a compaction start the hook again with the session's file.
  assert.deepEqual(exported(tmp, envFile), { done: true, text: `${line}\n` });
});

test("the run id is the one run.begin answered, once the session's run state holds it", (t) => {
  const tmp = folder(t);
  const envFile = path.join(tmp, "session-env.sh");
  assert.equal(writeRunBegun(SESSION, "cc-answered-1", { tmp }), true);
  assert.deepEqual(exported(tmp, envFile), { done: true, text: `${runIdEnvLine("cc-answered-1")}\n` });
});

test("an answered id follows the derived one in the file and wins in the shell", { skip: WINDOWS }, async (t) => {
  const tmp = folder(t);
  const envFile = path.join(tmp, "session-env.sh");
  const derived = runIdEnvLine(`cc-${SESSION}`);
  assert.deepEqual(exported(tmp, envFile), { done: true, text: `${derived}\n` });
  // The begin answered another id; the session is resumed or compacted.
  assert.equal(writeRunBegun(SESSION, "cc-answered-1", { tmp }), true);
  assert.deepEqual(exported(tmp, envFile), { done: true, text: `${derived}\n${runIdEnvLine("cc-answered-1")}\n` });
  assert.deepEqual(await sourced(envFile), { code: 0, out: "run=cc-answered-1" });
});

test("no run id is set off the record, on Windows, without the file, under Codex or with the run ledger off", (t) => {
  const tmp = folder(t);
  const envFile = path.join(tmp, "session-env.sh");
  const none = { done: false, text: null };
  assert.deepEqual(exported(tmp, envFile, SESSION, { view: { off: true } }), none);
  assert.deepEqual(exported(tmp, envFile, SESSION, { platform: "win32" }), none);
  assert.deepEqual(exported(tmp, envFile, SESSION, { env: { CLAUDE_ENV_FILE: "" } }), none);
  assert.deepEqual(exported(tmp, envFile, SESSION, { client: "codex" }), none);
  assert.deepEqual(exported(tmp, envFile, SESSION, { env: { LOOM_RUN_LEDGER: "off" } }), none);
  assert.deepEqual(
    exported(tmp, envFile, SESSION, { env: { LOOM_RUN_ID: "triage-1234", LOOM_RUN_LEDGER: "off" } }),
    none,
  );
  // A session that was off the record and is back on gets its line.
  assert.deepEqual(exported(tmp, envFile, SESSION, { view: { off: false, everOff: true } }), {
    done: true,
    text: `${runIdEnvLine(`cc-${SESSION}`)}\n`,
  });
});

test("the run id Claude Code started with wins in the shell over the session's own, also at a resume", {
  skip: WINDOWS,
}, async (t) => {
  const tmp = folder(t);
  const envFile = path.join(tmp, "session-env.sh");
  const own = runIdEnvLine(`cc-${SESSION}`);
  const script = runIdEnvLine("triage-1234");
  // A person starts the session; later a script that began a run exports its id and resumes it.
  assert.deepEqual(exported(tmp, envFile), { done: true, text: `${own}\n` });
  const inherited = { env: { LOOM_RUN_ID: "triage-1234" } };
  assert.deepEqual(exported(tmp, envFile, SESSION, inherited), { done: true, text: `${own}\n${script}\n` });
  assert.deepEqual(exported(tmp, envFile, SESSION, inherited), { done: true, text: `${own}\n${script}\n` });
  assert.deepEqual(await sourced(envFile), { code: 0, out: "run=triage-1234" });
  // The person resumes it again, with no id of their own: the session's run is back.
  assert.deepEqual(exported(tmp, envFile), { done: true, text: `${own}\n${script}\n${own}\n` });
  assert.deepEqual(await sourced(envFile), { code: 0, out: `run=cc-${SESSION}` });
  // A value the trailer block would not write is not kept: the session's own id is.
  assert.deepEqual(exported(tmp, envFile, SESSION, { env: { LOOM_RUN_ID: "a b" } }), {
    done: true,
    text: `${own}\n${script}\n${own}\n`,
  });
});

test("a run id the shell would read as more than a word sets nothing", (t) => {
  const tmp = folder(t);
  const envFile = path.join(tmp, "session-env.sh");
  for (const sessionId of ["", "a b", "x';touch /tmp/y;'", "line\nbreak", "x".repeat(126)]) {
    assert.deepEqual(exported(tmp, envFile, sessionId), { done: false, text: null }, JSON.stringify(sessionId));
  }
  // A stored answer that is not a run id is not used: the derived id is.
  assert.equal(writeJsonFile(sessionStatePath("run", SESSION, { tmp }), { begun: true, run_id: "a b" }), true);
  assert.deepEqual(exported(tmp, envFile), { done: true, text: `${runIdEnvLine(`cc-${SESSION}`)}\n` });
});

test("a line is appended once, on a line of its own, after what the file held", (t) => {
  const dir = folder(t);
  const envFile = path.join(dir, "env.sh");
  assert.equal(appendEnvLine(envFile, "export A=1"), true);
  assert.equal(fs.readFileSync(envFile, "utf8"), "export A=1\n");
  fs.appendFileSync(envFile, "export OTHER=1");
  assert.equal(appendEnvLine(envFile, "export B=2"), true);
  assert.equal(appendEnvLine(envFile, "export A=1"), true);
  assert.equal(fs.readFileSync(envFile, "utf8"), "export A=1\nexport OTHER=1\nexport B=2\n");
  // A file that cannot be read or written holds no line.
  assert.equal(appendEnvLine(dir, "export C=3"), false);
  assert.equal(appendEnvLine(path.join(dir, "missing", "env.sh"), "export C=3"), false);
});

/** The SessionStart hook, as Claude Code runs it, with no server to answer. */
function startSession(box, extra = {}) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [path.join(root, "hooks", "loom-session-start.mjs"), "SessionStart"], {
      env: hostEnv({
        PATH: process.env.PATH,
        HOME: box.home,
        TMPDIR: box.tmp,
        LOOM_BASE_URL: "http://127.0.0.1:9",
        LOOM_AUTO_SIGNUP: "off",
        LOOM_INJECT_CONTEXT: "false",
        CLAUDE_ENV_FILE: box.envFile,
        ...extra,
      }),
      cwd: os.tmpdir(),
    });
    let stdout = "";
    child.stdout.on("data", (c) => (stdout += c));
    child.on("close", (code) => resolve({ code, stdout }));
    child.stdin.end(JSON.stringify({ hook_event_name: "SessionStart", session_id: SESSION, cwd: box.cwd }));
  });
}

function sandbox(t) {
  const dir = folder(t);
  const box = { home: path.join(dir, "home"), tmp: path.join(dir, "tmp"), cwd: path.join(dir, "work") };
  for (const d of [box.home, box.tmp, box.cwd]) fs.mkdirSync(d);
  box.envFile = path.join(box.tmp, "session-env.sh");
  return box;
}

test("a session's start sets its run id in the shell the session's commands run in", { skip: WINDOWS }, async (t) => {
  const box = sandbox(t);
  assert.equal((await startSession(box)).code, 0);
  assert.deepEqual(await sourced(box.envFile), { code: 0, out: `run=cc-${SESSION}` });
});

test("a session that starts off the record sets no run id", { skip: WINDOWS }, async (t) => {
  const box = sandbox(t);
  writeDurable(durablePath("sessions", SESSION, { env: { HOME: box.home } }), {
    ...newRecord({ session_id: SESSION }, 1, "claude-code"),
    off: true,
    ever_off: true,
    spans: [[1, null]],
  });
  const r = await startSession(box);
  assert.match(r.stdout, /still off the record/);
  assert.equal(fs.existsSync(box.envFile), false);
});
