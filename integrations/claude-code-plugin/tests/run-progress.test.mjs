// The run's live state (lib/run-progress.mjs): the marker that orders the
// hooks' reports, when a tool call is due one, and what a report says.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import {
  DOING_MAX,
  SIGNAL_EVENTS,
  THROTTLE_MS,
  checkoutFacts,
  claimSend,
  codexRunLine,
  endRunState,
  firstSentence,
  jobSignal,
  lastActionOf,
  noteSignal,
  progressBody,
  progressDue,
  readProgressMarker,
  reportsTurns,
  signalPatch,
  snapshotOf,
} from "../lib/run-progress.mjs";
import { OFF_PROGRESS_KEYS, offAllows } from "../lib/off-record-gate.mjs";
import { repoIdentity } from "../lib/loom-client.mjs";
import { beginBody, markedBegin } from "../lib/run-hook.mjs";
import { sessionStatePath, writeJsonFile } from "../lib/tmp-state.mjs";

const FIXTURES = new URL("./fixtures/", import.meta.url);
const hookPayload = (client, name) =>
  JSON.parse(fs.readFileSync(new URL(`hook-payloads/${client}/${name}.json`, FIXTURES), "utf8"));
const WIRE = JSON.parse(fs.readFileSync(new URL("run-ledger-wire.json", FIXTURES), "utf8"));

function tmpDir(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-run-progress-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

const LEDGER_ON = { LOOM_MODE: "both" };

test("only Claude Code's launcher and Codex report turns", () => {
  assert.equal(reportsTurns(["node", "/p/hooks/loom-record.mjs", "Stop"], {}), true);
  // Its detached copy runs as the launcher too.
  assert.equal(reportsTurns(["node", "/p/hooks/loom-record.mjs", "Stop", "-", "/tmp/job.json"], {}), true);
  assert.equal(reportsTurns(["node", "/p/hooks/loom-run.mjs", "Stop", "codex"], {}), true);
  // The generic wiring and Cline run loom-run with no turn's end to report.
  assert.equal(reportsTurns(["node", "/p/hooks/loom-run.mjs", "UserPromptSubmit"], {}), false);
  assert.equal(reportsTurns(["node", "/p/hooks/loom-run.mjs", "UserPromptSubmit", "cline"], {}), false);
});

test("each host event sets the turn and wait it means, from the hosts' own payloads", () => {
  const turns = { turns: true };
  const cc = (name) => hookPayload("claude-code", name);
  const cx = (name) => hookPayload("codex", name);
  assert.deepEqual(signalPatch("UserPromptSubmit", {}, turns), { turn_open: true, waiting: "" });
  assert.deepEqual(signalPatch("Stop", cc("stop"), turns), { turn_open: false, waiting: "" });
  assert.deepEqual(signalPatch("Stop", cx("stop"), turns), { turn_open: false, waiting: "" });
  for (const name of ["interrupt", "interrupt-permission"]) {
    assert.deepEqual(signalPatch("Interrupt", cc(name), turns), { turn_open: false, waiting: "" }, name);
  }
  assert.deepEqual(signalPatch("Interrupt", cx("interrupt"), turns), { turn_open: false, waiting: "" });
  assert.deepEqual(signalPatch("PermissionRequest", cc("permission-request"), turns), { waiting: "permission" });
  assert.deepEqual(signalPatch("PermissionRequest", cx("permission-request"), turns), { waiting: "permission" });
  assert.deepEqual(signalPatch("Notification", cc("notification-permission"), turns), { waiting: "permission" });
  assert.equal(signalPatch("Notification", { notification_type: "auth_success" }, turns), null);
  assert.equal(signalPatch("PreToolUse", { tool_name: "Read" }, turns), null);
  assert.equal(signalPatch("PostToolUse", {}, turns), null);
  // A host that reports no turn's end never writes one.
  assert.deepEqual(signalPatch("UserPromptSubmit", {}, { turns: false }), { waiting: "" });
  assert.deepEqual(signalPatch("Stop", {}, { turns: false }), { waiting: "" });
});

test("a question asked in the session stays one through the permission prompt Claude Code shows for it", () => {
  // The host's own order: PreToolUse, PermissionRequest of the same tool, then
  // a permission notification that names no tool.
  const asked = { waiting: "asked_in_session", turn_open: true };
  const cc = (name) => hookPayload("claude-code", name);
  assert.deepEqual(signalPatch("PreToolUse", cc("ask-user-question"), { turns: true }), asked);
  assert.equal(signalPatch("PermissionRequest", cc("permission-request-ask"), { turns: true, marker: asked }), null);
  // A question whose PreToolUse noted nothing (a hook that ran late or not at all).
  assert.deepEqual(signalPatch("PermissionRequest", cc("permission-request-ask"), { turns: true }), asked);
  const notification = cc("notification-permission");
  assert.equal(signalPatch("Notification", notification, { turns: true, marker: asked }), null);
  // A permission prompt no PermissionRequest announced (the sandbox's network prompt).
  assert.deepEqual(signalPatch("Notification", notification, { turns: true, marker: { waiting: "" } }), {
    waiting: "permission",
  });
});

test("in auto mode a choice left to the person waits like a permission prompt, inside an open turn", () => {
  // Auto mode raises no PermissionRequest for it: the notification comes alone.
  const input = hookPayload("claude-code", "notification-agent-input");
  const waits = { waiting: "permission" };
  assert.deepEqual(
    signalPatch("Notification", input, { turns: true, marker: { turn_open: true, waiting: "" } }),
    waits,
  );
  assert.deepEqual(
    signalPatch("Notification", input, { turns: true, marker: { turn_open: null, waiting: "" } }),
    waits,
  );
  const asked = { turn_open: true, waiting: "asked_in_session" };
  assert.equal(signalPatch("Notification", input, { turns: true, marker: asked }), null);
  assert.equal(signalPatch("Notification", input, { turns: true, marker: { turn_open: false, waiting: "" } }), null);
});

test("an idle prompt ends the turn, also one the marker reads ended, whose Stop report may have been lost", () => {
  const idle = hookPayload("claude-code", "notification-idle");
  const closed = { turn_open: false, waiting: "" };
  for (const marker of [
    { turn_open: true, waiting: "" },
    { turn_open: null, waiting: "" },
    { turn_open: false, waiting: "permission" },
    closed,
  ]) {
    assert.deepEqual(signalPatch("Notification", idle, { turns: true, marker }), closed, JSON.stringify(marker));
  }
  // A host that reports no turn's end clears a wait and nothing else.
  assert.deepEqual(signalPatch("Notification", idle, { turns: false, marker: { waiting: "permission" } }), {
    waiting: "",
  });
  assert.equal(signalPatch("Notification", idle, { turns: false, marker: { waiting: "" } }), null);
});

test("every stamp is above the last one, also when the clock went back", (t) => {
  const tmp = tmpDir(t);
  const sid = "s-seq";
  const a = noteSignal("UserPromptSubmit", { session_id: sid }, { turns: true, tmp, now: 5000 });
  assert.deepEqual(a, { at: 5000, turn_open: true, waiting: "", seq: 5000 });
  const b = noteSignal("PermissionRequest", { session_id: sid }, { turns: true, tmp, now: 4000 });
  assert.deepEqual(b, { at: 4000, turn_open: true, waiting: "permission", seq: 5001 });
  // A tool call that ran clears the wait and keeps the turn open.
  const c = claimSend(sid, { turns: true, tmp, now: 4500 });
  assert.deepEqual(c, { at: 4500, turn_open: true, waiting: "", seq: 5002 });
  const d = noteSignal("Stop", { session_id: sid }, { turns: true, tmp, now: 9000 });
  assert.equal(d.seq, 9000);
  assert.deepEqual(readProgressMarker(sid, { tmp }), d);
  // An event that changes nothing writes nothing.
  assert.equal(noteSignal("PreToolUse", { session_id: sid, tool_name: "Read" }, { turns: true, tmp, now: 9500 }), null);
  assert.equal(noteSignal("Stop", {}, { turns: true, tmp, now: 9500 }), null);
  assert.equal(readProgressMarker(sid, { tmp }).seq, 9000);
  endRunState(sid, { tmp });
  assert.deepEqual(readProgressMarker(sid, { tmp }), { at: 0, turn_open: null, waiting: "", seq: 0 });
});

test("a copy sends only a well-formed snapshot from its job", () => {
  const marker = { at: 1, turn_open: true, waiting: "permission", seq: 7 };
  const snap = snapshotOf(marker);
  assert.deepEqual(snap, { turn_open: true, waiting: "permission", seq: 7 });
  assert.deepEqual(jobSignal({ loom_run_signal: snap }), snap);
  assert.deepEqual(jobSignal({ loom_run_signal: { turn_open: null, waiting: "", seq: 3 } }), {
    turn_open: null,
    waiting: "",
    seq: 3,
  });
  for (const bad of [
    undefined,
    null,
    "x",
    { turn_open: true, waiting: "", seq: 0 },
    { turn_open: true, waiting: "", seq: 1.5 },
    { turn_open: true, waiting: "", seq: "7" },
    { turn_open: true, waiting: "busy", seq: 7 },
    { turn_open: "yes", waiting: "", seq: 7 },
  ]) {
    assert.equal(jobSignal({ loom_run_signal: bad }), null, JSON.stringify(bad));
  }
});

test("a tool call is due a report at once after a wait or a closed turn, else once a minute, and never before a prompt", (t) => {
  const tmp = tmpDir(t);
  const sid = "s-due";
  const p = { session_id: sid };
  const due = (opts) => progressDue("PostToolUse", p, { env: LEDGER_ON, tmp, turns: true, ...opts });
  const seed = (m) => writeJsonFile(sessionStatePath("run-progress", sid, { tmp }), m);
  assert.equal(due({ now: 1e6 }), false, "no prompt reported yet");
  seed({ at: 1e6, turn_open: true, waiting: "", seq: 1e6 });
  assert.equal(due({ now: 1e6 + 10_000 }), false);
  assert.equal(due({ now: 1e6 + THROTTLE_MS }), true);
  // Off the record the minute's report carries nothing, so none is due.
  assert.equal(due({ now: 1e6 + THROTTLE_MS, off: true }), false);
  seed({ at: 1e6, turn_open: true, waiting: "permission", seq: 1e6 });
  assert.equal(due({ now: 1e6 + 1 }), true);
  assert.equal(due({ now: 1e6 + 1, off: true }), true);
  // A tool call after a Stop: a gate held the turn open.
  seed({ at: 1e6, turn_open: false, waiting: "", seq: 1e6 });
  assert.equal(due({ now: 1e6 + 1 }), true);
  assert.equal(due({ now: 1e6 + 1, turns: false }), false);
  // The ledger off, or no session: never.
  assert.equal(due({ now: 1e6 + 1, env: { LOOM_RUN_LEDGER: "off" } }), false);
  assert.equal(progressDue("PostToolUse", {}, { env: LEDGER_ON, tmp, now: 1e6 + 1 }), false);
});

test("the last action names a program, a tool or a path, never an argument", () => {
  const root = "/work/repo";
  const act = (tool_name, tool_input) => lastActionOf({ tool_name, tool_input }, { root });
  assert.equal(act("Edit", { file_path: "/work/repo/app/models.py" }), "edited app/models.py");
  const patch = "*** Begin Patch\n*** Update File: a.py\n@@\n*** Add File: b.py\n+x\n*** End Patch\n";
  assert.equal(act("apply_patch", { input: patch }), "edited a.py +1");
  assert.equal(act("Write", {}), "edited a file");
  assert.equal(act("Read", { file_path: "/etc/hosts" }), "read hosts");
  assert.equal(act("Read", { file_path: "/work/repo/src/x.ts" }), "read src/x.ts");
  assert.equal(act("Grep", { pattern: "password" }), "searched");
  assert.equal(act("mcp__plugin_clickhouse-loom_loom__loom_search", { query: "q" }), "called loom_search");
  assert.equal(act("WebFetch", { url: "https://example.com/?token=x" }), "used WebFetch");
  const ran = (command) => act("Bash", { command });
  assert.equal(ran("cd app && FOO=1 pytest -k parser"), "ran pytest");
  assert.equal(ran('git commit -m "fix the parser"'), "ran git commit");
  assert.equal(ran("git -C /work/repo status"), "ran git");
  assert.equal(ran("/usr/local/bin/npm test"), "ran npm test");
  assert.equal(ran("make"), "ran make");
  assert.equal(ran("python3 -m pytest -q tests/test_app.py"), "ran pytest");
  assert.equal(ran("python3 manage.py migrate"), "ran python3");
  // A launcher's `run` names the program it starts.
  assert.equal(ran("poetry run pytest -x"), "ran pytest");
  assert.equal(ran("uv run python -m pytest tests"), "ran pytest");
  assert.equal(ran("uv run make check"), "ran make check");
  assert.equal(ran("uv run --with rich pytest"), "ran uv run");
  // As does what only starts a program.
  assert.equal(ran("CI=1 npx jest --runInBand"), "ran jest");
  assert.equal(ran("time make test"), "ran make test");
  assert.equal(ran("pnpm exec tsc --noEmit"), "ran tsc");
  assert.equal(ran("uv sync"), "ran uv sync");
  assert.equal(ran(""), "ran a command");
  // A backslash at a line's end continues the part; `&&` there does not end it.
  assert.equal(ran("pytest \\\n  -q tests/"), "ran pytest");
  assert.equal(ran("cd app &&\n  make lint"), "ran make lint");
  // Codex's shell tool, an argv list.
  assert.equal(act("exec_command", { cmd: "uv run pytest tests" }), "ran pytest");
  assert.equal(act("shell", { command: ["bash", "-lc", "ls -la"] }), "ran ls");
  const secrets = [
    `curl -H "Authorization: Bearer ghp_${"a".repeat(36)}" https://api.github.com`,
    "export AWS_SECRET_ACCESS_KEY=abc && aws s3 ls s3://private-bucket",
    "psql postgres://admin:hunter2@db.internal/prod",
    "gh pr create --title 'leak the plan' --body secret",
    "git push https://user:" + "pa55word@example.com/repo.git",
  ];
  assert.deepEqual(secrets.map(ran), ["ran curl", "ran aws", "ran psql", "ran gh pr", "ran git push"]);
});

test("doing is the reply's first sentence, its code dropped and its secrets redacted", () => {
  assert.equal(firstSentence("Fixed the parser. Then ran the tests."), "Fixed the parser.");
  assert.equal(firstSentence("Done!\nNext I will look at the CI."), "Done!");
  assert.equal(firstSentence("```js\nconst a = 1;\n```\nThe fix is in.  More."), "The fix is in.");
  // A dot inside a name is no sentence's end.
  assert.equal(firstSentence("Edited app/models.py and run.mjs now"), "Edited app/models.py and run.mjs now");
  assert.equal(firstSentence("x".repeat(900)).length, DOING_MAX);
  const token = "ghp_" + "a".repeat(36);
  assert.ok(!firstSentence(`Set GITHUB_TOKEN=${token} in the env.`).includes(token));
  assert.equal(firstSentence(""), "");
  assert.equal(firstSentence(undefined), "");
});

test("the checkout's branch, HEAD and merge base come from git, and what git cannot give is left out", (t) => {
  const dir = tmpDir(t);
  const g = (...args) => execFileSync("git", args, { cwd: dir, encoding: "utf8" }).trim();
  g("init", "-q", "-b", "main");
  // No commit yet: no HEAD to name, so nothing that would clear a stored value.
  assert.deepEqual(checkoutFacts(dir), {});
  g("-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base");
  const base = g("rev-parse", "HEAD");
  // No remote default branch: no merge base.
  assert.deepEqual(checkoutFacts(dir), { branch: "main", head_sha: base });
  g("update-ref", "refs/remotes/origin/main", base);
  g("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main");
  g("checkout", "-q", "-b", "feat/run-state");
  g("-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "work");
  const head = g("rev-parse", "HEAD");
  assert.deepEqual(checkoutFacts(dir), { branch: "feat/run-state", head_sha: head, base_commit: base });
  // A detached HEAD is on no branch.
  g("checkout", "-q", "--detach");
  assert.deepEqual(checkoutFacts(dir), { branch: "", head_sha: head, base_commit: base });
  assert.deepEqual(checkoutFacts(path.join(dir, "missing")), {});
});

test("a report names the session's run, its stamped turn and wait, and off the record nothing else", () => {
  const scope = { org: "acme", namespace: "dev", agent: "claude-code" };
  const marker = { at: 1, turn_open: false, waiting: "", seq: 42 };
  const fields = { last_action: "ran pytest", branch: "main" };
  assert.deepEqual(progressBody(scope, "s1", fields, { marker, turns: true }), {
    org: "acme",
    namespace: "dev",
    session_id: "s1",
    run_id: "cc-s1",
    waiting: "",
    signal_seq: 42,
    turn_open: false,
    last_action: "ran pytest",
    branch: "main",
  });
  // A host that reports no turns sends no turn, and a report with no stamp no wait.
  assert.equal("turn_open" in progressBody(scope, "s1", {}, { marker, turns: false }), false);
  assert.deepEqual(Object.keys(progressBody(scope, "s1", fields)).sort(), [
    "branch",
    "last_action",
    "namespace",
    "org",
    "run_id",
    "session_id",
  ]);
  const off = progressBody(scope, "s1", fields, { marker, turns: true, off: true });
  assert.deepEqual(Object.keys(off).sort(), [...OFF_PROGRESS_KEYS].sort());
  assert.ok(offAllows("run.progress", off));
  assert.equal(offAllows("run.progress", { ...off, last_action: "ran pytest" }), false);
  assert.equal(offAllows("run.progress", { ...off, doing: "" }), false);
});

test("the bodies the wire fixture records are the ones the plugin builds", () => {
  const scope = { org: WIRE.scope.org, namespace: WIRE.scope.namespace };
  const sid = WIRE.scope.session_id;
  const r = WIRE.requests;
  const stamped = (body) => ({ at: 1, turn_open: body.turn_open ?? null, waiting: body.waiting, seq: body.signal_seq });
  const prompt = r["run.progress.prompt"];
  assert.deepEqual(
    progressBody(scope, sid, { last_action: "prompt" }, { marker: stamped(prompt), turns: true }),
    prompt,
  );
  const tool = r["run.progress.tool"];
  const action = lastActionOf(WIRE.tool_call, { root: "/work/api" });
  assert.deepEqual(progressBody(scope, sid, { last_action: action }, { marker: stamped(tool), turns: true }), tool);
  const wait = r["run.progress.wait"];
  assert.deepEqual(progressBody(scope, sid, {}, { marker: stamped(wait), turns: true }), wait);
  const stop = r["run.progress.stop"];
  const stopFields = Object.fromEntries(Object.entries(stop).filter(([k]) => !OFF_PROGRESS_KEYS.has(k)));
  assert.deepEqual(progressBody(scope, sid, stopFields, { marker: stamped(stop), turns: true }), stop);
  const off = r["run.progress.off"];
  assert.deepEqual(
    progressBody(scope, sid, { last_action: "x" }, { marker: stamped(off), turns: true, off: true }),
    off,
  );
  assert.ok(offAllows("run.progress", off));
  // The begin: the checkout's repository from its remote, and its facts as loom-run adds them.
  const repo = repoIdentity(WIRE.repo.remote);
  assert.deepEqual(repo, { id: WIRE.repo.repo_id, slug: "acme/api", canonical: WIRE.repo.canonical });
  const beginScope = { ...scope, agent: "claude-code", project: "api", tags: ["project:api"], repo };
  const payload = { session_id: sid, cwd: "/work/api" };
  const begin = r["run.begin"];
  const facts = { branch: begin.branch, head_sha: begin.head_sha, base_commit: begin.base_commit };
  assert.deepEqual({ ...beginBody(beginScope, payload, begin.goal), ...facts }, begin);
  const offView = { off: true, everOff: true, spans: [[1, null]] };
  assert.deepEqual(
    markedBegin({ ...beginBody(beginScope, payload, begin.goal), ...facts }, offView),
    r["run.begin.off"],
  );
  assert.ok(offAllows("run.begin", r["run.begin.off"]));
});

test("Codex's agent is told its run's id, and asks an attending person in the conversation", () => {
  const head =
    "# Loom: this session's run id is cx-019a; pass it as run_id to run.complete, run.progress, run.intent and decision.record.";
  assert.equal(
    codexRunLine("cx-019a"),
    `${head} Pass it to question.ask only in a headless run; when your person is in this conversation, ask them here.`,
  );
  assert.equal(
    codexRunLine("cx-019a", { unattended: true }),
    `${head} This run is unattended: ask with question.ask, passing it.`,
  );
});
