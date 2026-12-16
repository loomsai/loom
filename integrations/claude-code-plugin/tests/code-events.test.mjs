// The code hook's event spool (lib/code-events.mjs): what a read puts into
// the model's context, when a spool is flushed, and how each answer of
// code.hook_events settles the lines a flusher claimed. The flusher is never
// started: `spawn` hands the job to the test, and `post` stands in for the
// server. In process (startInlineFlush, as under OpenCode) the claims are
// posted to a local server.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import {
  CHUNK_EVENTS,
  FLUSH_EVERY_MS,
  FLUSH_LINES,
  IDLE_MS,
  MAX_AGE_MS,
  SPOOL_MAX_LINES,
  appendEvents,
  estimateTokensRead,
  eventId,
  flushSession,
  postClaims,
  sweepIdleSpools,
} from "../lib/code-events.mjs";
import { READ_CAPS as CLAUDE_CAPS } from "../lib/adapters/claude-code.mjs";
import { READ_CAPS as CODEX_CAPS } from "../lib/adapters/codex.mjs";
import { READ_CAPS as GEMINI_CAPS } from "../lib/adapters/gemini.mjs";
import { READ_CAPS as OPENCODE_CAPS } from "../lib/adapters/opencode.mjs";
import { TOKENS_MAX } from "../lib/code-contract.mjs";
import { UNCOUNTED_LINES } from "../lib/code-shunt.mjs";
import { attributeHook, resolveServerUrl } from "../lib/loom-client.mjs";
import { EndpointError } from "../lib/mcp-endpoint.mjs";
import { tmpStatePath, writeJsonFile } from "../lib/tmp-state.mjs";
import { stub } from "./code-hook-entry.mjs";
/** A JWT-shaped token whose one claim is `jti: "t"`, the id its spool lines carry. */
const TOKEN = "e30.eyJqdGkiOiJ0In0.sig";

import { hostEnv, withEnv } from "./host-env.mjs";

const URL_ = "http://127.0.0.1:9";
const SCOPE = { org: "o", namespace: "code-x" };
const CALL = { session_id: "s1", client: "claude-code" };
const SPOOL_RE = /^loom-code-events-[0-9a-f]{12}\.events\.jsonl$/;
const RETRY_RE = /^loom-code-events-retry-[0-9a-f]{16}\.jsonl$/;
const CLAIM_RE = /^loom-code-events-claim-[0-9a-f]{12}\.events\.jsonl$/;

/** `fn({tmp, jobs, spawn})` in a fresh TMPDIR, with the hook's settings reset
 *  and `env` on top. `spawn` keeps each job's claims in `jobs`. */
async function inTmp(fn, env = {}) {
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-events-")));
  const settings = Object.fromEntries(
    Object.keys(process.env)
      .filter((k) => /^(LOOM_|CLAUDE_PLUGIN_OPTION_|CLAUDE_PLUGIN_ROOT$)/.test(k))
      .map((k) => [k, undefined]),
  );
  const home = path.join(tmp, "home");
  fs.mkdirSync(home);
  const jobs = [];
  const spawn = (argv, text) => {
    assert.match(argv[0], /hooks[\\/]loom-code-events-flush\.mjs$/);
    jobs.push(JSON.parse(text).claims);
    return true;
  };
  try {
    const vars = { ...settings, HOME: home, TMPDIR: tmp, LOOM_BASE_URL: URL_, LOOM_API_KEY: TOKEN, ...env };
    return await withEnv(hostEnv(vars), () => fn({ tmp, jobs, spawn }));
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

const event = (ts_ms = Date.now(), fields = {}) => ({ event_id: eventId(ts_ms), ts_ms, tool: "Read", ...fields });
const named = (tmp, re) => fs.readdirSync(tmp).filter((n) => re.test(n));
/** The lines of the files in `tmp` named as `re` says, parsed. */
const linesOf = (tmp, re) =>
  named(tmp, re).flatMap((n) =>
    fs
      .readFileSync(path.join(tmp, n), "utf8")
      .split("\n")
      .filter(Boolean)
      .map((l) => JSON.parse(l)),
  );
const spoolLines = (tmp) => linesOf(tmp, SPOOL_RE);
/** A stand-in for postBoundedResult answering `status`, keeping each body. */
function server(status = 200) {
  const posts = [];
  const post = async (op, body) => {
    assert.equal(op, "code.hook_events");
    posts.push(body);
    return { status: typeof status === "function" ? status(body) : status, body: {} };
  };
  return { posts, post };
}
/** The spool of `scope` and `call` under server `srv` (runHook's unless
 *  given) and runHook's token. */
const spoolOf = (tmp, scope = SCOPE, call = CALL, srv = URL_) =>
  tmpStatePath("code-events", `${srv}|${"t"}|${scope.org}/${scope.namespace}|${call.session_id}`, {
    ext: ".events.jsonl",
    tmp,
  });
/** As if the spool of `scope` and `call` was posted at `ts`: it is not due
 *  again until 20 lines or a minute later. */
const postedAt = (tmp, ts, scope = SCOPE, call = CALL, srv = URL_) =>
  writeJsonFile(tmpStatePath("code-events-posted", spoolOf(tmp, scope, call, srv), { tmp }), { ts });
/** Claim the spool's lines for a flusher: the claims its job names. */
function claimed(tmp, jobs, spawn, events, { scope = SCOPE, call = CALL, now = Date.now() } = {}) {
  const before = jobs.length;
  appendEvents(scope, call, events, { tmp, now, spawn });
  assert.equal(jobs.length, before + 1, "a flusher was started");
  return jobs.at(-1);
}

test("tokens a read puts into the context: a 300 KB file under each client's cap", () => {
  const bytes = 300 * 1024;
  // Claude Code refuses a whole Read of over 256 KB with a short error; a
  // ranged one shows up to 25,000 tokens; a Bash output is cut at 30,000 characters.
  assert.equal(estimateTokensRead({ bytes, lineCount: 3000, cap: CLAUDE_CAPS.Read }), 100);
  assert.equal(estimateTokensRead({ bytes, lineCount: 3000, offset: 1, limit: 3000, cap: CLAUDE_CAPS.Read }), 25000);
  assert.equal(estimateTokensRead({ bytes, lineCount: 3000, offset: 1, limit: 300, cap: CLAUDE_CAPS.Read }), 7680);
  assert.equal(estimateTokensRead({ bytes, lineCount: 3000, cap: CLAUDE_CAPS.Bash }), 7500);
  // Codex documents no cap: bytes/4, up to the most the server takes.
  assert.equal(estimateTokensRead({ bytes, lineCount: 3000, cap: CODEX_CAPS.shell }), 76800);
  assert.equal(estimateTokensRead({ bytes: 4 * TOKENS_MAX + 4, lineCount: 1, cap: CODEX_CAPS.shell }), TOKENS_MAX);
  // Gemini CLI shows the first 2,000 lines of a read_file; OpenCode 2,000 lines and 50 KiB of a read.
  assert.equal(estimateTokensRead({ bytes, lineCount: 3000, cap: GEMINI_CAPS.read_file }), 51200);
  assert.equal(estimateTokensRead({ bytes, lineCount: 3000, offset: 2001, cap: GEMINI_CAPS.read_file }), 25600);
  assert.equal(estimateTokensRead({ bytes, lineCount: 3000, cap: OPENCODE_CAPS.read }), 12800);
  assert.equal(estimateTokensRead({ bytes, lineCount: 3000, offset: 1, limit: 100, cap: OPENCODE_CAPS.read }), 2560);
  // OpenCode cuts a shell command's output to 2,000 lines and 50 KiB too: a `cat` of the file,
  // and of an 18,000-byte file of 3,000 short lines, of which it shows 2,000.
  assert.equal(estimateTokensRead({ bytes, lineCount: 3000, cap: OPENCODE_CAPS.shell }), 12800);
  assert.equal(estimateTokensRead({ bytes: 18000, lineCount: 3000, cap: OPENCODE_CAPS.shell }), 3000);
  assert.equal(estimateTokensRead({ bytes: 0, lineCount: 0 }), 0);
});

test("tokens a read of a file too large to count puts into the context: the lines it shows, at its first bytes' line length", () => {
  // 5 MiB in lines of 80 bytes, as its first 64 KiB measured them: 65,536 lines.
  const bytes = 5 * 1024 * 1024;
  const huge = { bytes, lineCount: UNCOUNTED_LINES, lineBytes: 80 };
  // Gemini CLI shows 2,000 lines of a read_file, wherever it starts: its end is not known, so
  // a read near the 65,536 lines the sample gives, or past them, shows 2,000 too.
  assert.equal(estimateTokensRead({ ...huge, cap: GEMINI_CAPS.read_file }), 40000);
  assert.equal(estimateTokensRead({ ...huge, offset: 2001, cap: GEMINI_CAPS.read_file }), 40000);
  assert.equal(estimateTokensRead({ ...huge, offset: 65000, cap: GEMINI_CAPS.read_file }), 40000);
  assert.equal(estimateTokensRead({ ...huge, offset: 70000, cap: GEMINI_CAPS.read_file }), 40000);
  assert.equal(estimateTokensRead({ ...huge, offset: 70000, limit: 100, cap: CLAUDE_CAPS.Read }), 2000);
  assert.equal(estimateTokensRead({ ...huge, cap: OPENCODE_CAPS.read }), 12800);
  assert.equal(estimateTokensRead({ ...huge, offset: 1, limit: 100, cap: OPENCODE_CAPS.read }), 2000);
  // Claude Code refuses a whole Read of it; a ranged one shows the lines asked for, 2,000 without a limit.
  assert.equal(estimateTokensRead({ ...huge, cap: CLAUDE_CAPS.Read }), 100);
  assert.equal(estimateTokensRead({ ...huge, offset: 1, limit: 100, cap: CLAUDE_CAPS.Read }), 2000);
  assert.equal(estimateTokensRead({ ...huge, offset: 10, cap: CLAUDE_CAPS.Read }), 25000);
  // Codex's `sed -n 1,20p` shows 20 lines; its `cat`, the whole file.
  assert.equal(estimateTokensRead({ ...huge, offset: 1, limit: 20, cap: CODEX_CAPS.shell }), 400);
  assert.equal(estimateTokensRead({ ...huge, cap: CODEX_CAPS.shell }), bytes / 4);
  // A file with no newline in its first 64 KiB has lines of 64 KiB at least.
  const long = { bytes, lineCount: UNCOUNTED_LINES, lineBytes: 64 * 1024 };
  assert.equal(estimateTokensRead({ ...long, offset: 1, limit: 1, cap: CODEX_CAPS.shell }), 16384);
});

test("a spool line names its server, token, scope, session, client and the hook's version, and never the token", async () => {
  await inTmp(({ tmp, jobs, spawn }) => {
    const ev = event();
    postedAt(tmp, Date.now());
    appendEvents(SCOPE, CALL, [ev], { tmp, spawn });
    assert.deepEqual(jobs, []);
    const [line] = spoolLines(tmp);
    assert.deepEqual(Object.keys(line), [
      "v",
      "srv",
      "tid",
      "org",
      "namespace",
      "session_id",
      "client",
      "hook_version",
      "ev",
    ]);
    assert.deepEqual(
      { ...line, hook_version: "" },
      {
        v: 1,
        srv: URL_,
        tid: "t",
        org: "o",
        namespace: "code-x",
        session_id: "s1",
        client: "claude-code",
        hook_version: "",
        ev,
      },
    );
    assert.match(line.hook_version, /^\d+\.\d+\.\d+/);
    assert.equal(line.tid, "t", "the token's jti");
    assert.ok(!fs.readFileSync(path.join(tmp, named(tmp, SPOOL_RE)[0]), "utf8").includes(TOKEN));
    if (process.platform !== "win32") assert.equal(fs.statSync(spoolOf(tmp)).mode & 0o777, 0o600);
  });
});

test("nothing is kept with LOOM_SHUNT_REPORT off, without a token or its jti, for a session id the server would not store, or where tmp cannot be written", async () => {
  for (const env of [{ LOOM_SHUNT_REPORT: "off" }, { LOOM_API_KEY: undefined }, { LOOM_API_KEY: "t" }]) {
    await inTmp(({ tmp, jobs, spawn }) => {
      appendEvents(SCOPE, CALL, [event()], { tmp, spawn });
      assert.deepEqual([named(tmp, SPOOL_RE), jobs], [[], []], JSON.stringify(env));
    }, env);
  }
  await inTmp(({ tmp, jobs, spawn }) => {
    for (const session_id of ["", "a b", "x".repeat(129), "../s1"]) {
      appendEvents(SCOPE, { ...CALL, session_id }, [event()], { tmp, spawn });
    }
    assert.deepEqual([named(tmp, SPOOL_RE), jobs], [[], []]);
    // No throw: the verdict never waits on its events.
    appendEvents(SCOPE, CALL, [event()], { tmp: path.join(tmp, "missing", "dir"), spawn });
    assert.deepEqual(jobs, []);
  });
});

test("a spool is flushed at its first line, then at 20 lines or a minute after its last post", async () => {
  await inTmp(({ tmp, jobs, spawn }) => {
    const t0 = Date.now();
    appendEvents(SCOPE, CALL, [event(t0)], { tmp, now: t0, spawn });
    assert.equal(jobs.length, 1, "no post yet: the first line goes");
    for (let i = 1; i < FLUSH_LINES; i++) appendEvents(SCOPE, CALL, [event(t0)], { tmp, now: t0 + i, spawn });
    assert.equal(jobs.length, 1, "19 lines within the minute wait");
    appendEvents(SCOPE, CALL, [event(t0)], { tmp, now: t0 + FLUSH_LINES, spawn });
    assert.equal(jobs.length, 2, "the 20th line flushes");
    appendEvents(SCOPE, CALL, [event(t0)], { tmp, now: t0 + FLUSH_LINES + 1, spawn });
    assert.equal(jobs.length, 2);
    appendEvents(SCOPE, CALL, [event(t0)], { tmp, now: t0 + FLUSH_EVERY_MS + FLUSH_LINES, spawn });
    assert.equal(jobs.length, 3, "a minute after the last post");
    // Each flush claimed what the spool held: nothing is left in it.
    assert.deepEqual(named(tmp, SPOOL_RE), []);
    assert.deepEqual(
      jobs.map((claims) => claims.map((c) => fs.readFileSync(c, "utf8").split("\n").filter(Boolean).length)),
      [[1], [FLUSH_LINES], [2]],
    );
  });
});

test("past 2,000 lines a spool drops its oldest", async () => {
  await inTmp(({ tmp, jobs, spawn }) => {
    // A server that answers 404: nothing is flushed, so the spool only grows.
    writeJsonFile(tmpStatePath("code-events-n1", URL_, { tmp }), { ts: Date.now() });
    const now = Date.now();
    const events = Array.from({ length: SPOOL_MAX_LINES + 10 }, (_, i) => event(now + i));
    appendEvents(SCOPE, CALL, events.slice(0, SPOOL_MAX_LINES - 5), { tmp, now, spawn });
    appendEvents(SCOPE, CALL, events.slice(SPOOL_MAX_LINES - 5), { tmp, now, spawn });
    assert.deepEqual(jobs, []);
    assert.deepEqual(
      spoolLines(tmp).map((l) => l.ev.event_id),
      events.slice(10).map((e) => e.event_id),
    );
  });
});

test("while the server answers 404 nothing is flushed for an hour, and the lines wait in their spool", async () => {
  await inTmp(({ tmp, jobs, spawn }) => {
    writeJsonFile(tmpStatePath("code-events-n1", URL_, { tmp }), { ts: Date.now() });
    appendEvents(SCOPE, CALL, [event()], { tmp, spawn });
    // The session's end lists no spool, so a Stop reads none of them.
    const readdir = fs.readdirSync;
    const listed = [];
    fs.readdirSync = (dir, ...rest) => (listed.push(dir), readdir(dir, ...rest));
    try {
      assert.equal(flushSession("s1", { tmp, spawn }), false);
    } finally {
      fs.readdirSync = readdir;
    }
    assert.deepEqual(listed, []);
    assert.deepEqual(jobs, []);
    assert.equal(spoolLines(tmp).length, 1);
    // An hour later the marker is stale.
    assert.equal(flushSession("s1", { tmp, now: Date.now() + 61 * 60 * 1000, spawn }), true);
  });
});

test("the session's end flushes its own spools, and no other session's", async () => {
  await inTmp(({ tmp, jobs, spawn }) => {
    // Posted a moment ago: neither spool is due on its own.
    const now = Date.now();
    for (const session_id of ["s1", "s2"]) {
      postedAt(tmp, now, SCOPE, { ...CALL, session_id });
      appendEvents(SCOPE, { ...CALL, session_id }, [event(now)], { tmp, now, spawn });
    }
    assert.deepEqual(jobs, []);
    assert.equal(flushSession("s1", { tmp, spawn }), true);
    assert.equal(jobs.length, 1);
    const sessions = jobs[0].flatMap((c) =>
      fs
        .readFileSync(c, "utf8")
        .split("\n")
        .filter(Boolean)
        .map((l) => JSON.parse(l).session_id),
    );
    assert.deepEqual(sessions, ["s1"]);
    assert.deepEqual(
      spoolLines(tmp).map((l) => l.session_id),
      ["s2"],
    );
    assert.equal(flushSession("", { tmp, spawn }), false);
  });
});

test("each answer of code.hook_events settles a chunk: stored or refused is done, 404 and 401/403 wait, no answer is retried unchanged", async () => {
  const cases = [
    [200, { spool: 0, retry: 0, n1: false }],
    [422, { spool: 0, retry: 0, n1: false }],
    [404, { spool: 1, retry: 0, n1: true }],
    [401, { spool: 1, retry: 0, n1: false }],
    [403, { spool: 1, retry: 0, n1: false }],
    [0, { spool: 0, retry: 1, n1: false }],
    [408, { spool: 0, retry: 1, n1: false }],
    [429, { spool: 0, retry: 1, n1: false }],
    [503, { spool: 0, retry: 1, n1: false }],
  ];
  for (const [status, left] of cases) {
    await inTmp(async ({ tmp, jobs, spawn }) => {
      const claims = claimed(tmp, jobs, spawn, [event()]);
      const raw = fs.readFileSync(claims[0], "utf8");
      const { posts, post } = server(status);
      await postClaims(claims, { tmp, post });
      assert.equal(posts.length, 1, String(status));
      assert.deepEqual(Object.keys(posts[0]), ["org", "namespace", "session_id", "client", "hook_version", "events"]);
      assert.equal(fs.existsSync(claims[0]), false, `${status}: the claim is removed`);
      const retries = named(tmp, RETRY_RE);
      assert.deepEqual(
        {
          spool: spoolLines(tmp).length,
          retry: retries.length,
          n1: fs.existsSync(tmpStatePath("code-events-n1", URL_, { tmp })),
        },
        left,
        String(status),
      );
      // A retry file holds the chunk's own bytes: the server may have stored them.
      if (retries.length) assert.equal(fs.readFileSync(path.join(tmp, retries[0]), "utf8"), raw);
    });
  }
});

test("a flush posts the retry files first, each as the chunk it holds; one that fails again stays", async () => {
  await inTmp(async ({ tmp, jobs, spawn }) => {
    const first = claimed(tmp, jobs, spawn, [event()]);
    await postClaims(first, { tmp, post: server(503).post });
    const [retry] = named(tmp, RETRY_RE);
    const raw = fs.readFileSync(path.join(tmp, retry), "utf8");
    await postClaims([], { tmp, post: server(0).post });
    assert.equal(fs.readFileSync(path.join(tmp, retry), "utf8"), raw, "a failed retry stays as it is");
    const next = claimed(tmp, jobs, spawn, [event()], { now: Date.now() + FLUSH_EVERY_MS });
    const { posts, post } = server(200);
    await postClaims(next, { tmp, post });
    assert.equal(posts.length, 2);
    assert.deepEqual(
      posts[0].events.map((e) => e.event_id),
      raw
        .split("\n")
        .filter(Boolean)
        .map((l) => JSON.parse(l).ev.event_id),
      "the retry goes first, unchanged",
    );
    assert.deepEqual(named(tmp, RETRY_RE), []);
  });
});

/** A retry file in `tmp` of `lines` lines of SCOPE and CALL that token id
 *  `tid` judged, written `ageMs` ago: its events. */
function retryFile(tmp, ageMs, { lines = 1, tid = "t" } = {}) {
  const events = Array.from({ length: lines }, () => event());
  const text = events.map(
    (ev) => `${JSON.stringify({ v: 1, srv: URL_, tid, ...SCOPE, ...CALL, hook_version: "1.0.0", ev })}\n`,
  );
  const file = path.join(tmp, `loom-code-events-retry-${events[0].event_id.slice(4)}.jsonl`);
  fs.writeFileSync(file, text.join(""), { mode: 0o600 });
  const at = (Date.now() - ageMs) / 1000;
  fs.utimesSync(file, at, at);
  return events;
}

const postedIds = (posts) => posts.flatMap((p) => p.events.map((e) => e.event_id));

test("of two flushers at once, each spool line and each retry file is posted by one", async () => {
  await inTmp(async ({ tmp, jobs, spawn }) => {
    const [retried] = retryFile(tmp, 1000);
    const now = Date.now();
    const lines = ["s1", "s2"].map((session_id) => {
      const ev = event(now);
      postedAt(tmp, now, SCOPE, { ...CALL, session_id });
      appendEvents(SCOPE, { ...CALL, session_id }, [ev], { tmp, now, spawn });
      return ev;
    });
    assert.equal(flushSession("s1", { tmp, spawn }), true);
    assert.equal(flushSession("s1", { tmp, spawn }), false, "the spool is claimed once");
    assert.equal(flushSession("s2", { tmp, spawn }), true);
    const posts = [];
    const post = async (op, body) => {
      await new Promise((r) => setTimeout(r, 20));
      posts.push(body);
      return { status: 200, body: {} };
    };
    await Promise.all(jobs.map((claims) => postClaims(claims, { tmp, post })));
    assert.deepEqual(postedIds(posts).sort(), [retried, ...lines].map((e) => e.event_id).sort());
    assert.deepEqual(named(tmp, RETRY_RE), []);
  });
});

test("a flush stops at the first post that fails, oldest retry first; its claims go back to their spools", async () => {
  for (const status of [0, 503]) {
    await inTmp(async ({ tmp, jobs, spawn }) => {
      const [oldest] = retryFile(tmp, 2000);
      retryFile(tmp, 1000);
      const claims = claimed(tmp, jobs, spawn, [event()]);
      const { posts, post } = server(status);
      await postClaims(claims, { tmp, post });
      assert.deepEqual(postedIds(posts), [oldest.event_id], `${status}: one post to the failing server`);
      assert.equal(named(tmp, RETRY_RE).length, 2, `${status}: the retry files stay`);
      assert.equal(fs.existsSync(claims[0]), false);
      assert.equal(spoolLines(tmp).length, 1, `${status}: the claim's line is back in its spool, never posted`);
    });
  }
});

test("a 404 stops the flush at its first post: every line it claimed waits in its spool, and the later retry files stay", async () => {
  const ids = (events) => events.map((e) => e.event_id).sort();
  for (const retries of [0, 2]) {
    await inTmp(async ({ tmp, jobs, spawn }) => {
      const [oldest, newer] = Array.from({ length: retries }, (_, i) => retryFile(tmp, (2 - i) * 1000));
      // Two chunks: without a retry file the first is posted, and the second is not.
      const events = Array.from({ length: CHUNK_EVENTS + 50 }, () => event());
      const claims = claimed(tmp, jobs, spawn, events);
      const { posts, post } = server(404);
      await postClaims(claims, { tmp, post });
      assert.deepEqual(
        postedIds(posts),
        (oldest ?? events.slice(0, CHUNK_EVENTS)).map((e) => e.event_id),
      );
      assert.equal(fs.existsSync(claims[0]), false);
      assert.deepEqual(
        ids(linesOf(tmp, RETRY_RE).map((l) => l.ev)),
        ids(newer ?? []),
        `${retries}: the next file is not taken`,
      );
      assert.deepEqual(ids(spoolLines(tmp).map((l) => l.ev)), ids([...(oldest ?? []), ...events]));
    });
  }
});

test("an outage leaves one retry file however many flushes it sees, and every line waits in it or a spool", async () => {
  await inTmp(async ({ tmp, jobs, spawn }) => {
    const { posts, post } = server(503);
    const sent = [];
    for (let i = 0; i < 3; i++) {
      // Two chunks each: the first flush posts one and keeps it to retry, the next ones post only that.
      const events = Array.from({ length: CHUNK_EVENTS + 50 }, () => event());
      sent.push(...events);
      await postClaims(claimed(tmp, jobs, spawn, events), { tmp, post });
    }
    assert.equal(posts.length, 3, "one post per flush");
    assert.equal(named(tmp, RETRY_RE).length, 1);
    assert.deepEqual(
      [...linesOf(tmp, RETRY_RE), ...spoolLines(tmp)].map((l) => l.ev.event_id).sort(),
      sent.map((e) => e.event_id).sort(),
    );
  });
});

test("a user's retry files hold at most 2,000 lines: past that the oldest files go", async () => {
  await inTmp(async ({ tmp, jobs, spawn }) => {
    // Eleven chunks of 200 lines another token judged: this flush leaves them for it.
    const files = Array.from({ length: 11 }, (_, i) =>
      retryFile(tmp, (20 - i) * 1000, { lines: CHUNK_EVENTS, tid: "other" }),
    );
    const failed = event();
    const { posts, post } = server(503);
    await postClaims(claimed(tmp, jobs, spawn, [failed]), { tmp, post });
    assert.deepEqual(postedIds(posts), [failed.event_id]);
    const left = linesOf(tmp, RETRY_RE).map((l) => l.ev.event_id);
    // The chunk that just failed and the nine newest files: 1,801 lines. The two oldest went.
    assert.equal(left.length, 1 + 9 * CHUNK_EVENTS);
    assert.ok(left.includes(failed.event_id));
    for (const evs of files.slice(0, 2)) assert.ok(!left.includes(evs[0].event_id));
    for (const evs of files.slice(2)) assert.ok(evs.every((ev) => left.includes(ev.event_id)));
  });
});

test("a flush drops lines older than seven days, posts each scope apart in chunks of 200, and leaves another identity's lines for it", async () => {
  await inTmp(async ({ tmp, jobs, spawn }) => {
    const now = Date.now();
    const other = { org: "o", namespace: "code-y" };
    for (const scope of [SCOPE, other]) postedAt(tmp, now, scope);
    const many = Array.from({ length: CHUNK_EVENTS * 2 + 50 }, () => event(now));
    // Past 20 lines the spool is due: written in one append, it is claimed whole.
    appendEvents(SCOPE, CALL, [event(now - MAX_AGE_MS - 1000), ...many], { tmp, now, spawn });
    appendEvents(other, CALL, [event(now)], { tmp, now, spawn });
    // A line another token judged: posted only by that token.
    const spool = spoolOf(tmp, other);
    const foreign = JSON.stringify({ ...JSON.parse(fs.readFileSync(spool, "utf8")), tid: "other" });
    fs.appendFileSync(spool, `${foreign}\n`);
    assert.equal(flushSession("s1", { tmp, now, spawn }), true);
    assert.equal(jobs.length, 2);
    const { posts, post } = server(200);
    await postClaims(jobs.flat(), { tmp, now, post });
    assert.deepEqual(
      posts.map((p) => [p.namespace, p.events.length]),
      [
        ["code-x", CHUNK_EVENTS],
        ["code-x", CHUNK_EVENTS],
        ["code-x", 50],
        ["code-y", 1],
      ],
    );
    assert.deepEqual(
      spoolLines(tmp).map((l) => [l.namespace, l.tid]),
      [["code-y", "other"]],
      "the other token's line is back in its spool",
    );
  });
});

test("a flusher reads only claims of its own tmp", async () => {
  await inTmp(async ({ tmp }) => {
    const elsewhere = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-events-other-")));
    try {
      const line = JSON.stringify({ v: 1, srv: URL_, tid: "t", org: "o", namespace: "code-x", ev: event() });
      const outside = path.join(elsewhere, "loom-code-events-claim-0123456789ab.events.jsonl");
      const misnamed = path.join(tmp, "victim.jsonl");
      for (const f of [outside, misnamed]) fs.writeFileSync(f, `${line}\n`, { mode: 0o600 });
      const { posts, post } = server(200);
      await postClaims([outside, misnamed], { tmp, post });
      assert.deepEqual(posts, []);
      assert.ok(fs.existsSync(outside) && fs.existsSync(misnamed));
    } finally {
      fs.rmSync(elsewhere, { recursive: true, force: true });
    }
  });
});

test("the idle sweep: at most once per ten minutes, it drops week-old files, flushes idle spools and takes over lost claims", async () => {
  await inTmp(({ tmp, jobs, spawn }) => {
    const now = Date.now();
    const sweepMarker = tmpStatePath("code-events-sweep", process.getuid?.() ?? "", { tmp });
    // A spool posted a moment ago, so not due on its own.
    postedAt(tmp, now);
    appendEvents(SCOPE, CALL, [event(now)], { tmp, now, spawn });
    assert.equal(sweepIdleSpools({ tmp, now, spawn }), false, "not idle yet");
    assert.equal(sweepIdleSpools({ tmp, now: now + 1000, idleMs: 0, spawn }), false, "the last sweep was a second ago");
    // The file times are a moment past `now`: a second more is ten minutes after them.
    const idle = now + IDLE_MS + 1000;
    fs.rmSync(sweepMarker);
    assert.equal(sweepIdleSpools({ tmp, now: idle, spawn }), true, "idle for ten minutes");
    assert.equal(jobs.length, 1);
    // The flusher never ran: ten minutes after the claim was taken, it is taken over.
    fs.rmSync(sweepMarker);
    assert.equal(sweepIdleSpools({ tmp, now: Date.now() + IDLE_MS + 1000, spawn }), true);
    assert.equal(jobs.length, 2);
    assert.notEqual(jobs[1][0], jobs[0][0]);
    // A week later every line is too old to post: the files go.
    fs.rmSync(sweepMarker);
    assert.equal(sweepIdleSpools({ tmp, now: Date.now() + MAX_AGE_MS + 1000, spawn }), false);
    assert.deepEqual(
      fs.readdirSync(tmp).filter((n) => /^loom-code-events-(?!sweep-|job-)/.test(n)),
      [],
    );
  });
});

test("the idle sweep never throws: with an unresolvable server it drops week-old files and starts no flusher", async () => {
  await inTmp(
    ({ tmp, jobs, spawn }) => {
      const line = (ev, session_id) =>
        `${JSON.stringify({ v: 1, srv: URL_, tid: "t", ...SCOPE, ...CALL, session_id, hook_version: "1.0.0", ev })}\n`;
      const idle = spoolOf(tmp);
      const old = spoolOf(tmp, SCOPE, { ...CALL, session_id: "s2" });
      fs.writeFileSync(idle, line(event(), "s1"), { mode: 0o600 });
      fs.writeFileSync(old, line(event(Date.now() - MAX_AGE_MS - 1000), "s2"), { mode: 0o600 });
      assert.throws(() => resolveServerUrl(), EndpointError);
      assert.equal(sweepIdleSpools({ tmp, now: Date.now() + 1000, idleMs: 0, spawn }), false);
      assert.deepEqual(jobs, []);
      assert.ok(fs.existsSync(idle), "the idle spool waits");
      assert.equal(fs.existsSync(old), false, "the week-old spool went");
    },
    // Under Claude Code an origin-only server_url is no MCP endpoint.
    { CLAUDE_PLUGIN_OPTION_SERVER_URL: URL_ },
  );
});

/** startInlineFlush of a copy of lib/code-events.mjs of its own, so the
 *  other tests keep the detached flusher: {events, dispose, tick}, `tick` the
 *  minute's flush, which the test runs in the interval's place. It flushes
 *  again when the process runs out of work. */
async function inProcess(t, copy) {
  const events = await import(`../lib/code-events.mjs?${copy}`);
  let unref = 0;
  const every = t.mock.method(globalThis, "setInterval", () => ({ unref: () => void unref++ }));
  const once = t.mock.method(process, "once", () => process);
  const dispose = events.startInlineFlush();
  every.mock.restore();
  once.mock.restore();
  assert.deepEqual(
    every.mock.calls.map((c) => c.arguments[1]),
    [FLUSH_EVERY_MS],
  );
  assert.equal(unref, 1, "the minute's timer never holds the process");
  assert.deepEqual(
    once.mock.calls.map((c) => c.arguments),
    [["beforeExit", dispose]],
  );
  assert.equal(events.startInlineFlush(), dispose, "once per process");
  return { events, dispose, tick: every.mock.calls[0].arguments[0] };
}

/** The hook-call headers of the requests `server` saw: none for a post that is the flusher's. */
const callHeaders = (server) =>
  server.seen.flatMap(({ headers }) =>
    ["x-loom-conversation-id", "x-loom-tool-call-id", "x-loom-hook-event", "x-loom-repo"].filter((h) => h in headers),
  );

test("in process, each minute posts the spools that are due, the dispose all the others, and nothing while the code plane is off", async (t) => {
  const server = await stub({ "/v1/code.hook_events": { accepted: 1 } });
  try {
    await inTmp(
      async ({ tmp }) => {
        const { events, dispose, tick } = await inProcess(t, "in-process");
        const at = (session_id) => ({ ...CALL, session_id });
        const sessions = () => server.seen.map((s) => s.body.session_id);
        // A call judged in this process, in the loom-client.mjs the copy shares: no post names it.
        attributeHook({ session_id: "s9", tool_use_id: "t9", hook_event_name: "PreToolUse", cwd: process.cwd() });
        // s1 was posted a second before s2: a minute after s2's post only s1 is due.
        const now = Date.now();
        postedAt(tmp, now - 1000, SCOPE, at("s1"), server.url);
        postedAt(tmp, now, SCOPE, at("s2"), server.url);
        for (const session_id of ["s1", "s2"]) events.appendEvents(SCOPE, at(session_id), [event(now)], { tmp, now });
        assert.equal(named(tmp, SPOOL_RE).length, 2);
        const clock = t.mock.method(Date, "now", () => now + FLUSH_EVERY_MS - 1);
        tick();
        clock.mock.restore();
        for (let i = 0; i < 100 && !sessions().length; i++) await new Promise((r) => setTimeout(r, 50));
        assert.deepEqual(sessions(), ["s1"]);
        assert.ok(fs.existsSync(spoolOf(tmp, SCOPE, at("s2"), server.url)));
        await dispose();
        assert.deepEqual(sessions(), ["s1", "s2"]);
        assert.deepEqual(named(tmp, SPOOL_RE), []);
        assert.deepEqual(callHeaders(server), []);
        assert.deepEqual(
          server.seen.map((s) => s.headers["x-loom-hook-name"]),
          ["loom-code-events-flush", "loom-code-events-flush"],
        );
        // With the code plane off a due spool is claimed and posted by no one: the claim waits for a later sweep.
        await withEnv({ LOOM_MODE: "memory" }, async () => {
          events.appendEvents(SCOPE, at("s3"), [event()], { tmp });
          await dispose();
        });
        assert.deepEqual(sessions(), ["s1", "s2"]);
        assert.deepEqual(
          linesOf(tmp, CLAIM_RE).map((l) => l.session_id),
          ["s3"],
        );
      },
      { LOOM_BASE_URL: server.url },
    );
  } finally {
    server.close();
  }
});

test("in process, a dispose leaves the minute's flush running for a host that sets the hook up again", async (t) => {
  const server = await stub({ "/v1/code.hook_events": { accepted: 1 } });
  try {
    await inTmp(
      async ({ tmp }) => {
        const { events, dispose, tick } = await inProcess(t, "set-up-again");
        await dispose();
        assert.equal(events.startInlineFlush(), dispose);
        const now = Date.now();
        postedAt(tmp, now, SCOPE, CALL, server.url);
        events.appendEvents(SCOPE, CALL, [event(now)], { tmp, now });
        const clock = t.mock.method(Date, "now", () => now + FLUSH_EVERY_MS);
        tick();
        clock.mock.restore();
        for (let i = 0; i < 100 && !server.seen.length; i++) await new Promise((r) => setTimeout(r, 50));
        assert.deepEqual(
          server.seen.map((s) => s.body.session_id),
          ["s1"],
        );
      },
      { LOOM_BASE_URL: server.url },
    );
  } finally {
    server.close();
  }
});

test("in process, every flush post waits at most 2 s: a server that never answers holds the dispose for a minute's flush still running and for its own", async (t) => {
  const asked = [];
  const silent = http.createServer((req) => void asked.push(req.url));
  await new Promise((r) => silent.listen(0, "127.0.0.1", r));
  const url = `http://127.0.0.1:${silent.address().port}`;
  try {
    await inTmp(
      async ({ tmp }) => {
        const { events, dispose, tick } = await inProcess(t, "silent");
        const at = (session_id) => ({ ...CALL, session_id });
        // s0 was posted a second before the others: a minute after theirs only s0 is due.
        const now = Date.now();
        for (const session_id of ["s0", "s1", "s2"]) {
          postedAt(tmp, session_id === "s0" ? now - 1000 : now, SCOPE, at(session_id), url);
          events.appendEvents(SCOPE, at(session_id), [event(now)], { tmp, now });
        }
        assert.equal(named(tmp, SPOOL_RE).length, 3);
        const started = Date.now();
        const clock = t.mock.method(Date, "now", () => now + FLUSH_EVERY_MS - 1);
        tick();
        clock.mock.restore();
        // The host disposes the hook while the minute's post of s0 waits.
        await dispose();
        // That post, then the dispose's first, of s0's retry file: 2 s each, where the minute's waited 10 s.
        const took = Date.now() - started;
        assert.ok(took < 6000, String(took));
        assert.deepEqual(asked, ["/v1/code.hook_events", "/v1/code.hook_events"]);
        // s0's chunk waits in its retry file, and the other spools' lines are back in their spools.
        assert.deepEqual(
          linesOf(tmp, RETRY_RE).map((l) => l.session_id),
          ["s0"],
        );
        assert.deepEqual(
          spoolLines(tmp)
            .map((l) => l.session_id)
            .sort(),
          ["s1", "s2"],
        );
      },
      { LOOM_BASE_URL: url },
    );
  } finally {
    silent.closeAllConnections();
    silent.close();
  }
});

test("in process, the minute's flush and the dispose throw nothing when the server cannot be resolved, and the spool waits", async (t) => {
  await inTmp(async ({ tmp }) => {
    const { events, dispose, tick } = await inProcess(t, "unresolvable");
    postedAt(tmp, Date.now());
    events.appendEvents(SCOPE, CALL, [event()], { tmp });
    assert.ok(fs.existsSync(spoolOf(tmp)));
    // Under Claude Code an origin-only server_url is no MCP endpoint.
    await withEnv({ CLAUDE_PLUGIN_OPTION_SERVER_URL: URL_ }, async () => {
      assert.throws(() => resolveServerUrl(), EndpointError);
      assert.doesNotThrow(tick);
      await dispose();
    });
    assert.equal(spoolLines(tmp).length, 1);
  });
});
