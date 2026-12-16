import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { HEADER, MAX_LINE_TOKENS, MAX_TOKENS, compose, tokensOf } from "../lib/attention.mjs";
import {
  COUNTED_NOTICE_KEY,
  captureDeclaration,
  userCorrectionsAttention,
  userCorrectionsOn,
  userCorrectionsReply,
} from "../lib/user-corrections.mjs";

const SERVER = "https://loom.example";
const SCOPE = `${SERVER}|acme|team`;
const NOW = 1_000_000_000_000;
const WHERE = { serverUrl: SERVER, namespace: "team" };
const OFFER = {
  offer_id: "uc_0123456789abcdef",
  n: 2,
  subject: "package_manager",
  claim: "install with npm",
  instruction: "use pnpm, not npm",
  stated_key: "",
  sessions: [
    { session_id: "s2", at: "2026-03-05", goal: "fix the importer" },
    { session_id: "s1", at: "2026-03-02", goal: "" },
  ],
};
const reply = (offers = [OFFER], counting = true) => ({ counting, shown: "own", corrections: 3, turns: 40, offers });

function dirs(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "loom-user-corrections-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const tmp = path.join(root, "tmp");
  fs.mkdirSync(tmp);
  return { tmp, home: path.join(root, "home"), durable: path.join(root, "home", ".loom", "state") };
}

test("on unless LOOM_USER_CORRECTIONS, the plugin option or the config file says off, in that order", () => {
  assert.equal(userCorrectionsOn({}, {}), true);
  assert.equal(userCorrectionsOn({}, { user_corrections: false }), false);
  assert.equal(userCorrectionsOn({ CLAUDE_PLUGIN_OPTION_USER_CORRECTIONS: "true" }, { user_corrections: false }), true);
  assert.equal(userCorrectionsOn({ CLAUDE_PLUGIN_OPTION_USER_CORRECTIONS: "false" }, {}), false);
  assert.equal(
    userCorrectionsOn({ LOOM_USER_CORRECTIONS: "on", CLAUDE_PLUGIN_OPTION_USER_CORRECTIONS: "false" }, {}),
    true,
  );
  assert.equal(userCorrectionsOn({ LOOM_USER_CORRECTIONS: "off" }, { user_corrections: true }), false);
});

test("an offer is one slot-6 onRise item asking first, with the trailer and the person's words", () => {
  const { items, notices } = userCorrectionsAttention(reply(), WHERE);
  assert.deepEqual(items, [
    {
      slot: 6,
      key: "user-correction:uc_0123456789abcdef",
      line:
        "Ask the user whether to pin uc_0123456789abcdef (corrected in 2 sessions); accept only on yes, " +
        "decline on no: use pnpm, not npm",
      noun: ["repeated correction", "repeated corrections"],
      onRise: true,
      rise: 2,
      person:
        'Loom: you corrected the agent on "use pnpm, not npm" in 2 sessions (2026-03-05 fix the importer; ' +
        "2026-03-02). Your agent will ask whether to pin it. https://loom.example/memories?namespace=team",
      trailer:
        "Offers: loom_op memory.user_corrections.accept {offer_id} on yes, memory.user_corrections.decline " +
        '{offer_id} on no. apply_to "team" pins it for everyone in team; ask first.',
    },
  ]);
  assert.deepEqual(
    notices.map((n) => [n.priority, n.key, n.once, n.version]),
    [[3, COUNTED_NOTICE_KEY, true, 1]],
  );
  assert.ok(notices[0].text.startsWith("Loom counts user corrections in team: it notes each turn"), notices[0].text);
  assert.ok(notices[0].text.includes('LOOM_USER_CORRECTIONS=off, or in Claude Code the plugin option "Count user'));
});

test("the person's words name at most three sessions and link the stated memory", () => {
  const sessions = ["05", "04", "03", "02", "01"].map((d) => ({ session_id: d, at: `2026-03-${d}`, goal: "g" }));
  const [item] = userCorrectionsAttention(
    reply([{ ...OFFER, n: 5, stated_key: "package manager", sessions }]),
    WHERE,
  ).items;
  assert.match(item.person, /in 5 sessions \(2026-03-05 g; 2026-03-04 g; 2026-03-03 g\)\. /);
  assert.ok(item.person.endsWith(" https://loom.example/memories?namespace=team&memory=package+manager"), item.person);
});

test("nothing where the namespace does not count, for no reply, and no item for an offer that is not one", () => {
  assert.deepEqual(userCorrectionsAttention(null, WHERE), { items: [], notices: [] });
  assert.deepEqual(userCorrectionsAttention(reply([OFFER], false), WHERE), { items: [], notices: [] });
  const odd = [
    { ...OFFER, offer_id: "uc_short" },
    { ...OFFER, n: 1 },
    { ...OFFER, instruction: "  " },
  ];
  const { items, notices } = userCorrectionsAttention(reply(odd), WHERE);
  assert.deepEqual(items, []);
  assert.equal(notices.length, 1, "the counting notice stands without an offer");
});

test("a 200-character instruction is cut in the line, and the trailer stays whole", (t) => {
  const long = { ...OFFER, instruction: "use the vendored copy of the parser ".repeat(6).trim() };
  const { items } = userCorrectionsAttention(reply([long]), WHERE);
  const out = compose({ items, systemMessage: true, scopeKey: SCOPE, now: NOW, ...dirs(t) });
  const [header, line, trailer] = out.section.split("\n");
  assert.equal(header, HEADER);
  assert.ok(line.startsWith("Ask the user whether to pin uc_0123456789abcdef (corrected in 2 sessions);"), line);
  assert.ok(line.endsWith("…") && tokensOf(line) <= MAX_LINE_TOKENS, line);
  assert.equal(trailer, items[0].trailer);
  assert.ok(tokensOf(out.section) <= MAX_TOKENS);
});

test("the counting notice goes first, once, a printed offer waits for its count to rise, and a reopened one comes back", (t) => {
  const where = dirs(t);
  const run = (now) => {
    const { items, notices } = userCorrectionsAttention(reply(), WHERE);
    return compose({ items, notices, systemMessage: true, scopeKey: SCOPE, now, ...where });
  };
  const first = run(NOW);
  assert.match(first.notice, /^Loom counts user corrections in team:/);
  assert.deepEqual(first.printed, ["user-correction:uc_0123456789abcdef"]);
  const env = { HOME: where.home };
  assert.deepEqual(captureDeclaration({ scopeKey: SCOPE, env, config: {} }), { count_user_corrections: true });
  // Printed once: the item and its words wait for its count to rise.
  const second = run(NOW + 1);
  assert.equal(second.section, "");
  assert.equal(second.notice, "");
  // Declined, then reopened with undecline at the same count: shown at the next start.
  const reopenedAt = "2026-03-06T09:30:00";
  const reopened = userCorrectionsAttention(reply([{ ...OFFER, reopened_at: reopenedAt }]), WHERE);
  const third = compose({ ...reopened, systemMessage: true, scopeKey: SCOPE, now: NOW + 2, ...where });
  assert.deepEqual(third.printed, [`user-correction:uc_0123456789abcdef:${reopenedAt}`]);
  assert.match(third.notice, /^Loom: you corrected the agent on "use pnpm, not npm"/);
});

test("a capture declares only once the person was told in this scope, and not with the feature off", (t) => {
  const where = dirs(t);
  const env = { HOME: where.home };
  assert.deepEqual(captureDeclaration({ scopeKey: SCOPE, env, config: {} }), {});
  const { notices } = userCorrectionsAttention(reply([]), WHERE);
  compose({ notices, scopeKey: SCOPE, now: NOW, ...where });
  assert.deepEqual(captureDeclaration({ scopeKey: SCOPE, env, config: {} }), { count_user_corrections: true });
  assert.deepEqual(captureDeclaration({ scopeKey: `${SERVER}|acme|other`, env, config: {} }), {});
  assert.deepEqual(
    captureDeclaration({ scopeKey: SCOPE, env: { ...env, LOOM_USER_CORRECTIONS: "off" }, config: {} }),
    {},
  );
  assert.deepEqual(captureDeclaration({ scopeKey: SCOPE, env, config: { user_corrections: false } }), {});
});

test("the reply asks for the open offers, and is null off, unscoped or from a server without the op", async (t) => {
  let status = 200;
  const bodies = [];
  const server = http.createServer((req, res) => {
    let sent = "";
    req.on("data", (c) => (sent += c));
    req.on("end", () => {
      bodies.push({ url: req.url, body: JSON.parse(sent) });
      res.writeHead(status, { "content-type": "application/json" });
      res.end(JSON.stringify(status === 200 ? reply() : { detail: "Not Found" }));
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  t.after(() => server.close());
  const serverUrl = `http://127.0.0.1:${server.address().port}`;
  const scope = { org: "acme", namespace: "team" };
  const ask = (extra = {}) => userCorrectionsReply({ scope, token: "t", serverUrl, env: {}, config: {}, ...extra });
  assert.deepEqual(await ask(), reply());
  assert.deepEqual(bodies, [
    { url: "/v1/memory.user_corrections.list", body: { org: "acme", namespace: "team", offers_only: true } },
  ]);
  assert.equal(await ask({ env: { LOOM_USER_CORRECTIONS: "off" } }), null);
  assert.equal(await ask({ scope: { org: "acme", namespace: "" } }), null);
  assert.equal(bodies.length, 1, "neither asked");
  status = 404;
  assert.equal(await ask(), null);
});
