// A switch's action: `loom: save` hands off the session's window and its
// brief at once and answers the person's line, within the action's budget;
// `loom: save "<text>"` writes the text as one memory and answers its key;
// `loom: work` binds, creates, reopens, closes or lists workstreams; and
// `loom: help` asks whether the bound workstream is closed. The hand-offs and
// the server are injected; lib/session-handoff.mjs has their own tests.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { withEnv } from "./host-env.mjs";

import { releaseLease, takeLease } from "../lib/cursor-lease.mjs";
import { runFlushJob } from "../lib/flush-job.mjs";
import { postBoundedResult, resolveScope } from "../lib/loom-client.mjs";
import { NOTICE_LINE_MAX, noticeBytes, readNotices, takeNotices } from "../lib/save-report.mjs";
import { autoBriefKey } from "../lib/session-brief.mjs";
import { briefCursorPath, briefHandOff } from "../lib/session-handoff.mjs";
import { sessionView, setSessionWork } from "../lib/session-lineage.mjs";
import { confirmationText } from "../lib/session-switches.mjs";
import {
  BRIEF_NOTICE_MAX,
  SAVE_HEADERS,
  SAVE_LEASE_WAIT_MS,
  SAVE_TIMEOUT_MS,
  briefNotice,
  runSwitchAction,
  verbatimKey,
} from "../lib/switch-actions.mjs";
import { readCursor, writeCursor } from "../lib/tmp-state.mjs";

// Every state file goes to this process's own temp directory, and the scope is fixed.
const TMP = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-switch-actions-")));
process.on("exit", () => fs.rmSync(TMP, { recursive: true, force: true }));
Object.assign(process.env, {
  TMPDIR: TMP,
  TEMP: TMP,
  TMP,
  LOOM_BASE_URL: "http://127.0.0.1:9",
  LOOM_ORG: "o",
  LOOM_NAMESPACE: "coding",
  LOOM_CONFIG_FILE: path.join(TMP, "config.json"),
  LOOM_PROJECT_SCOPE: "tag",
  LOOM_PROJECT_NAME: "x",
  LOOM_HOOK_TIMEOUT_MS: "500",
});

const NOW = 1_800_000_000_000;
const MIN = 60_000;
const VIEW = { off: false, spans: [] };
const PAYLOAD = { session_id: "s1", transcript_path: "/t.jsonl", cwd: "/w" };
const SAVE = { view: VIEW, action: { kind: "save", sw: { kind: "save", mode: "window" } } };
const ON = { LOOM_SESSION_MEMORY: "on" };
const result = (status, extra = {}) => ({
  status,
  turns: 0,
  offLeftOut: false,
  lastAt: null,
  busySince: null,
  id: "",
  ...extra,
});

/** Hand-offs that answer `memory` and record each call, in order. */
function handOffs(memory = (opts) => result("sent", { turns: 6, id: opts.id })) {
  const calls = [];
  return {
    calls,
    deps: {
      memoryHandOff: async (trigger, payload, opts) => (calls.push(["memory", trigger, payload, opts]), memory(opts)),
      briefHandOff: async (trigger, payload, opts) => (calls.push(["brief", trigger, payload, opts]), result("sent")),
      resolveToken: () => "tok",
      post: async (op, body, opts) => (
        calls.push(["post", op, body, opts]), { status: 0, body: null, code: "ECONNREFUSED" }
      ),
    },
  };
}

const save = (deps, { env = ON, budgetMs } = {}) =>
  runSwitchAction(SAVE, PAYLOAD, { env, now: NOW, deps, ...(budgetMs && { budgetMs }) });

test("a sent save answers the turn count and tags the window save:<id>", async () => {
  const h = handOffs();
  const a = await save(h.deps);
  const [, trigger, payload, opts] = h.calls[0];
  assert.deepEqual([trigger, payload], ["save", PAYLOAD]);
  assert.match(opts.id, /^[0-9a-f]{12}$/);
  assert.deepEqual(opts, {
    view: VIEW,
    id: opts.id,
    extraTags: [`save:${opts.id}`],
    defer: false,
    timeoutMs: SAVE_TIMEOUT_MS,
    headers: { "x-loom-hook-name": "loom-save" },
    leaseWaitMs: SAVE_LEASE_WAIT_MS,
  });
  assert.deepEqual(a, {
    person: "Loom: saving this session's last 6 turns now. Loom reports what was kept at your next prompt.",
    agent: "",
    startedId: opts.id,
  });
  assert.notEqual((await save(handOffs().deps)).startedId, opts.id, "each save has its own id");
});

test("off-record turns left out add the parenthesis", async () => {
  const h = handOffs((opts) => result("sent", { turns: 9, offLeftOut: true, id: opts.id }));
  assert.equal(
    (await save(h.deps)).person,
    "Loom: saving this session's last 9 turns now (off-the-record turns left out). Loom reports what was kept at your next prompt.",
  );
});

const VERBATIM_HINT = ' To keep one sentence as written, type loom: save "<sentence>".';

test("a busy lease answers nothing-to-save aged from the lease", async () => {
  const h = handOffs(() => result("busy", { busySince: NOW - 5 * MIN }));
  assert.deepEqual(await save(h.deps), {
    person: `Loom: nothing to save. Loom took this session's turns 5 minutes ago; they can take a minute to be findable.${VERBATIM_HINT}`,
    agent: "",
    startedId: "",
  });
});

test("an old hand-off drops the findable clause", async () => {
  const at = async (ago) => (await save(handOffs(() => result("nothing", { lastAt: NOW - ago })).deps)).person;
  const ago = (words) => `Loom: nothing to save. Loom took this session's turns ${words} ago`;
  assert.equal(await at(9 * MIN), `${ago("9 minutes")}; they can take a minute to be findable.${VERBATIM_HINT}`);
  assert.equal(await at(10 * MIN), `${ago("10 minutes")}.${VERBATIM_HINT}`);
  // An age spoken as 10 minutes drops it too, so the line never contradicts itself.
  assert.equal(await at(9.5 * MIN), `${ago("10 minutes")}.${VERBATIM_HINT}`);
  assert.equal(await at(3 * 3600_000), `${ago("3 hours")}.${VERBATIM_HINT}`);
});

test("the nothing-to-save line names the verbatim form", async () => {
  const person = (await save(handOffs(() => result("nothing", { lastAt: NOW - MIN })).deps)).person;
  assert.ok(person.endsWith(VERBATIM_HINT), person);
});

test("no hand-off yet and too few turns answers the fewer-than-2-turns line", async () => {
  const h = handOffs(() => result("nothing"));
  assert.equal((await save(h.deps)).person, "Loom: nothing to save yet; this session has fewer than 2 turns.");
});

test("session memory off answers the memory-off line and hands nothing off", async () => {
  const off = "Loom: session memory is off here, so nothing was saved.";
  for (const [env, token] of [
    [{ LOOM_SESSION_MEMORY: "off" }, "tok"],
    [{ LOOM_MODE: "code" }, "tok"],
    [ON, ""],
  ]) {
    const h = handOffs();
    h.deps.resolveToken = () => token;
    assert.deepEqual(await save(h.deps, { env }), { person: off, agent: "", startedId: "" }, JSON.stringify(env));
    assert.deepEqual(h.calls, []);
  }
});

test("the brief moves with the save under trigger stop", async () => {
  // After the memory hand-off, whatever it answered; its own wire trigger is stop (session-handoff).
  for (const memory of [(opts) => result("sent", { turns: 2, id: opts.id }), () => result("nothing")]) {
    const h = handOffs(memory);
    await save(h.deps);
    assert.deepEqual(
      h.calls.map(([kind, trigger]) => [kind, trigger]),
      [
        ["memory", "save"],
        ["brief", "save"],
      ],
    );
    assert.deepEqual(h.calls[1][3], { view: VIEW, headers: SAVE_HEADERS });
  }
  const h = handOffs();
  await save(h.deps, { env: { ...ON, LOOM_SESSION_BRIEF: "off" } });
  assert.deepEqual(
    h.calls.map(([kind]) => kind),
    ["memory"],
  );
});

test("the action ends within the budget", async () => {
  const h = handOffs(() => new Promise(() => {}));
  const t0 = Date.now();
  const a = await save(h.deps, { budgetMs: 100 });
  assert.ok(Date.now() - t0 < 1000, "answered by the budget");
  assert.equal(
    a.person,
    "Loom: the save failed (could not start the hand-off). Loom tries those turns again at this session's next capture; type loom: save to retry now.",
  );
  assert.deepEqual(
    h.calls.map(([kind]) => kind),
    ["memory"],
    "no brief starts past the budget",
  );
});

test("a save timeout ends the hand-offs even if the wall clock still shows time left", async (t) => {
  t.mock.method(Date, "now", () => NOW);
  const h = handOffs(() => new Promise(() => {}));
  const a = await save(h.deps, { budgetMs: 1 });
  assert.match(a.person, /the save failed/);
  assert.deepEqual(
    h.calls.map(([kind]) => kind),
    ["memory"],
  );
});

test("a spawn that failed, or a throw, answers the failed line", async () => {
  const failed = await save(handOffs(() => result("failed")).deps);
  assert.match(failed.person, /^Loom: the save failed \(could not start the hand-off\)\./);
  const thrown = await save(
    handOffs(() => {
      throw new Error("boom");
    }).deps,
  );
  assert.match(thrown.person, /^Loom: the save failed \(plugin error\)\./);
  assert.equal(thrown.startedId, "");
});

// --- loom: save "<text>" ---------------------------------------------------------

const SID = `verbatim-${process.pid}`;
const VPAYLOAD = { session_id: SID, cwd: "/w" };
const TEXT = "Use FINAL only in the admin path";
const verbatim = (text = TEXT, { rest = "", view = VIEW } = {}) => ({
  view,
  action: { kind: "save", sw: { kind: "save", mode: "verbatim", text, typed: 'save "…"', rest } },
});
const setOk = (body = {}) => ({ status: 200, body: { status: "active", ...body } });

/** `runSwitchAction` for a verbatim save whose post answers `reply`; the calls it made. */
async function saveText(reply, { text = TEXT, rest, view, env = ON, payload = VPAYLOAD, token = "tok" } = {}) {
  const h = handOffs();
  h.deps.resolveToken = () => token;
  h.deps.post = async (op, body, opts) => (h.calls.push(["post", op, body, opts]), reply);
  const a = await runSwitchAction(verbatim(text, { rest, view }), payload, { env, now: NOW, deps: h.deps });
  return { ...a, calls: h.calls };
}

test("a verbatim save posts one memory.set with the person-said tags, the session's run_id and no extraction call", async () => {
  const scope = resolveScope("/w");
  const view = { ...VIEW, work: { name: "ledger-move", org: scope.org, namespace: scope.namespace, at_ms: 1 } };
  const key = verbatimKey(TEXT);
  const a = await saveText(setOk({ memory_key: key }), { view });
  assert.deepEqual(
    a.calls.map(([kind, op]) => [kind, op]),
    [["post", "memory.set"]],
    "no hand-off, no brief",
  );
  const [, , body, opts] = a.calls[0];
  const saveTag = body.tags.at(-1);
  assert.match(saveTag, /^save:[0-9a-f]{12}$/);
  assert.deepEqual(body, {
    org: scope.org,
    namespace: scope.namespace,
    agent: scope.agent,
    session_id: SID,
    run_id: `cc-${SID}`,
    memory_key: key,
    value: TEXT,
    memory_type: "semantic",
    tags: ["source:claude-code", ...scope.tags, "work:ledger-move", "source_role:user", saveTag],
  });
  assert.equal(opts.token, "tok");
  assert.deepEqual(opts.headers, SAVE_HEADERS);
  assert.ok(opts.timeoutMs > 0 && opts.timeoutMs <= 12_000, String(opts.timeoutMs));
  assert.deepEqual(
    [a.person, a.agent, a.startedId],
    [`Loom kept: "${TEXT}" (${key}). Not meant? Ask the agent to delete ${key}.`, "", ""],
  );
  // Without a session id neither id is sent: run_id would store "".
  const none = await saveText(setOk(), { payload: { cwd: "/w" } });
  const [, , bare] = none.calls[0];
  assert.deepEqual(["session_id" in bare, "run_id" in bare], [false, false]);
});

test("a verbatim save puts the token's scope on the request and hashes only the sentence", async () => {
  for (const [org, namespace] of [
    ["one", "coding"],
    ["one", "other"],
    ["two", "coding"],
  ]) {
    const claims = Buffer.from(JSON.stringify({ org, namespaces: [namespace] })).toString("base64url");
    const token = `test.${claims}.test`;
    const a = await withEnv({ LOOM_ORG: "", LOOM_NAMESPACE: "", LOOM_API_KEY: token }, () =>
      saveText(setOk(), { token }),
    );
    const [, , body] = a.calls[0];
    assert.deepEqual([body.org, body.namespace], [org, namespace]);
    assert.equal(body.memory_key, "said_use_final_only_in_the_admin_path_1fbb0e72");
  }
});

test("the key uses the first eight hex digits of the exact text's SHA-256 digest", () => {
  const key = verbatimKey(TEXT);
  assert.equal(key, "said_use_final_only_in_the_admin_path_1fbb0e72");
  assert.equal(verbatimKey(TEXT), key, "a resend restates the same row");
  assert.notEqual(verbatimKey(`${TEXT}.`), key);
  // A text with no ASCII letter or digit has no slug.
  assert.equal(verbatimKey("行IDを変えない"), "said_id_80d7a6ea");
  assert.equal(verbatimKey("行を変えない"), "said_7f240a89");
  // The slug is cut to 50 with no trailing "_", so the key fits 64 characters.
  const long = verbatimKey(`${"abcd ".repeat(9)}abcd efgh ijkl`);
  assert.equal(long, `said_${"abcd_".repeat(9)}abcd_8b872625`);
  assert.ok(long.length <= 64, long);
});

test("a long text's answer shows its first 60 characters and an ellipsis", async () => {
  const text = "x".repeat(59) + "😀yz";
  const a = await saveText(setOk({ memory_key: "said_k" }), { text });
  assert.equal(a.person, `Loom kept: "${"x".repeat(59)}😀…" (said_k). Not meant? Ask the agent to delete said_k.`);
});

test("a merged verbatim save names the existing key and offers no delete", async () => {
  const merged = await saveText(setOk({ status: "", noop: true, memory_key: "said_x", merged_into_key: "ledger_ids" }));
  assert.equal(merged.person, "Loom already holds this as ledger_ids; nothing new was kept.");
  // A duplicate row is a write: it is the person's to delete.
  const duplicate = await saveText(setOk({ status: "duplicate", memory_key: "said_x", duplicate_of: "m1" }));
  assert.equal(duplicate.person, `Loom kept: "${TEXT}" (said_x). Not meant? Ask the agent to delete said_x.`);
});

test("a proposed reply says it waits for review", async () => {
  const review = `Loom kept: "${TEXT}" (said_x); it waits for review. Not meant? Ask the agent to delete said_x.`;
  assert.equal((await saveText(setOk({ status: "proposed", memory_key: "said_x" }))).person, review);
  const advised = setOk({ memory_key: "said_x", advisories: ["review_required: the namespace reviews writes"] });
  assert.equal((await saveText(advised)).person, review);
});

test("a refused write answers its reason", async () => {
  const blacklisted = {
    status: 409,
    body: { detail: { code: "BLACKLISTED", message: "the namespace refuses this fact" } },
  };
  assert.equal((await saveText(blacklisted)).person, "Loom: not kept: the namespace refuses this fact.");
  assert.equal((await saveText({ status: 429, body: {} })).person, "Loom: not kept: too many requests.");
  assert.equal(
    (await saveText({ status: 403, body: { detail: { code: "FORBIDDEN" } } })).person,
    "Loom: not kept: FORBIDDEN.",
  );
});

test("an unreachable server answers send it again", async () => {
  const again = "Loom could not reach the server; nothing was kept. Send it again.";
  for (const res of [
    { status: 0, body: null, code: "ECONNREFUSED" },
    { status: 0, body: null, code: "TIMEOUT" },
    { status: 502, body: null },
    { status: 200, body: null },
  ]) {
    assert.equal((await saveText(res)).person, again, JSON.stringify(res));
  }
});

test("a secret is never sent", async () => {
  for (const text of [
    "the key is ghp_0123456789abcdefghij0123",
    "password=hunter22 in the admin path",
    "tok is tok-12345678",
  ]) {
    const a = await saveText(setOk(), { text, token: "tok-12345678" });
    assert.equal(a.person, "Loom: that text looks like it holds a secret; nothing was kept.", text);
    assert.deepEqual(a.calls, [], text);
  }
});

test("session memory off does not block a verbatim save", async () => {
  const a = await saveText(setOk({ memory_key: "said_x" }), { env: { LOOM_SESSION_MEMORY: "off" } });
  assert.match(a.person, /^Loom kept: "/);
  // The memory plane off, or no token, does.
  for (const [env, token] of [
    [{ LOOM_MODE: "code" }, "tok"],
    [ON, ""],
  ]) {
    const off = await saveText(setOk(), { env, token });
    assert.equal(off.person, "Loom: session memory is off here, so nothing was saved.", JSON.stringify(env));
    assert.deepEqual(off.calls, []);
  }
});

test("a verbatim save with lines after it ends its line with the resend sentence", async () => {
  const held = " Your other lines were not run; send them again without the save line.";
  const kept = await saveText(setOk({ memory_key: "said_x" }), { rest: "fix the bug" });
  assert.equal(kept.person, `Loom kept: "${TEXT}" (said_x). Not meant? Ask the agent to delete said_x.${held}`);
  const h = handOffs();
  h.deps.post = async () => {
    throw new Error("boom");
  };
  const thrown = await runSwitchAction(verbatim(TEXT, { rest: "fix the bug" }), VPAYLOAD, { env: ON, deps: h.deps });
  assert.equal(thrown.person, `Loom: not kept: plugin error.${held}`);
});

// --- loom: work ------------------------------------------------------------------

const HOUR = 3600_000;
const iso = (ms) => new Date(ms).toISOString().slice(0, 19);
const ok = (body) => ({ status: 200, body });
const refusal = (status, code, message) => ({ status, body: { detail: { code, message } } });
const UNREACHED = { status: 0, body: null, code: "ECONNREFUSED" };
const OLDER = { status: 404, body: { detail: "Not Found" } };
const OVERLOADED = refusal(503, "OVERLOADED", "a replica runs a build without workstream marks");
const bound = (name) => ({ name, org: "o", namespace: "coding", at_ms: 1 });
const viewOf = (name) => ({ ...VIEW, work: name ? bound(name) : null });
let sessionsMade = 0;

/** A fresh session id and the hook payload naming it, its transcript empty. */
function payload() {
  const sid = `work-${++sessionsMade}`;
  const transcript = path.join(TMP, `${sid}.jsonl`);
  fs.writeFileSync(transcript, "");
  return { session_id: sid, transcript_path: transcript, cwd: TMP };
}

/** A brief_get answer for `work/<name>`: open, saved 2 hours ago by alice. */
const got = (name, extra = {}) => ({
  found: true,
  brief_key: `work/${name}`,
  revision: 3,
  project: "x",
  branch: "fix/ledger-tests",
  actor: "human:alice",
  updated_at: iso(NOW - 2 * HOUR),
  age_seconds: 7200,
  closed_at: null,
  closed_by: "",
  branches: ["feat/ledger", "fix/ledger-tests"],
  repos: ["github.com/acme/loom"],
  sections: {
    goal: "Move the ledger to the new store.",
    status: "Writes go to both stores.",
    next_steps: ["Switch the reads", "Drop the old table"],
    open_questions: ["How long a backfill window?"],
  },
  ...extra,
});
const CLOSED = { closed_at: iso(NOW - 3 * 24 * HOUR), closed_by: "human:bob" };

/** A server answering `routes` (op → answer, or a function of the body), a
 *  leave answering `leave`, and a binding that records; every call in `log`. */
function fake(routes = {}, { leave = () => result("sent"), binds = true } = {}) {
  const log = [];
  return {
    log,
    posts: () => log.filter(([kind]) => kind === "post").map(([, op, body]) => [op, body]),
    deps: {
      resolveToken: () => "tok",
      post: async (op, body, opts) => {
        log.push(["post", op, body, opts]);
        const r = routes[op];
        return typeof r === "function" ? r(body) : (r ?? UNREACHED);
      },
      setSessionWork: (p, work) => (log.push(["bind", work]), binds),
      briefHandOff: async (trigger, p, opts) => (log.push(["leave", trigger, opts]), leave(opts)),
    },
  };
}

const workSwitch = (op, name, view = VIEW) => ({
  view,
  action: { kind: "work", sw: { kind: "work", op, ...(name && { name }) }, client: "claude-code" },
});
const work = (op, name, f, { view, env = {}, p = payload(), budgetMs } = {}) =>
  runSwitchAction(workSwitch(op, name, view), p, { env, now: NOW, deps: f.deps, ...(budgetMs && { budgetMs }) });
const kinds = (f) => f.log.map(([kind, op]) => (kind === "post" ? op : kind));

/** A checkout whose origin is acme/loom: a session there names its repository. */
const LOOM_CHECKOUT = path.join(TMP, "loom-checkout");
fs.mkdirSync(LOOM_CHECKOUT);
execFileSync("git", ["init", "-q"], { cwd: LOOM_CHECKOUT });
execFileSync("git", ["remote", "add", "origin", "git@github.com:acme/loom.git"], { cwd: LOOM_CHECKOUT });
const inLoom = () => ({ ...payload(), cwd: LOOM_CHECKOUT });

/** A session.brief_list item for `work/<name>`: open, last saved on main of acme/loom
 *  2 days ago by alice, from 2 branches. */
const listed = (name, extra = {}) => ({
  brief_key: `work/${name}`,
  revision: 2,
  branch: "main",
  branches_count: 2,
  branches: ["release/1.4", "main"],
  repo: "acme/loom",
  actor: "human:alice",
  mine: false,
  updated_at: iso(NOW - 2 * 24 * HOUR),
  goal: "Move ledger rows to the new table\nthen drop the old one",
  closed_at: null,
  ...extra,
});
const listOf = (items) => ok({ briefs: items });
const LIST_HEAD = "Loom: open workstreams, most recently saved first. Type loom: work <name> to continue one.";

test("work new saves revision 1 with no sections under trigger manual and binds after success", async () => {
  const f = fake({ "session.brief_save": ok({ brief_key: "work/eng-123", revision: 1, changed: true }) });
  const p = payload();
  const a = await work("new", "eng-123", f, { p });
  assert.deepEqual(a, {
    person: "Loom: started workstream eng-123. Other sessions can continue it now with loom: work eng-123.",
    agent: "",
    startedId: "",
  });
  assert.deepEqual(kinds(f), ["leave", "session.brief_save", "bind"]);
  const [, , body, opts] = f.log[1];
  assert.deepEqual(
    [body.org, body.namespace, body.session_id, body.brief_key, body.if_revision, body.sections, body.trigger],
    ["o", "coding", p.session_id, "work/eng-123", 0, {}, "manual"],
  );
  assert.equal(body.project, "x");
  assert.ok(opts.timeoutMs > 0 && opts.timeoutMs <= 500, "each request within the request bound");
  assert.deepEqual(f.log[2][1], { name: "eng-123", org: "o", namespace: "coding", at_ms: NOW });
  // Bound to another, the line names the one left.
  const moving = fake({ "session.brief_save": ok({ brief_key: "work/eng-123", revision: 1, changed: true }) });
  assert.equal(
    (await work("new", "eng-123", moving, { view: viewOf("ledger-move") })).person,
    "Loom: started workstream eng-123; this session leaves ledger-move, whose turns so far stay with ledger-move. Other sessions can continue it now with loom: work eng-123.",
  );
});

test("work new on an existing name answers the exists line, closed or not", async () => {
  const exists = (g) =>
    fake({ "session.brief_save": refusal(409, "REVISION_CONFLICT", "stored revision is 3"), "session.brief_get": g });
  const open = exists(ok(got("ledger-move")));
  assert.equal(
    (await work("new", "ledger-move", open)).person,
    "Loom: ledger-move already exists (repository loom, last saved by alice 2 hours ago). To continue it, type: loom: work ledger-move. For separate work, pick another name.",
  );
  assert.deepEqual(kinds(open), ["leave", "session.brief_save", "session.brief_get"], "nothing bound");
  assert.equal(
    (await work("new", "ledger-move", exists(ok(got("ledger-move", CLOSED))))).person,
    "Loom: ledger-move exists and is closed (last saved 2 hours ago). To reopen it, type: loom: work ledger-move. For new work, pick another name.",
  );
  assert.equal(
    (await work("new", "ledger-move", exists(UNREACHED))).person,
    "Loom couldn't start ledger-move (it already exists). Nothing changed.",
  );
});

test("WS-EXISTS and WS-CONTINUE name a repository only for a brief saved from one, and the project for one saved from none", async () => {
  // `repos` lists repositories first reached first and brief_get names no head's: a brief
  // saved from loom, then billing, then loom again names neither.
  const cases = [
    [["github.com/acme/loom"], "(repository loom, last saved", "(saved 2 hours ago from loom; branches"],
    [["github.com/acme/loom", "github.com/acme/billing"], "(last saved", "(saved 2 hours ago; branches"],
    [[], "(repository x, last saved", "(saved 2 hours ago from x; branches"],
  ];
  for (const [repos, exists, continues] of cases) {
    const g = ok(got("ledger-move", { repos }));
    const f = fake({ "session.brief_save": refusal(409, "REVISION_CONFLICT", "conflict"), "session.brief_get": g });
    assert.equal(
      (await work("new", "ledger-move", f)).person,
      `Loom: ledger-move already exists ${exists} by alice 2 hours ago). To continue it, type: loom: work ledger-move. For separate work, pick another name.`,
    );
    assert.equal(
      (await work("continue", "ledger-move", fake({ "session.brief_get": g }))).person,
      `Loom: this session continues ledger-move ${continues}: feat/ledger, fix/ledger-tests). The agent gets its brief with your next prompt.`,
    );
  }
});

test("a failed work new binds nothing", async () => {
  const denied = fake({ "session.brief_save": refusal(403, "FORBIDDEN", "token lacks the writer role") });
  assert.equal(
    (await work("new", "eng-123", denied)).person,
    "Loom couldn't start eng-123 (token lacks the writer role). Nothing changed.",
  );
  const unreached = fake({ "session.brief_save": UNREACHED });
  assert.equal(
    (await work("new", "eng-123", unreached)).person,
    "Loom could not reach the server, so this session's workstream did not change. Try again.",
  );
  for (const f of [denied, unreached]) assert.equal(kinds(f).includes("bind"), false);
});

test("continue against an older server binds and reports WS-CONTINUE", async () => {
  // An older brief_get serves no branches, repos or closed_at.
  const { branches, repos, closed_at, closed_by, ...older } = got("ledger-move");
  const f = fake({ "session.brief_get": ok(older) });
  const p = payload();
  const a = await work("continue", "ledger-move", f, { p });
  assert.equal(
    a.person,
    "Loom: this session continues ledger-move (saved 2 hours ago from x; branches: fix/ledger-tests). The agent gets its brief with your next prompt.",
  );
  assert.deepEqual(kinds(f), ["session.brief_get", "leave", "bind"]);
  assert.deepEqual(f.log[0][2].include_sections, true);
  assert.equal(readNotices(p.session_id).filter((e) => e.e === "brief").length, 1);
});

test("continue reopens a closed workstream and says so", async () => {
  const f = fake({
    "session.brief_get": ok(got("ledger-move", CLOSED)),
    "session.brief_close": ok({ brief_key: "work/ledger-move", state: "open" }),
  });
  const p = payload();
  assert.equal(
    (await work("continue", "ledger-move", f, { p })).person,
    "Loom: reopened ledger-move (closed 3 days ago; branches: feat/ledger, fix/ledger-tests). The agent gets its brief with your next prompt; its next steps may be out of date.",
  );
  assert.deepEqual(kinds(f), ["session.brief_get", "leave", "session.brief_close", "bind"]);
  assert.deepEqual([f.log[2][2].brief_key, f.log[2][2].state], ["work/ledger-move", "open"]);
  const [brief] = readNotices(p.session_id).filter((e) => e.e === "brief");
  assert.deepEqual([brief.id, brief.key, brief.at], [`brief:${NOW}`, "work/ledger-move", NOW]);
});

test("reopening a closed workstream while bound to another names the workstream left", async () => {
  const f = fake({
    "session.brief_get": ok(got("ledger-move", CLOSED)),
    "session.brief_close": ok({ brief_key: "work/ledger-move", state: "open" }),
  });
  assert.equal(
    (await work("continue", "ledger-move", f, { view: viewOf("eng-123") })).person,
    "Loom: reopened ledger-move (closed 3 days ago; branches: feat/ledger, fix/ledger-tests); this session leaves eng-123, whose turns so far stay with eng-123. The agent gets its brief with your next prompt; its next steps may be out of date.",
  );
});

test("continue of the bound workstream changes nothing", async () => {
  const f = fake({ "session.brief_get": ok(got("ledger-move")) });
  const p = payload();
  assert.equal(
    (await work("continue", "ledger-move", f, { view: viewOf("ledger-move"), p })).person,
    "Loom: this session already continues ledger-move; nothing changed.",
  );
  assert.deepEqual(kinds(f), ["session.brief_get"]);
  assert.deepEqual(readNotices(p.session_id), []);
  // Still bound to it once closed, naming it reopens it: its turns stay where they are.
  const closed = fake({
    "session.brief_get": ok(got("ledger-move", CLOSED)),
    "session.brief_close": ok({ brief_key: "work/ledger-move", state: "open" }),
  });
  assert.match(
    (await work("continue", "ledger-move", closed, { view: viewOf("ledger-move") })).person,
    /^Loom: reopened ledger-move /,
  );
  assert.deepEqual(kinds(closed), ["session.brief_get", "session.brief_close"]);
});

test("a workstream with no branch or repository renders no empty field", async () => {
  const bare = { branches: [], repos: [], project: "", actor: "" };
  for (const branch of ["HEAD", ""]) {
    const g = got("ledger-move", { ...bare, branch });
    assert.equal(
      (await work("continue", "ledger-move", fake({ "session.brief_get": ok(g) }))).person,
      "Loom: this session continues ledger-move (saved 2 hours ago). The agent gets its brief with your next prompt.",
    );
    const reopen = fake({
      "session.brief_get": ok({ ...g, ...CLOSED }),
      "session.brief_close": ok({ brief_key: "work/ledger-move", state: "open" }),
    });
    assert.equal(
      (await work("continue", "ledger-move", reopen)).person,
      "Loom: reopened ledger-move (closed 3 days ago). The agent gets its brief with your next prompt; its next steps may be out of date.",
    );
    const exists = fake({
      "session.brief_save": refusal(409, "REVISION_CONFLICT", "conflict"),
      "session.brief_get": ok(g),
    });
    assert.equal(
      (await work("new", "ledger-move", exists)).person,
      "Loom: ledger-move already exists (last saved 2 hours ago). To continue it, type: loom: work ledger-move. For separate work, pick another name.",
    );
  }
  // A listed one: no repository names none, from a session whose repository is named, and
  // no branch (or a detached HEAD's) leaves out the branch part with its count.
  const f = fake({
    "session.brief_list": listOf([
      listed("ledger-move", { repo: "" }),
      listed("eng-123", { branch: "", repo: "acme/billing" }),
      listed("eng-124", { branch: "HEAD" }),
    ]),
  });
  assert.deepEqual((await work("list", undefined, f, { p: inLoom() })).person.split("\n").slice(1), [
    "ledger-move · main (2 branches) · alice · 2 days ago · Move ledger rows to the new table",
    "eng-123 · alice · 2 days ago · Move ledger rows to the new table",
    "eng-124 · alice · 2 days ago · Move ledger rows to the new table",
  ]);
});

test("moving names the workstream left and saves its turns there first", async () => {
  const f = fake({ "session.brief_get": ok(got("ledger-move")) });
  assert.equal(
    (await work("continue", "ledger-move", f, { view: viewOf("eng-123") })).person,
    "Loom: this session moves from eng-123 to ledger-move; its turns so far stay with eng-123. The agent gets ledger-move's brief with your next prompt.",
  );
  assert.deepEqual(kinds(f), ["session.brief_get", "leave", "bind"]);
  const [, trigger, opts] = f.log[1];
  assert.deepEqual(
    [trigger, opts.key, opts.headers, opts.rollback, opts.leaseWaitMs],
    ["save", "work/eng-123", SAVE_HEADERS, false, SAVE_LEASE_WAIT_MS],
  );
});

test("a 403 on reopen or close and a 401 on the get answer WS-REFUSED with the reason and bind nothing", async () => {
  const viewer = refusal(403, "FORBIDDEN", "role viewer cannot write here");
  const reopen = fake({ "session.brief_get": ok(got("ledger-move", CLOSED)), "session.brief_close": viewer });
  assert.equal(
    (await work("continue", "ledger-move", reopen)).person,
    "Loom couldn't look up or change workstreams (role viewer cannot write here). Nothing changed.",
  );
  const close = fake({ "session.brief_close": viewer });
  assert.equal(
    (await work("close", undefined, close, { view: viewOf("ledger-move") })).person,
    "Loom couldn't look up or change workstreams (role viewer cannot write here). Nothing changed.",
  );
  const get = fake({ "session.brief_get": refusal(401, "UNAUTHORIZED", "token expired") });
  assert.equal(
    (await work("continue", "ledger-move", get)).person,
    "Loom couldn't look up or change workstreams (token expired). Nothing changed.",
  );
  for (const f of [reopen, close, get]) assert.equal(kinds(f).includes("bind"), false);
});

test("no token answers WS-NEW-FAILED for new and WS-REFUSED for continue and close, sending nothing", async () => {
  for (const [env, token, reason] of [
    [{}, "", "no Loom token"],
    [{ LOOM_MODE: "code" }, "tok", "the memory plane is off here"],
  ]) {
    const run = async (op, name, view) => {
      const f = fake();
      f.deps.resolveToken = () => token;
      const a = await work(op, name, f, { env, view });
      assert.deepEqual(f.log, [], op);
      return a.person;
    };
    assert.equal(await run("new", "eng-123"), `Loom couldn't start eng-123 (${reason}). Nothing changed.`);
    const refused = `Loom couldn't look up or change workstreams (${reason}). Nothing changed.`;
    assert.equal(await run("continue", "eng-123"), refused);
    assert.equal(await run("close", undefined, viewOf("eng-123")), refused);
  }
});

test("a missing name lists up to three close names and creates nothing", async () => {
  const list = (keys) =>
    fake({
      "session.brief_get": ok({ found: false, brief_key: "work/ledger-mvoe" }),
      // An older server ignores key_prefixes: other briefs come back too.
      "session.brief_list": ok({ briefs: keys.map((brief_key) => ({ brief_key, revision: 1 })) }),
    });
  const f = list([
    "work/ledger-move",
    "work/ledger",
    "work/ledger-moves",
    "work/ledgers-x",
    "auto/x/main",
    "work/billing",
  ]);
  assert.equal(
    (await work("continue", "ledger-mvoe", f)).person,
    "Loom: no workstream named ledger-mvoe. Did you mean ledger-move, ledger-moves or ledger? To start a new one, type: loom: work new ledger-mvoe",
  );
  assert.deepEqual(kinds(f), ["session.brief_get", "session.brief_list"]);
  assert.deepEqual([f.log[1][2].key_prefixes, f.log[1][2].limit], [["work/"], 50]);
  assert.equal(
    (await work("continue", "zzz", list(["work/ledger-move"]))).person,
    "Loom: no workstream named zzz. To start a new one, type: loom: work new zzz",
  );
  assert.match(
    (await work("continue", "ledger-mvoe", list(["work/ledger-move"]))).person,
    /Did you mean ledger-move\?/,
  );
  const two = list(["work/ledger-move", "work/ledger-mov"]);
  // Nearest first.
  assert.match((await work("continue", "ledger-mvoe", two)).person, /Did you mean ledger-move or ledger-mov\?/);
});

test("close leaves the brief, writes closed and unbinds", async () => {
  const f = fake({ "session.brief_close": ok({ brief_key: "work/ledger-move", state: "closed" }) });
  assert.equal(
    (await work("close", undefined, f, { view: viewOf("ledger-move") })).person,
    "Loom: closed ledger-move. This session's brief goes back to the branch brief. Type loom: work ledger-move to reopen it.",
  );
  assert.deepEqual(kinds(f), ["leave", "session.brief_close", "bind"]);
  assert.equal(f.log[0][2].key, "work/ledger-move");
  assert.deepEqual([f.log[1][2].brief_key, f.log[1][2].state], ["work/ledger-move", "closed"]);
  assert.equal(f.log[2][1], null);
  // A brief that is gone unbinds too.
  const gone = fake({ "session.brief_close": refusal(404, "RESOURCE_NOT_FOUND", "no workstream brief with this key") });
  assert.match(
    (await work("close", undefined, gone, { view: viewOf("ledger-move") })).person,
    /^Loom: closed ledger-move\./,
  );
  assert.equal(gone.log.at(-1)[1], null);
});

test("close with none bound sends nothing", async () => {
  const f = fake();
  assert.equal((await work("close", undefined, f)).person, "Loom: this session has no workstream; nothing changed.");
  // A binding made under another namespace is none here.
  const other = { ...VIEW, work: { ...bound("ledger-move"), namespace: "other" } };
  assert.equal(
    (await work("close", undefined, f, { view: other })).person,
    "Loom: this session has no workstream; nothing changed.",
  );
  assert.deepEqual(f.log, []);
});

test("an older server answers C8", async () => {
  const line = "Loom: workstreams need a newer Loom server; nothing changed.";
  for (const answer of [OLDER, OVERLOADED]) {
    const close = fake({ "session.brief_close": answer });
    assert.equal((await work("close", undefined, close, { view: viewOf("ledger-move") })).person, line);
    const reopen = fake({ "session.brief_get": ok(got("ledger-move", CLOSED)), "session.brief_close": answer });
    assert.equal((await work("continue", "ledger-move", reopen)).person, line);
    for (const f of [close, reopen]) assert.equal(kinds(f).includes("bind"), false);
  }
});

test("the brief notice holds goal, status, next steps and open questions within 2,000 characters", async () => {
  const p = payload();
  await work("continue", "ledger-move", fake({ "session.brief_get": ok(got("ledger-move")) }), { p });
  const [{ text }] = readNotices(p.session_id).filter((e) => e.e === "brief");
  assert.ok(text.length <= BRIEF_NOTICE_MAX);
  assert.ok(
    text.startsWith(
      "Loom workstream brief work/ledger-move (revision 3, saved 2 hours ago). This is where the work stood, not a source of facts; load the whole brief with session.brief_get brief_key=work/ledger-move.\n<loom-recalled-data id=",
    ),
  );
  for (const line of [
    "Goal: Move the ledger to the new store.",
    "Status: Writes go to both stores.",
    "Next steps:\n- Switch the reads\n- Drop the old table",
    "Open questions:\n- How long a backfill window?",
  ]) {
    assert.ok(text.includes(line), line);
  }
  assert.match(text, /\n<\/loom-recalled-data id="[^"]+">$/);
  // Long sections go from the open questions, then the next steps, then the status is cut.
  const long = (n, c) => Array.from({ length: n }, (_, i) => `${c}${i} ${"x".repeat(150)}`);
  const big = got("ledger-move", {
    sections: {
      goal: "g".repeat(600),
      status: "s".repeat(1500),
      next_steps: long(10, "n"),
      open_questions: long(10, "q"),
    },
  });
  const cut = briefNotice(big, { id: "brief:1", key: "work/ledger-move", at: NOW });
  assert.ok(cut.length <= BRIEF_NOTICE_MAX && cut.length > BRIEF_NOTICE_MAX - 200, String(cut.length));
  assert.equal(cut.includes("Open questions:"), false);
  assert.equal(cut.includes("Next steps:"), false);
  assert.match(cut, /\nStatus: s+…\n/);
  assert.ok(cut.includes(`Goal: ${"g".repeat(600)}\n`), "the goal stays whole while the status can give way");
  // A brief with no section holds the header alone.
  const empty = briefNotice(got("ledger-move", { sections: {} }), { id: "brief:1", key: "work/ledger-move", at: NOW });
  assert.equal(empty.includes("loom-recalled-data"), false);
});

test("a 2,000-character CJK brief is queued and delivered whole within NOTICE_LINE_MAX", async () => {
  const cjk = (n) => '账本迁移"引号"\n换行'.repeat(Math.ceil(n / 12)).slice(0, n);
  const g = got("ledger-move", {
    sections: {
      goal: cjk(600),
      status: cjk(900),
      next_steps: [cjk(250), cjk(250)],
      open_questions: [cjk(250)],
    },
  });
  const p = payload();
  await work("continue", "ledger-move", fake({ "session.brief_get": ok(g) }), { p });
  const [event] = readNotices(p.session_id).filter((e) => e.e === "brief");
  assert.ok(event, "the notice is cut, not dropped");
  assert.ok(noticeBytes(event) <= NOTICE_LINE_MAX);
  const { briefs } = takeNotices(p.session_id, NOW + 1000);
  assert.equal(briefs.length, 1);
  const [text] = briefs;
  assert.ok(text.startsWith("Loom workstream brief work/ledger-move (revision 3, "));
  assert.ok(text.includes("brief_key=work/ledger-move."));
  assert.match(text, /\n<\/loom-recalled-data id="[^"]+">$/);
  assert.match(text, /Goal: 账本迁移/);
});

/** The real brief hand-off, with its flusher captured in `jobs`. */
function realLeave(jobs = []) {
  return (trigger, p, opts) => briefHandOff(trigger, p, { ...opts, dispatch: (job) => (jobs.push(job), true) });
}

test("work switch with the brief lease held waits at most 2 s, then refuses without binding", async () => {
  for (const [op, name, view] of [
    ["continue", "ledger-move", viewOf("eng-123")],
    ["close", undefined, viewOf("eng-123")],
  ]) {
    const p = payload();
    const holder = takeLease("brief", p.session_id, { trigger: "Stop", holdMs: 25_000 });
    const f = fake({ "session.brief_get": ok(got("ledger-move", CLOSED)) });
    f.deps.briefHandOff = realLeave();
    const t0 = Date.now();
    const a = await work(op, name, f, { view, p });
    const took = Date.now() - t0;
    assert.equal(
      a.person,
      "Loom: still saving eng-123's brief; nothing changed. Send the switch again in a minute.",
      op,
    );
    assert.ok(took >= 1500 && took < 2500, `${op} waited ${took} ms`);
    assert.equal(kinds(f).includes("session.brief_close"), false, op);
    assert.equal(kinds(f).includes("bind"), false, op);
    assert.deepEqual(readNotices(p.session_id), [], op);
    releaseLease(holder.path, holder.lease.id);
  }
});

test("a work switch right after a save answers WS-BUSY within 2.5 s and binds nothing", async () => {
  const p = payload();
  fs.appendFileSync(
    p.transcript_path,
    `${JSON.stringify({ type: "user", timestamp: new Date().toISOString(), message: { role: "user", content: "Rename the parser's header field." } })}\n`,
  );
  // The save's brief job holds the lease until its flusher ends.
  const saved = await runSwitchAction(SAVE, p, {
    env: ON,
    now: NOW,
    deps: { ...handOffs(() => result("nothing")).deps, briefHandOff: realLeave() },
  });
  assert.equal(saved.person, "Loom: nothing to save yet; this session has fewer than 2 turns.");
  const f = fake({ "session.brief_save": ok({ brief_key: "work/x", revision: 1, changed: true }) });
  f.deps.briefHandOff = realLeave();
  const t0 = Date.now();
  const a = await work("new", "x", f, { p });
  assert.ok(Date.now() - t0 < 2500);
  assert.equal(a.person, "Loom: still saving this branch's brief; nothing changed. Send the switch again in a minute.");
  assert.deepEqual(kinds(f), [], "nothing created or bound");
});

test("work new with a busy lease creates nothing", async () => {
  const f = fake({}, { leave: () => result("busy", { busySince: NOW }) });
  assert.equal(
    (await work("new", "x", f)).person,
    "Loom: still saving this branch's brief; nothing changed. Send the switch again in a minute.",
  );
  assert.deepEqual(kinds(f), ["leave"]);
});

test("leave runs no hand-off with LOOM_SESSION_BRIEF_KEY set or briefs off", async () => {
  for (const env of [{ LOOM_SESSION_BRIEF_KEY: "team/plan" }, { LOOM_SESSION_BRIEF: "off" }]) {
    const f = fake({ "session.brief_save": ok({ brief_key: "work/x", revision: 1, changed: true }) });
    assert.match((await work("new", "x", f, { env })).person, /^Loom: started workstream x\./);
    assert.deepEqual(kinds(f), ["session.brief_save", "bind"], JSON.stringify(env));
  }
});

/** Append one ask and its reply to `p`'s transcript. */
function ask(p, text) {
  const at = new Date().toISOString();
  fs.appendFileSync(
    p.transcript_path,
    `${JSON.stringify({ type: "user", timestamp: at, message: { role: "user", content: text } })}\n` +
      `${JSON.stringify({ type: "assistant", timestamp: at, message: { role: "assistant", content: [{ type: "text", text: `Done: ${text}` }] } })}\n`,
  );
}

const deliver = (job, res) =>
  runFlushJob(job, { post: async () => res, cursor: { read: (f) => fs.readFileSync(f, "utf8"), write: writeCursor } });

/** The real binding, the real leave, and a server that creates and finds workstreams. */
function realWork(jobs) {
  const f = fake({
    "session.brief_save": ok({ brief_key: "work/x", revision: 1, changed: true }),
    "session.brief_get": ok(got("b")),
  });
  f.deps.setSessionWork = setSessionWork;
  f.deps.briefHandOff = realLeave(jobs);
  return f;
}

test("a refused leave post does not roll the brief cursor back", async () => {
  for (const answer of [refusal(403, "FORBIDDEN", "no"), UNREACHED]) {
    for (const [op, name, from, key] of [
      ["new", "x", "", "work/x"],
      ["continue", "b", "a", "work/b"],
    ]) {
      const p = payload();
      if (from) assert.ok(setSessionWork(p, bound(from)));
      ask(p, "First: rename the parser's header field.");
      const jobs = [];
      const a = await work(op, name, realWork(jobs), { view: sessionView(p.session_id), p });
      assert.doesNotMatch(a.person, /couldn't|could not|still saving/, a.person);
      assert.equal(jobs.length, 1, "leave sent the turns before the switch");
      const leftTo = jobs[0].posts[0].body.brief_key;
      assert.equal(leftTo, from ? `work/${from}` : autoBriefKey("x", ""));
      await deliver(jobs[0], answer);
      const view = sessionView(p.session_id);
      assert.equal(view.work.name, name, "the binding moved");
      assert.equal(readCursor(briefCursorPath(p.session_id)), fs.statSync(p.transcript_path).size);
      ask(p, "Second: add the header test.");
      const next = [];
      await realLeave(next)("PreCompact", p, { view });
      const body = next[0].posts[0].body;
      const events = JSON.stringify(body.events);
      assert.deepEqual([body.brief_key, events.includes("First:"), events.includes("Second:")], [key, false, true]);
    }
  }
});

test("a leave window below the bar moves the brief cursor and the next hand-off sends only events after the switch, to the new key", async () => {
  const p = payload();
  for (let i = 0; i < 6; i++) ask(p, `Step ${i}: rename the parser's header field.`);
  const first = [];
  await realLeave(first)("PreCompact", p, { view: sessionView(p.session_id) });
  await deliver(first[0], ok({ brief_key: "auto/x", revision: 1, changed: true }));
  // Two replies alone are under a later save's bar.
  for (const text of ["Renamed it.", "Also updated the docs."]) {
    fs.appendFileSync(
      p.transcript_path,
      `${JSON.stringify({ type: "assistant", timestamp: new Date().toISOString(), message: { role: "assistant", content: [{ type: "text", text }] } })}\n`,
    );
  }
  const jobs = [];
  const f = realWork(jobs);
  const leaves = [];
  const leave = f.deps.briefHandOff;
  f.deps.briefHandOff = async (...args) => {
    const r = await leave(...args);
    leaves.push(r.status);
    return r;
  };
  assert.match(
    (await work("new", "x", f, { view: sessionView(p.session_id), p })).person,
    /^Loom: started workstream x\./,
  );
  assert.deepEqual([leaves, jobs.length], [["nothing"], 0]);
  assert.equal(readCursor(briefCursorPath(p.session_id)), fs.statSync(p.transcript_path).size);
  ask(p, "Third: add the header test.");
  const next = [];
  await realLeave(next)("PreCompact", p, { view: sessionView(p.session_id) });
  const body = next[0].posts[0].body;
  const events = JSON.stringify(body.events);
  assert.equal(body.brief_key, "work/x");
  assert.deepEqual([events.includes("Renamed it."), events.includes("Third:")], [false, true]);
});

test("work new or close after a continue leaves the brief of the workstream left undelivered", async () => {
  const routes = {
    "session.brief_get": ok(got("a")),
    "session.brief_save": ok({ brief_key: "work/b", revision: 1, changed: true }),
    "session.brief_close": ok({ brief_key: "work/a", state: "closed" }),
  };
  for (const [op, name] of [
    ["new", "b"],
    ["close", undefined],
  ]) {
    const p = payload();
    await work("continue", "a", fake(routes), { p });
    // Claude Code blocks a prompt that is only a switch, so no prompt delivered the brief.
    await work(op, name, fake(routes), { p, view: viewOf("a") });
    assert.deepEqual(takeNotices(p.session_id, NOW + 1000).briefs, [], op);
  }
  // A binding that does not move keeps the brief owed.
  const p = payload();
  await work("continue", "a", fake(routes), { p });
  await work("close", undefined, fake(routes, { binds: false }), { p, view: viewOf("a") });
  assert.equal(takeNotices(p.session_id, NOW + 1000).briefs.length, 1);
});

test("a binding that cannot be recorded answers WS-NEW-FAILED for new and WS-UNREACHABLE for continue and close, and queues no brief notice", async () => {
  const routes = {
    "session.brief_save": ok({ brief_key: "work/x", revision: 1, changed: true }),
    "session.brief_get": ok(got("x")),
    "session.brief_close": ok({ brief_key: "work/x", state: "closed" }),
  };
  const unreachable = "Loom could not reach the server, so this session's workstream did not change. Try again.";
  for (const [op, name, view, line] of [
    ["new", "x", VIEW, "Loom couldn't start x (could not record it on this machine). Nothing changed."],
    ["continue", "x", VIEW, unreachable],
    ["close", undefined, viewOf("x"), unreachable],
  ]) {
    const p = payload();
    const f = fake(routes, { binds: false });
    assert.equal((await work(op, name, f, { view, p })).person, line, op);
    assert.deepEqual(readNotices(p.session_id), [], op);
  }
});

test("a work action that throws answers WS-UNREACHABLE", async () => {
  const f = fake({
    "session.brief_get": () => {
      throw new Error("boom");
    },
  });
  assert.equal(
    (await work("continue", "x", f)).person,
    "Loom could not reach the server, so this session's workstream did not change. Try again.",
  );
});

// --- loom: work alone, and loom: help -------------------------------------------

test("the list shows up to 10 open workstreams with branch, count, person and age", async () => {
  const items = [
    listed("ledger-move"),
    listed("billing-fix", {
      branch: "release/1.4",
      branches_count: 1,
      repo: "acme/billing",
      actor: "human:bob",
      updated_at: iso(NOW - 3 * HOUR),
      goal: "Fix invoice rounding",
    }),
    listed("pricing", { mine: true, repo: "bob/loom", updated_at: iso(NOW - 3 * 7 * 24 * HOUR) }),
    ...Array.from({ length: 8 }, (_, i) => listed(`w${i}`)),
  ];
  const f = fake({ "session.brief_list": listOf(items) });
  const lines = (await work("list", undefined, f, { p: inLoom() })).person.split("\n");
  assert.deepEqual(lines.slice(0, 4), [
    LIST_HEAD,
    "ledger-move · main (2 branches) · alice · 2 days ago · Move ledger rows to the new table",
    // Another repository than the session's is named; one branch has no count.
    "billing-fix · release/1.4 in billing · bob · 3 hours ago · Fix invoice rounding",
    // The caller's own save names no person; a fork of the session's repository has its
    // name, so it names no repository.
    "pricing · main (2 branches) · 3 weeks ago · Move ledger rows to the new table",
  ]);
  // The 11th says more exist and is not shown.
  assert.deepEqual([lines.length, lines.at(-2).startsWith("w6 · "), lines.at(-1)], [12, true, "(more not shown)"]);
  assert.deepEqual(kinds(f), ["session.brief_list"]);
  const [, , body] = f.log[0];
  assert.deepEqual(
    [body.key_prefixes, body.state, body.limit, body.org, body.namespace],
    [["work/"], "open", 11, "o", "coding"],
  );
  // Ten or fewer: no closing line.
  const ten = fake({ "session.brief_list": listOf(items.slice(0, 10)) });
  const shown = (await work("list", undefined, ten, { p: inLoom() })).person.split("\n");
  assert.deepEqual([shown.length, shown.includes("(more not shown)")], [11, false]);
});

test("the list line of a just-started workstream has no trailing separator", async () => {
  const f = fake({
    "session.brief_list": listOf([
      listed("pricing-question", { branches_count: 1, mine: true, goal: "", updated_at: iso(NOW - 30_000) }),
    ]),
  });
  assert.equal(
    (await work("list", undefined, f, { p: inLoom() })).person,
    `${LIST_HEAD}\npricing-question · main · 1 minute ago`,
  );
});

test("the bound workstream is marked, closed or not", async () => {
  // Listed: marked, and no other request.
  const open = fake({ "session.brief_list": listOf([listed("eng-123"), listed("ledger-move")]) });
  const lines = (await work("list", undefined, open, { p: inLoom(), view: viewOf("ledger-move") })).person.split("\n");
  assert.equal(
    lines[2],
    "ledger-move (this session) · main (2 branches) · alice · 2 days ago · Move ledger rows to the new table",
  );
  assert.deepEqual(kinds(open), ["session.brief_list"]);
  // Closed, so not listed: one brief_get reads it, and its line comes last.
  const closed = fake({
    "session.brief_list": listOf([listed("eng-123")]),
    "session.brief_get": ok(got("ledger-move", CLOSED)),
  });
  const after = (await work("list", undefined, closed, { p: inLoom(), view: viewOf("ledger-move") })).person;
  assert.equal(
    after.split("\n").at(-1),
    "ledger-move (this session, closed) · fix/ledger-tests (2 branches) · alice · 2 hours ago · Move the ledger to the new store.",
  );
  assert.deepEqual(kinds(closed), ["session.brief_list", "session.brief_get"]);
  assert.deepEqual([closed.log[1][2].brief_key, closed.log[1][2].include_sections], ["work/ledger-move", true]);
  // Saved from this repository, then another: brief_get names neither as the head's
  // (`repos` come first saved first), so the line names none.
  const fromRepos = async (repos) => {
    const f = fake({
      "session.brief_list": listOf([]),
      "session.brief_get": ok(got("ledger-move", { ...CLOSED, repos })),
    });
    return (await work("list", undefined, f, { p: inLoom(), view: viewOf("ledger-move") })).person.split("\n")[1];
  };
  assert.equal(
    await fromRepos(["github.com/acme/loom", "github.com/acme/billing"]),
    "ledger-move (this session, closed) · fix/ledger-tests (2 branches) · alice · 2 hours ago · Move the ledger to the new store.",
  );
  // From one other repository: the line names it.
  assert.equal(
    await fromRepos(["github.com/acme/billing"]),
    "ledger-move (this session, closed) · fix/ledger-tests in billing (2 branches) · alice · 2 hours ago · Move the ledger to the new store.",
  );
  // Gone: nothing to show for it.
  const gone = fake({
    "session.brief_list": listOf([]),
    "session.brief_get": ok({ found: false, brief_key: "work/ledger-move" }),
  });
  assert.equal(
    (await work("list", undefined, gone, { view: viewOf("ledger-move") })).person,
    "Loom: no open workstreams. To start one, type: loom: work new <name>",
  );
});

test("none open answers the empty line", async () => {
  const f = fake({ "session.brief_list": listOf([]) });
  assert.equal(
    (await work("list", undefined, f)).person,
    "Loom: no open workstreams. To start one, type: loom: work new <name>",
  );
  assert.deepEqual(kinds(f), ["session.brief_list"]);
});

test("a refused list answers WS-REFUSED, an unreached one WS-UNREACHABLE", async () => {
  const list = (answer) => work("list", undefined, fake({ "session.brief_list": answer }));
  assert.equal(
    (await list(refusal(403, "FORBIDDEN", "role viewer cannot read here"))).person,
    "Loom couldn't look up or change workstreams (role viewer cannot read here). Nothing changed.",
  );
  assert.equal(
    (await list(UNREACHED)).person,
    "Loom could not reach the server, so this session's workstream did not change. Try again.",
  );
  // An older server reads neither filter and names them.
  const older = "Loom: workstreams need a newer Loom server; nothing changed.";
  for (const field of ["key_prefixes", "state"]) {
    assert.equal((await list(ok({ briefs: [listed("x")], ignored_args: [field] }))).person, older, field);
  }
  assert.equal((await list(OLDER)).person, older);
});

const helpSwitch = (view) => ({
  view,
  action: { kind: "help", sw: { kind: "help", typed: "help", rest: "", skill: false } },
});
const help = (f, { view = viewOf("ledger-move"), env = {} } = {}) =>
  runSwitchAction(helpSwitch(view), payload(), { env, now: NOW, deps: f.deps });
const helpText = (state) => confirmationText("T-HELP", { state });

test("help names the workstream and closed", async () => {
  const closed = fake({ "session.brief_get": ok(got("ledger-move", CLOSED)) });
  assert.deepEqual(await help(closed), {
    person: helpText("on the record, workstream ledger-move (closed)"),
    agent: "",
    startedId: "",
  });
  const [, op, body, opts] = closed.log[0];
  assert.deepEqual(
    [op, body.brief_key, body.include_sections, opts.timeoutMs <= 1500],
    ["session.brief_get", "work/ledger-move", undefined, true],
  );
  const open = fake({ "session.brief_get": ok(got("ledger-move")) });
  assert.equal((await help(open)).person, helpText("on the record, workstream ledger-move"));
  // A failed get, no token or the memory plane off leave "(closed)" out.
  assert.equal(
    (await help(fake({ "session.brief_get": UNREACHED }))).person,
    helpText("on the record, workstream ledger-move"),
  );
  const none = fake();
  none.deps.resolveToken = () => "";
  assert.equal((await help(none)).person, helpText("on the record, workstream ledger-move"));
  assert.equal(
    (await help(none, { env: { LOOM_MODE: "code" } })).person,
    helpText("on the record, workstream ledger-move"),
  );
  assert.deepEqual(none.log, []);
  // A get that throws answers the fallback, which names the workstream of this scope.
  const thrown = fake({
    "session.brief_get": () => {
      throw new Error("boom");
    },
  });
  assert.equal((await help(thrown)).person, helpText("on the record, workstream ledger-move"));
  // A binding of another namespace does not apply here: none is named or asked about.
  const other = fake();
  const elsewhere = { ...VIEW, work: { ...bound("ledger-move"), namespace: "other" } };
  assert.equal((await help(other, { view: elsewhere })).person, helpText("on the record"));
  assert.deepEqual(other.log, []);
});

test("help answers within 2 s when the server holds the request", async (t) => {
  // The server reads the request and never answers.
  const held = http.createServer(() => {});
  await new Promise((r) => held.listen(0, "127.0.0.1", r));
  t.after(() => {
    held.closeAllConnections();
    held.close();
  });
  const url = `http://127.0.0.1:${held.address().port}`;
  const f = fake();
  f.deps.post = (op, body, opts) => postBoundedResult(op, body, { ...opts, token: "tok", serverUrl: url });
  const started = Date.now();
  // A request bound of 10 s: help's own bound is the one that holds.
  const a = await withEnv({ LOOM_HOOK_TIMEOUT_MS: "10000" }, () => help(f));
  assert.ok(Date.now() - started < 2000, `${Date.now() - started} ms`);
  assert.equal(a.person, helpText("on the record, workstream ledger-move"));
});
