// bin/loom-memories-waiting.mjs: list, apply, undo, on and off.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { saveInstall } from "../lib/plugin-options.mjs";
import { hostEnv } from "./host-env.mjs";

process.env.LOOM_HOOK_NO_MAIN = "1";
const { APPLY_HELP, baseKey, buildList, followsSuggestion, parseDecisions, refusal, relayLine } = await import(
  "../bin/loom-memories-waiting.mjs"
);

const SCRIPT = fileURLToPath(new URL("../bin/loom-memories-waiting.mjs", import.meta.url));
const NOW = Date.now();
const NS = "team";
const sha = (c) => c.repeat(64);

/** A listed row as `list` saves it. */
const saved = (n, ref, extra = {}) => ({
  n,
  ref,
  key: ref,
  sha: sha(String(n)),
  id: `id-${n}`,
  kept_tags: [],
  quote: `quote ${n}`,
  replaces: [],
  ...extra,
});
const listOf = (rows, extra = {}) => ({ at: NOW, rows, sensitive: [], ...extra });
const decisions = (d) => ({ keep: [], drop: [], edit: {}, ...d });

test("parseDecisions: the shape apply --help names, and nothing else", () => {
  assert.deepEqual(parseDecisions('{"keep":["a"]}'), { keep: ["a"], drop: [], edit: {}, suggested: undefined });
  assert.deepEqual(parseDecisions('{"keep":["a","a"]}').keep, ["a"]);
  for (const bad of [
    "",
    "nope",
    "[]",
    '{"keep":"a"}',
    '{"edit":["a"]}',
    '{"edit":{"a":1}}',
    '{"suggested":{"keep":"a"}}',
  ]) {
    assert.equal(parseDecisions(bad), null, bad);
  }
  assert.match(APPLY_HELP, /^apply reads JSON on stdin/);
});

test("refusal: E1-E7, before anything is sent", () => {
  const rows = [saved(1, "a"), saved(2, "b"), saved(3, "c")];
  const list = listOf(rows, { sensitive: ["s"] });
  assert.equal(refusal(decisions({ keep: ["a"] }), list, NS, NOW), "");
  assert.equal(
    refusal(decisions({ keep: ["a"] }), listOf(rows, { at: NOW - 3 * 3600 * 1000 }), NS, NOW),
    "Not applied: no list from the last 2 hours; run list again and show it.",
  );
  assert.equal(
    refusal(decisions({ keep: ["a"] }), null, NS, NOW),
    "Not applied: no list from the last 2 hours; run list again and show it.",
  );
  assert.equal(
    refusal(decisions({ keep: ["s"] }), list, NS, NOW),
    "Not applied: s is sensitive; review it with loom proposals show s --namespace team or in the dashboard.",
  );
  assert.equal(
    refusal(decisions({ drop: ["zz"] }), list, NS, NOW),
    "Not applied: zz was not in the last list; run list again.",
  );
  assert.equal(
    refusal(decisions({ keep: ["a"], drop: ["a"] }), list, NS, NOW),
    "Not applied: 1 is both kept and dropped; ask the user which they meant.",
  );
  const twins = listOf([
    saved(1, "a", { replaces: [{ id: "old", sha: sha("f") }] }),
    saved(2, "b", { replaces: [{ id: "old", sha: sha("f") }] }),
  ]);
  assert.equal(
    refusal(decisions({ keep: ["a"], edit: { b: "text" } }), twins, NS, NOW),
    "Not applied: 1 and 2 replace the same memory; ask the user which one to keep, or for one merged text.",
  );
  assert.equal(
    refusal(decisions({ keep: ["a"], drop: ["b"] }), twins, NS, NOW),
    "",
    "keeping one of two twins is fine",
  );
  assert.equal(refusal(decisions({ edit: { a: "  " } }), list, NS, NOW), "Not applied: the text for 1 is empty.");
  assert.equal(
    refusal(decisions({ edit: { a: "x".repeat(2001) } }), list, NS, NOW),
    "Not applied: the text for 1 is over 2,000 characters.",
  );
  // A shown row whose key a sensitive row shares is still decided.
  assert.equal(refusal(decisions({ keep: ["a"] }), listOf(rows, { sensitive: ["a"] }), NS, NOW), "");
  // A ref named twice in one kind is one decision.
  assert.equal(refusal(parseDecisions('{"keep":["a","a"],"drop":["b","b"]}'), list, NS, NOW), "");
  const unhashed = listOf([saved(1, "a", { replaces: [{ id: "old", sha: "", by_edit: true }] })]);
  assert.equal(
    refusal(decisions({ keep: ["a"] }), unhashed, NS, NOW),
    "Not applied: 1 replaces a sensitive memory; review it in the dashboard.",
  );
});

test("followsSuggestion: the same refs of each kind, in any order", () => {
  const suggested = { keep: ["a", "b"], drop: ["c"] };
  assert.equal(followsSuggestion(decisions({ keep: ["b", "a"], drop: ["c"], suggested })), true);
  assert.equal(followsSuggestion(decisions({ keep: ["a"], drop: ["c"], suggested })), false);
  assert.equal(followsSuggestion(decisions({ keep: ["a", "b"], drop: ["c"] })), false);
  assert.equal(followsSuggestion(decisions({ keep: ["a"], suggested: { keep: ["a", "a"] } })), true);
});

test("relayLine: T15", () => {
  const row = (n) => ({ quote: `quote ${n}` });
  const round = { kept: [row(1), row(2)], edited: [row(3)], dropped: [1, 2, 3, 4, 5].map((n) => row(n)), waiting: [] };
  assert.equal(
    relayLine(round, { replacing: 1, leftServedKept: 0, leftServedEdited: 0 }),
    'Kept 2 (1 replaces an older memory), edited 1, dropped 5 ("quote 1…", "quote 2…", "quote 3…", and 2 more). ' +
      'Say "undo" to bring back the dropped ones; edits stay saved.',
  );
  const waiting = {
    kept: [],
    edited: [],
    dropped: [],
    waiting: [{ why: "not in your reply" }, { why: "not in your reply" }],
  };
  assert.equal(relayLine(waiting, {}), "Nothing was applied. 2 stay waiting (not in your reply).");
});

test("relayLine: a kept row nobody had decided is now recorded as the user's decision", () => {
  const row = (n, records_decision) => ({ quote: `quote ${n}`, records_decision });
  const round = (kept) => ({ kept, edited: [], dropped: [], waiting: [] });
  assert.equal(
    relayLine(round([row(1, true), row(2, false)]), { replacing: 1, leftServedKept: 0, leftServedEdited: 0 }),
    'Kept 2 ("quote 1…" is now recorded as your decision; 1 replaces an older memory).',
  );
  assert.equal(
    relayLine(round([1, 2, 3, 4].map((n) => row(n, true))), {}),
    'Kept 4 ("quote 1…", "quote 2…", "quote 3…", and 1 more are now recorded as your decisions).',
  );
  assert.equal(relayLine(round([row(1, false)]), {}), "Kept 1.");
});

test("baseKey: a held capture's sibling suffix goes", () => {
  assert.equal(baseKey("project/rule/x_r0a1b2c"), "project/rule/x");
  assert.equal(baseKey("project/rule/x"), "project/rule/x");
});

const proposal = (n, extra = {}) => ({
  memory_key: `k/${n}`,
  memory_id: `id-${n}`,
  content_sha256: sha(String(n)),
  value_preview: `memory ${n}`,
  kept_tags: [`tag:${n}`],
  replaces: [],
  replaces_total: 0,
  seen_count: 1,
  expiring: false,
  ...extra,
});
const page = (proposals, extra = {}) => ({
  proposals,
  total: proposals.length,
  expiring_3d: 0,
  capture_ttl_days: 14,
  legend: "",
  ...extra,
});
test("buildList: header, refs, notes, and sensitive rows that take no row's place", () => {
  const replaced = {
    memory_id: "old-1",
    content_sha256: sha("e"),
    value_preview: "the old rule",
    by_edit: false,
    kept_tags: [],
  };
  const proposals = [
    proposal(1, { replaces: [replaced], replaces_total: 2, seen_count: 3, expiring: true }),
    proposal(2, { memory_key: "k/1", replaces: [replaced] }),
    proposal(3, { content_sha256: "", memory_key: "k/secret" }),
  ];
  const { out, saved: list } = buildList(page(proposals, { total: 14 }), NS);
  assert.equal(out.header, "14 memories from your recent sessions are waiting for review (oldest first, showing 2):");
  assert.deepEqual(
    out.rows.map((r) => [r.n, r.ref, r.text]),
    [
      [1, `k/1#${sha("1").slice(0, 8)}`, "memory 1"],
      [2, `k/1#${sha("2").slice(0, 8)}`, "memory 2"],
    ],
  );
  assert.equal(
    out.rows[0].note,
    'replaces: "the old rule" +1 more; replaces the same memory as 2; seen 3 times; dropped in 3 days',
  );
  assert.match(
    out.sensitive,
    /^1 sensitive memory \(k\/secret\) is not shown here — review it with loom proposals show k\/secret --namespace team or in the dashboard,/,
  );
  assert.match(out.sensitive, /14 days old\.$/);
  assert.deepEqual(list.sensitive, ["k/secret"]);
  assert.deepEqual(list.rows[0].kept_tags, ["tag:1"]);
  assert.equal(list.rows[0].quote, "memory 1");
  assert.deepEqual(list.rows[0].replaces, [{ id: "old-1", sha: sha("e"), by_edit: false, kept_tags: [] }]);

  assert.equal(list.rows[0].sha, sha("1"), "the listing's hash is the whole value's");

  const one = buildList(page([proposal(1)]), NS);
  assert.equal(one.out.header, "1 memory from your recent sessions is waiting for review:");
  assert.equal(buildList(page([]), NS).out.empty, "No Loom memories are waiting for review.");
  assert.equal(
    buildList({ proposals: [], total: 0 }, NS).out.unavailable,
    "unavailable: capture review — the server does not support it yet; upgrade the server",
  );
  // Only sensitive rows: no header above an empty list, the sensitive line alone.
  const hidden = buildList(page([proposal(1, { content_sha256: "" }), proposal(2, { content_sha256: "" })]), NS);
  assert.deepEqual([hidden.out.header, hidden.out.rows], ["", []]);
  assert.match(
    hidden.out.sensitive,
    /^2 sensitive memories \(k\/1, k\/2\) are not shown here — review each with loom proposals show <key> --namespace team /,
  );
});

const LEGEND =
  "undecided: put forward, never decided; said=assistant: said by the assistant, adopted by no user turn; " +
  "lines marked undecided are not rules: ask the user before acting on one.";
const ASSISTANT_IDEA = { said_by: "assistant", stage: "undecided", label: "(undecided, said=assistant)" };

test("buildList: a row's label prints inside its one note, under the server's legend", () => {
  const replaced = { memory_id: "old-1", content_sha256: sha("e"), value_preview: "the old rule", kept_tags: [] };
  const proposals = [
    proposal(1, { ...ASSISTANT_IDEA, replaces: [replaced], replaces_total: 1, seen_count: 3, expiring: true }),
    proposal(2, { said_by: "assistant", stage: "decided" }),
    proposal(3, { said_by: "user", stage: "undecided", label: "(undecided)" }),
    proposal(4, { said_by: "user", stage: "decided" }),
  ];
  const { out, saved: list } = buildList(page(proposals, { legend: LEGEND }), NS);
  assert.deepEqual(
    out.rows.map((r) => r.note),
    ['replaces: "the old rule"; undecided, said=assistant; seen 3 times; dropped in 3 days', "", "undecided", ""],
  );
  assert.equal(out.legend, LEGEND);
  // A keep records the user's decision on what the assistant alone said or nobody decided.
  assert.deepEqual(
    list.rows.map((r) => r.records_decision),
    [true, true, true, false],
  );
  // The legend explains the server's whole page: a sensitive row's label is not shown here.
  const sensitive = proposal(2, { ...ASSISTANT_IDEA, content_sha256: "" });
  assert.equal(buildList(page([proposal(1), sensitive], { legend: LEGEND }), NS).out.legend, "");
});

// --- the script as a process, against a stand-in server ----------------------------------

/** A server that answers each op with `answers[op](body)`: a body, or {http, body} for another status. */
async function standIn(answers) {
  const calls = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      const op = req.url.replace(/^\/v1\//, "");
      const body = raw ? JSON.parse(raw) : {};
      calls.push({ op, body });
      const handler = answers[op];
      const answer = handler ? handler(body) : { http: 404, body: { error: "no such op" } };
      const { http: status, body: out } = answer && "http" in answer ? answer : { http: 200, body: answer };
      res.writeHead(status, { "content-type": "application/json" });
      res.end(JSON.stringify(out));
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  return { calls, url: `http://127.0.0.1:${server.address().port}`, close: () => server.close() };
}

/** A scratch home: its config and its capture-review file. */
function scratchHome(config = {}) {
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-waiting-")));
  fs.mkdirSync(path.join(home, ".loom"), { mode: 0o700 });
  fs.writeFileSync(path.join(home, ".loom", "config.json"), JSON.stringify(config), { mode: 0o600 });
  return {
    home,
    config: () => JSON.parse(fs.readFileSync(path.join(home, ".loom", "config.json"), "utf8")),
    entries: () => JSON.parse(fs.readFileSync(path.join(home, ".loom", "capture-review.json"), "utf8")),
    remove: () => fs.rmSync(home, { recursive: true, force: true }),
  };
}

function runScript(args, { home, url, stdin = "", env = {} }) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [SCRIPT, ...args], {
      cwd: home,
      env: hostEnv({
        PATH: process.env.PATH,
        HOME: home,
        TMPDIR: home,
        LOOM_BASE_URL: url,
        LOOM_API_KEY: "tok",
        LOOM_ORG: "acme",
        LOOM_NAMESPACE: "personal-dev",
        ...env,
      }),
    });
    let stdout = "";
    child.stdout.on("data", (c) => (stdout += c));
    child.on("close", (code) => resolve({ code, text: stdout.trim() }));
    child.stdin.end(stdin);
  });
}

const OWN = { found: true, own: true, own_with_personal_token: true };
const decideAll = (body) => ({
  results: body.memory_keys.map((memory_key) => ({ memory_key, decided: true, code: "" })),
});

test("list, apply and undo: one round against the server", async () => {
  const old = {
    memory_id: "old-3",
    content_sha256: sha("e"),
    value_preview: "old text",
    by_edit: false,
    kept_tags: ["kept:x"],
  };
  const server = await standIn({
    "memory.proposals": () =>
      page([proposal(1, ASSISTANT_IDEA), proposal(2), proposal(3, { replaces: [old] }), proposal(4)], {
        legend: LEGEND,
      }),
    "memory.update_by_id": () => ({ memory_id: "old-3", status: "active" }),
    "memory.proposal_decide": decideAll,
  });
  const h = scratchHome();
  try {
    const listed = await runScript(["list", "--json"], { home: h.home, url: server.url });
    assert.equal(listed.code, 0);
    const out = JSON.parse(listed.text);
    assert.equal(out.header, "4 memories from your recent sessions are waiting for review (oldest first):");
    assert.deepEqual([out.rows[0].note, out.legend], ["undecided, said=assistant", LEGEND]);
    assert.deepEqual(server.calls[0].body, {
      org: "acme",
      namespace: "personal-dev",
      mine: true,
      order: "oldest",
      limit: 20,
      consumer: "loom-memories-waiting",
    });
    const [key] = Object.keys(h.entries());
    assert.equal(key, `${server.url}|acme|personal-dev`);
    assert.ok(h.entries()[key].listed_at > 0);

    server.calls.length = 0;
    const input = { keep: ["k/1"], drop: ["k/2"], edit: { "k/3": "new text" } };
    const applied = await runScript(["apply"], {
      home: h.home,
      url: server.url,
      stdin: JSON.stringify({ ...input, suggested: { keep: ["k/1"], drop: ["k/2"], edit: ["k/3"] } }),
    });
    assert.equal(
      applied.text,
      'Kept 1 ("memory 1…" is now recorded as your decision), edited 1, dropped 1 ("memory 2…"). ' +
        "1 stays waiting (not in your reply). " +
        'Say "undo" to bring back the dropped ones; edits stay saved.',
    );
    assert.equal(applied.code, 0);
    const ops = server.calls.map((c) => [c.op, c.body.decision || "", c.body.reason || ""]);
    assert.deepEqual(ops, [
      ["memory.update_by_id", "", ""],
      ["memory.proposal_decide", "accept", ""],
      ["memory.proposal_decide", "reject", "dropped in review"],
      ["memory.proposal_decide", "reject", "edited"],
    ]);
    assert.deepEqual(server.calls[0].body, {
      org: "acme",
      memory_id: "old-3",
      value: "new text",
      tags: ["kept:x"],
      if_match_sha256: sha("e"),
      consumer: "loom-memories-waiting",
    });
    assert.deepEqual(server.calls[1].body.approved_sha256, { "k/1": sha("1") });
    assert.equal(server.calls[1].body.consumer, "loom-memories-waiting:ok");
    const entry = h.entries()[key];
    assert.equal(entry.last_list, null);
    assert.deepEqual(entry.last_drops, [{ key: "k/2", sha: sha("2") }]);
    assert.ok(entry.applied_at > 0);

    // A second apply has no list to apply to.
    const again = await runScript(["apply"], { home: h.home, url: server.url, stdin: JSON.stringify(input) });
    assert.deepEqual(again, {
      code: 2,
      text: "Not applied: no list from the last 2 hours; run list again and show it.",
    });

    server.calls.length = 0;
    const undone = await runScript(["undo"], { home: h.home, url: server.url });
    assert.deepEqual(undone, { code: 0, text: "Brought back 1 memory; it waits for review again." });
    assert.deepEqual(
      server.calls.map((c) => [c.op, c.body.decision, c.body.memory_keys]),
      [["memory.proposal_decide", "reopen", ["k/2"]]],
    );
    const nothing = await runScript(["undo"], { home: h.home, url: server.url });
    assert.deepEqual(nothing, { code: 0, text: "Nothing to bring back: the last round dropped nothing." });
  } finally {
    server.close();
    h.remove();
  }
});

test("apply: Loom not answering applies nothing and keeps the list; a refusal names the namespace", async () => {
  const answers = {
    "memory.proposals": () => page([proposal(1)]),
    "memory.proposal_decide": () => ({ http: 503, body: {} }),
  };
  const server = await standIn(answers);
  const h = scratchHome();
  try {
    await runScript(["list", "--json"], { home: h.home, url: server.url });
    const input = JSON.stringify({ keep: ["k/1"] });
    const silent = await runScript(["apply"], { home: h.home, url: server.url, stdin: input });
    assert.deepEqual(silent, {
      code: 1,
      text: "Nothing was applied: Loom did not answer; the memories still wait. Try again in a minute.",
    });
    answers["memory.proposal_decide"] = () => ({ http: 403, body: {} });
    const refused = await runScript(["apply"], { home: h.home, url: server.url, stdin: input });
    assert.equal(refused.code, 1);
    assert.match(
      refused.text,
      /^Nothing was applied: Loom refused the decision — personal-dev may no longer be yours alone/,
    );
    const bad = await runScript(["apply"], { home: h.home, url: server.url, stdin: "keep 1" });
    assert.deepEqual(bad, { code: 2, text: "Not applied: the input is not what apply reads; see apply --help." });
  } finally {
    server.close();
    h.remove();
  }
});

test("list: Loom down prints one line and exits 1", async () => {
  const h = scratchHome();
  try {
    const down = await runScript(["list"], { home: h.home, url: "http://127.0.0.1:9" });
    assert.deepEqual(down, { code: 1, text: "Loom did not answer; try again in a minute." });
    const usage = await runScript(["nope"], { home: h.home, url: "http://127.0.0.1:9" });
    assert.equal(usage.code, 2);
  } finally {
    h.remove();
  }
});

test("on: written to the config; the namespace's answer picks the line", async () => {
  const answers = { "namespace.get": () => OWN, "memory.proposals": () => page([], { total: 0 }) };
  const server = await standIn(answers);
  const h = scratchHome({ token: "tok" });
  try {
    const on = await runScript(["on"], { home: h.home, url: server.url });
    assert.equal(on.code, 0);
    assert.equal(
      on.text,
      "Capture review is on for this machine. In personal-dev, which is yours alone under this token, memories Loom " +
        "learns from your sessions are not used until you keep them (what your agent saves on purpose is not held); " +
        'ones offered to you and left for 14 days are dropped. Turn it off with "stop holding Loom memories".',
    );
    assert.equal(h.config().capture_review, true);
    assert.equal(h.config().token, "tok", "the rest of the config stays");
    assert.equal(server.calls.find((c) => c.op === "memory.proposals").body.consumer, "loom-memories-waiting:on");

    const env = await runScript(["on"], { home: h.home, url: server.url, env: { LOOM_CAPTURE_REVIEW: "off" } });
    assert.deepEqual(env, {
      code: 1,
      text: "Not changed: LOOM_CAPTURE_REVIEW=off is set in this shell and wins; remove it to use this switch.",
    });
  } finally {
    server.close();
    h.remove();
  }
});

test("on in a shared namespace, and with a general token in a personal one", async () => {
  for (const [ns, line] of [
    [
      { found: true, own: false, own_with_personal_token: false },
      "unavailable: capture review — personal-dev is shared; memories from your sessions there are saved and used as before",
    ],
    [
      { found: true, own: false, own_with_personal_token: true },
      `unavailable: capture review — this token does not act as personal-dev's owner; use a "My coding agent" token`,
    ],
  ]) {
    const server = await standIn({ "namespace.get": () => ns, "memory.proposals": () => page([], { total: 0 }) });
    const h = scratchHome();
    try {
      const on = await runScript(["on"], { home: h.home, url: server.url });
      assert.equal(
        on.text,
        "Capture review is on for this machine; it applies only in namespaces that are yours alone, under a token " +
          `that acts as you (a sign-in, a "My coding agent" token, or loom mint-token --user-token).\n${line}`,
      );
    } finally {
      server.close();
      h.remove();
    }
  }
});

test("off counts what waits, and writes the switch with its time", async () => {
  const server = await standIn({
    "namespace.get": () => OWN,
    "memory.proposals": () => page([], { total: 3, expiring_3d: 1 }),
  });
  const h = scratchHome({ capture_review: true });
  try {
    const off = await runScript(["off"], { home: h.home, url: server.url });
    assert.equal(off.code, 0);
    assert.equal(
      off.text,
      "Capture review is off for this machine: new memories from your sessions are saved and used right away. " +
        '3 memories still wait in personal-dev (1 is dropped in 3 days) — say "review Loom memories" to go through them; ' +
        "until then they are not used, and each is dropped once it has waited 14 days.",
    );
    const config = h.config();
    assert.equal(config.capture_review, false);
    assert.ok(config.capture_review_off_at > 0);
    const count = server.calls.find((c) => c.op === "memory.proposals").body;
    assert.equal(count.consumer, "loom-memories-waiting:off");
    assert.equal(count.offered_before, new Date(config.capture_review_off_at).toISOString());
    const [entry] = Object.values(h.entries());
    assert.deepEqual([entry.waiting_at_off, entry.off_at], [3, config.capture_review_off_at]);

    const captureOff = await runScript(["off"], { home: h.home, url: server.url, env: { LOOM_SESSION_MEMORY: "off" } });
    assert.match(
      captureOff.text,
      /While LOOM_SESSION_MEMORY=off, Loom does not drop them or mention them again; loom-status shows them\.$/,
    );
  } finally {
    server.close();
    h.remove();
  }
});

/** The ops a run sent, with each decide's decision and reason. */
const opsOf = (calls) => calls.map((c) => [c.op, c.body.decision || "", c.body.reason || ""]);

test("apply: keep over a pinned memory edits it; a lock leaves the row waiting", async () => {
  const pinned = {
    memory_id: "pinned-1",
    content_sha256: sha("p"),
    value_preview: "the pinned rule",
    by_edit: true,
    kept_tags: ["kept:p"],
  };
  const answers = {
    "memory.proposals": () => page([proposal(1, { replaces: [pinned] })]),
    "memory.get_by_id": () => ({ found: true, content_sha256: sha("1"), value: "the whole captured value" }),
    "memory.update_by_id": () => ({ memory_id: "pinned-1", status: "active" }),
    "memory.proposal_decide": decideAll,
  };
  const server = await standIn(answers);
  const h = scratchHome();
  const input = JSON.stringify({ keep: ["k/1"] });
  try {
    await runScript(["list", "--json"], { home: h.home, url: server.url });
    server.calls.length = 0;
    const kept = await runScript(["apply"], { home: h.home, url: server.url, stdin: input });
    assert.deepEqual(kept, { code: 0, text: "Kept 1 (1 replaces an older memory)." });
    assert.deepEqual(opsOf(server.calls), [
      ["memory.get_by_id", "", ""],
      ["memory.update_by_id", "", ""],
      ["memory.proposal_decide", "reject", "edited"],
    ]);
    assert.deepEqual(server.calls[0].body, { org: "acme", memory_id: "id-1", consumer: "loom-memories-waiting" });
    assert.deepEqual(server.calls[1].body, {
      org: "acme",
      memory_id: "pinned-1",
      value: "the whole captured value",
      tags: ["kept:p"],
      if_match_sha256: sha("p"),
      consumer: "loom-memories-waiting",
    });
    assert.deepEqual(server.calls[2].body.approved_sha256, { "k/1": sha("1") });
    assert.deepEqual(Object.values(h.entries())[0].last_drops, [], "a keep is never undone as a drop");

    answers["memory.update_by_id"] = () => ({ http: 423, body: { error: "locked" } });
    await runScript(["list", "--json"], { home: h.home, url: server.url });
    server.calls.length = 0;
    const locked = await runScript(["apply"], { home: h.home, url: server.url, stdin: input });
    assert.deepEqual(locked, {
      code: 0,
      text: "Nothing was applied. 1 stays waiting (the memory it replaces is locked).",
    });
    assert.deepEqual(
      server.calls.map((c) => c.op),
      ["memory.get_by_id", "memory.update_by_id"],
    );
  } finally {
    server.close();
    h.remove();
  }
});

test("apply: an edit of a row that replaces nothing writes its base key; refused, changed and partial rounds", async () => {
  const held = "k/1_r0a1b2c";
  const answers = {
    "memory.proposals": () => page([proposal(1, { memory_key: held }), proposal(2)]),
    "memory.set": () => ({ memory_id: "new-1", status: "active" }),
    "memory.proposal_decide": decideAll,
  };
  const server = await standIn(answers);
  const h = scratchHome();
  const round = async (input) => {
    await runScript(["list", "--json"], { home: h.home, url: server.url });
    server.calls.length = 0;
    return runScript(["apply"], { home: h.home, url: server.url, stdin: JSON.stringify(input) });
  };
  const edit = { edit: { [held]: "the user's text" } };
  try {
    // edit sends kept_tags, at the key the held capture replaces
    assert.deepEqual(await round(edit), { code: 0, text: "Edited 1. 1 stays waiting (not in your reply)." });
    assert.deepEqual(opsOf(server.calls), [
      ["memory.set", "", ""],
      ["memory.proposal_decide", "reject", "edited"],
    ]);
    const set = server.calls[0].body;
    assert.deepEqual(
      [set.org, set.namespace, set.memory_key, set.value, set.tags],
      ["acme", "personal-dev", "k/1", "the user's text", ["tag:1"]],
    );
    assert.equal(typeof set.agent, "string");

    // failed edit leaves the row waiting: a refused write rejects nothing
    answers["memory.set"] = () => ({ http: 409, body: { error: "changed" } });
    assert.deepEqual(await round(edit), {
      code: 0,
      text: "Nothing was applied. 2 stay waiting (changed since the list; run list again; not in your reply).",
    });
    assert.deepEqual(
      server.calls.map((c) => c.op),
      ["memory.set"],
    );

    // changed stays waiting: a decide that decides nothing
    answers["memory.proposal_decide"] = (body) => ({
      results: body.memory_keys.map((memory_key) => ({ memory_key, decided: false, code: "changed" })),
    });
    assert.deepEqual(await round({ keep: ["k/2"] }), {
      code: 0,
      text: "Nothing was applied. 2 stay waiting (changed since the list; run list again; not in your reply).",
    });

    // partial (E11): Loom stops answering after an edit landed
    answers["memory.set"] = () => ({ memory_id: "new-1", status: "active" });
    answers["memory.proposal_decide"] = () => ({ http: 503, body: {} });
    assert.deepEqual(await round({ ...edit, keep: ["k/2"] }), {
      code: 1,
      text: "Saved 1 edit; the rest were not applied and still wait (Loom did not answer).",
    });

    // Any other failed decide (an expired token) applies nothing, and says so.
    answers["memory.proposal_decide"] = () => ({ http: 401, body: { error: "unauthenticated" } });
    assert.deepEqual(await round({ keep: ["k/2"] }), {
      code: 1,
      text: "Nothing was applied: Loom did not answer; the memories still wait. Try again in a minute.",
    });
  } finally {
    server.close();
    h.remove();
  }
});

test("list reaches the server the hooks saved, not the one config.json names", async () => {
  const server = await standIn({ "memory.proposals": () => page([proposal(1)]) });
  const h = scratchHome({ url: "http://127.0.0.1:9" });
  try {
    const endpoint = `${server.url}/mcp?toolset=coding&schema_profile=plugin`;
    saveInstall({ CLAUDE_PLUGIN_ROOT: "/plugin", CLAUDE_PLUGIN_OPTION_SERVER_URL: endpoint }, { tmp: h.home });
    const listed = await runScript(["list", "--json"], {
      home: h.home,
      url: "http://127.0.0.1:9",
      env: { LOOM_BASE_URL: undefined },
    });
    assert.equal(listed.code, 0);
    assert.deepEqual(
      server.calls.map((c) => c.op),
      ["memory.proposals"],
    );
    assert.deepEqual(Object.keys(h.entries()), [`${server.url}|acme|personal-dev`]);
  } finally {
    server.close();
    h.remove();
  }
});

test("on: the server lacks support (T13), or did not answer the count (T18 alone)", async () => {
  const answers = { "namespace.get": () => ({ found: true }), "memory.proposals": () => ({ total: 0 }) };
  const server = await standIn(answers);
  const h = scratchHome();
  const general =
    "Capture review is on for this machine; it applies only in namespaces that are yours alone, under a token " +
    'that acts as you (a sign-in, a "My coding agent" token, or loom mint-token --user-token).';
  try {
    const old = await runScript(["on"], { home: h.home, url: server.url });
    assert.deepEqual(old, {
      code: 0,
      text: `${general}\nunavailable: capture review — the server does not support it yet; upgrade the server`,
    });
    answers["namespace.get"] = () => OWN;
    answers["memory.proposals"] = () => ({ http: 503, body: {} });
    const silent = await runScript(["on"], { home: h.home, url: server.url });
    assert.deepEqual(silent, { code: 0, text: general });
  } finally {
    server.close();
    h.remove();
  }
});

test("off names other namespaces only when one is own", async () => {
  const server = await standIn({ "namespace.get": () => OWN, "memory.proposals": () => page([], { total: 0 }) });
  const h = scratchHome({ capture_review: true });
  const others =
    " Memories held in your other namespaces are counted the next time you work in each, and follow the same rule from then.";
  const base = "Capture review is off for this machine: new memories from your sessions are saved and used right away.";
  try {
    const file = path.join(h.home, ".loom", "capture-review.json");
    fs.writeFileSync(file, JSON.stringify({ "http://other|acme|team": { own: false } }), { mode: 0o600 });
    assert.deepEqual(await runScript(["off"], { home: h.home, url: server.url }), { code: 0, text: base });
    fs.writeFileSync(file, JSON.stringify({ "http://other|acme|personal-ana": { own: true } }), { mode: 0o600 });
    assert.deepEqual(await runScript(["off"], { home: h.home, url: server.url }), { code: 0, text: base + others });
  } finally {
    server.close();
    h.remove();
  }
});
