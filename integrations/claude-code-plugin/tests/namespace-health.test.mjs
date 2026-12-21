// The namespace-health hook — one audit per session, one line on a critical.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  AUDIT_WINDOW_SECONDS,
  auditBody,
  criticalCodes,
  decideAsk,
  decideAudit,
  healthPayload,
  renderHealth,
} from "../lib/namespace-health.mjs";

const finding = (code, severity, count = 1) => ({ code, severity, count });

test("auditBody: the session's namespace, one day, no samples", () => {
  const body = auditBody({ org: "acme", namespace: "sre" });
  assert.equal(body.org, "acme");
  assert.equal(body.namespace, "sre");
  assert.equal(body.window_seconds, 86400);
  assert.equal(AUDIT_WINDOW_SECONDS, 86400);
  assert.equal(body.sample_limit, 0);
  assert.equal(body.consumer, "claude-code-namespace-health");
});

test("criticalCodes: criticals with a count, in report order; warnings, infos and junk ignored", () => {
  const report = {
    findings: [
      finding("hash_keys", "warning", 599),
      finding("exact_key_store", "critical", 6606),
      finding("version_churn", "info", 0),
      finding("double_encoded_values", "critical", 760),
      finding("coordination_as_memory", "critical", 0),
      null,
      { severity: "critical", count: 3 },
    ],
  };
  assert.deepEqual(criticalCodes(report), ["exact_key_store", "double_encoded_values"]);
  assert.deepEqual(criticalCodes(null), []);
  assert.deepEqual(criticalCodes({ findings: "nope" }), []);
  assert.deepEqual(criticalCodes({ healthy: true, findings: [] }), []);
});

test("renderHealth: one line naming the namespace, the count, the codes and the skill", () => {
  const report = {
    namespace: "from-report",
    findings: [finding("exact_key_store", "critical", 6606), finding("double_encoded_values", "critical", 760)],
  };
  assert.equal(
    renderHealth(report, "clickhouse/ops-alerts"),
    "loom: namespace clickhouse/ops-alerts has 2 critical usage findings (exact_key_store, double_encoded_values) — run /loom-optimize",
  );
  assert.equal(
    renderHealth({ findings: [finding("unembedded_rows", "critical")] }, "ns"),
    "loom: namespace ns has 1 critical usage finding (unembedded_rows) — run /loom-optimize",
  );
  // The report's namespace is the fallback for the scope's.
  assert.match(renderHealth(report, ""), /^loom: namespace from-report has 2/);
  // One line, whatever the report holds.
  assert.equal(renderHealth(report, "ns").split("\n").length, 1);
});

test("renderHealth: silence on a healthy namespace, a warning-only one, an error or no report", () => {
  assert.equal(renderHealth({ healthy: true, findings: [finding("hash_keys", "warning", 10)] }, "ns"), "");
  assert.equal(renderHealth({ findings: [] }, "ns"), "");
  assert.equal(renderHealth(null, "ns"), ""); // postBounded returned null: server down / slow / 4xx
  assert.equal(renderHealth({ error: "boom" }, "ns"), "");
  assert.equal(healthPayload(""), null);
});

test("renderHealth: many codes are capped with a +N tail", () => {
  const report = {
    findings: ["a", "b", "c", "d", "e", "f", "g"].map((c) => finding(c, "critical", 2)),
  };
  assert.equal(
    renderHealth(report, "ns"),
    "loom: namespace ns has 7 critical usage findings (a, b, c, d, e, +2) — run /loom-optimize",
  );
});

const BOUND_MS = 3000;

test("decideAudit: with no copy at work the first stop audits, every later one passes", () => {
  const first = decideAudit({}, BOUND_MS);
  assert.equal(first.audit, true);
  assert.ok(first.cache.audited_at > 0);
  const second = decideAudit(first.cache, BOUND_MS);
  assert.equal(second.audit, false);
  assert.equal(second.cache, first.cache);
  assert.equal(decideAudit(null, BOUND_MS).audit, true);
});

test("decideAsk: a prompt's copy asks once per session, and not after a stop has", () => {
  const first = decideAsk({});
  assert.equal(first.ask, true);
  assert.ok(first.state.asked_at > 0);
  assert.equal(decideAsk(first.state).ask, false);
  assert.equal(decideAsk({ ...first.state, line: "" }).ask, false);
  assert.equal(decideAsk(decideAudit({}, BOUND_MS).cache).ask, false);
  assert.equal(decideAsk(null).ask, true);
});

test("decideAudit: a stop passes while a copy is asking, tells its verdict once, and never audits", () => {
  const asking = decideAsk({}).state;
  const pending = decideAudit(asking, BOUND_MS);
  assert.deepEqual([pending.audit, pending.line], [false, undefined]);
  assert.equal(pending.cache, asking, "nothing to write: a later stop still tells");

  const line = "loom: namespace ns has 1 critical usage finding (x) — run /loom-optimize";
  const told = decideAudit({ ...asking, line }, BOUND_MS);
  assert.deepEqual([told.audit, told.line], [false, line]);
  assert.ok(told.cache.audited_at > 0);
  const after = decideAudit(told.cache, BOUND_MS);
  assert.deepEqual([after.audit, after.line], [false, undefined]);

  // A healthy namespace, or an audit that did not answer: nothing to tell, once.
  const quiet = decideAudit({ ...asking, line: "" }, BOUND_MS);
  assert.deepEqual([quiet.audit, quiet.line], [false, ""]);
  assert.ok(quiet.cache.audited_at > 0);
});

test("decideAudit: a copy that asked longer ago than a live one takes and stored no verdict died, so the stop audits", () => {
  const asked = { asked_at: 1000 };
  assert.equal(decideAudit(asked, BOUND_MS, 1000 + BOUND_MS).audit, false, "a live copy may still answer");
  const overdue = decideAudit(asked, BOUND_MS, 1001 + BOUND_MS);
  assert.equal(overdue.audit, true);
  assert.deepEqual(overdue.cache, { asked_at: 1000, audited_at: 1001 + BOUND_MS });
  // The stop has marked the session: no later one asks, and the copy does not either.
  assert.equal(decideAudit(overdue.cache, BOUND_MS).audit, false);
  assert.equal(decideAsk(overdue.cache).ask, false);
  // A verdict, however late, is told with no call.
  assert.equal(decideAudit({ ...asked, line: "" }, BOUND_MS, 1001 + BOUND_MS).audit, false);
});

test("healthPayload: the line rides a block-once reason, nothing else", () => {
  assert.deepEqual(healthPayload("loom: namespace ns has 1 critical usage finding (x) — run /loom-optimize"), {
    decision: "block",
    reason: "loom: namespace ns has 1 critical usage finding (x) — run /loom-optimize",
  });
});

test("a Stop prints the audit's line with what is not drawn in a finding's code escaped", async () => {
  const { spawn } = await import("node:child_process");
  const fs = await import("node:fs");
  const http = await import("node:http");
  const os = await import("node:os");
  const path = await import("node:path");
  const { fileURLToPath } = await import("node:url");
  const { hostEnv } = await import("./host-env.mjs");
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-nshealth-shown-")));
  const report = { namespace: "personal-dev", findings: [finding("exact\u202e\u{e0049}_key", "critical", 12)] };
  const server = http.createServer((req, res) => {
    req.resume();
    req.on("end", () => {
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify(req.url === "/v1/namespace.audit" ? report : {}));
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const env = hostEnv({
    PATH: process.env.PATH,
    HOME: tmp,
    TMPDIR: tmp,
    LOOM_BASE_URL: `http://127.0.0.1:${server.address().port}`,
    LOOM_API_KEY: "test-token",
    LOOM_ORG: "acme",
    LOOM_NAMESPACE: "personal-dev",
  });
  const hook = fileURLToPath(new URL("../hooks/loom-namespace-health.mjs", import.meta.url));
  try {
    const out = await new Promise((resolve) => {
      const child = spawn(process.execPath, [hook, "Stop"], { cwd: tmp, env });
      let text = "";
      child.stdout.on("data", (c) => (text += c));
      child.on("close", () => resolve(text));
      child.stdin.end(JSON.stringify({ session_id: "s1", cwd: tmp }));
    });
    assert.deepEqual(JSON.parse(out), {
      decision: "block",
      reason:
        "loom: namespace personal-dev has 1 critical usage finding (exact\\u202e\\udb40\\udc49_key) — run /loom-optimize",
    });
  } finally {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

// --- the capture-review line at a Stop ---------------------------------------------------

test("a Stop with the namespace audit off sends the session's one capture-review line, at a boundary, once", async () => {
  const { spawn } = await import("node:child_process");
  const fs = await import("node:fs");
  const os = await import("node:os");
  const path = await import("node:path");
  const { fileURLToPath } = await import("node:url");
  const { hostEnv } = await import("./host-env.mjs");
  const { entryKey, offerLine } = await import("../lib/capture-review.mjs");
  const { sessionStatePath, writeJsonFile } = await import("../lib/tmp-state.mjs");
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-nshealth-review-")));
  const env = hostEnv({
    PATH: process.env.PATH,
    HOME: tmp,
    TMPDIR: tmp,
    LOOM_BASE_URL: "http://127.0.0.1:9",
    LOOM_API_KEY: `e30.${Buffer.from('{"jti":"tok"}').toString("base64url")}.sig`,
    LOOM_ORG: "acme",
    LOOM_NAMESPACE: "personal-dev",
    LOOM_CAPTURE_REVIEW: "on",
    LOOM_NAMESPACE_HEALTH: "off",
  });
  const hook = fileURLToPath(new URL("../hooks/loom-namespace-health.mjs", import.meta.url));
  const stop = (payload) =>
    new Promise((resolve) => {
      const child = spawn(process.execPath, [hook, "Stop"], { cwd: tmp, env });
      let out = "";
      child.stdout.on("data", (c) => (out += c));
      child.on("close", () => resolve(out.trim()));
      child.stdin.end(JSON.stringify({ session_id: "s1", cwd: tmp, last_assistant_message: "Done.", ...payload }));
    });
  try {
    const started = Date.now() - 60_000;
    writeJsonFile(sessionStatePath("capreview", "s1", { tmp }), {
      own: true,
      supported: true,
      waiting: 4,
      expiring_3d: 0,
      turns: 9,
      question: "",
      started_at: started,
    });
    fs.mkdirSync(path.join(tmp, ".loom"), { mode: 0o700 });
    const key = entryKey("http://127.0.0.1:9", "acme", "personal-dev");
    const entry = { own: true, own_at: Date.now(), own_token: "tok" };
    fs.writeFileSync(path.join(tmp, ".loom", "capture-review.json"), JSON.stringify({ [key]: entry }), { mode: 0o600 });

    assert.equal(await stop({ stop_hook_active: true }), "", "a Stop this hook caused never blocks again");
    assert.equal(await stop({ last_assistant_message: "Shall I go on?" }), "", "a reply that asks is mid-task");
    assert.deepEqual(JSON.parse(await stop({})), { decision: "block", reason: offerLine(4, 0) });
    assert.equal(await stop({}), "", "one Stop line a session");
    const written = JSON.parse(fs.readFileSync(path.join(tmp, ".loom", "capture-review.json"), "utf8"))[key];
    assert.equal(written.offer_at, started);
    assert.equal(written.offer_session, "s1");
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

// --- the suggestion count ----------------------------------------------------------------

/** The hook run at `event` against a stand-in that answers `memory.suggestions` with a count
 *  of 2, in a scratch home; each request the stand-in got, and the session's count state. */
async function countRun(event, payload, extraEnv = {}) {
  const { spawn } = await import("node:child_process");
  const fs = await import("node:fs");
  const http = await import("node:http");
  const os = await import("node:os");
  const path = await import("node:path");
  const { fileURLToPath } = await import("node:url");
  const { hostEnv } = await import("./host-env.mjs");
  const { readSessionState } = await import("../lib/tmp-state.mjs");
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-nshealth-count-")));
  const calls = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      calls.push({ op: req.url.replace(/^\/v1\//, ""), body: raw ? JSON.parse(raw) : {} });
      res.setHeader("content-type", "application/json");
      res.end(JSON.stringify(req.url === "/v1/memory.suggestions" ? { suggestions: [], total: 2, hidden: 0 } : {}));
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const env = hostEnv({
    PATH: process.env.PATH,
    HOME: tmp,
    TMPDIR: tmp,
    LOOM_BASE_URL: `http://127.0.0.1:${server.address().port}`,
    LOOM_API_KEY: "test-token",
    LOOM_ORG: "acme",
    LOOM_NAMESPACE: "team",
    ...extraEnv,
  });
  const hook = fileURLToPath(new URL("../hooks/loom-namespace-health.mjs", import.meta.url));
  try {
    await new Promise((resolve) => {
      const child = spawn(process.execPath, [hook, event], { cwd: tmp, env });
      child.stdout.resume();
      child.on("close", resolve);
      child.stdin.end(JSON.stringify({ session_id: "s1", cwd: tmp, ...payload }));
    });
    return { calls, state: readSessionState("suggest", "s1", { tmp }) };
  } finally {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

test("UserPromptSubmit counts when health is off", async () => {
  const { calls, state } = await countRun(
    "UserPromptSubmit",
    { prompt: "fix the bug" },
    { LOOM_NAMESPACE_HEALTH: "off" },
  );
  assert.deepEqual(calls, [
    {
      op: "memory.suggestions",
      body: { org: "acme", namespace: "team", count_only: true, mine: true, consumer: "link-suggestions-stop" },
    },
  ]);
  assert.equal(state.waiting, 2);
  assert.equal(state.read_at, state.asked_at);
});

test("off the record reads nothing", async () => {
  for (const event of ["UserPromptSubmit", "Stop"]) {
    const { calls, state } = await countRun(event, { prompt: "loom: off-record\nfix the bug", loom_off_record: true });
    assert.deepEqual(calls, [], event);
    assert.deepEqual(state, {}, event);
  }
});

test("a run with no one to offer to reads no count", async () => {
  for (const event of ["UserPromptSubmit", "Stop"]) {
    const { calls, state } = await countRun(event, { prompt: "fix the bug" }, { CI: "true" });
    assert.deepEqual(
      calls.map(({ op }) => op),
      ["namespace.audit"],
      event,
    );
    assert.deepEqual(state, {}, event);
  }
});
