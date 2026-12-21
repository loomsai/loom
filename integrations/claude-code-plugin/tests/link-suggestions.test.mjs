// lib/link-suggestions.mjs: when the Stop offer's count is read, and what it sends.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import { entryKey, reviewFile, updateEntry } from "../lib/capture-review.mjs";
import {
  AFTER_HANDOFF_MS,
  COUNT_EVERY_MS,
  SUGGEST_STATE,
  countAtStop,
  countDue,
  countIfDue,
  readCount,
  readSuggestState,
  targetState,
  writeSuggestState,
} from "../lib/link-suggestions.mjs";
import { sessionStatePath } from "../lib/tmp-state.mjs";

const NOW = Date.UTC(2026, 11, 1, 12);
const MIN = 60 * 1000;
const scope = { org: "acme", namespace: "team", agent: "claude-code", tags: ["repo:1"], repo: { id: "1" } };
const serverUrl = "http://loom.test";
let sessions = 0;
const sessionId = () => `suggest-test-${process.pid}-${++sessions}`;

/** A post stand-in that answers `res` and records each call. */
function fakePost(res) {
  const calls = [];
  const post = async (op, body, opts) => {
    calls.push({ op, body, opts });
    return res;
  };
  return { calls, post };
}

test("countDue: first prompt reads", () => {
  assert.equal(countDue({}, null, NOW), true);
  assert.equal(countDue({}, NOW - MIN, NOW), true, "a fresh hand-off does not hold the first read");
});

test("countDue: waits 2 minutes after a hand-off", () => {
  const state = { asked_at: NOW - 30 * MIN, read_at: NOW - 30 * MIN, waiting: 0 };
  assert.equal(countDue(state, null, NOW), false, "no hand-off yet");
  assert.equal(countDue(state, NOW - AFTER_HANDOFF_MS + 1, NOW), false);
  assert.equal(countDue(state, NOW - AFTER_HANDOFF_MS, NOW), true);
});

test("countDue: reads at most every 10 minutes", () => {
  const handedOff = NOW - 5 * MIN;
  const read = (ago) => ({ asked_at: NOW - ago, read_at: NOW - ago, waiting: 2 });
  assert.equal(countDue(read(COUNT_EVERY_MS - 1), handedOff, NOW), false);
  assert.equal(countDue(read(COUNT_EVERY_MS), handedOff, NOW), true);
  // An ask that got no answer counts too: a silent server is not asked at every prompt.
  assert.equal(countDue({ asked_at: NOW - MIN, read_at: NOW - 30 * MIN }, handedOff, NOW), false);
  assert.equal(countDue({ asked_at: NOW - MIN }, handedOff, NOW), false);
});

test("countDue: an ask with no answer is asked again 10 minutes on, hand-off or not", () => {
  const failed = (ago) => ({ asked_at: NOW - ago, failed_at: NOW - ago });
  assert.equal(countDue(failed(COUNT_EVERY_MS - 1), null, NOW), false);
  assert.equal(countDue(failed(COUNT_EVERY_MS), null, NOW), true, "no count yet: no hand-off to wait for");
  // After an answer, a later ask that got none is asked again as well.
  const after = { asked_at: NOW - COUNT_EVERY_MS, failed_at: NOW - COUNT_EVERY_MS, read_at: NOW - 30 * MIN };
  assert.equal(countDue(after, null, NOW), true);
});

test("countDue: stops after unsupported", () => {
  const state = { asked_at: NOW - 60 * MIN, read_at: NOW - 60 * MIN, waiting: 0, unsupported: true };
  assert.equal(countDue(state, NOW - 5 * MIN, NOW), false);
});

test("readCount: 404 is silent", async () => {
  for (const status of [404, 403]) {
    const { post } = fakePost({ status, body: { error: "no such op" } });
    assert.deepEqual(await readCount({ scope, token: "t", serverUrl, post, now: NOW }), {
      waiting: 0,
      read_at: NOW,
      unsupported: true,
    });
  }
  const down = fakePost({ status: 0, body: null });
  assert.equal(await readCount({ scope, token: "t", serverUrl, post: down.post, now: NOW }), null);
  const failed = fakePost({ status: 503, body: {} });
  assert.equal(await readCount({ scope, token: "t", serverUrl, post: failed.post, now: NOW }), null);
});

test("readCount: body carries scope and flags only", async () => {
  const { calls, post } = fakePost({ status: 200, body: { suggestions: [], total: 4, hidden: 0 } });
  const read = await readCount({ scope, token: "t", serverUrl, since: NOW - 60 * MIN, post, now: NOW });
  assert.deepEqual(read, { waiting: 4, read_at: NOW });
  assert.deepEqual(calls, [
    {
      op: "memory.suggestions",
      body: {
        org: "acme",
        namespace: "team",
        count_only: true,
        mine: true,
        since: new Date(NOW - 60 * MIN).toISOString(),
        consumer: "link-suggestions-stop",
      },
      opts: { token: "t", serverUrl },
    },
  ]);
  await readCount({ scope, token: "t", serverUrl, post, now: NOW });
  assert.equal("since" in calls[1].body, false, "no list yet: no bound");
});

test("countAtStop: asks when no ask was stamped", async () => {
  fs.rmSync(reviewFile(), { force: true });
  const listedAt = NOW - 90 * MIN;
  // A later list whose suggestions read failed does not move the bound.
  updateEntry(entryKey(serverUrl, scope.org, scope.namespace), { suggestions_listed_at: listedAt, listed_at: NOW });
  const sid = sessionId();
  const { calls, post } = fakePost({ status: 200, body: { total: 3 } });
  const stop = () => countAtStop({ sessionId: sid, scopeOf: () => scope, token: "t", serverUrl, post, now: NOW });
  try {
    assert.deepEqual(await stop(), { waiting: 3, read_at: NOW });
    assert.equal(calls.length, 1);
    assert.equal(calls[0].body.since, new Date(listedAt).toISOString(), "since the person's last list of them");
    assert.deepEqual(readSuggestState(sid), { asked_at: NOW, waiting: 3, read_at: NOW });
    // The next Stop tells the stored count with no call.
    assert.deepEqual(await stop(), { waiting: 3, read_at: NOW });
    assert.equal(calls.length, 1);
  } finally {
    fs.rmSync(sessionStatePath(SUGGEST_STATE, sid), { force: true });
    fs.rmSync(reviewFile(), { force: true });
  }
});

test("countAtStop: an ask still at work is not asked over; one that died is", async () => {
  const sid = sessionId();
  const { calls, post } = fakePost({ status: 200, body: { total: 1 } });
  const stop = (now) =>
    countAtStop({ sessionId: sid, scopeOf: () => scope, token: "t", serverUrl, post, now, overdueMs: 6000 });
  try {
    writeSuggestState(sid, { asked_at: NOW });
    assert.deepEqual(await stop(NOW + 6000), { waiting: 0, read_at: 0 });
    assert.equal(calls.length, 0);
    assert.deepEqual(await stop(NOW + 6001), { waiting: 1, read_at: NOW + 6001 });
    assert.equal(calls.length, 1);
  } finally {
    fs.rmSync(sessionStatePath(SUGGEST_STATE, sid), { force: true });
  }
});

test("countAtStop: an ask that ended with no answer is asked again 10 minutes on, not at every Stop", async () => {
  const sid = sessionId();
  let res = { status: 0, body: null };
  const calls = [];
  const post = async (op, body) => {
    calls.push(body);
    return res;
  };
  const stop = (now) =>
    countAtStop({ sessionId: sid, scopeOf: () => scope, token: "t", serverUrl, post, now, overdueMs: 6000 });
  try {
    assert.deepEqual(await stop(NOW), { waiting: 0, read_at: 0 });
    assert.equal(calls.length, 1);
    assert.deepEqual(readSuggestState(sid), { asked_at: NOW, failed_at: NOW });
    assert.deepEqual(await stop(NOW + COUNT_EVERY_MS - 1), { waiting: 0, read_at: 0 });
    assert.equal(calls.length, 1, "within 10 minutes of the ask that got no answer");
    // A wiring with no prompt copy (Codex) recovers at a Stop.
    res = { status: 200, body: { total: 2 } };
    const later = NOW + COUNT_EVERY_MS;
    assert.deepEqual(await stop(later), { waiting: 2, read_at: later });
    assert.equal(calls.length, 2);
    // The answer stands: no ask at the next Stops.
    assert.deepEqual(await stop(later + 2 * COUNT_EVERY_MS), { waiting: 2, read_at: later });
    assert.equal(calls.length, 2);
    // A later ask that died, then got no answer here: the last answer stands.
    res = { status: 503, body: {} };
    writeSuggestState(sid, { asked_at: later + 3 * COUNT_EVERY_MS });
    assert.deepEqual(await stop(later + 3 * COUNT_EVERY_MS + MIN), { waiting: 2, read_at: later });
    assert.equal(calls.length, 3);
  } finally {
    fs.rmSync(sessionStatePath(SUGGEST_STATE, sid), { force: true });
  }
});

test("countIfDue: the ask is stamped before the checkout is looked up", async () => {
  const sid = sessionId();
  const { calls, post } = fakePost({ status: 200, body: { total: 2 } });
  const scopeOf = () => {
    assert.deepEqual(readSuggestState(sid), { asked_at: NOW }, "a Stop meanwhile sees an ask at work");
    return scope;
  };
  try {
    await countIfDue({ sessionId: sid, scopeOf, token: "t", serverUrl, post, now: NOW });
    assert.equal(calls.length, 1);
    assert.deepEqual(readSuggestState(sid), { asked_at: NOW, waiting: 2, read_at: NOW });
    // No scope: the ask ends with nothing sent, and the next prompt waits as after any ask.
    const none = sessionId();
    await countIfDue({ sessionId: none, scopeOf: () => null, token: "t", serverUrl, post, now: NOW });
    assert.equal(calls.length, 1);
    assert.deepEqual(readSuggestState(none), { asked_at: NOW, failed_at: NOW });
    fs.rmSync(sessionStatePath(SUGGEST_STATE, none), { force: true });
  } finally {
    fs.rmSync(sessionStatePath(SUGGEST_STATE, sid), { force: true });
  }
});

test("targetState: refuted wins; a set-aside reason's words, none for other", () => {
  assert.equal(targetState({ target_status: "refuted", target_set_aside: "scope" }), "(hypothesis, refuted)");
  assert.equal(targetState({ target_status: "open", target_set_aside: "premise" }), "(set aside: a premise changed)");
  assert.equal(targetState({ target_set_aside: "other" }), "(set aside)");
  assert.equal(targetState({ target_status: "supported", target_set_aside: "" }), "");
});
