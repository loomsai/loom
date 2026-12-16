// The save report channel: which line a save's events give at a prompt, said
// once, and a notices file whose lines stay whole.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { assertMode } from "./host-env.mjs";
import {
  NOTICE_LINE_MAX,
  UNCONFIRMED_GRACE_MS,
  appendNotice,
  dueNotices,
  keptLine,
  keptOf,
  noticeBytes,
  noticesPath,
  queuedSince,
  readNotices,
  reportExitMs,
  takeNotices,
  withDueNotices,
} from "../lib/save-report.mjs";

const T0 = 1_700_000_000_000;
const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), "loom-save-report-"));

const save = (id, at = T0) => ({ e: "sent", id, trigger: "save", n: 4, at, exit_at: at + reportExitMs(120_000) });
const auto = (id, at) => ({ e: "sent", id, trigger: "Stop", n: 40, at });
const titled = (...names) => names.map((t) => ({ t, scope: "" }));
const done = (id, n, { proposed = 0, titles = titled(...["A", "B", "C"].slice(0, n)), keys } = {}) => ({
  e: "done",
  id,
  n,
  proposed,
  titles,
  keys: keys ?? Array.from({ length: n }, (_, i) => `${id}-k${i + 1}`),
  at: T0 + 100,
});
const told = (id, what) => ({ e: "told", id, what, at: T0 + 200 });
const person = (events, now = T0 + 1000, opts) => dueNotices(events, now, opts).person;

const KEPT_A = "Loom kept 1 memory from your save: A.";
const PENDING = "Loom: your save is still being processed; the result comes with a later prompt.";
const UNCONFIRMED =
  'Loom could not confirm what your save kept. Search for it, or type loom: save "<sentence>" to keep the key point as written.';

test("an outcome not yet told is due once, then told final", () => {
  const dir = tmp();
  const file = noticesPath("s1", { tmp: dir });
  appendNotice(file, save("a"));
  appendNotice(file, done("a", 1));
  const first = takeNotices("s1", T0 + 1000, { tmp: dir });
  assert.equal(first.person, KEPT_A);
  assert.deepEqual(first.told, [{ e: "told", id: "a", what: "final", at: T0 + 1000 }]);
  assert.deepEqual(readNotices("s1", { tmp: dir }).at(-1), first.told[0]);
  assertMode(file, 0o600);
  assert.deepEqual(takeNotices("s1", T0 + 2000, { tmp: dir }), { person: "", agent: "", briefs: [], told: [] });
});

test("pending is said once per save", () => {
  const events = [save("a")];
  const due = dueNotices(events, T0 + 1000);
  assert.equal(due.person, PENDING);
  assert.deepEqual(due.told, [{ e: "told", id: "a", what: "pending", at: T0 + 1000 }]);
  events.push(...due.told);
  assert.equal(person(events, T0 + 2000), "");
  // Its outcome still comes once it is known.
  events.push(done("a", 1));
  assert.equal(person(events, T0 + 3000), KEPT_A);
});

test("a skipped save is neither due nor told, and its sent still counts as later", () => {
  const events = [save("a"), save("b", T0 + 5)];
  const due = dueNotices(events, T0 + 1000, { skip: new Set(["b"]) });
  assert.equal(due.person, UNCONFIRMED);
  assert.deepEqual(
    due.told.map((t) => [t.id, t.what]),
    [["a", "final"]],
  );
  // At the next prompt, with nothing skipped, b is pending.
  assert.equal(person([...events, ...due.told]), PENDING);
});

test("queuedSince returns distinct ids", () => {
  const queued = (queue_id, at) => ({ e: "queued", id: `w-${at}`, queue_id, at });
  const events = [queued("q0", T0 - 1), queued("q1", T0 + 1), save("a"), queued("q2", T0 + 2), queued("q1", T0 + 3)];
  assert.deepEqual(queuedSince(events, T0), ["q1", "q2"]);
  const many = Array.from({ length: 25 }, (_, i) => queued(`q${i}`, T0 + i));
  assert.deepEqual(
    queuedSince(many, T0),
    Array.from({ length: 20 }, (_, i) => `q${24 - i}`),
  );
});

test("a later sent makes a save with no outcome and no queued event unconfirmed", () => {
  const events = [save("a"), auto("w", T0 + 10)];
  const due = dueNotices(events, T0 + 1000);
  assert.equal(due.person, UNCONFIRMED);
  assert.deepEqual(due.told, [{ e: "told", id: "a", what: "final", at: T0 + 1000 }]);
});

test("a queued save with a later hand-off stays pending and reports done", () => {
  const events = [save("a"), { e: "queued", id: "a", queue_id: "q1", at: T0 + 1 }, auto("w", T0 + 10)];
  const due = dueNotices(events, T0 + 1000);
  assert.equal(due.person, PENDING);
  events.push(...due.told, done("a", 1));
  assert.equal(person(events, T0 + 2000), KEPT_A);
});

test("an unknown event gives the unconfirmed line", () => {
  assert.equal(person([save("a"), { e: "unknown", id: "a", at: T0 + 100 }]), UNCONFIRMED);
});

test("a save past its exit plus 60 s gives the unconfirmed line", () => {
  const events = [save("a")];
  const late = events[0].exit_at + UNCONFIRMED_GRACE_MS;
  assert.equal(person(events, late), PENDING);
  assert.equal(person(events, late + 1), UNCONFIRMED);
});

test("two done saves join in one line", () => {
  const events = [save("a"), done("a", 2, { titles: titled("A1", "A2") }), save("b", T0 + 5), done("b", 0)];
  assert.equal(person(events), "Loom, from your last 2 saves: kept 2 memories: A1 · A2; nothing new to keep.");
});

test("two saves held by capture review give one review line and no empty sentence", () => {
  const events = [save("a"), done("a", 0, { proposed: 2 }), save("b", T0 + 5), done("b", 0, { proposed: 1 })];
  assert.equal(
    person(events),
    'Loom: 3 memories from your last 2 saves wait for your review; other sessions see them once you keep them. Say "review Loom memories".',
  );
});

test("a kept save and a held save give SV-SEVERAL then SV-REVIEW-SEVERAL", () => {
  const events = [save("a"), done("a", 1, { titles: titled("X") }), save("b", T0 + 5), done("b", 0, { proposed: 1 })];
  assert.equal(
    person(events),
    "Loom, from your last 2 saves: kept 1 memory: X. " +
      'Loom: 1 memory from your last 2 saves waits for your review; other sessions see it once you keep it. Say "review Loom memories".',
  );
});

test("a failed and a kept save give two sentences on one line", () => {
  const failed = { e: "failed", id: "b", reason: "HTTP 500", at: T0 + 100 };
  assert.equal(
    person([save("a"), done("a", 1), save("b", T0 + 5), failed]),
    `${KEPT_A} Loom: the save failed (HTTP 500). Loom tries those turns again at this session's next capture; type loom: save to retry now.`,
  );
});

test("a denied save gives SV-DENIED and promises no retry", () => {
  const failed = { e: "failed", id: "a", reason: "the token cannot write here", denied: true, at: T0 + 100 };
  const line = person([save("a"), failed]);
  assert.equal(
    line,
    "Loom: the save failed (the token cannot write here); this token cannot save here, so nothing was kept.",
  );
  assert.equal(/retry|again/.test(line), false);
});

test("two failed saves name only the oldest and tell both final", () => {
  const events = [
    save("a"),
    { e: "failed", id: "a", reason: "HTTP 500", at: T0 + 100 },
    save("b", T0 + 5),
    { e: "failed", id: "b", reason: "HTTP 502", at: T0 + 100 },
  ];
  const due = dueNotices(events, T0 + 1000);
  assert.equal(
    due.person,
    "Loom: the save failed (HTTP 500). Loom tries those turns again at this session's next capture; type loom: save to retry now.",
  );
  assert.deepEqual(
    due.told.map((t) => [t.id, t.what]),
    [
      ["a", "final"],
      ["b", "final"],
    ],
  );
});

test("review rows give the review line, one row the singular", () => {
  assert.equal(
    person([save("a"), done("a", 2, { proposed: 3, titles: titled("A", "B") })]),
    "Loom kept 2 memories from your save: A · B. " +
      'Loom: 3 memories from your save wait for your review; other sessions see them once you keep them. Say "review Loom memories".',
  );
  assert.equal(
    person([save("a"), done("a", 0, { proposed: 1 })]),
    'Loom: 1 memory from your save waits for your review; other sessions see it once you keep it. Say "review Loom memories".',
  );
  assert.equal(person([save("a"), done("a", 0)]), "Loom: nothing new to keep from your save.");
});

test("titles past 3 add the more count, scoped titles their marker, and a cut title its …", () => {
  const long = "The parser reads exactly one header a line, never two; a second header goes to the next line.";
  const kept = keptOf([
    { memory_key: "k1", value: `${long}\nsecond line`, status: "active" },
    { memory_key: "k2", value: "Run the ingest tests alone", fact_scope: "session", status: "active" },
    { memory_key: "held", value: "Held for review", status: "proposed" },
    { memory_key: "k3", value: { rule: "one header" }, fact_scope: "branch", status: "active" },
    { memory_key: "k4", value: null, status: "active" },
    { memory_key: "k5", value: "Fifth", fact_scope: "everywhere", status: "active" },
  ]);
  assert.deepEqual(kept, {
    n: 5,
    proposed: 1,
    titles: [
      { t: `${[...long].slice(0, 60).join("")}…`, scope: "" },
      { t: "Run the ingest tests alone", scope: "session" },
      { t: '{"rule":"one header"}', scope: "branch" },
    ],
    keys: ["k1", "k2", "k3", "k4", "k5"],
  });
  assert.equal(
    keptLine(kept),
    `Loom kept 5 memories from your save: ${long.slice(0, 60)}… · Run the ingest tests alone (this session only) · ` +
      `{"rule":"one header"} (this branch only) (2 more).`,
  );
  // A title the server withheld reads as its key; one of exactly 60 characters is not cut.
  const sixty = "x".repeat(60);
  assert.deepEqual(
    keptOf([
      { memory_key: "secret/k", value: null },
      { memory_key: "k", value: sixty },
    ]).titles,
    [
      { t: "secret/k", scope: "" },
      { t: sixty, scope: "" },
    ],
  );
});

test("automatic sends give no line", () => {
  const events = [auto("w1", T0), { e: "queued", id: "w1", queue_id: "q1", at: T0 + 1 }, auto("w2", T0 + 10)];
  assert.deepEqual(dueNotices(events, T0 + 10 * 3600_000), { person: "", agent: "", briefs: [], told: [] });
});

test("a torn line is skipped", () => {
  const dir = tmp();
  const file = noticesPath("torn", { tmp: dir });
  const lines = [
    JSON.stringify(save("a")),
    '{"e":"done","id":"a","n":1,"proposed":0,"titl',
    "[1,2]",
    JSON.stringify({ x: 1 }),
    JSON.stringify(save("b", T0 + 5)),
  ];
  fs.writeFileSync(file, `${lines.join("\n")}\n`, { mode: 0o600 });
  const events = readNotices("torn", { tmp: dir });
  assert.deepEqual(
    events.map((e) => e.id),
    ["a", "b"],
  );
  // Its save has no outcome: the later save makes it unconfirmed.
  assert.equal(person(events, T0 + 1000, { skip: new Set(["b"]) }), UNCONFIRMED);
  assert.deepEqual(readNotices("missing", { tmp: dir }), []);
});

test("the agent line adds at most 20 keys and none when agentKeys is false", () => {
  const keys = (id) => Array.from({ length: 15 }, (_, i) => `${id}/k${i}`);
  const events = [
    save("a"),
    done("a", 15, { titles: titled("A"), keys: keys("a") }),
    save("b", T0 + 5),
    done("b", 15, { titles: titled("B"), keys: keys("b") }),
  ];
  const due = dueNotices(events, T0 + 1000);
  const want = [...keys("a"), ...keys("b").slice(0, 5)];
  assert.equal(due.agent, `${due.person} Memory keys: ${want.join(", ")}.`);
  assert.equal(dueNotices(events, T0 + 1000, { agentKeys: false }).agent, "");
  // A line with no kept keys reaches the agent as the person reads it.
  assert.equal(dueNotices([save("c")], T0 + 1000).agent, PENDING);
});

test("withDueNotices puts the due lines after the prompt's own and skips the save it started", () => {
  const dir = tmp();
  const file = noticesPath("s2", { tmp: dir });
  for (const ev of [save("a"), done("a", 1), save("b", T0 + 5)]) appendNotice(file, ev);
  const started = { person: "Loom: saving.", agent: "", startedId: "b" };
  const opts = { now: T0 + 1000, tmp: dir };
  // Codex relays the person's line, so the agent gets only lines of its own.
  assert.deepEqual(withDueNotices("s2", started, opts), {
    person: `Loom: saving. ${KEPT_A}`,
    agent: `${KEPT_A} Memory keys: a-k1.`,
    briefs: [],
  });
  assert.deepEqual(withDueNotices("s2", started, opts), { person: "Loom: saving.", agent: "", briefs: [] });
  // Claude Code shows the person's line to the person alone; off the record, no keys.
  const claude = { ...opts, agentKeys: false, personToAgent: true };
  appendNotice(file, done("b", 0));
  assert.deepEqual(withDueNotices("s2", started, claude), {
    person: "Loom: saving.",
    agent: "Loom: saving.",
    briefs: [],
  });
  const none = "Loom: nothing new to keep from your save.";
  assert.deepEqual(withDueNotices("s2", { person: "", agent: "" }, claude), { person: none, agent: none, briefs: [] });
});

test("a brief event is delivered once as agent context", () => {
  const dir = tmp();
  const file = noticesPath("s3", { tmp: dir });
  const brief = (id, text) => ({ e: "brief", id, key: "work/ledger-move", text, at: T0 });
  appendNotice(file, brief("brief:1", "Loom workstream brief work/old-one (revision 2, saved 1 minute ago)."));
  appendNotice(file, brief("brief:2", "Loom workstream brief work/ledger-move (revision 3, saved 1 minute ago)."));
  const opts = { now: T0 + 1000, tmp: dir, personToAgent: true };
  // Off the record the brief waits.
  const off = withDueNotices("s3", { person: "", agent: "" }, { ...opts, agentKeys: false });
  assert.deepEqual(off, { person: "", agent: "", briefs: [] });
  // The newest only: the session has left the workstream of an older one, which is told unshown.
  const first = withDueNotices("s3", { person: "Loom: this session continues ledger-move.", agent: "" }, opts);
  assert.deepEqual(first.briefs, ["Loom workstream brief work/ledger-move (revision 3, saved 1 minute ago)."]);
  assert.equal(first.person, "Loom: this session continues ledger-move.", "the person reads no brief");
  assert.deepEqual(
    readNotices("s3", { tmp: dir })
      .filter((e) => e.e === "told")
      .map((e) => [e.id, e.what]),
    [
      ["brief:1", "final"],
      ["brief:2", "final"],
    ],
  );
  assert.deepEqual(withDueNotices("s3", { person: "", agent: "" }, opts), { person: "", agent: "", briefs: [] });
});

test("appendNotice cuts titles before dropping an oversized line, measured in UTF-8 bytes", () => {
  const dir = tmp();
  const file = path.join(dir, "loom-notices-test.jsonl");
  // 700 CJK characters are 700 UTF-16 units but 2,100 UTF-8 bytes: two such
  // titles fit by length and not by bytes.
  const cjk = "解".repeat(700);
  appendNotice(file, done("a", 3, { titles: titled(cjk, cjk, cjk), keys: [] }));
  const [kept] = fs
    .readFileSync(file, "utf8")
    .trim()
    .split("\n")
    .map((l) => JSON.parse(l));
  assert.equal(kept.titles.length, 1);
  assert.ok(noticeBytes(kept) <= NOTICE_LINE_MAX);
  assertMode(file, 0o600);
  // The agent's keys go before the person's titles.
  const keys = Array.from({ length: 20 }, (_, i) => `${"k".repeat(250)}${i}`);
  appendNotice(file, done("b", 3, { keys }));
  const b = JSON.parse(fs.readFileSync(file, "utf8").trim().split("\n")[1]);
  assert.deepEqual(b.titles, titled("A", "B", "C"));
  assert.ok(b.keys.length > 0 && b.keys.length < 20);
  assert.ok(noticeBytes(b) <= NOTICE_LINE_MAX);
  // Any other event that does not fit is left out.
  appendNotice(file, { e: "failed", id: "c", reason: "x".repeat(NOTICE_LINE_MAX), at: T0 });
  assert.equal(fs.readFileSync(file, "utf8").trim().split("\n").length, 2);
  // An escaped quote counts two bytes and a CJK character three.
  assert.equal(noticeBytes({ t: '"' }) - noticeBytes({ t: "" }), 2);
  assert.equal(noticeBytes({ t: "解" }) - noticeBytes({ t: "" }), 3);
  // A file it may not write is no error.
  assert.doesNotThrow(() => appendNotice(dir, save("d")));
});
