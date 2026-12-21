// Capture review: the switch, the durable entry, the primer line, the Stop line
// and the status check (lib/capture-review.mjs).
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { MAX_LINE_TOKENS, compose, tokensOf } from "../lib/attention.mjs";
import {
  KEYS,
  OWN_TTL_MS,
  STOP_HOLDING_LINE,
  UNSUPPORTED,
  attentionItem,
  bothLine,
  cachedOwn,
  captureFields,
  captureReviewCheck,
  captureReviewItems,
  captureReviewSource,
  entryKey,
  gapText,
  interactive,
  offPatch,
  offUnseen,
  offerLine,
  offeredBefore,
  otherOwn,
  ownShaped,
  readEntry,
  reviewFile,
  reviewing,
  stopLine,
  stopReviewLine,
  suggestionsLine,
  updateEntry,
  x2Due,
  x2Line,
} from "../lib/capture-review.mjs";
import { tokenId } from "../lib/loom-client.mjs";
import { readJsonFile, sessionStatePath, writeJsonFile } from "../lib/tmp-state.mjs";

const NOW = Date.UTC(2026, 11, 1, 12);
const DAY = 86400 * 1000;
const scope = { org: "acme", namespace: "personal-dev" };
const serverUrl = "http://loom.test";
const KEY = entryKey(serverUrl, scope.org, scope.namespace);
const ON = { LOOM_CAPTURE_REVIEW: "on" };
/** A JWT-shaped token whose one claim is `jti`; nothing here checks a signature. */
const jwt = (jti) => `e30.${Buffer.from(JSON.stringify({ jti })).toString("base64url")}.sig`;
const TOK = jwt("tok");
const digest = tokenId(TOK);
const ownEntry = { own: true, own_at: NOW, own_token: digest };
let sessions = 0;
const sessionId = () => `capreview-test-${process.pid}-${++sessions}`;

/** A fresh durable file and session state for each test. */
function reset() {
  fs.rmSync(reviewFile(), { force: true });
}

/** A post stand-in: answers by op, records each call. */
function fakePost(answers) {
  const calls = [];
  const post = async (op, body) => {
    calls.push({ op, body });
    const answer = answers[op];
    return typeof answer === "function" ? answer(body) : (answer ?? null);
  };
  return { calls, post };
}

const counts = (total, extra = {}) => ({ total, expiring_3d: 0, corrected_7d: 0, capture_ttl_days: 14, ...extra });

test("captureReviewSource: the variable, then the config key, then the plugin option", () => {
  assert.deepEqual(captureReviewSource({}, {}), { on: false, source: "default" });
  assert.deepEqual(captureReviewSource({ CLAUDE_PLUGIN_OPTION_CAPTURE_REVIEW: "true" }, {}), {
    on: true,
    source: "plugin option",
  });
  assert.deepEqual(captureReviewSource({ CLAUDE_PLUGIN_OPTION_CAPTURE_REVIEW: "true" }, { capture_review: false }), {
    on: false,
    source: "~/.loom/config.json",
  });
  assert.deepEqual(captureReviewSource({ LOOM_CAPTURE_REVIEW: "on" }, { capture_review: false }), {
    on: true,
    source: "LOOM_CAPTURE_REVIEW",
  });
  assert.deepEqual(captureReviewSource({ LOOM_CAPTURE_REVIEW: "off" }, { capture_review: true }), {
    on: false,
    source: "LOOM_CAPTURE_REVIEW",
  });
});

test("x2Due: review off with no switch set, at most once in 30 days", () => {
  assert.equal(x2Due(false, {}, NOW, {}, {}), true);
  assert.equal(x2Due(true, {}, NOW, {}, {}), false);
  assert.equal(x2Due(false, {}, NOW, { LOOM_CAPTURE_REVIEW: "off" }, {}), false, "x2 not due with env");
  assert.equal(x2Due(false, {}, NOW, {}, { capture_review: false }), false);
  assert.equal(x2Due(false, { x2_at: NOW - 29 * DAY }, NOW, {}, {}), false);
  assert.equal(x2Due(false, { x2_at: NOW - 31 * DAY }, NOW, {}, {}), true);
});

test("cachedOwn: only this token's answer within a day", () => {
  assert.equal(cachedOwn(ownEntry, digest, NOW), true);
  assert.equal(cachedOwn(ownEntry, tokenId(jwt("other")), NOW), null);
  assert.equal(cachedOwn(ownEntry, digest, NOW + OWN_TTL_MS), null);
  assert.equal(cachedOwn({}, digest, NOW), null);
  assert.equal(digest, "tok", "the jti, nothing derived from the secret");
  assert.equal(tokenId("tok"), "", "no jti");
  assert.equal(cachedOwn({ ...ownEntry, own_token: "" }, tokenId("tok"), NOW), null, "no jti: never cached");
});

test("ownShaped: true only for own_with_personal_token: true", () => {
  assert.equal(ownShaped({ own_with_personal_token: true }), true);
  assert.equal(ownShaped({ own_with_personal_token: false }), false);
  assert.equal(ownShaped({}), false);
  assert.equal(ownShaped(null), false);
});

test("reviewing is false after off while capture is off", () => {
  const entry = { waiting_at_off: 2 };
  assert.equal(reviewing(true, {}, {}), true);
  assert.equal(reviewing(false, {}, {}), false);
  assert.equal(reviewing(false, entry, {}), true);
  assert.equal(reviewing(false, entry, { LOOM_SESSION_MEMORY: "off" }), false);
});

test("offUnseen reads the config's off time", () => {
  const config = { capture_review: false, capture_review_off_at: NOW };
  assert.equal(offUnseen(false, { off_checked_at: NOW - 1 }, config), true);
  assert.equal(offUnseen(false, {}, config), true);
  assert.equal(offUnseen(false, { off_checked_at: NOW + 1 }, config), false);
  assert.equal(offUnseen(false, {}, { capture_review: false }), false);
  assert.equal(offUnseen(true, {}, config), false);
});

test("reviewing after a machine off seen here", () => {
  const offAt = NOW - DAY;
  const entry = offPatch(2, offAt, NOW);
  assert.equal(reviewing(false, entry, {}), true);
  // A later session counts its own start; the one that ran `off` never does.
  assert.equal(offeredBefore(entry, { sessionId: "s", startedAt: NOW, on: false }), new Date(NOW).toISOString());
  assert.equal(offeredBefore(entry, { sessionId: "s", startedAt: offAt - 1, on: false }), null);
  assert.deepEqual(captureFields(entry, { sessionId: "s", startedAt: NOW, digest, env: {}, config: {}, now: NOW }), {
    expire_offered_before: new Date(NOW).toISOString(),
  });
  const state = { own: true, supported: true, waiting: 3, expiring_3d: 0, started_at: NOW };
  assert.ok(stopLine({ state, entry, on: false, sessionId: "s", now: NOW }));
  const before = { ...state, started_at: offAt - 1 };
  assert.equal(stopLine({ state: before, entry, on: false, sessionId: "s", now: NOW }), null);
});

test("captureFields: proposed while on, nothing for a namespace this token found shared", () => {
  const fields = (entry, env) => captureFields(entry, { sessionId: "s", digest, env, config: {}, now: NOW });
  assert.deepEqual(fields({}, ON), { proposed: true });
  assert.deepEqual(fields({}, {}), {});
  assert.deepEqual(fields({ ...ownEntry, own: false }, ON), {});
  // Another token's `false` does not count: the capture holds and the server decides.
  assert.deepEqual(fields({ ...ownEntry, own: false, own_token: "other" }, ON), { proposed: true });
  // An offer from an earlier session bounds the expiry.
  const offered = { offer_at: NOW - DAY, offer_session: "earlier" };
  assert.deepEqual(fields(offered, ON), { proposed: true, expire_offered_before: new Date(NOW - DAY).toISOString() });
  // This session's own offer does not: the previous one does.
  assert.deepEqual(fields({ offer_at: NOW, offer_session: "s" }, ON), { proposed: true });
});

test("otherOwn: another entry found own, never the current one", () => {
  reset();
  updateEntry(KEY, { own: true });
  assert.equal(otherOwn(KEY), false);
  updateEntry(entryKey(serverUrl, "acme", "other"), { own: false });
  assert.equal(otherOwn(KEY), false);
  updateEntry(entryKey(serverUrl, "acme", "third"), { own: true });
  assert.equal(otherOwn(KEY), true);
  reset();
});

test("updateEntry merges and readEntry answers {} for a missing key", () => {
  reset();
  assert.deepEqual(readEntry(KEY), {});
  assert.equal(updateEntry(KEY, { a: 1 }), true);
  assert.equal(updateEntry(KEY, { b: 2 }), true);
  assert.deepEqual(readEntry(KEY), { a: 1, b: 2 });
  if (process.platform !== "win32") assert.equal(fs.statSync(reviewFile()).mode & 0o777, 0o600);
  reset();
});

test("exact texts", () => {
  const item = (state) => attentionItem({ state, entry: {}, on: true, namespace: "ns", tokenId: digest });
  const base = { own: true, supported: true, waiting: 5, expiring_3d: 0 };
  assert.equal(
    item(base).line,
    `5 memories from the user's recent sessions are waiting for review. Do not ask now; if the user asks, follow loom-memory "Review".`,
  );
  assert.equal(
    item({ ...base, expiring_3d: 2 }).line,
    `5 memories from the user's recent sessions are waiting for review; 2 are dropped in 3 days. Do not ask now; if the user asks, follow loom-memory "Review".`,
  );
  assert.equal(
    item({ ...base, expiring_3d: 2 }).person,
    `Loom: 5 memories from your sessions are waiting for review (2 are dropped in 3 days). Say "review Loom memories" when you have a minute.`,
  );
  assert.equal(
    item({ ...base, waiting: 1 }).person,
    `Loom: 1 memory from your sessions is waiting for review. Say "review Loom memories" when you have a minute.`,
  );
  const said = (text) =>
    `Before you finish: in your final reply, add one last line: "${text}" Do not ask anything else about it.`;
  assert.equal(
    offerLine(5, 2),
    said(
      "Loom has 5 memories from your recent sessions waiting for review (2 are dropped in 3 days) — say 'review Loom memories' to go through them.",
    ),
  );
  assert.equal(
    x2Line(3),
    said(
      "You corrected 3 memories Loom saved from your sessions this week. Loom can hold new ones until you keep them — say 'hold Loom memories' to turn that on.",
    ),
  );
  assert.equal(
    STOP_HOLDING_LINE,
    said(
      "Loom offered you its waiting memories twice in 3 weeks and you did not go through them — say 'stop holding Loom memories' to have new ones used right away.",
    ),
  );
  assert.equal(
    gapText("team", false),
    "unavailable: capture review — team is shared; memories from your sessions there are saved and used as before",
  );
  assert.equal(
    gapText("personal-dev", true),
    `unavailable: capture review — this token does not act as personal-dev's owner; use a "My coding agent" token`,
  );
  assert.equal(UNSUPPORTED, "unavailable: capture review — the server does not support it yet; upgrade the server");
});

test("every primer line fits, for 9+ memories and a long namespace", () => {
  const item = (state, ns = "ns") => attentionItem({ state, entry: {}, on: true, namespace: ns, tokenId: digest });
  const many = { own: true, supported: true, waiting: 12, expiring_3d: 11 };
  const lines = [item(many).line, item({ ...many, expiring_3d: 0 }).line];
  for (const ns of ["n".repeat(56), "n".repeat(128)]) {
    lines.push(item({ own: false, own_shaped: true }, ns).line, item({ own: false, own_shaped: false }, ns).line);
  }
  for (const line of lines) assert.ok(tokensOf(line) <= MAX_LINE_TOKENS, `${tokensOf(line)} tokens: ${line}`);
  assert.match(lines[0], /^9\+ memories .* 9\+ are dropped in 3 days/);
});

test("attentionItem: slot 2 when some expire, 3 otherwise; the gap once per token; nothing unknown", () => {
  const item = (state, entry = {}, on = true) => attentionItem({ state, entry, on, namespace: "ns", tokenId: digest });
  const base = { own: true, supported: true, waiting: 2, expiring_3d: 0 };
  assert.equal(item(base).slot, 3);
  assert.equal(item({ ...base, expiring_3d: 1 }).slot, 2);
  assert.equal(item(base).key, KEYS.waiting);
  assert.deepEqual(item(base).noun, ["memory to review", "memories to review"]);
  assert.equal(item({ ...base, waiting: 0 }), null);
  assert.equal(item({ ...base, supported: false }), null);
  assert.equal(item({ ...base, own: null }), null, "unknown own shows nothing");
  // Review off: the line stays while memories from before `off` wait.
  assert.equal(item(base, {}, false), null);
  assert.ok(item(base, { waiting_at_off: 2 }, false));
  // The gap: once per token.
  const gap = item({ own: false, own_shaped: true });
  assert.equal(gap.key, KEYS.gap + digest);
  assert.deepEqual(gap.noun, ["operator gap", "operator gaps"]);
  assert.equal(item({ own: false }, { gap_at: { [digest]: NOW } }), null);
  assert.equal(item({ own: false }, {}, false), null, "no gap line with review off");
});

test("captureReviewItems: one namespace.get, one count with the session's offer bound, the item", async () => {
  reset();
  const { calls, post } = fakePost({
    "namespace.get": { found: true, own: true, own_with_personal_token: true },
    "memory.proposals": counts(4),
  });
  const sid = sessionId();
  const items = await captureReviewItems({
    scope,
    token: TOK,
    serverUrl,
    payload: { session_id: sid },
    post,
    env: ON,
    config: {},
    now: NOW,
  });
  assert.deepEqual(
    calls.map((c) => c.op),
    ["namespace.get", "memory.proposals"],
  );
  assert.deepEqual(calls[1].body, { ...scope, count_only: true, mine: true, consumer: "capture-review-start" });
  assert.equal(items.length, 1);
  assert.equal(items[0].count, 4);
  const entry = readEntry(KEY);
  assert.deepEqual([entry.own, entry.own_token, entry.own_shaped], [true, digest, true]);
  const state = readJsonFile(sessionStatePath("capreview", sid));
  assert.deepEqual([state.waiting, state.supported, state.started_at, state.question], [4, true, NOW, ""]);

  // A compaction rerun asks nothing.
  const again = fakePost({});
  const reused = await captureReviewItems({
    scope,
    token: TOK,
    serverUrl,
    payload: { session_id: sid, source: "compact" },
    post: again.post,
    env: ON,
    config: {},
    now: NOW,
  });
  assert.deepEqual([reused, again.calls], [[], []]);

  // The cached own answers the next session: only the count is asked, bound by the last offer.
  updateEntry(KEY, { offer_at: NOW - DAY, offer_session: "earlier" });
  const next = fakePost({ "memory.proposals": counts(4) });
  await captureReviewItems({
    scope,
    token: TOK,
    serverUrl,
    payload: { session_id: sessionId() },
    post: next.post,
    env: ON,
    config: {},
    now: NOW,
  });
  assert.deepEqual(
    next.calls.map((c) => c.op),
    ["memory.proposals"],
  );
  assert.equal(next.calls[0].body.offered_before, new Date(NOW - DAY).toISOString());
  fs.rmSync(sessionStatePath("capreview", sid), { force: true });
  reset();
});

test("captureReviewItems: own cache is per token, and found:false or no answer is unknown", async () => {
  reset();
  updateEntry(KEY, { own: false, own_at: NOW, own_token: tokenId(jwt("A")) });
  const asked = fakePost({ "namespace.get": { found: false } });
  const items = await captureReviewItems({
    scope,
    token: jwt("B"),
    serverUrl,
    payload: { session_id: sessionId() },
    post: asked.post,
    env: ON,
    config: {},
    now: NOW,
  });
  assert.deepEqual(
    asked.calls.map((c) => c.op),
    ["namespace.get"],
  );
  assert.deepEqual(items, [], "unknown own: no count, no gap line");
  const silent = fakePost({});
  assert.deepEqual(
    await captureReviewItems({
      scope,
      token: jwt("B"),
      serverUrl,
      payload: { session_id: sessionId() },
      post: silent.post,
      env: ON,
      config: {},
      now: NOW,
    }),
    [],
    "namespace.get timeout shows no gap line",
  );
  reset();
});

test("captureReviewItems: a shared namespace gives the gap line and no count", async () => {
  reset();
  const { calls, post } = fakePost({ "namespace.get": { found: true, own: false, own_with_personal_token: false } });
  const items = await captureReviewItems({
    scope,
    token: TOK,
    serverUrl,
    payload: { session_id: sessionId() },
    post,
    env: ON,
    config: {},
    now: NOW,
  });
  assert.deepEqual(
    calls.map((c) => c.op),
    ["namespace.get"],
  );
  assert.equal(items[0].line, gapText(scope.namespace, false));
  reset();
});

test("captureReviewItems: an old server shows nothing; review off counts nothing unless X2 is due", async () => {
  reset();
  updateEntry(KEY, ownEntry);
  const old = fakePost({ "memory.proposals": { total: 3 } });
  assert.deepEqual(
    await captureReviewItems({
      scope,
      token: TOK,
      serverUrl,
      payload: { session_id: sessionId() },
      post: old.post,
      env: ON,
      config: {},
      now: NOW,
    }),
    [],
  );
  // Off with X2 not due (the config key is set): no call.
  const off = fakePost({});
  await captureReviewItems({
    scope,
    token: TOK,
    serverUrl,
    payload: { session_id: sessionId() },
    post: off.post,
    env: {},
    config: { capture_review: false },
    now: NOW,
  });
  assert.deepEqual(off.calls, []);
  // Off with X2 due: the count asks for corrections, and two make the session's question.
  const sid = sessionId();
  const x2 = fakePost({ "memory.proposals": counts(0, { corrected_7d: 2 }) });
  const items = await captureReviewItems({
    scope,
    token: TOK,
    serverUrl,
    payload: { session_id: sid },
    post: x2.post,
    env: {},
    config: {},
    now: NOW,
  });
  assert.deepEqual(items, []);
  assert.deepEqual(x2.calls[0].body, {
    ...scope,
    count_only: true,
    mine: true,
    corrected: true,
    consumer: "capture-review-start:x2",
  });
  assert.equal(readJsonFile(sessionStatePath("capreview", sid)).question, "x2");
  fs.rmSync(sessionStatePath("capreview", sid), { force: true });
  reset();
});

test("captureReviewItems: off in another namespace counts here once; zero clears waiting_at_off", async () => {
  reset();
  updateEntry(KEY, ownEntry);
  const config = { capture_review: false, capture_review_off_at: NOW - DAY };
  const first = fakePost({ "memory.proposals": counts(2) });
  const items = await captureReviewItems({
    scope,
    token: TOK,
    serverUrl,
    payload: { session_id: sessionId() },
    post: first.post,
    env: {},
    config,
    now: NOW,
  });
  assert.equal(first.calls[0].body.offered_before, new Date(NOW).toISOString());
  assert.equal(items[0].count, 2);
  const entry = readEntry(KEY);
  assert.deepEqual([entry.waiting_at_off, entry.off_at, entry.off_checked_at], [2, NOW - DAY, NOW]);

  // The next session counts through `reviewing`; a count of 0 clears the mark.
  const second = fakePost({ "memory.proposals": counts(0) });
  await captureReviewItems({
    scope,
    token: TOK,
    serverUrl,
    payload: { session_id: sessionId() },
    post: second.post,
    env: {},
    config,
    now: NOW + 1,
  });
  assert.equal(second.calls.length, 1);
  assert.equal(readEntry(KEY).waiting_at_off, 0);
  const third = fakePost({});
  await captureReviewItems({
    scope,
    token: TOK,
    serverUrl,
    payload: { session_id: sessionId() },
    post: third.post,
    env: {},
    config,
    now: NOW + 2,
  });
  assert.deepEqual(third.calls, [], "nothing waits: no call");

  // With session capture off, an unseen `off` is not counted.
  reset();
  updateEntry(KEY, ownEntry);
  const captureOff = fakePost({});
  await captureReviewItems({
    scope,
    token: TOK,
    serverUrl,
    payload: { session_id: sessionId() },
    post: captureOff.post,
    env: { LOOM_SESSION_MEMORY: "off" },
    config,
    now: NOW,
  });
  assert.deepEqual(captureOff.calls, []);
  reset();
});

test("interactive: not CI, not agent mode, not claude -p", () => {
  assert.equal(interactive({}), true);
  assert.equal(interactive({ CLAUDE_CODE_ENTRYPOINT: "cli" }), true);
  assert.equal(interactive({ CLAUDE_CODE_ENTRYPOINT: "sdk-cli" }), false);
  assert.equal(interactive({ CI: "true" }), false);
  assert.equal(interactive({ LOOM_CLIENT_ID: "a", LOOM_WORKLOAD_TOKEN: "t" }), false);
});

/** A session whose SessionStart counted `waiting`, at its `turns`th Stop. */
function stopSession(state, entry = ownEntry) {
  reset();
  updateEntry(KEY, entry);
  const sid = sessionId();
  const sp = sessionStatePath("capreview", sid);
  writeJsonFile(sp, {
    own: true,
    supported: true,
    waiting: 4,
    expiring_3d: 0,
    turns: 9,
    question: "",
    started_at: NOW,
    ...state,
  });
  let claimed = 0;
  const stop = (opts = {}) =>
    stopReviewLine({
      payload: {
        session_id: sid,
        cwd: fs.realpathSync(process.env.HOME),
        last_assistant_message: "Done.",
        ...opts.payload,
      },
      keyOf: () => KEY,
      healthLine: opts.healthLine || "",
      questionFree: () => claimed === 0,
      claimQuestion: () => claimed++,
      env: opts.env || ON,
    });
  return { sid, sp, stop, claimed: () => claimed };
}

test("stopReviewLine: the offer once a session, at the tenth turn", () => {
  const s = stopSession({ turns: 8 });
  assert.equal(s.stop(), "", "nine turns: not a boundary yet");
  assert.equal(s.stop(), offerLine(4, 0));
  assert.equal(s.claimed(), 1);
  const entry = readEntry(KEY);
  assert.equal(entry.offer_at, NOW, "the offer is dated by the count it quotes");
  assert.equal(entry.offer_session, s.sid);
  assert.equal(entry.offers.length, 1);
  assert.equal(s.stop(), "", "one Stop line a session");
  fs.rmSync(s.sp, { force: true });
  reset();
});

test("stopReviewLine: the health line goes alone, and the next Stop sends this one", () => {
  const s = stopSession({});
  assert.equal(s.stop({ healthLine: "loom: namespace ns has 1 critical usage finding (x) — run /loom-optimize" }), "");
  assert.equal(s.claimed(), 0);
  assert.equal(s.stop(), offerLine(4, 0));
  fs.rmSync(s.sp, { force: true });
  reset();
});

test("stopReviewLine: nothing mid-task, outside an interactive session, or after a round", () => {
  const asks = stopSession({});
  assert.equal(asks.stop({ payload: { last_assistant_message: "Shall I run the tests?" } }), "");
  assert.equal(asks.stop({ env: { ...ON, CLAUDE_CODE_ENTRYPOINT: "sdk-cli" } }), "");
  assert.equal(asks.stop({ env: { ...ON, CI: "1" } }), "");
  fs.rmSync(asks.sp, { force: true });
  const round = stopSession({}, { ...ownEntry, listed_at: NOW + 1 });
  assert.equal(round.stop(), "", "no offer after a user-started round");
  fs.rmSync(round.sp, { force: true });
  const few = stopSession({ waiting: 2 });
  assert.equal(few.stop(), "", "fewer than 3 and none expiring");
  fs.rmSync(few.sp, { force: true });
  reset();
});

test("stopReviewLine: stop-holding before the offer, X2 with review off", () => {
  const stop = stopSession({ question: "stop" });
  assert.equal(stop.stop(), STOP_HOLDING_LINE);
  assert.equal(readEntry(KEY).stop_holding_at > 0, true);
  fs.rmSync(stop.sp, { force: true });
  const x2 = stopSession({ question: "x2", corrected_7d: 3, waiting: 0 });
  assert.equal(x2.stop({ env: {} }), x2Line(3));
  assert.equal(readEntry(KEY).x2_at > 0, true);
  fs.rmSync(x2.sp, { force: true });
  reset();
});

test("stopReviewLine: no session state, no line and no file", () => {
  const sid = sessionId();
  const line = stopReviewLine({
    payload: { session_id: sid },
    keyOf: () => KEY,
    healthLine: "",
    questionFree: () => true,
    claimQuestion: () => assert.fail("no claim"),
    env: ON,
  });
  assert.equal(line, "");
  assert.equal(fs.existsSync(sessionStatePath("capreview", sid)), false);
});

test("captureReviewCheck: off by default, the count while on, the gap for a shared namespace", async () => {
  reset();
  const check = (env, config, answers = {}) =>
    captureReviewCheck({ scope, key: KEY, digest, ask: fakePost(answers).post, env, config, now: NOW });
  assert.deepEqual(await check({}, {}), {
    grade: "PASS",
    detail:
      "capture review: off (LOOM_CAPTURE_REVIEW, capture_review in ~/.loom/config.json, or the plugin option turns it on)",
  });
  assert.deepEqual(await check({}, { capture_review: false }), {
    grade: "PASS",
    detail: "capture review: off (~/.loom/config.json)",
  });
  updateEntry(KEY, ownEntry);
  assert.deepEqual(await check(ON, {}, { "memory.proposals": counts(5, { expiring_3d: 1 }) }), {
    grade: "PASS",
    detail: "capture review: on (LOOM_CAPTURE_REVIEW) in personal-dev: 5 waiting (1 dropped in 3 days)",
  });
  assert.deepEqual(await check(ON, {}, { "memory.proposals": { total: 5 } }), { grade: "WARN", detail: UNSUPPORTED });
  updateEntry(KEY, { waiting_at_off: 2 });
  assert.deepEqual(
    await check({ LOOM_SESSION_MEMORY: "off" }, { capture_review: false }, { "memory.proposals": counts(2) }),
    {
      grade: "PASS",
      detail:
        "capture review: off (~/.loom/config.json) in personal-dev: 2 waiting; none is dropped or mentioned while LOOM_SESSION_MEMORY=off",
    },
  );
  reset();
  assert.deepEqual(
    await check(ON, {}, { "namespace.get": { found: true, own: false, own_with_personal_token: true } }),
    {
      grade: "WARN",
      detail: gapText(scope.namespace, true, { full: true }),
    },
  );
  reset();
});

test("compose prints the waiting line and tells the person once a day", () => {
  const dir = fs.mkdtempSync(`${process.env.HOME}/compose-`);
  const item = attentionItem({
    state: { own: true, supported: true, waiting: 5, expiring_3d: 0 },
    entry: {},
    on: true,
    namespace: "ns",
    tokenId: digest,
  });
  const out = compose({ items: [item], systemMessage: true, now: NOW, tmp: dir, durable: dir });
  assert.match(out.section, /5 memories from the user's recent sessions are waiting for review/);
  assert.equal(out.notice, item.person);
  const later = compose({ items: [item], systemMessage: true, now: NOW + 3600 * 1000, tmp: dir, durable: dir });
  assert.equal(later.notice, "");
  assert.match(later.section, /waiting for review/, "the agent's line prints every session");
  fs.rmSync(dir, { recursive: true, force: true });
});

test("captureReviewItems: the session start's own namespace.get answers, a cached state does not, and review off with nothing due asks nothing", async () => {
  reset();
  const state = { own: true, ownKnown: true, ownWithPersonalToken: false };
  const shared = fakePost({ "memory.proposals": counts(1) });
  await captureReviewItems({
    scope,
    token: TOK,
    serverUrl,
    payload: { session_id: sessionId() },
    namespaceState: Promise.resolve({ ...state, fetched: true }),
    post: shared.post,
    env: ON,
    config: {},
    now: NOW,
  });
  assert.deepEqual(
    shared.calls.map((c) => c.op),
    ["memory.proposals"],
  );
  assert.equal(readEntry(KEY).own, true);
  reset();
  const cached = fakePost({ "namespace.get": { found: true, own: true }, "memory.proposals": counts(1) });
  await captureReviewItems({
    scope,
    token: TOK,
    serverUrl,
    payload: { session_id: sessionId() },
    namespaceState: Promise.resolve(state),
    post: cached.post,
    env: ON,
    config: {},
    now: NOW,
  });
  assert.deepEqual(
    cached.calls.map((c) => c.op),
    ["namespace.get", "memory.proposals"],
  );
  reset();
  const quiet = fakePost({});
  await captureReviewItems({
    scope,
    token: TOK,
    serverUrl,
    payload: { session_id: sessionId() },
    post: quiet.post,
    env: {},
    config: { capture_review: false },
    now: NOW,
  });
  assert.deepEqual(quiet.calls, []);
  reset();
});

test("captureReviewItems: a session start that asked and got no answer, or no own, asks nothing more", async () => {
  for (const asked of [null, { own: false, ownKnown: false, ownWithPersonalToken: false, fetched: true }]) {
    reset();
    const quiet = fakePost({ "namespace.get": { found: true, own: true }, "memory.proposals": counts(4) });
    const items = await captureReviewItems({
      scope,
      token: TOK,
      serverUrl,
      payload: { session_id: sessionId() },
      namespaceState: Promise.resolve(asked),
      post: quiet.post,
      env: ON,
      config: {},
      now: NOW,
    });
    assert.deepEqual(quiet.calls, [], "own stays unknown: no second namespace.get, no count");
    assert.deepEqual(items, []);
    assert.equal(readEntry(KEY).own, undefined, "nothing cached");
  }
  reset();
});

test("stopReviewLine: a session that found no own namespace serving review resolves no scope", () => {
  for (const state of [{ own: null }, { own: false }, { supported: false }]) {
    const s = stopSession({ turns: 20, ...state });
    const line = stopReviewLine({
      payload: { session_id: s.sid, last_assistant_message: "Done." },
      keyOf: () => assert.fail("no scope is resolved"),
      healthLine: false,
      questionFree: () => true,
      claimQuestion: () => assert.fail("no claim"),
      env: ON,
    });
    assert.equal(line, "");
    assert.equal(readJsonFile(s.sp).turns, 21, "the turn still counts");
    fs.rmSync(s.sp, { force: true });
  }
  reset();
});

/** A checkout with one commit dated `ms`. */
function checkoutCommittedAt(ms) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "capreview-git-")));
  const date = new Date(ms).toISOString();
  const env = { ...process.env, GIT_AUTHOR_DATE: date, GIT_COMMITTER_DATE: date };
  const git = (...args) =>
    execFileSync("git", ["-c", "user.name=t", "-c", "user.email=t@t", ...args], { cwd: dir, env });
  git("init", "-q");
  git("commit", "-q", "--allow-empty", "-m", "work");
  return dir;
}

test("stopReviewLine: a commit since the session began is a boundary at the first turn", () => {
  const after = checkoutCommittedAt(NOW + 3600 * 1000);
  const before = checkoutCommittedAt(NOW - 3600 * 1000);
  try {
    const early = stopSession({ turns: 0 });
    assert.equal(early.stop({ payload: { cwd: before } }), "", "a commit from before the session is no boundary");
    fs.rmSync(early.sp, { force: true });
    const s = stopSession({ turns: 0 });
    assert.equal(s.stop({ payload: { cwd: after } }), offerLine(4, 0));
    fs.rmSync(s.sp, { force: true });
  } finally {
    fs.rmSync(after, { recursive: true, force: true });
    fs.rmSync(before, { recursive: true, force: true });
  }
  reset();
});

test("stopReviewLine: without last_assistant_message the transcript's tail is the reply", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "capreview-transcript-"));
  const transcript = (text) => {
    const file = path.join(dir, "t.jsonl");
    const lines = [
      { type: "user", message: { role: "user", content: "go" } },
      { type: "assistant", message: { role: "assistant", content: [{ type: "text", text }] } },
    ];
    fs.writeFileSync(file, `${lines.map((l) => JSON.stringify(l)).join("\n")}\n`);
    return file;
  };
  try {
    const asks = stopSession({});
    const mid = { last_assistant_message: undefined, transcript_path: transcript("Shall I run the tests?") };
    assert.equal(asks.stop({ payload: mid }), "", "a reply that ends with a question is mid-task");
    fs.rmSync(asks.sp, { force: true });
    const done = stopSession({});
    const end = { last_assistant_message: undefined, transcript_path: transcript("The tests pass.") };
    assert.equal(done.stop({ payload: end }), offerLine(4, 0));
    fs.rmSync(done.sp, { force: true });
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
  reset();
});

// --- suggestions in the Stop offer ----------------------------------------------------------

const said = (text) =>
  `Before you finish: in your final reply, add one last line: "${text}" Do not ask anything else about it.`;
const held = (state) => ({ own: true, supported: true, waiting: 0, expiring_3d: 0, started_at: NOW, ...state });

test("suggestionsLine and bothLine match PRD copy", () => {
  assert.equal(
    suggestionsLine(3),
    said('Loom has 3 suggestions from your recent sessions. Say "review Loom memories".'),
  );
  assert.equal(
    suggestionsLine(1),
    said('Loom has 1 suggestion from your recent sessions. Say "review Loom memories".'),
  );
  assert.equal(
    bothLine(2, 3),
    said('Loom has 2 memories and 3 suggestions waiting for your review. Say "review Loom memories".'),
  );
});

test("stopLine: suggestions alone offer", () => {
  const pick = stopLine({
    state: held({}),
    entry: ownEntry,
    on: true,
    sessionId: "s",
    suggestions: 3,
    suggestReadAt: NOW,
  });
  assert.deepEqual(pick, { line: suggestionsLine(3), patch: {} });
  // Review off, nothing held: suggestions are still offered.
  const off = stopLine({
    state: held({}),
    entry: ownEntry,
    on: false,
    sessionId: "s",
    suggestions: 2,
    suggestReadAt: NOW,
  });
  assert.equal(off.line, suggestionsLine(2));
  assert.equal(stopLine({ state: held({}), entry: ownEntry, on: true, sessionId: "s", suggestions: 0 }), null);
});

test("stopLine: one combined line with held", () => {
  for (const waiting of [1, 4]) {
    const pick = stopLine({
      state: held({ waiting }),
      entry: ownEntry,
      on: true,
      sessionId: "s",
      suggestions: 3,
      suggestReadAt: NOW,
      now: NOW + 1,
    });
    assert.equal(pick.line, bothLine(waiting, 3));
    assert.deepEqual([pick.patch.offer_at, pick.patch.offer_session, pick.patch.offers], [NOW, "s", [NOW + 1]]);
  }
});

test("stopLine: a list after the count is stale", () => {
  const entry = { ...ownEntry, listed_at: NOW + 10, suggestions_listed_at: NOW + 10 };
  const state = held({ waiting: 4 });
  assert.equal(stopLine({ state, entry, on: true, sessionId: "s", suggestions: 3, suggestReadAt: NOW }), null);
  // A count read after the list is fresh; the held count, read at the start, is not.
  const fresh = stopLine({ state, entry, on: true, sessionId: "s", suggestions: 3, suggestReadAt: NOW + 20 });
  assert.deepEqual(fresh, { line: suggestionsLine(3), patch: {} });
  // A list whose suggestions read failed showed none of them: the count still stands.
  const unread = { ...ownEntry, listed_at: NOW + 10 };
  const offered = stopLine({ state, entry: unread, on: true, sessionId: "s", suggestions: 3, suggestReadAt: NOW });
  assert.deepEqual(offered, { line: suggestionsLine(3), patch: {} });
});

test("stopLine: team namespace offers suggestions", () => {
  for (const state of [held({ own: false }), held({ own: null, supported: false })]) {
    const pick = stopLine({ state, entry: {}, on: true, sessionId: "s", suggestions: 5, suggestReadAt: NOW });
    assert.deepEqual(pick, { line: suggestionsLine(5), patch: {} });
  }
});

test("stopReviewLine: no git for a session with neither", () => {
  const s = stopSession({ own: false, turns: 20 });
  const stop = (suggestions) =>
    stopReviewLine({
      payload: { session_id: s.sid, last_assistant_message: "Done." },
      keyOf: () => assert.fail("no scope is resolved"),
      healthLine: false,
      questionFree: () => true,
      claimQuestion: () => assert.fail("no claim"),
      suggestions,
      suggestReadAt: NOW,
      env: ON,
    });
  assert.equal(stop(0), "");
  fs.rmSync(s.sp, { force: true });
  // With suggestions it resolves the scope and offers them in a namespace that is not own.
  const team = stopSession({ own: false, turns: 20 }, {});
  const line = stopReviewLine({
    payload: { session_id: team.sid, cwd: fs.realpathSync(process.env.HOME), last_assistant_message: "Done." },
    keyOf: () => KEY,
    healthLine: false,
    questionFree: () => true,
    claimQuestion: () => {},
    suggestions: 3,
    suggestReadAt: NOW,
    env: ON,
  });
  assert.equal(line, suggestionsLine(3));
  fs.rmSync(team.sp, { force: true });
  reset();
});
