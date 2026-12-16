// run.begin can answer another run id than the derived one; the run hook
// keeps it in the session's run state and every later hook uses it.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { appendRecalledStash, readRunState, recalledStashPath, sessionRunId, writeRunBegun } from "../lib/run-hook.mjs";
import { appendChecks } from "../lib/run-checks.mjs";
import { STALE_STATE_MS, sessionStatePath, sweepStaleStateFiles, writeJsonFile } from "../lib/tmp-state.mjs";
import { recallBody } from "../lib/prompt-recall.mjs";
import { sessionMemoryBody } from "../lib/session-memory.mjs";
import { hostEnv, withTmpdir } from "./host-env.mjs";

const HOOK = path.join(path.dirname(fileURLToPath(import.meta.url)), "..", "hooks", "loom-run.mjs");
const scope = { org: "o", namespace: "coding", agent: "claude-code", project: "loom", tags: [] };

function freshTmp() {
  return fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-runid-")));
}

function runHook(event, payload, { tmp, url }) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [HOOK, event], {
      env: hostEnv({ PATH: process.env.PATH, HOME: tmp, TMPDIR: tmp, LOOM_BASE_URL: url, LOOM_API_KEY: "t" }),
      stdio: ["pipe", "ignore", "ignore"],
    });
    child.on("close", resolve);
    child.stdin.end(JSON.stringify(payload));
  });
}

// A fake server: run.begin answers `beginRunId` after `delayMs`, calling
// `onBegin` when it arrives; every request is recorded.
async function withServer(
  { beginRunId, delayMs = 0, beginStatus = 200, firstBeginDelayMs = 0, completeDelayMs = 0, onBegin },
  fn,
) {
  let begins = 0;
  const seen = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => {
      raw += c;
    });
    req.on("end", () => {
      const entry = { url: req.url, body: raw ? JSON.parse(raw) : {}, at: Date.now() };
      seen.push(entry);
      res.on("close", () => {
        entry.closedAt = Date.now();
      });
      if (onBegin && req.url.endsWith("/run.begin")) onBegin();
      const answer = req.url.endsWith("/run.begin") ? { run_id: beginRunId } : {};
      const first = req.url.endsWith("/run.begin") && begins++ === 0;
      setTimeout(
        () => {
          if (req.url.endsWith("/run.begin")) res.statusCode = beginStatus;
          res.setHeader("content-type", "application/json");
          res.end(JSON.stringify(answer));
        },
        delayMs + (first ? firstBeginDelayMs : 0) + (req.url.endsWith("/run.complete") ? completeDelayMs : 0),
      );
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  try {
    return await fn(`http://127.0.0.1:${server.address().port}`, seen);
  } finally {
    server.closeAllConnections();
    server.close();
  }
}

test("the id run.begin answers is used by run.complete, prompt recall and session memory", async () => {
  const tmp = freshTmp();
  await withServer({ beginRunId: "0123abcd" }, async (url, seen) => {
    const payload = { session_id: "s1", cwd: tmp, prompt: "fix the bug" };
    await runHook("UserPromptSubmit", payload, { tmp, url });
    await runHook("SessionEnd", { ...payload, reason: "exit" }, { tmp, url });
    const begin = seen.find((r) => r.url.endsWith("/run.begin"));
    const complete = seen.find((r) => r.url.endsWith("/run.complete"));
    assert.equal(begin.body.run_id, "cc-s1", "begin still asks for the derived id");
    assert.equal(complete.body.run_id, "0123abcd");
  });
  // SessionEnd closed the run, but the other SessionEnd hooks still read its id.
  withTmpdir(tmp, () => {
    assert.equal(sessionRunId("s1"), "0123abcd");
    assert.equal(recallBody(scope, { session_id: "s1" }, "q").run_id, "0123abcd");
    const turns = [
      { role: "user", content: "remember that the build uses make" },
      { role: "assistant", content: "noted, the build uses make" },
    ];
    assert.equal(sessionMemoryBody(scope, { session_id: "s1" }, turns).run_id, "0123abcd");
  });
});

test("a run.begin that times out is asked again, and the run it opens is completed", async () => {
  const tmp = freshTmp();
  await withServer({ beginRunId: "late", delayMs: 2500 }, async (url) => {
    await runHook("UserPromptSubmit", { session_id: "s2", cwd: tmp, prompt: "p" }, { tmp, url });
  });
  // Not begun: nothing was answered; only the attempt is marked.
  withTmpdir(tmp, () => {
    assert.equal(readRunState("s2").begun, undefined);
    assert.equal(readRunState("s2").attempted, true);
  });
  await withServer({ beginRunId: "0a1b2c3d" }, async (url, seen) => {
    const payload = { session_id: "s2", cwd: tmp, prompt: "next" };
    await runHook("UserPromptSubmit", payload, { tmp, url });
    await runHook("SessionEnd", { ...payload, reason: "exit" }, { tmp, url });
    const begin = seen.find((r) => r.url.endsWith("/run.begin"));
    const complete = seen.find((r) => r.url.endsWith("/run.complete"));
    assert.equal(begin.body.run_id, "cc-s2", "the retry asks for the same derived id");
    assert.equal(complete.body.run_id, "0a1b2c3d", "the run the retry opened is the one completed");
    assert.equal(complete.body.session_id, "s2");
  });
});

test("a run.begin refused with a 4xx is not asked again", async () => {
  const tmp = freshTmp();
  await withServer({ beginRunId: "x", beginStatus: 403 }, async (url, seen) => {
    const payload = { session_id: "s3", cwd: tmp, prompt: "p" };
    await runHook("UserPromptSubmit", payload, { tmp, url });
    await runHook("UserPromptSubmit", { ...payload, prompt: "q" }, { tmp, url });
    await runHook("SessionEnd", { ...payload, reason: "exit" }, { tmp, url });
    assert.equal(seen.filter((r) => r.url.endsWith("/run.begin")).length, 1, "asked once");
    assert.equal(seen.filter((r) => r.url.endsWith("/run.complete")).length, 0, "nothing to close");
  });
});

test("a run.begin that never answered is asked again at SessionEnd, and the run it answers is closed", async () => {
  const tmp = freshTmp();
  await withServer({ beginRunId: "late", delayMs: 2500 }, async (url) => {
    await runHook("UserPromptSubmit", { session_id: "s4", cwd: tmp, prompt: "p" }, { tmp, url });
  });
  await withServer({ beginRunId: "r0wn0f54" }, async (url, seen) => {
    await runHook("SessionEnd", { session_id: "s4", cwd: tmp, reason: "exit" }, { tmp, url });
    const begin = seen.find((r) => r.url.endsWith("/run.begin"));
    assert.equal(begin.body.run_id, "cc-s4", "asked again with the same derived id");
    assert.equal(begin.body.goal, "p", "and the same goal");
    assert.equal(seen.find((r) => r.url.endsWith("/run.complete")).body.run_id, "r0wn0f54");
  });
});

test("a begin answered after SessionEnd closed the run does not mark it begun again", async () => {
  const tmp = freshTmp();
  // Under Claude Code the prompt's begin runs detached, so a short session can end before
  // its answer: this is the state SessionEnd leaves when it has asked again and closed the run.
  const closed = () => writeJsonFile(sessionStatePath("run", "s4b", { tmp }), { run_id: "0a1b2c3d" });
  await withServer({ beginRunId: "0a1b2c3d", onBegin: closed }, async (url) => {
    await runHook("UserPromptSubmit", { session_id: "s4b", cwd: tmp, prompt: "p" }, { tmp, url });
  });
  // Still closed, so a resumed session's next prompt opens a new run.
  withTmpdir(tmp, () => assert.deepEqual(readRunState("s4b"), { run_id: "0a1b2c3d" }));
});

test("a begin answered after a SessionEnd that got no answer does not mark the run begun", async () => {
  const tmp = freshTmp();
  const payload = { session_id: "s4c", cwd: tmp, prompt: "p" };
  let asked;
  const firstBegin = new Promise((resolve) => (asked = resolve));
  // The prompt's begin is answered at 1,300 ms, inside its own bound. The session ends
  // meanwhile: its begin, capped at 400 ms, has given up by then, so it closes nothing.
  await withServer({ beginRunId: "0a1b2c3d", delayMs: 1300, onBegin: () => asked() }, async (url, seen) => {
    const prompt = runHook("UserPromptSubmit", payload, { tmp, url });
    await firstBegin;
    await runHook("SessionEnd", { ...payload, reason: "exit" }, { tmp, url });
    await prompt;
    assert.equal(seen.filter((r) => r.url.endsWith("/run.complete")).length, 0, "nothing was closed");
  });
  // Not begun with no close to come: a resumed session's next prompt asks again.
  withTmpdir(tmp, () => {
    assert.equal(readRunState("s4c").begun, undefined);
    assert.equal(readRunState("s4c").attempted, true);
  });
});

test("a begin answered while SessionEnd waits on its own ask stays begun, and the run is closed", async () => {
  const tmp = freshTmp();
  // The prompt's hook kept the begin, and its detached process is waiting on the answer.
  writeJsonFile(sessionStatePath("run", "s4d", { tmp }), { attempted: true, body: { run_id: "cc-s4d" }, at: 1 });
  // That answer lands once SessionEnd has asked again; SessionEnd's own ask gets none in its 400 ms.
  const answered = () => writeRunBegun("s4d", "0a1b2c3d", { tmp });
  await withServer({ beginRunId: "0a1b2c3d", firstBeginDelayMs: 600, onBegin: answered }, async (url, seen) => {
    await runHook("SessionEnd", { session_id: "s4d", cwd: tmp, reason: "exit" }, { tmp, url });
    const completes = seen.filter((r) => r.url.endsWith("/run.complete"));
    assert.deepEqual(
      completes.map((r) => r.body.run_id),
      ["0a1b2c3d"],
    );
  });
  withTmpdir(tmp, () => assert.deepEqual(readRunState("s4d"), { run_id: "0a1b2c3d" }));
});

test("a begin whose answer was lost is recovered, not duplicated, on the next prompt", async () => {
  // One server: the first begin commits but its answer arrives after the hook's
  // timeout; the retry gets the same id (the server's begin is idempotent).
  const tmp = freshTmp();
  await withServer({ beginRunId: "r5ame1d0", firstBeginDelayMs: 2500 }, async (url, seen) => {
    const payload = { session_id: "s7", cwd: tmp, prompt: "p" };
    await runHook("UserPromptSubmit", payload, { tmp, url });
    await runHook("UserPromptSubmit", { ...payload, prompt: "q" }, { tmp, url });
    await runHook("SessionEnd", { ...payload, reason: "exit" }, { tmp, url });
    const begins = seen.filter((r) => r.url.endsWith("/run.begin"));
    assert.equal(begins.length, 2);
    assert.deepEqual(
      begins.map((r) => r.body.run_id),
      ["cc-s7", "cc-s7"],
      "the retry carries the same derived id",
    );
    assert.equal(seen.find((r) => r.url.endsWith("/run.complete")).body.run_id, "r5ame1d0");
  });
});

test("every retry re-sends the first begin's goal and request", async () => {
  const tmp = freshTmp();
  await withServer({ beginRunId: "late", delayMs: 2500 }, async (url) => {
    await runHook("UserPromptSubmit", { session_id: "s9", cwd: tmp, prompt: "first ask" }, { tmp, url });
  });
  await withServer({ beginRunId: "x", beginStatus: 403 }, async (url, seen) => {
    const payload = { session_id: "s9", cwd: tmp, prompt: "a follow-up" };
    await runHook("UserPromptSubmit", payload, { tmp, url });
    await runHook("SessionEnd", { ...payload, reason: "exit" }, { tmp, url });
    const begins = seen.filter((r) => r.url.endsWith("/run.begin"));
    assert.equal(begins.length, 2, "the refused prompt and SessionEnd");
    for (const r of begins) {
      assert.equal(r.body.goal, "first ask");
      assert.equal(r.body.user_request, "first ask");
    }
  });
});

test("the retry state holds the redacted body, never the raw prompt", async () => {
  const tmp = freshTmp();
  const secret = "ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789";
  // One credential well inside the body, one straddling the request's cut.
  const prompt = `use ${secret} here ` + "x".repeat(8000 - 30) + ` ${secret} tail`;
  await withServer({ beginRunId: "late", delayMs: 2500 }, async (url) => {
    await runHook("UserPromptSubmit", { session_id: "s10", cwd: tmp, prompt }, { tmp, url });
  });
  const raw = fs.readFileSync(
    withTmpdir(tmp, () => sessionStatePath("run", "s10")),
    "utf8",
  );
  assert.ok(withTmpdir(tmp, () => readRunState("s10")).attempted);
  for (const frag of ["ghp_", "abcdefghijklmnopqrstuvwxyz"]) assert.ok(!raw.includes(frag), frag);
  assert.equal(raw.includes(" tail"), false, "nothing past the request's cut");
});

test("a re-sent begin and the close fit Codex's one-second SessionEnd budget", async () => {
  const tmp = freshTmp();
  await withServer({ beginRunId: "late", delayMs: 2500 }, async (url) => {
    await runHook("UserPromptSubmit", { session_id: "s11", cwd: tmp, prompt: "p" }, { tmp, url });
  });
  // The re-sent begin answers inside its 400 ms cap with room for a loaded
  // machine's scheduling delay; the close would take past the deadline.
  await withServer({ beginRunId: "r5ess1on", delayMs: 200, completeDelayMs: 1100 }, async (url, seen) => {
    await runHook("SessionEnd", { session_id: "s11", cwd: tmp, reason: "exit" }, { tmp, url });
    const begin = seen.find((r) => r.url.endsWith("/run.begin"));
    const close = seen.find((r) => r.url.endsWith("/run.complete"));
    assert.ok(close, "the close was sent");
    // From the begin's arrival to the hook dropping the close: the hook's own time,
    // without node's start-up. The server would answer the close at 1500 ms.
    const spent = close.closedAt - begin.at;
    assert.ok(spent < 1000, `begin and close took ${spent} ms`);
  });
});

test("a run whose begin is asked again at SessionEnd closes with the keys the session was served", async () => {
  const tmp = freshTmp();
  withTmpdir(tmp, () => writeJsonFile(sessionStatePath("run", "s12"), { attempted: true, at: Date.now() }));
  appendRecalledStash("s12", ["team/rule/lock-order"], tmp);
  // loom-session-memory runs beside this hook and removes the stash while the begin is awaited.
  const onBegin = () => fs.rmSync(recalledStashPath("s12", tmp));
  await withServer({ beginRunId: "r5ess1on", onBegin }, async (url, seen) => {
    await runHook("SessionEnd", { session_id: "s12", cwd: tmp, reason: "exit" }, { tmp, url });
    const close = seen.find((r) => r.url.endsWith("/run.complete"));
    assert.ok(close, "the close was sent");
    assert.deepEqual(close.body.recalled_keys, ["team/rule/lock-order"]);
  });
});

/** loom-run's SessionEnd for the session `sid`, whose begin was asked with no
 *  answer, on a clock that only the fake requests and the close's preparation
 *  move: run.begin takes 200 ms, writing the closed run's state
 *  `preparationMs` and each run.complete `closeMs`. A run.complete with checks
 *  is refused for the run's limit of check ids when `refuseChecks`. Each
 *  request's op, timeout bound, start and whether it carried checks. */
async function sessionEndOnClock(tmp, sid, { preparationMs = 0, closeMs = 0, refuseChecks = false } = {}) {
  withTmpdir(tmp, () =>
    writeJsonFile(sessionStatePath("run", sid), {
      attempted: true,
      body: { run_id: `cc-${sid}`, goal: "test", user_request: "test" },
    }),
  );
  const script = `
    import fs from "node:fs";
    import http from "node:http";
    import { Readable } from "node:stream";
    let now = 0;
    let bound;
    let prepared = false;
    const requests = [];
    const write = fs.writeSync;
    fs.writeSync = (file, value, ...options) => {
      if (value === '{"run_id":"r-budget"}') {
        now += ${preparationMs};
        prepared = true;
      }
      return write(file, value, ...options);
    };
    Date.now = () => now;
    AbortSignal.timeout = (ms) => {
      bound = ms;
      return new AbortController().signal;
    };
    const limit = { detail: { code: "RUN_CHECKS_LIMIT", message: "past 2000", limit: 2000, held: 2000 } };
    http.request = (url, options, answered) => {
      const op = String(url).split("/").at(-1);
      const end = (sent) => {
        const checks = "checks" in JSON.parse(String(sent || "{}"));
        requests.push({ op, bound, at: now, checks });
        if (op === "run.begin") now += 200;
        if (op === "run.complete") now += ${closeMs};
        const refused = ${refuseChecks} && op === "run.complete" && checks;
        const body = Buffer.from(JSON.stringify(refused ? limit : { run_id: "r-budget" }));
        answered(Object.assign(Readable.from([body]), { statusCode: refused ? 409 : 200, headers: {} }));
      };
      return { on() {}, destroy() {}, end };
    };
    process.on("exit", () => fs.writeSync(1, JSON.stringify({ requests, now, prepared })));
    process.argv = [process.execPath, ${JSON.stringify(HOOK)}, "SessionEnd"];
    await import(${JSON.stringify(pathToFileURL(HOOK).href)});
  `;
  const result = await new Promise((resolve, reject) => {
    const child = spawn(process.execPath, ["--input-type=module", "--eval", script], {
      env: hostEnv({
        PATH: process.env.PATH,
        HOME: tmp,
        TMPDIR: tmp,
        LOOM_BASE_URL: "http://127.0.0.1:1",
        LOOM_API_KEY: "t",
      }),
      stdio: ["pipe", "pipe", "pipe"],
    });
    let out = "";
    let err = "";
    child.stdout.on("data", (part) => {
      out += part;
    });
    child.stderr.on("data", (part) => {
      err += part;
    });
    child.on("error", reject);
    child.on("close", (code) => resolve({ code, out, err }));
    child.stdin.end(JSON.stringify({ session_id: sid, cwd: tmp, reason: "exit" }));
  });
  assert.equal(result.code, 0, result.err);
  return JSON.parse(result.out);
}

test("close admission deducts preparation from the shared deadline", async (t) => {
  for (const preparationMs of [0, 650, 750]) {
    await t.test(`preparation ${preparationMs} ms`, async () => {
      const observed = await sessionEndOnClock(freshTmp(), "budget", { preparationMs });
      assert.equal(observed.prepared, true, "the clock advances at close preparation");
      assert.deepEqual(observed.requests[0], { op: "run.begin", bound: 400, at: 0, checks: false });
      const closes = observed.requests.filter((request) => request.op === "run.complete");
      if (preparationMs >= 700) {
        assert.deepEqual(closes, [], "an expired budget admits no close request");
      } else {
        assert.equal(closes.length, 1, "the admitted close is sent");
        assert.ok(closes[0].bound > 0);
        assert.ok(closes[0].at + closes[0].bound <= 900, "preparation cannot extend the shared deadline");
      }
    });
  }
});

test("a close the check limit refuses goes again only inside the shared deadline", async (t) => {
  for (const closeMs of [300, 750]) {
    await t.test(`first close ${closeMs} ms`, async () => {
      const tmp = freshTmp();
      const check = { check_id: "toolu_1:0", name: "pytest", result: "fail", ran_at: new Date().toISOString() };
      appendChecks("limit", [check], { tmp });
      const observed = await sessionEndOnClock(tmp, "limit", { closeMs, refuseChecks: true });
      const closes = observed.requests.filter((request) => request.op === "run.complete");
      assert.deepEqual(
        closes.map((close) => close.checks),
        closeMs < 700 ? [true, false] : [true],
      );
      for (const close of closes) assert.ok(close.bound > 0 && close.at + close.bound <= 900, JSON.stringify(close));
    });
  }
});

test("a 429 is a busy moment: the next prompt asks again", async () => {
  const tmp = freshTmp();
  await withServer({ beginRunId: "x", beginStatus: 429 }, async (url) => {
    await runHook("UserPromptSubmit", { session_id: "s5", cwd: tmp, prompt: "p" }, { tmp, url });
  });
  withTmpdir(tmp, () => assert.equal(readRunState("s5").refused, undefined));
  await withServer({ beginRunId: "5a5a5a5a" }, async (url, seen) => {
    const payload = { session_id: "s5", cwd: tmp, prompt: "q" };
    await runHook("UserPromptSubmit", payload, { tmp, url });
    await runHook("SessionEnd", { ...payload, reason: "exit" }, { tmp, url });
    assert.equal(seen.find((r) => r.url.endsWith("/run.complete")).body.run_id, "5a5a5a5a");
  });
});

test("a refusal after an unanswered begin is asked once more at SessionEnd", async () => {
  const tmp = freshTmp();
  await withServer({ beginRunId: "late", delayMs: 2500 }, async (url) => {
    await runHook("UserPromptSubmit", { session_id: "s6", cwd: tmp, prompt: "p" }, { tmp, url });
  });
  await withServer({ beginRunId: "x", beginStatus: 403 }, async (url, seen) => {
    const payload = { session_id: "s6", cwd: tmp, prompt: "q" };
    await runHook("UserPromptSubmit", payload, { tmp, url });
    await runHook("SessionEnd", { ...payload, reason: "exit" }, { tmp, url });
    // The earlier attempt is kept through the refusal, so SessionEnd asks again; a
    // token refused run.begin is refused run.complete too, so nothing is closed.
    assert.equal(seen.filter((r) => r.url.endsWith("/run.begin")).length, 2);
    assert.equal(seen.filter((r) => r.url.endsWith("/run.complete")).length, 0);
  });
});

test("a 2xx without a usable run id leaves the begin attempted", async () => {
  const tmp = freshTmp();
  await withServer({ beginRunId: "" }, async (url) => {
    await runHook("UserPromptSubmit", { session_id: "s8", cwd: tmp, prompt: "p" }, { tmp, url });
  });
  withTmpdir(tmp, () => {
    assert.equal(readRunState("s8").attempted, true);
    assert.equal(readRunState("s8").refused, undefined);
  });
});

test("a session never reads another session's stored id", () => {
  const tmp = freshTmp();
  assert.ok(writeRunBegun("s1", "0123abcd", { tmp }));
  assert.equal(sessionRunId("s1", { tmp }), "0123abcd");
  assert.equal(sessionRunId("s2", { tmp }), "cc-s2");
  assert.equal(sessionRunId("", { tmp }), "", "no session, no run");
});

test("a malformed answer is not stored", () => {
  const tmp = freshTmp();
  writeRunBegun("s1", "../../etc", { tmp });
  assert.equal(sessionRunId("s1", { tmp }), "cc-s1");
  writeRunBegun("s1", 42, { tmp });
  assert.equal(sessionRunId("s1", { tmp }), "cc-s1");
  assert.equal(writeRunBegun("", "0123abcd", { tmp }), false);
});

test("a stored id read within the sweep age outlives the sweep", () => {
  const tmp = freshTmp();
  const old = new Date(Date.now() - STALE_STATE_MS - 60_000);
  writeRunBegun("s1", "0123abcd", { tmp });
  writeRunBegun("s2", "4567ef", { tmp });
  for (const sid of ["s1", "s2"]) fs.utimesSync(sessionStatePath("run", sid, { tmp }), old, old);
  assert.equal(sessionRunId("s1", { tmp }), "0123abcd"); // s1 is still running
  sweepStaleStateFiles({ tmp });
  assert.equal(sessionRunId("s1", { tmp }), "0123abcd");
  assert.equal(sessionRunId("s2", { tmp }), "cc-s2", "an idle session's state is swept");
});
