// Slot 1's out-of-date memories, the out-of-date gap and the client status check
// (lib/out-of-date.mjs), through the composer (lib/attention.mjs).
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  HEADER,
  MAX_TOKENS,
  compose,
  conflictsAttention,
  durableStateDir,
  gapLine,
  partialLine,
  questionAsked,
  tokensOf,
} from "../lib/attention.mjs";
import { outOfDateCheck, outOfDateItems, outOfDateShown } from "../lib/out-of-date.mjs";

const SCOPE = "http://localhost:7777|o|personal-dev";
const REPO = "repo:0123456789";
const NOW = 1_000_000_000_000;
const NOUN = ["out-of-date memory", "out-of-date memories"];
// What the server renders (server/memory/domain/event_refs.py `slot_line`, `instruction`).
const LINE_A =
  'Out of date: project/status/auth "Auth refactor in progress in PR #4127 until it lands before th…" — PR #4127 merged 2026-12-09.';
const LINE_B =
  'Out of date: project/status/ci "CI split blocked until #4410 is fixed." — issue #4410 closed 2026-12-10.';
const ASK = (them, each, actor = "") =>
  `Before relying on ${them}, or at the end of the task, ask the user once whether to update, delete or keep ${each} ` +
  `(keep: loom_op memory.verify with ${actor}the memory_id and content_sha256 from loom_memory_get); ` +
  "change nothing without an answer.";
const ONE = ASK("it", "it");
const TWO = ASK("these", "each");
const ONE_NO_SIGN_IN = ASK("it", "it", 'actor "process:you" and ');
const PR_HISTORY_OFF = {
  repo: "github.com/x/y",
  repo_tag: REPO,
  state: "off",
  cause: "pr_history_off",
  reason: "PR history is off",
  setting: "LOOM_CODE_PR_HISTORY_ENABLED=true",
};
const PR_HISTORY_GAP = {
  state: "off",
  feature: "out-of-date checks",
  cause: "PR history is off",
  fix: "the Loom operator sets LOOM_CODE_PR_HISTORY_ENABLED=true",
};

const item = (id, line) => ({ memory_key: `k-${id}`, memory_id: id, line, event: {} });
/** A startup pack whose slot lists `items` of `total` marked memories. */
const listing = (items, { total = items.length, instruction = items.length > 1 ? TWO : ONE } = {}) => ({
  out_of_date: { items, total, instruction, gap: null, coverage: { repo_tag: REPO, state: "on", cause: "" } },
});
/** A startup pack that lists nothing and sends `gap` for `coverage`. */
const gapped = (gap, coverage = PR_HISTORY_OFF) => ({
  out_of_date: { items: [], total: 0, instruction: "", gap, coverage },
});

/** A fresh tmp dir and ~/.loom/state for one compose test, removed after it. */
function dirs(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "loom-out-of-date-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const tmp = path.join(root, "tmp");
  fs.mkdirSync(tmp);
  return { tmp, durable: path.join(root, "home", ".loom", "state") };
}
const composer = (where) => (rest) => compose({ scopeKey: SCOPE, now: NOW, ...where, ...rest });
const sectionLines = (section) => section.split("\n").slice(1);

/** A fresh durable state dir under this file's temporary HOME. */
function freshDurable() {
  fs.rmSync(durableStateDir(), { recursive: true, force: true });
}

let sessions = 0;
const sessionId = () => `out-of-date-test-${process.pid}-${++sessions}`;

test("listed memories are slot-1 items with the server's line and its instruction as trailer", () => {
  const items = outOfDateItems(listing([item("m1", LINE_A), item("m2", LINE_B)]), { scopeKey: SCOPE });
  assert.deepEqual(items, [
    { slot: 1, key: "out-of-date:m1", line: LINE_A, noun: NOUN, trailer: TWO },
    { slot: 1, key: "out-of-date:m2", line: LINE_B, noun: NOUN, trailer: TWO },
  ]);
});

test("the marked memories not listed are one line-less item that only counts them", () => {
  const items = outOfDateItems(listing([item("m1", LINE_A)], { total: 4 }), { scopeKey: SCOPE });
  assert.deepEqual(items.at(-1), { slot: 1, key: `out-of-date-rest:${REPO}`, line: "", noun: NOUN, count: 3 });
  assert.equal(items.length, 2);
});

test("no field, no items: a server that sends no out_of_date, or an empty slot", () => {
  for (const pack of [{}, null, { out_of_date: null }, gapped(null)]) {
    assert.deepEqual(outOfDateItems(pack, { scopeKey: SCOPE }), [], JSON.stringify(pack));
  }
});

test("gap item in slot 6, cause in key: weekly, the operator's fix, partial for merged PRs only", () => {
  freshDurable();
  assert.deepEqual(outOfDateItems(gapped(PR_HISTORY_GAP), { scopeKey: SCOPE }), [
    {
      slot: 6,
      key: `out-of-date-gap:${REPO}:pr_history_off`,
      line: gapLine("out-of-date checks", "PR history is off", PR_HISTORY_GAP.fix),
      noun: ["operator gap", "operator gaps"],
      weekly: true,
    },
  ]);
  const merged = {
    state: "partial",
    feature: "out-of-date checks (merged PRs only)",
    cause: "the server has no token to read closed issues",
    fix: "the Loom operator sets LOOM_GITHUB_TOKEN",
  };
  const [partial] = outOfDateItems(gapped(merged, { repo_tag: REPO, state: "partial", cause: "no_token" }), {
    scopeKey: SCOPE,
  });
  assert.equal(partial.line, partialLine(merged.feature, merged.cause, merged.fix));
  assert.equal(partial.key, `out-of-date-gap:${REPO}:no_token`);
});

const NO_REPOSITORY = { repo: "", repo_tag: "", state: "off", cause: "repo_not_indexed" };
const NO_REPOSITORY_GAP = {
  state: "off",
  feature: "out-of-date checks",
  cause: "no repository is indexed on this Loom",
  fix: "tell the user, and index one only at their request (code.repo.add)",
  once: true,
};

test("once gap: offered until a printed one writes its marker in the home's state", () => {
  freshDurable();
  const pack = gapped(NO_REPOSITORY_GAP, NO_REPOSITORY);
  const [once] = outOfDateItems(pack, { scopeKey: SCOPE });
  assert.deepEqual(
    [once.slot, once.key, once.weekly, once.line],
    [
      6,
      "out-of-date-gap-once:repo_not_indexed",
      undefined,
      gapLine("out-of-date checks", NO_REPOSITORY_GAP.cause, NO_REPOSITORY_GAP.fix),
    ],
  );
  // Not printed (another operator gap took slot 6): no marker, offered again.
  outOfDateShown([], { sessionId: sessionId(), scopeKey: SCOPE });
  assert.equal(outOfDateItems(pack, { scopeKey: SCOPE }).length, 1);
  outOfDateShown([once.key], { sessionId: sessionId(), scopeKey: SCOPE });
  assert.deepEqual(outOfDateItems(pack, { scopeKey: SCOPE }), []);
  // The marker is the namespace's: another namespace is still offered the gap.
  assert.equal(outOfDateItems(pack, { scopeKey: "http://localhost:7777|o|team" }).length, 1);
});

test("once gap per cause: a later cause in the same namespace is a gap of its own", () => {
  freshDurable();
  const [first] = outOfDateItems(gapped(NO_REPOSITORY_GAP, NO_REPOSITORY), { scopeKey: SCOPE });
  outOfDateShown([first.key], { sessionId: sessionId(), scopeKey: SCOPE });
  const linksOff = gapped(
    {
      state: "off",
      feature: "out-of-date checks",
      cause: "memory code links are off",
      fix: "the Loom operator sets LOOM_MEMORY_CODE_LINKS_ENABLED=true",
      once: true,
    },
    { repo_tag: REPO, state: "off", cause: "link_worker_off" },
  );
  const [next] = outOfDateItems(linksOff, { scopeKey: SCOPE });
  assert.equal(next.key, "out-of-date-gap-once:link_worker_off");
});

test("printed_items_claim_the_question: a printed memory asks it, a gap or the rest key does not", () => {
  const asked = sessionId();
  outOfDateShown(["out-of-date:m1"], { sessionId: asked, scopeKey: SCOPE });
  assert.equal(questionAsked(asked), true);
  const notAsked = sessionId();
  outOfDateShown([`out-of-date-rest:${REPO}`, `out-of-date-gap:${REPO}:pr_history_off`, "gap-extraction"], {
    sessionId: notAsked,
    scopeKey: SCOPE,
  });
  assert.equal(questionAsked(notAsked), false);
});

test("slot 1 through the composer: two lines and one trailer, the rest in Also waiting, nothing when none", (t) => {
  const run = composer(dirs(t));
  const two = run({
    items: outOfDateItems(listing([item("m1", LINE_A), item("m2", LINE_B)], { total: 5 }), { scopeKey: SCOPE }),
  });
  assert.deepEqual(sectionLines(two.section), [LINE_A, LINE_B, TWO, "Also waiting: 3 out-of-date memories."]);
  assert.deepEqual(two.printed, ["out-of-date:m1", "out-of-date:m2"]);
  assert.ok(tokensOf(two.section) <= MAX_TOKENS, `${tokensOf(two.section)} tokens`);
  const none = run({ items: outOfDateItems(listing([]), { scopeKey: SCOPE }) });
  assert.equal(none.section, "");
});

test("slot 6 through the composer: the weekly gap prints once a week", (t) => {
  freshDurable();
  const run = composer(dirs(t));
  const items = outOfDateItems(gapped(PR_HISTORY_GAP), { scopeKey: SCOPE });
  const first = run({ items });
  assert.deepEqual(sectionLines(first.section), [items[0].line]);
  assert.equal(run({ items, now: NOW + 3600 * 1000 }).section, "");
});

test("codex: the conflicts notice and one memory with its trailer fit the section, the conflicts item left over", (t) => {
  const conflicts = conflictsAttention({ count: 8, serverUrl: "http://localhost:7777", namespace: "personal-dev" });
  const notice = `Tell the user once: ${conflicts.notices[0].text}`;
  // The notice, the memory and its trailer take 139 tokens with sign-in, which
  // leaves room for the conflicts count, and 145 without, which leaves none.
  const waiting = "Also waiting: 8 conflicting memories.";
  for (const [trailer, tokens, rest] of [
    [ONE, 148, [waiting]],
    [ONE_NO_SIGN_IN, 145, []],
  ]) {
    const pack = listing([item("m1", LINE_A)], { instruction: trailer });
    const out = composer(dirs(t))({
      items: [...outOfDateItems(pack, { scopeKey: SCOPE }), ...conflicts.items],
      notices: conflicts.notices,
    });
    assert.equal(out.section, [HEADER, notice, LINE_A, trailer, ...rest].join("\n"));
    assert.equal(tokensOf(out.section), tokens);
    assert.deepEqual([out.printed, out.noticeKey], [["out-of-date:m1"], "conflicts"]);
  }
});

test("client status: not indexed warns with the repository, indexed reads the server's coverage", () => {
  assert.deepEqual(outOfDateCheck({ indexed: false }, "github.com/x/y"), {
    grade: "WARN",
    detail:
      "unavailable: out-of-date checks for github.com/x/y — this repository is not indexed on this Loom; " +
      "tell the user, and index it only at their request (code.repo.add)",
  });
  assert.deepEqual(outOfDateCheck({ indexed: true, eventCoverage: { state: "on", line: "on" } }, "x"), {
    grade: "PASS",
    detail: "on",
  });
  const line =
    "unavailable: out-of-date checks for github.com/x/y — PR history is off; the Loom operator sets LOOM_CODE_PR_HISTORY_ENABLED=true";
  assert.deepEqual(outOfDateCheck({ indexed: true, eventCoverage: { state: "off", line } }, "x"), {
    grade: "WARN",
    detail: line,
  });
  // No line: an older server, an unanswered lookup, or no checkout.
  for (const [lookup, repo] of [
    [{ indexed: true }, "x"],
    [{ indexed: true, eventCoverage: null }, "x"],
    [null, "x"],
    [{ unresolved: true }, "x"],
    [{ indexed: false }, ""],
  ]) {
    assert.equal(outOfDateCheck(lookup, repo), null, JSON.stringify(lookup));
  }
});
