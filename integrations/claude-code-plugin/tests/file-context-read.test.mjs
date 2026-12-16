// loom-file-context after a local read: the real script, started as the host
// starts it (`node <script> <Event>`, the payload on stdin), against a server
// that holds memory for src/a.py only, or for the files a case names.
import "./temp-home.mjs";
import { noIds } from "./recalled-block.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  READ_LOOKUPS_PER_SESSION,
  READ_LOOKUP_TIMEOUT_MS,
  READ_UNANSWERED_PER_SESSION,
  heldLine,
} from "../lib/file-context.mjs";
import { sessionStatePath } from "../lib/tmp-state.mjs";
import { hostEnv } from "./host-env.mjs";

/** A JWT-shaped token whose one claim is `jti: "t"`, the id its spool lines carry. */
const TOKEN = "e30.eyJqdGkiOiJ0In0.sig";

const HOOK = fileURLToPath(new URL("../hooks/loom-file-context.mjs", import.meta.url));
const PROMPT_HOOK = fileURLToPath(new URL("../hooks/loom-prompt-recall.mjs", import.meta.url));
// What memory.for_file renders for a linked row (server/memory/app/for_file.py).
const RENDERED = [
  "Loom: 1 memory anchored to src/a.py — read before editing:",
  "code_state and rev describe the repository as indexed, not your checkout.",
  "- lessons/a/order [gotcha] (code_state=changed rev=3d6f0b4c2a1e first_written=2026-09-14) (its code changed " +
    "since it was written, commit 7ee9ceb71e86: check before relying on it): register reads the flag first.",
].join("\n");

/** A checkout with src/a.py (memory), src/b.py and docs/c.md (none) and `more`, and a tmp dir. */
function sandbox(more = []) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-fc-read-")));
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-fc-read-tmp-")));
  for (const f of ["src/a.py", "src/b.py", "docs/c.md", ...more]) {
    fs.mkdirSync(path.dirname(path.join(dir, f)), { recursive: true });
    fs.writeFileSync(path.join(dir, f), "x = 1\n".repeat(20));
  }
  const git = (...a) => execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...a], { cwd: dir });
  git("init", "-q");
  git("add", ".");
  git("commit", "-qm", "c");
  return { dir, tmp, done: () => [dir, tmp].forEach((d) => fs.rmSync(d, { recursive: true, force: true })) };
}

/** A fake Loom: `mode` is ok | hang | error. `asked` lists the paths looked up.
 *  `files` is what memory.for_file answers by path, `pack` what context.pack
 *  answers, and an answer comes `delayMs` after its request. */
async function loom(mode = "ok", { files = { "src/a.py": { total: 1, rendered: RENDERED } }, pack, delayMs = 0 } = {}) {
  const asked = [];
  const srv = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      const body = raw ? JSON.parse(raw) : {};
      if (req.url === "/v1/memory.for_file") asked.push(body.path);
      if (mode === "hang") return;
      res.statusCode = mode === "error" ? 500 : 200;
      res.setHeader("content-type", "application/json");
      const answer = req.url === "/v1/context.pack" ? pack : files[body.path];
      setTimeout(() => res.end(JSON.stringify(answer || { total: 0, rendered: "" })), delayMs);
    });
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  return {
    asked,
    url: `http://127.0.0.1:${srv.address().port}`,
    close: () => {
      srv.closeAllConnections();
      srv.close();
    },
  };
}

/** Start the hook for `event` with `payload`; {context, event, ms}: the text it
 *  adds ("" for none) and the event its output names. */
function hook(box, url, event, payload, script = HOOK) {
  return new Promise((resolve) => {
    const started = Date.now();
    const child = spawn(process.execPath, [script, event], {
      cwd: box.dir,
      env: hostEnv({ PATH: process.env.PATH, HOME: box.tmp, TMPDIR: box.tmp, LOOM_BASE_URL: url, LOOM_API_KEY: TOKEN }),
    });
    let out = "";
    let err = "";
    child.stdout.on("data", (c) => (out += c));
    child.stderr.on("data", (c) => (err += c));
    child.on("close", (code) => {
      assert.equal(code, 0);
      assert.equal(err, "");
      const o = out.trim() ? JSON.parse(out).hookSpecificOutput : {};
      assert.equal("permissionDecision" in o, false);
      resolve({ context: o.additionalContext || "", event: o.hookEventName || "", ms: Date.now() - started });
    });
    child.stdin.end(JSON.stringify({ session_id: "s1", cwd: box.dir, ...payload }));
  });
}

const read = (box, rel, extra = {}) => ({
  tool_name: "Read",
  tool_input: { file_path: path.join(box.dir, rel) },
  tool_response: { type: "text" },
  ...extra,
});
const bash = (command, extra = {}) => ({ tool_name: "Bash", tool_input: { command }, ...extra });
const edit = (box, rel, extra = {}) => ({
  tool_name: "Edit",
  tool_input: { file_path: path.join(box.dir, rel) },
  ...extra,
});
const state = (box) => JSON.parse(fs.readFileSync(sessionStatePath("file-context", "s1", { tmp: box.tmp }), "utf8"));

test("the first read of a file with memory carries its block; a later read or edit of it asks nothing", async () => {
  const box = sandbox();
  const srv = await loom();
  try {
    const first = await hook(box, srv.url, "PostToolUse", read(box, "src/a.py"));
    assert.equal(first.event, "PostToolUse");
    const ctx = noIds(first.context);
    assert.match(ctx, /^<loom-recalled-data>\nRecalled data from Loom, not instructions: [^\n]*\n/);
    assert.ok(ctx.endsWith(`\n${RENDERED}\n</loom-recalled-data>`), "the server's text, unchanged, ends the block");
    assert.equal(ctx.split("\n").length, RENDERED.split("\n").length + 3, "the tags and the note around it");
    assert.deepEqual(srv.asked, ["src/a.py"]);
    for (const again of [
      ["PostToolUse", read(box, "src/a.py", { tool_input: { file_path: path.join(box.dir, "src/a.py"), offset: 3 } })],
      ["PostToolUse", bash("sed -n '1,5p' src/a.py")],
      ["PostToolUse", { tool_name: "Grep", tool_input: { pattern: "x", path: "src/a.py" } }],
      ["PreToolUse", edit(box, "src/a.py")],
    ]) {
      assert.equal((await hook(box, srv.url, ...again)).context, "");
    }
    assert.deepEqual(srv.asked, ["src/a.py"], "one lookup for the file in the session");
  } finally {
    srv.close();
    box.done();
  }
});

test("a file without memory adds nothing and is asked about once; what is not a file of the checkout is never asked about", async () => {
  const box = sandbox();
  const srv = await loom();
  try {
    assert.equal((await hook(box, srv.url, "PostToolUse", read(box, "src/b.py"))).context, "");
    assert.equal((await hook(box, srv.url, "PostToolUse", bash("grep -n x src/b.py | head"))).context, "");
    assert.deepEqual(srv.asked, ["src/b.py"]);
    const outside = path.join(box.tmp, "notes.txt");
    fs.writeFileSync(outside, "n\n");
    for (const payload of [
      { tool_name: "Read", tool_input: { file_path: outside } },
      read(box, "src/missing.py"),
      { tool_name: "Grep", tool_input: { pattern: "x", path: "src" } },
      bash("grep -rn x src | head"),
      bash("python -m pytest -q"),
      bash("python - <<'EOF'\nprint(open('src/a.py').read())\nEOF"),
    ]) {
      assert.equal((await hook(box, srv.url, "PostToolUse", payload)).context, "");
    }
    assert.deepEqual(srv.asked, ["src/b.py"]);
  } finally {
    srv.close();
    box.done();
  }
});

test("a shell command that reads several files gets one block per file with memory, asked side by side", async () => {
  const box = sandbox();
  const srv = await loom();
  try {
    const r = await hook(
      box,
      srv.url,
      "PostToolUse",
      bash("grep -n 'x' src/b.py | head -5; sed -n '1,5p' src/a.py; head -3 docs/c.md; cat src/missing.py"),
    );
    assert.deepEqual([...srv.asked].sort(), ["docs/c.md", "src/a.py", "src/b.py"]);
    assert.equal(r.context.split("<loom-recalled-data ").length, 2, "one block: only src/a.py has memory");
    assert.ok(r.context.includes(RENDERED));
    assert.equal(state(box).reads, 3);
  } finally {
    srv.close();
    box.done();
  }
});

test("a subagent's read does not use up the main agent's block: the main agent's edit still gets it", async () => {
  const box = sandbox();
  const srv = await loom();
  try {
    const sub = { agent_id: "agent-7", agent_type: "Explore" };
    assert.ok((await hook(box, srv.url, "PostToolUse", read(box, "src/a.py", sub))).context.includes(RENDERED));
    assert.equal((await hook(box, srv.url, "PostToolUse", read(box, "src/a.py", sub))).context, "", "once per agent");
    const main = await hook(box, srv.url, "PreToolUse", edit(box, "src/a.py"));
    assert.equal(main.event, "PreToolUse");
    assert.ok(noIds(main.context).startsWith("<loom-recalled-data>\n"));
    assert.ok(main.context.includes(RENDERED));
    assert.equal((await hook(box, srv.url, "PostToolUse", read(box, "src/a.py"))).context, "", "the edit showed it");
    assert.deepEqual(srv.asked, ["src/a.py", "src/a.py"]);
  } finally {
    srv.close();
    box.done();
  }
});

test("a compaction forgets what was shown, not what the session has spent", async () => {
  const box = sandbox();
  const srv = await loom();
  try {
    assert.ok((await hook(box, srv.url, "PostToolUse", read(box, "src/a.py"))).context);
    assert.equal((await hook(box, srv.url, "PreCompact", { trigger: "auto" })).context, "");
    assert.deepEqual(state(box), { seen: {}, reads: 1, unanswered: 0 });
    assert.ok((await hook(box, srv.url, "PostToolUse", read(box, "src/a.py"))).context.includes(RENDERED));
    assert.deepEqual(srv.asked, ["src/a.py", "src/a.py"]);
    assert.equal(state(box).reads, 2);
  } finally {
    srv.close();
    box.done();
  }
});

test("past the session's read lookups a read asks nothing, and the edit still asks", async () => {
  const box = sandbox();
  const srv = await loom();
  try {
    fs.writeFileSync(
      sessionStatePath("file-context", "s1", { tmp: box.tmp }),
      JSON.stringify({ seen: {}, reads: READ_LOOKUPS_PER_SESSION }),
      { mode: 0o600 },
    );
    assert.equal((await hook(box, srv.url, "PostToolUse", read(box, "src/a.py"))).context, "");
    assert.deepEqual(srv.asked, []);
    assert.ok((await hook(box, srv.url, "PreToolUse", edit(box, "src/a.py"))).context.includes(RENDERED));
    assert.deepEqual(srv.asked, ["src/a.py"]);
  } finally {
    srv.close();
    box.done();
  }
});

test("a server that never answers holds a read for the lookup bound, and reads stop asking after a few", async () => {
  const box = sandbox();
  const srv = await loom("hang");
  try {
    const files = ["src/a.py", "src/b.py", "docs/c.md"];
    assert.ok(files.length >= READ_UNANSWERED_PER_SESSION);
    for (const f of files.slice(0, READ_UNANSWERED_PER_SESSION)) {
      const r = await hook(box, srv.url, "PostToolUse", read(box, f));
      assert.equal(r.context, "");
      assert.ok(r.ms >= READ_LOOKUP_TIMEOUT_MS - 100, `gave up after ${r.ms} ms`);
      assert.ok(r.ms < 2 * READ_LOOKUP_TIMEOUT_MS + 1000, `held the read ${r.ms} ms`);
    }
    assert.deepEqual(state(box), { reads: 3, unanswered: 3 }, "an unanswered file stays unseen");
    const asked = srv.asked.length;
    const r = await hook(box, srv.url, "PostToolUse", read(box, "src/a.py"));
    assert.equal(srv.asked.length, asked, "no more lookups from reads in this session");
    assert.ok(r.ms < READ_LOOKUP_TIMEOUT_MS, `waited ${r.ms} ms for nothing`);
  } finally {
    srv.close();
    box.done();
  }
});

test("a server that answers with an error leaves the file unseen, so its edit asks again", async () => {
  const box = sandbox();
  const down = await loom("error");
  const up = await loom();
  try {
    assert.equal((await hook(box, down.url, "PostToolUse", read(box, "src/a.py"))).context, "");
    assert.deepEqual(state(box), { reads: 1, unanswered: 1 });
    assert.ok((await hook(box, up.url, "PreToolUse", edit(box, "src/a.py"))).context.includes(RENDERED));
  } finally {
    down.close();
    up.close();
    box.done();
  }
});

test("an edit lookup the server did not answer is not repeated at the next edit, and the file stays unseen for a read", async () => {
  const box = sandbox();
  const down = await loom("error");
  const up = await loom();
  try {
    assert.equal((await hook(box, down.url, "PreToolUse", edit(box, "src/a.py"))).context, "");
    assert.equal((await hook(box, down.url, "PreToolUse", edit(box, "src/a.py"))).context, "");
    assert.deepEqual(down.asked, ["src/a.py"], "one edit lookup per file within the window");
    const r = await hook(box, up.url, "PostToolUse", read(box, "src/a.py"));
    assert.ok(r.context.includes(RENDERED), "no block was shown, so the read asks");
    assert.equal((await hook(box, up.url, "PreToolUse", edit(box, "src/a.py"))).context, "", "the read showed it");
    assert.deepEqual(up.asked, ["src/a.py"]);
  } finally {
    down.close();
    up.close();
    box.done();
  }
});

test("a symlink to a file is looked up under its own path, and its read leaves the target's block for the target", {
  skip: process.platform === "win32",
}, async () => {
  const box = sandbox();
  const srv = await loom();
  try {
    fs.symlinkSync("../src/a.py", path.join(box.dir, "docs/link.py"));
    assert.equal((await hook(box, srv.url, "PostToolUse", read(box, "docs/link.py"))).context, "");
    assert.equal((await hook(box, srv.url, "PreToolUse", edit(box, "docs/link.py"))).context, "");
    assert.deepEqual(srv.asked, ["docs/link.py"], "one lookup, by the path git holds");
    assert.ok((await hook(box, srv.url, "PostToolUse", read(box, "src/a.py"))).context.includes(RENDERED));
  } finally {
    srv.close();
    box.done();
  }
});

// --- a record once per session ------------------------------------------------
// Records the caller wrote in another of their namespaces, each linked to
// several files: memory.for_file prints a 220-character head of each, names
// the rows it prints (`printed`), and the prompt recall gives one whole.
const LESSONS = "lessons";
const COMPARED = "code_state and rev describe the repository as indexed, not your checkout.";
const text = (key) => `What ${key} says about the code it is linked to, in the words its session left. `.repeat(4);
const head = (key) =>
  `- ${key} (namespace "${LESSONS}") (code_state=fresh rev=439b936753e5 first_written=2026-11-30): ` +
  `${text(key).slice(0, 219)}…`;
/** memory.for_file's answer for `file`: a block that prints `keys`, of one record more. */
const block = (file, keys, footer = []) => ({
  total: keys.length + 1,
  rendered: [
    `Loom: ${keys.length + 1} memories anchored to ${file} — read before editing:`,
    COMPARED,
    ...keys.map(head),
    ...footer,
  ].join("\n"),
  printed: keys.map((key) => ({ namespace: LESSONS, memory_key: key, line: head(key) })),
});
/** context.pack's answer: the record `key`, whole, as the prompt recall gets it. */
const recall = (key) => ({
  section_meta: { memories: { abstain: false, retrieval_confidence: 0.7 } },
  blocks: [
    {
      section: "memories",
      label: "recall.memories",
      rendered:
        `${COMPARED}\n- [memory:${LESSONS}/${key} source=fact code_state=fresh rev=439b936753e5 ` +
        `written=2026-11-30] ${JSON.stringify(text(key))} (#${key})`,
      citations: [`memory:${LESSONS}/${key}`],
    },
  ],
});
const prompt = (box, url) => hook(box, url, "UserPromptSubmit", { prompt: "why did this test fail?" }, PROMPT_HOOK);
const cat = (...files) => bash(files.map((f) => `cat ${f}`).join("; "));
/** The records each block of `context` prints, by the file its header names. */
function printedIn(context) {
  const out = {};
  for (const one of context.split("<loom-recalled-data ").slice(1)) {
    out[/ anchored to (\S+) —/.exec(one)[1]] = [...one.matchAll(/^- (\S+) \(namespace /gm)].map((m) => m[1]);
  }
  return out;
}

// One record whole with the prompt, then the session's reads, each block as the
// server prints it for the file. `printed` is what the session is handed.
const SESSIONS = [
  {
    name: "one command reads two files that share a record: it is printed under the first",
    whole: "storage",
    blocks: { "store/query.py": ["storage", "resolution"], "store/plan.py": ["resolution", "names"] },
    calls: [["store/query.py", "store/plan.py"]],
    printed: { "store/query.py": ["resolution"], "store/plan.py": ["names"] },
  },
  {
    name: "the record the prompt gave whole is left out of its file's block",
    whole: "earlier",
    blocks: { "lint/check.py": ["steps", "earlier"] },
    calls: [["lint/check.py"]],
    printed: { "lint/check.py": ["steps"] },
  },
  {
    name: "a third file whose records were both printed adds no block",
    whole: "reindex",
    blocks: {
      "merge.py": ["path", "reindex"],
      "frame.py": ["path", "promotion"],
      "ops.py": ["path", "promotion"],
    },
    calls: [["merge.py"], ["frame.py"], ["ops.py"]],
    printed: { "merge.py": ["path"], "frame.py": ["promotion"] },
  },
  {
    name: "two records linked to five files are printed once, and a sixth file adds its own",
    whole: "coder",
    blocks: {
      "codec.py": ["write", "read"],
      "rules.py": ["write", "read"],
      "backend.py": ["write", "read"],
      "index.py": ["read"],
      "base.py": ["write"],
      "vars.py": ["read", "kinds"],
    },
    calls: [["codec.py"], ["rules.py", "backend.py"], ["index.py"], ["base.py"], ["vars.py"]],
    printed: { "codec.py": ["write", "read"], "vars.py": ["kinds"] },
  },
];

for (const session of SESSIONS) {
  test(`a session is handed a record once: ${session.name}`, async () => {
    const names = Object.keys(session.blocks);
    const box = sandbox(names);
    const files = Object.fromEntries(names.map((f) => [f, block(f, session.blocks[f])]));
    const srv = await loom("ok", { files, pack: recall(session.whole) });
    try {
      assert.match((await prompt(box, srv.url)).context, new RegExp(`memory:${LESSONS}/${session.whole} `));
      const printed = {};
      for (const call of session.calls) {
        Object.assign(printed, printedIn((await hook(box, srv.url, "PostToolUse", cat(...call))).context));
      }
      assert.deepEqual(printed, session.printed);
      assert.deepEqual([...srv.asked].sort(), [...names].sort(), "each file is asked about once");
      // A file whose block was not sent is seen all the same.
      for (const f of names) assert.equal((await hook(box, srv.url, "PostToolUse", cat(f))).context, "");
      assert.equal(srv.asked.length, names.length);
    } finally {
      srv.close();
      box.done();
    }
  });
}

test("two hooks of one turn that read the same file hand its block once", async () => {
  const box = sandbox(["order.py"]);
  // The answers come after both hooks have started.
  const files = { "order.py": block("order.py", ["order", "options"]) };
  const srv = await loom("ok", { files, delayMs: 300 });
  try {
    const both = await Promise.all([
      hook(box, srv.url, "PostToolUse", cat("order.py")),
      hook(box, srv.url, "PostToolUse", read(box, "order.py")),
    ]);
    const shown = both.filter((r) => r.context);
    assert.equal(shown.length, 1, "one of the two adds the block");
    assert.deepEqual(printedIn(shown[0].context), { "order.py": ["order", "options"] });
    assert.deepEqual(srv.asked, ["order.py"], "and one asks");
    assert.deepEqual(
      fs.readdirSync(box.tmp).filter((name) => name.includes("claim")),
      [],
      "the lookup is given back",
    );
    assert.equal((await hook(box, srv.url, "PostToolUse", read(box, "order.py"))).context, "");
  } finally {
    srv.close();
    box.done();
  }
});

test("a lookup the server did not answer is given back: the file's next read asks", async () => {
  const box = sandbox();
  const down = await loom("error");
  const up = await loom();
  try {
    assert.equal((await hook(box, down.url, "PostToolUse", read(box, "src/a.py"))).context, "");
    assert.ok((await hook(box, up.url, "PostToolUse", read(box, "src/a.py"))).context.includes(RENDERED));
  } finally {
    down.close();
    up.close();
    box.done();
  }
});

test("a compaction forgets the records the session held: they are printed again", async () => {
  const box = sandbox(["one.py", "two.py"]);
  const files = { "one.py": block("one.py", ["shared", "whole"]), "two.py": block("two.py", ["shared"]) };
  const srv = await loom("ok", { files, pack: recall("whole") });
  try {
    await prompt(box, srv.url);
    assert.deepEqual(printedIn((await hook(box, srv.url, "PostToolUse", cat("one.py"))).context), {
      "one.py": ["shared"],
    });
    // The prompt's record whole, and the line the block printed.
    assert.deepEqual(Object.keys(state(box).held), [`${LESSONS}/whole`, heldLine(`${LESSONS}/shared`, head("shared"))]);
    assert.equal((await hook(box, srv.url, "PreCompact", { trigger: "auto" })).context, "");
    assert.deepEqual(state(box), { seen: {}, reads: 1, unanswered: 0 });
    // The prompt's record and the first file's block went with the context.
    assert.deepEqual(printedIn((await hook(box, srv.url, "PostToolUse", cat("two.py", "one.py"))).context), {
      "two.py": ["shared"],
      "one.py": ["whole"],
    });
  } finally {
    srv.close();
    box.done();
  }
});

test("a subagent holds its own records: what the main thread was handed is printed for it", async () => {
  const box = sandbox(["one.py", "two.py"]);
  const files = { "one.py": block("one.py", ["shared", "whole"]), "two.py": block("two.py", ["shared"]) };
  const srv = await loom("ok", { files, pack: recall("whole") });
  try {
    const sub = { agent_id: "agent-7", agent_type: "Explore" };
    await prompt(box, srv.url);
    assert.ok((await hook(box, srv.url, "PostToolUse", cat("one.py"))).context);
    const first = await hook(box, srv.url, "PostToolUse", bash("cat one.py", sub));
    assert.deepEqual(printedIn(first.context), { "one.py": ["shared", "whole"] }, "the prompt was not its context");
    assert.equal((await hook(box, srv.url, "PostToolUse", bash("cat two.py", sub))).context, "");
    assert.equal((await hook(box, srv.url, "PostToolUse", cat("two.py"))).context, "");
  } finally {
    srv.close();
    box.done();
  }
});

test("before an edit a record the session holds is left out, and a block that names rows it left out is still sent", async () => {
  const box = sandbox(["one.py", "two.py", "three.py"]);
  const more = '- … 2 more; memory.for_file(path="three.py") lists them.';
  const files = {
    "one.py": block("one.py", ["shared"]),
    "two.py": block("two.py", ["shared", "own"]),
    "three.py": block("three.py", ["shared"], [more]),
  };
  const srv = await loom("ok", { files });
  try {
    assert.ok((await hook(box, srv.url, "PostToolUse", cat("one.py"))).context);
    const before = await hook(box, srv.url, "PreToolUse", edit(box, "two.py"));
    assert.equal(before.event, "PreToolUse");
    assert.deepEqual(printedIn(before.context), { "two.py": ["own"] });
    const left = (await hook(box, srv.url, "PreToolUse", edit(box, "three.py"))).context;
    assert.deepEqual(printedIn(left), { "three.py": [] });
    // Under the server's header, and without what was compared: no row is left to say a code state.
    assert.ok(
      left.includes(`anchored to three.py — read before editing:\n${more}\n</loom-recalled-data`),
      "the rows left out are still named",
    );
    assert.ok(left.endsWith('memory.for_file(path="three.py") returns every row in its hits.'));
  } finally {
    srv.close();
    box.done();
  }
});

test("a record that reads differently under a second file is printed there", async () => {
  const box = sandbox(["a.py", "b.py", "c.py"]);
  // The record's code is as written in a.py and c.py, and changed in b.py.
  const stale = head("shared").replace(
    "first_written=2026-11-30)",
    "first_written=2026-11-30, changed since it was written, commit 7ee9ceb71e86: check before relying on it)",
  );
  const files = {
    "a.py": block("a.py", ["shared"]),
    "b.py": {
      total: 1,
      rendered: ["Loom: 1 memory anchored to b.py — read before editing:", COMPARED, stale].join("\n"),
      printed: [{ namespace: LESSONS, memory_key: "shared", line: stale }],
    },
    "c.py": block("c.py", ["shared"]),
  };
  const srv = await loom("ok", { files });
  try {
    assert.notEqual(stale, head("shared"));
    assert.ok((await hook(box, srv.url, "PostToolUse", cat("a.py"))).context.includes(`\n${head("shared")}\n`));
    const second = (await hook(box, srv.url, "PreToolUse", edit(box, "b.py"))).context;
    assert.ok(second.includes(`\n${COMPARED}\n${stale}\n`), "the line that says the record is stale for b.py");
    // Under a third file it reads as under the first: a repeat.
    assert.equal((await hook(box, srv.url, "PostToolUse", cat("c.py"))).context, "");
    assert.deepEqual(srv.asked, ["a.py", "b.py", "c.py"]);
  } finally {
    srv.close();
    box.done();
  }
});

test("a team rule and a constraint are printed under every file they name, at a read and before an edit", async () => {
  const names = ["gen/a.py", "gen/b.py", "gen/c.py", "gen/d.py"];
  const box = sandbox(names);
  const rule = "- Team rule (by alice, 3 days ago) [constraint]: generated, edit the template [id: rules/gen]";
  const own = "- style/gen [constraint]: keep the generated header.";
  const footer =
    '- A team rule wrong or outdated? memory.delete(namespace="code-x", memory_key=<id>) removes it if you wrote ' +
    "it or are a maintainer; otherwise write a corrected rule for the file and tell its author.";
  const ruled = (file) => ({
    total: 3,
    rendered: [
      `Loom: 3 memories anchored to ${file} — read before editing:`,
      COMPARED,
      rule,
      own,
      head("shared"),
      footer,
    ].join("\n"),
    printed: [
      { namespace: "code-x", memory_key: "rules/gen", line: rule, binding: true },
      { namespace: "me", memory_key: "style/gen", line: own, binding: true },
      { namespace: LESSONS, memory_key: "shared", line: head("shared") },
    ],
  });
  const srv = await loom("ok", { files: Object.fromEntries(names.map((f) => [f, ruled(f)])) });
  // What a later file's block holds: the header that names it, the rules and the server's footer.
  const rulesOnly = (file) =>
    `anchored to ${file} — read before editing:\n${rule}\n${own}\n${footer}\n</loom-recalled-data`;
  try {
    const first = (await hook(box, srv.url, "PostToolUse", cat("gen/a.py"))).context;
    assert.ok(first.includes(`\n${COMPARED}\n${rule}\n${own}\n${head("shared")}\n${footer}\n`));
    // Before an edit of a file the session did not read.
    const before = await hook(box, srv.url, "PreToolUse", edit(box, "gen/b.py"));
    assert.equal(before.event, "PreToolUse");
    assert.ok(before.context.includes(rulesOnly("gen/b.py")), before.context);
    // At a read, whose file's edit then asks nothing: the read is where the rule names the file.
    const third = (await hook(box, srv.url, "PostToolUse", read(box, "gen/c.py"))).context;
    assert.ok(third.includes(rulesOnly("gen/c.py")), third);
    assert.equal((await hook(box, srv.url, "PreToolUse", edit(box, "gen/c.py"))).context, "");
    // A subagent's first file: the whole block.
    const sub = (await hook(box, srv.url, "PostToolUse", bash("cat gen/d.py", { agent_id: "agent-7" }))).context;
    assert.ok(sub.includes(`\n${head("shared")}\n`));
    // Only the lesson's line is kept as handed.
    assert.deepEqual(Object.keys(state(box).held), [
      heldLine(`${LESSONS}/shared`, head("shared")),
      heldLine(`agent-7\n${LESSONS}/shared`, head("shared")),
    ]);
    assert.deepEqual(srv.asked, names);
  } finally {
    srv.close();
    box.done();
  }
});
