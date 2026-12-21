// Repository rules: lib/instructions.mjs (markers, loaded_by, the sync and its
// saved outcomes, the line edits) and bin/loom-instructions.mjs (plan,
// decline, keep, undecline, decline --branch, review, foreign-commits, sync,
// the session-start offer and its refresh),
// against fixture git checkouts and a local stub of the server.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { hostEnv, withEnv, withTmpdir } from "./host-env.mjs";

process.env.LOOM_HOOK_NO_MAIN = "1";
const lib = await import("../lib/instructions.mjs");
const cli = await import("../bin/loom-instructions.mjs");
const attention = await import("../lib/attention.mjs");
const { repoIdentity } = await import("../lib/loom-client.mjs");

const BIN = fileURLToPath(new URL("../bin/loom-instructions.mjs", import.meta.url));
// The Codex plugin's copy, whose plugin-defaults.json makes its entry the fixed one.
const CODEX_BIN = fileURLToPath(new URL("../../codex-plugin/bin/loom-instructions.mjs", import.meta.url));
const ORIGIN = "https://github.com/acme/app.git";
const REPO_ID = repoIdentity(ORIGIN).id;
const TOKEN = "loom-test-token-0123456789";
const WINDOWS = process.platform === "win32";
const DAY_MS = 86_400_000;
const BOT = lib.BOT_EMAIL;
const marker = (hex, sha = "11111111") => `loom:${hex.repeat(12).slice(0, 12)}.${sha}`;
const tag = (m) => `<!-- ${m} -->`;

// --- fixtures ----------------------------------------------------------------------

const PERSON = { name: "Dev", email: "dev@example.com" };

function git(cwd, args, { author = PERSON, committer = author } = {}) {
  return execFileSync("git", args, {
    cwd,
    encoding: "utf8",
    env: {
      ...process.env,
      GIT_AUTHOR_NAME: author.name,
      GIT_AUTHOR_EMAIL: author.email,
      GIT_COMMITTER_NAME: committer.name,
      GIT_COMMITTER_EMAIL: committer.email,
    },
  }).trim();
}

function tempDir(t, prefix) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), prefix)));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function write(dir, files) {
  for (const [rel, text] of Object.entries(files)) {
    const file = path.join(dir, rel);
    if (text === null) {
      fs.rmSync(file, { force: true });
      continue;
    }
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, text);
  }
}

function commit(dir, files, message = "change", who = {}) {
  write(dir, files);
  git(dir, ["add", "-A"]);
  git(dir, ["commit", "-q", "--allow-empty", "-m", message], who);
  return git(dir, ["rev-parse", "HEAD"]);
}

/** A checkout of acme/app whose remote-tracking default branch holds `files`. */
function checkout(t, files = {}, { remotes = [["origin", ORIGIN]], track = remotes[0][0] } = {}) {
  const dir = tempDir(t, "loom-instr-repo-");
  git(dir, ["init", "-q", "-b", "main"]);
  for (const [name, url] of remotes) git(dir, ["remote", "add", name, url]);
  commit(dir, files, "init");
  git(dir, ["update-ref", `refs/remotes/${track}/main`, "HEAD"]);
  return dir;
}

/** A Loom commit: the workflow's author and committer and its trailer. */
const LOOM = { author: { name: "Loom", email: BOT } };
const loomMessage = "Rules from Loom\n\nLoom-Instructions: plan";

/** A stub server: `answer(op, body)` gives [status, json]; every call is kept. */
async function stub(t, answer = () => [200, {}]) {
  const calls = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (chunk) => (raw += chunk));
    req.on("end", () => {
      const op = req.url.replace(/^.*\/v1\//, "");
      const body = raw ? JSON.parse(raw) : null;
      calls.push({ op, body, url: req.url });
      const [status, out] = answer(op, body, calls) || [200, {}];
      res.writeHead(status, { "content-type": "application/json" });
      res.end(JSON.stringify(out));
    });
  });
  await new Promise((done) => server.listen(0, "127.0.0.1", done));
  t.after(() => new Promise((done) => server.close(done)));
  return { url: `http://127.0.0.1:${server.address().port}`, calls };
}

/** Run the script in `cwd`, as the skill does from the agent's shell. */
function run(cwd, home, args, env = {}, script = BIN) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [script, ...args], {
      cwd,
      env: hostEnv(
        Object.fromEntries(
          Object.entries({
            PATH: process.env.PATH,
            HOME: home,
            TMPDIR: home,
            LOOM_AUTO_SIGNUP: "off",
            LOOM_API_KEY: TOKEN,
            LOOM_ORG: "o",
            LOOM_NAMESPACE: "ns",
            ...env,
          }).filter(([, value]) => value !== undefined),
        ),
      ),
    });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (chunk) => (stdout += chunk));
    child.stderr.on("data", (chunk) => (stderr += chunk));
    child.on("close", (code) => resolve({ code, stdout, stderr }));
    child.stdin.end();
  });
}

/** A plan answer built from what the stub received, as the server builds it. */
function planAnswer(edits, extra = {}) {
  return (op, body) => {
    if (op !== "memory.instructions_plan") return [200, {}];
    const sent = body.files.find((file) => file.path === body.target_path);
    const text = sent ? sent.text : "";
    return [
      200,
      {
        repo: body.repo,
        target_path: body.target_path,
        base_sha256: sent ? lib.sha256(text) : "",
        edits,
        new_text: edits.length ? lib.applyEdits(text, edits) : null,
        scanned: { namespaces: body.namespaces },
        lines_after: 3,
        ...extra,
      },
    ];
  };
}

const ruleLine = (m, text, more = {}) => ({
  memory_id: `${m.slice(5, 17)}-0000-0000-0000-000000000000`,
  marker: m,
  key: "k",
  namespace: "ns",
  own_namespace: false,
  text,
  path: "",
  line: 0,
  applied: true,
  ...more,
});

const read = (dir, rel) => fs.readFileSync(path.join(dir, rel), "utf8");
const syncs = (server) => server.calls.filter((call) => call.op === "memory.instructions_sync");

// --- pure parts -----------------------------------------------------------------------

test("loadedBy follows CLAUDE.md text and imports", () => {
  const tree = (paths, links = []) =>
    new Map([
      ...paths.map((p) => [p, { mode: "100644", oid: p }]),
      ...links.map((p) => [p, { mode: "120000", oid: p }]),
    ]);
  const cases = [
    [
      "standalone CLAUDE.md",
      ["CLAUDE.md"],
      tree(["CLAUDE.md"]),
      { "CLAUDE.md": "rules" },
      { "CLAUDE.md": ["claude-code"] },
    ],
    ["AGENTS.md alone", ["AGENTS.md"], tree(["AGENTS.md"]), {}, { "AGENTS.md": ["claude-code", "codex"] }],
    [
      "beside a CLAUDE.md with text",
      ["AGENTS.md"],
      tree(["AGENTS.md", "CLAUDE.md"]),
      { "CLAUDE.md": "text" },
      { "AGENTS.md": ["codex"] },
    ],
    [
      "imported",
      ["AGENTS.md"],
      tree(["AGENTS.md", "CLAUDE.md"]),
      { "CLAUDE.md": "text\n@AGENTS.md\n" },
      { "AGENTS.md": ["claude-code", "codex"] },
    ],
    [
      "an import inside a fence",
      ["AGENTS.md"],
      tree(["AGENTS.md", "CLAUDE.md"]),
      { "CLAUDE.md": "x\n```\n@AGENTS.md\n```\n" },
      { "AGENTS.md": ["codex"] },
    ],
    [
      "comments only",
      ["AGENTS.md"],
      tree(["AGENTS.md", "CLAUDE.md"]),
      { "CLAUDE.md": "<!-- note -->\n" },
      { "AGENTS.md": ["claude-code", "codex"] },
    ],
    [
      ".claude/CLAUDE.md counts at the root",
      ["AGENTS.md"],
      tree(["AGENTS.md", ".claude/CLAUDE.md"]),
      { ".claude/CLAUDE.md": "text" },
      { "AGENTS.md": ["codex"] },
    ],
    [
      "the override wins for codex",
      ["AGENTS.md", "AGENTS.override.md"],
      tree(["AGENTS.md", "AGENTS.override.md"]),
      {},
      { "AGENTS.md": ["claude-code"], "AGENTS.override.md": ["codex"] },
    ],
    [
      "a nested folder uses its own CLAUDE.md",
      ["sub/AGENTS.md"],
      tree(["sub/AGENTS.md", "CLAUDE.md", "sub/CLAUDE.md"]),
      { "sub/CLAUDE.md": "text", "CLAUDE.md": "" },
      { "sub/AGENTS.md": ["codex"] },
    ],
    [
      "rules files",
      [".claude/rules/x.md"],
      tree([".claude/rules/x.md"]),
      {},
      { ".claude/rules/x.md": ["claude-code"] },
    ],
    [
      "a CLAUDE.md link to AGENTS.md",
      ["AGENTS.md"],
      tree(["AGENTS.md"], ["CLAUDE.md"]),
      { "CLAUDE.md": "AGENTS.md" },
      { "AGENTS.md": ["claude-code", "codex"] },
    ],
    [
      "a CLAUDE.md link elsewhere",
      ["AGENTS.md"],
      tree(["AGENTS.md", "docs/rules.md"], ["CLAUDE.md"]),
      { "CLAUDE.md": "docs/rules.md" },
      { "AGENTS.md": ["codex"] },
    ],
    [
      "an AGENTS.md link to CLAUDE.md",
      ["CLAUDE.md"],
      tree(["CLAUDE.md"], ["AGENTS.md"]),
      { "AGENTS.md": "CLAUDE.md", "CLAUDE.md": "rules" },
      { "CLAUDE.md": ["claude-code", "codex"] },
    ],
  ];
  for (const [name, paths, files, texts, want] of cases)
    assert.deepEqual(lib.loadedBy(paths, files, texts), want, name);
});

test("applyEdits applies line edits exactly as the server does", () => {
  const apply = lib.applyEdits;
  assert.equal(apply("a\nb\n", [{ op: "insert", line: 3, lines: ["c"] }]), "a\nb\nc\n");
  assert.equal(apply("a\r\nb\r\n", [{ op: "insert", line: 2, lines: ["x"] }]), "a\r\nx\r\nb\r\n", "CRLF inserts");
  assert.equal(apply("﻿a\n", [{ op: "replace", line: 1, lines: ["b"] }]), "﻿b\n", "the BOM stays");
  assert.equal(apply("a\nb", [{ op: "insert", line: 3, lines: ["c"] }]), "a\nb\nc", "no final line end stays so");
  assert.equal(apply("", [{ op: "insert", line: 1, lines: ["a"] }]), "a\n", "an empty text gains one");
  assert.equal(
    apply("rule  \t\nz\n", [{ op: "mark", line: 1, marker: "loom:aaaaaaaaaaaa.11111111" }]),
    "rule <!-- loom:aaaaaaaaaaaa.11111111 -->\nz\n",
  );
  assert.equal(apply("a\r\nb\n", [{ op: "remove", line: 1 }]), "b\n");
  assert.equal(apply("a\n", [{ op: "remove", line: 5 }]), null, "an edit past the text");
  assert.equal(
    lib.newLineOf(
      [
        { op: "remove", line: 4 },
        { op: "insert", line: 2, lines: ["x", "y"] },
      ],
      3,
    ),
    5,
  );
});

test("planNamespaces gives the plan, sync and a marker decline the same set; numbered entries send their own", () => {
  const scope = { namespace: "ns" };
  assert.deepEqual(lib.planNamespaces(scope, { codeNamespace: "team" }), {
    namespaces: ["ns"],
    optional_namespaces: ["team"],
    include_taken_up: true,
  });
  assert.deepEqual(lib.planNamespaces(scope, { named: ["a", "a", "b"], codeNamespace: "team" }), {
    namespaces: ["a", "b"],
    optional_namespaces: [],
    include_taken_up: false,
  });
  withEnv({ LOOM_NAMESPACES: " ci-a, ci-b ,," }, () =>
    assert.deepEqual(lib.planNamespaces(scope, { ci: true }), {
      namespaces: ["ci-a", "ci-b"],
      optional_namespaces: [],
      include_taken_up: false,
    }),
  );
  assert.deepEqual(lib.entryNamespaces({ namespace: "team-x" }), {
    namespaces: ["team-x"],
    optional_namespaces: [],
    include_taken_up: false,
  });
});

test("isLoomCommit checks the author, the trailer and the committer", () => {
  const trailers = "Loom-Instructions: plan";
  assert.ok(lib.isLoomCommit({ authorEmail: BOT, committerEmail: BOT, trailers }));
  assert.ok(lib.isLoomCommit({ authorEmail: BOT, committerEmail: "noreply@github.com", trailers }), "a web rebase");
  assert.ok(
    !lib.isLoomCommit({ authorEmail: BOT, committerEmail: "dev@example.com", trailers }),
    "a person amended it",
  );
  assert.ok(!lib.isLoomCommit({ authorEmail: BOT, committerEmail: BOT, trailers: "" }), "no trailer");
});

test("syncOutcome and syncGapLine name every failed sync and a partial one", () => {
  assert.deepEqual(lib.syncOutcome({ status: 200, body: {} }), { ok: true, why: "", unwritable: [] });
  assert.deepEqual(lib.syncOutcome({ status: 404, body: null }), { ok: false, why: "old_server", unwritable: [] });
  assert.deepEqual(lib.syncOutcome({ status: 0 }), { ok: false, why: "unreachable", unwritable: [] });
  assert.deepEqual(lib.syncOutcome({ status: 200, body: { reason: "not_writable", refused_namespace: "t" } }), {
    ok: false,
    why: "not_writable",
    ns: "t",
    unwritable: [],
  });
  const line = (outcome) => lib.syncGapLine({ ref: "refs/remotes/origin/main", ns: "ns", ...outcome });
  assert.match(
    line({ ok: false, why: "git" }),
    /^unavailable: repository rules sync — git could not read origin\/main;/,
  );
  assert.match(line({ ok: false, why: "http_500" }), /server answered HTTP 500/);
  assert.match(line({ ok: false, why: "old_server" }), /does not have repository rules yet/);
  assert.equal(line({ ok: true, unwritable: [] }), "");
  assert.match(line({ ok: true, unwritable: ["team-x"] }), /cannot write team-x; merged rules from it stay/);
  assert.match(line({ ok: true, unwritable: ["a", "b"] }), /cannot write a, b; merged rules from them stay/);
  assert.equal(lib.syncGapLine(null), "");
});

test("targetFile agrees with the shared target fixture", (t) => {
  const fixture = JSON.parse(fs.readFileSync(new URL("./fixtures/instruction-targets.json", import.meta.url), "utf8"));
  for (const entry of fixture.cases) {
    const dir = tempDir(t, "loom-instr-target-");
    write(dir, entry.files);
    assert.equal(lib.targetFile(dir, entry.client), entry.target, entry.name);
  }
});

const WORDS = { target: "AGENTS.md", slug: "acme/app", canonical: "github.com/acme/app" };
const base = (extra) => ({ repo: `repo:${REPO_ID}`, edits: [], scanned: { namespaces: ["ns"] }, ...extra });

test("printed text: first lines, reasons and rule counts", () => {
  const first = (out, opts = {}) => cli.renderPlan(base(out), { ...WORDS, ...opts }).split("\n")[0];
  const removal = (n) => ruleLine(marker(String(n)), "x", { line: n, path: "AGENTS.md", reason: "deleted in Loom" });
  assert.equal(
    first({
      edits: [
        { op: "remove", line: 2 },
        { op: "remove", line: 1 },
      ],
      removed: [removal(1), removal(2)],
    }),
    "Loom changed AGENTS.md (acme/app): 2 removed. Nothing is committed.",
  );
  assert.equal(
    first({ reason: "all_stated", scanned: { namespaces: ["ns"], marked: 2, already_stated: 1 } }),
    "Loom: nothing new for AGENTS.md; 3 rules from Loom are already in it.",
  );
  assert.equal(
    first({ reason: "all_stated", scanned: { marked: 1 } }),
    "Loom: nothing new for AGENTS.md; 1 rule from Loom is already in it.",
  );
  assert.equal(
    first({ reason: "none_eligible", scanned: { repo_tagged: 4, undecided: 1, other: 2, waiting_review: 1 } }),
    "Loom: 4 memories are tagged for acme/app; none can become a rule here (1 undecided, 2 for other reasons). 1 more wait for review.",
  );
  assert.equal(
    first({ reason: "none_eligible", scanned: { repo_tagged: 1 } }),
    "Loom: 1 memory is tagged for acme/app; none is a decided rule a person stated.",
  );
  assert.equal(
    first({ reason: "not_readable", refused_namespace: "t" }, { ci: true }).startsWith(
      "Loom: LOOM_API_KEY cannot read t;",
    ),
    true,
  );
  assert.equal(first({}), "Loom: nothing to change in AGENTS.md.");

  const close = { close: [ruleLine(marker("a"), "Use pnpm", { path: "AGENTS.md", line: 4, line_text: "Use npm" })] };
  const text = cli.renderPlan(base({ reason: "only_close", ...close }), { ...WORDS, numbers: [1] });
  assert.match(text, /^Loom: nothing added to AGENTS.md; 1 rule is close to lines already there \(see \? below\)\.\n/);
  assert.match(
    text,
    /\n {2}1 \? Skipped "Use pnpm": close to AGENTS.md:4 "Use npm"\. Same rule, or a conflict\? Say "add 1 anyway"\.\n/,
  );
});

test("named refusals print one line each, with the skill pointer for a procedure and the detail for out_of_date", () => {
  const refused = [
    {
      memory_id: "3f2a9c1e7b4d",
      reason: "procedural",
      detail: "loom skill save --from-memory app/deploy --name <name>",
    },
    { memory_id: "a1", reason: "out_of_date", detail: "out of date: PR #812 merged" },
    { memory_id: "a2", reason: "out_of_date", detail: "out-of-date check unavailable; run the plan again" },
    { memory_id: "a3", reason: "declined" },
    { memory_id: "a4", reason: "not_found" },
    { memory_id: "a5", reason: "not_found", detail: "ns holds too many memories" },
    { memory_id: "a6", reason: "id_prefix_collision" },
  ];
  const out = base({ reason: "all_stated", refused, scanned: { namespaces: ["ns", "team"], marked: 1 } });
  const lines = cli.renderPlan(out, WORDS).split("\n");
  assert.equal(lines[0], "Loom: nothing new for AGENTS.md; 1 rule from Loom is already in it.");
  assert.deepEqual(lines.slice(1, 8), [
    "  x Not added 3f2a9c1e7b4d: it is a procedure; save it as a skill with `loom skill save --from-memory app/deploy --name <name>`.",
    "  x Not added a1: out of date: PR #812 merged.",
    "  x Not added a2: out-of-date check unavailable; run the plan again.",
    '  x Not added a3: declined in review at this wording; say "undecline a3" to offer it again.',
    "  x Not added a4: no such memory in ns, team.",
    "  x Not added a5: ns holds too many memories.",
    "  x Not added a6: another memory tagged for acme/app starts with the same 12 characters, so a marker could not tell them apart.",
  ]);
});

test("one ! line lists every private rule, and an = line not applied carries the entry's marker", () => {
  const own = { own_namespace: true };
  const out = base({
    edits: [{ op: "insert", line: 1, lines: ["a", "b", "c"] }],
    added: [
      ruleLine(marker("a"), "A", own),
      ruleLine(marker("b"), "B", { namespace: "team" }),
      ruleLine(marker("c"), "C", own),
    ],
    already_stated: [ruleLine(marker("d"), "said in CLAUDE.md", { path: "CLAUDE.md", line: 3, applied: false })],
    lines_after: 3,
  });
  const text = cli.renderPlan(out, { ...WORDS, numbers: [1, 2, 3], written: true });
  assert.match(text, /^Loom added 3 rules to AGENTS.md \(acme\/app\)\. Nothing is committed\.\n/);
  assert.match(text, /\n {2}2 \+ B \(from team namespace team\)\n/);
  assert.match(
    text,
    /\n {2}! Rules 1 and 3 come from your private namespace; anyone who reads the repository will see them\.\n/,
  );
  assert.match(
    text,
    /\n {2}= Already in CLAUDE.md:3, "said in CLAUDE.md"; add <!-- loom:dddddddddddd.11111111 --> to that line by hand\.\n/,
  );
  assert.match(
    text,
    /\nAGENTS.md is now 3 lines\. Review with `git diff AGENTS.md`; commit on a branch when you're happy\.\n/,
  );
  // The last line asks to be told of a close, whatever the repository holds.
  assert.match(
    text,
    /\nTo drop a rule for good, say "decline 1"; Loom removes it from AGENTS.md\. If you close the PR instead, say so\.\n$/,
  );
  const dry = cli.renderPlan(out, { ...WORDS, dryRun: true });
  assert.match(dry, /^Loom would add 3 rules to AGENTS.md \(acme\/app\); nothing was written\.\n {2}\+ A\n/);
  assert.doesNotMatch(dry, /decline \d|Review with/);
  // The CI job's log has no numbers: the count form.
  assert.match(cli.renderPlan(out, { ...WORDS, ci: true, written: true }), /\n {2}! 2 rules come from your private/);
});

test("pr-body code spans hold backticks, name no namespace, and end with the marker search sentence", () => {
  const out = base({
    added: [ruleLine(marker("a"), "Run `make check` before pushing", { namespace: "secret-team", served_days: 9 })],
    removed: [ruleLine(marker("b"), "x", { line: 7, reason: "deleted in Loom", path: "AGENTS.md" })],
  });
  const body = cli.renderPrBody(out, { target: "AGENTS.md" });
  assert.match(
    body,
    /- Add, marker `loom:aaaaaaaaaaaa\.11111111`, served on 9 of the last 14 days: `` Run `make check` before pushing ``\n/,
  );
  assert.match(body, /- Remove line 7: deleted in Loom\.\n/);
  assert.doesNotMatch(body, /secret-team|@/);
  assert.match(body, /paste its marker into the Memories search of your Loom dashboard\.\n$/);
});

test("patchMarkers reads hunk lines only", () => {
  const patch = [
    "diff --git a/AGENTS.md b/AGENTS.md",
    "--- a/AGENTS.md",
    "+++ b/AGENTS.md",
    "@@ -1 +1 @@",
    `-old ${tag(marker("a"))}`,
    `+new ${tag(marker("b"))}`,
    `+++ looks like a header ${tag(marker("c"))}`,
  ].join("\n");
  const found = cli.patchMarkers(patch);
  assert.deepEqual([...found.added], [marker("b"), marker("c")]);
  assert.deepEqual([...found.removed], [marker("a")]);
});

// --- git: the default branch and its markers ----------------------------------------------

test("defaultRef reads the remote that is the repository: its HEAD, main or master, never another", async (t) => {
  const dir = checkout(
    t,
    {},
    {
      remotes: [
        ["origin", "https://github.com/me/app.git"],
        ["upstream", ORIGIN],
      ],
      track: "upstream",
    },
  );
  assert.equal(await lib.defaultRef(dir, REPO_ID), "refs/remotes/upstream/main", "a fork reads upstream");
  git(dir, ["update-ref", "refs/remotes/upstream/trunk", "HEAD"]);
  git(dir, ["symbolic-ref", "refs/remotes/upstream/HEAD", "refs/remotes/upstream/trunk"]);
  assert.equal(await lib.defaultRef(dir, REPO_ID), "refs/remotes/upstream/trunk", "HEAD wins");
  const master = checkout(t, {}, { remotes: [["origin", ORIGIN]], track: "origin" });
  git(master, ["update-ref", "-d", "refs/remotes/origin/main"]);
  git(master, ["update-ref", "refs/remotes/origin/master", "HEAD"]);
  assert.equal(await lib.defaultRef(master, REPO_ID), "refs/remotes/origin/master");
  assert.equal(await lib.defaultRef(master, "0000000000"), "", "no remote is the repository");
});

test("real git: markers in AGENTS.md and sub/AGENTS.md are sent once each, with loaded_by", async (t) => {
  const m1 = marker("a");
  const m2 = marker("b");
  const dir = checkout(t, {
    "AGENTS.md": `# Rules\n- one ${tag(m1)}\n`,
    "CLAUDE.md": "Project notes\n",
    "sub/AGENTS.md": `- two ${tag(m2)}\n- one again ${tag(m1)}\n`,
    "README.md": `not loaded ${tag(marker("c"))}\n`,
  });
  const found = await lib.markersAt(dir, "refs/remotes/origin/main");
  assert.equal(found.ok, true);
  const byMarker = Object.fromEntries(found.markers.map((entry) => [entry.marker, entry]));
  assert.deepEqual(Object.keys(byMarker).sort(), [m1, m2]);
  // AGENTS.md sits beside a CLAUDE.md with text (codex only); sub/AGENTS.md has none (both).
  assert.deepEqual(byMarker[m1].loaded_by, ["claude-code", "codex"], "the union over its files");
  assert.deepEqual(byMarker[m2], { marker: m2, path: "sub/AGENTS.md", loaded_by: ["claude-code", "codex"] });
  const empty = checkout(t, { "AGENTS.md": "no markers\n" });
  assert.deepEqual(await lib.markersAt(empty, "refs/remotes/origin/main"), { ok: true, markers: [] });
});

test("markersAt reads the same records whatever the user's git config says", async (t) => {
  const m1 = marker("a");
  const m2 = marker("b");
  const dir = checkout(t, { "AGENTS.md": `- one ${tag(m1)}\n`, "sub/AGENTS.md": `- two ${tag(m2)}\n` });
  const config = path.join(tempDir(t, "loom-instr-config-"), "gitconfig");
  fs.writeFileSync(config, "[grep]\n\tlineNumber = true\n\tcolumn = true\n[color]\n\tgrep = always\n");
  const found = await withEnv({ GIT_CONFIG_GLOBAL: config }, () => lib.markersAt(dir, "refs/remotes/origin/main"));
  assert.equal(found.ok, true);
  assert.deepEqual(found.markers.map((entry) => entry.marker).sort(), [m1, m2]);
});

/** A PATH whose `git` runs the shell `action` for the subcommand `sub` and
 *  is the real git otherwise. */
function gitWrapper(t, sub, action) {
  const wrap = tempDir(t, "loom-instr-git-");
  const realGit = execFileSync("sh", ["-c", "command -v git"], { encoding: "utf8" }).trim();
  const script = [
    "#!/bin/sh",
    // The subcommand: the first argument that is neither an option nor the value of -c.
    'sub=""; skip=""',
    'for a in "$@"; do',
    '  if [ -n "$skip" ]; then skip=""; continue; fi',
    '  case "$a" in -c) skip=1 ;; -*) ;; *) sub="$a"; break ;; esac',
    "done",
    `if [ "$sub" = "${sub}" ]; then ${action}; fi`,
    `exec "${realGit}" "$@"`,
  ];
  fs.writeFileSync(path.join(wrap, "git"), `${script.join("\n")}\n`, { mode: 0o755 });
  return `${wrap}${path.delimiter}${process.env.PATH}`;
}

/** syncFromDefaultBranch for `dir` in process, with `PATH` (a git wrapper first), against a stub. */
async function syncThrough(t, dir, PATH = process.env.PATH) {
  const server = await stub(t);
  const scope = { org: "o", namespace: "ns", repo: { id: REPO_ID, slug: "acme/app" } };
  const result = await withEnv({ PATH, LOOM_BASE_URL: server.url, LOOM_API_KEY: TOKEN }, () =>
    withTmpdir(tempDir(t, "loom-instr-tmp-"), () => lib.syncFromDefaultBranch(scope, dir, { serverUrl: server.url })),
  );
  return { result, calls: server.calls };
}

const SKIPPED_GIT = { result: { ref: "refs/remotes/origin/main", skipped: "git" }, calls: [] };

test("an ls-tree failure, a failed git grep and a record that does not parse send no request", {
  skip: WINDOWS,
}, async (t) => {
  const dir = checkout(t, { "AGENTS.md": `- one ${tag(marker("a"))}\n` });
  assert.deepEqual(await syncThrough(t, dir, gitWrapper(t, "ls-tree", "exit 1")), SKIPPED_GIT);
  assert.deepEqual(await syncThrough(t, dir, gitWrapper(t, "grep", "exit 2")), SKIPPED_GIT);
  // A record with a line number: the list is not cut short at it, it is refused.
  const numbered = `printf 'refs/remotes/origin/main:AGENTS.md\\000%s\\000%s\\n' 1 '${tag(marker("a"))}'; exit 0`;
  assert.deepEqual(await syncThrough(t, dir, gitWrapper(t, "grep", numbered)), SKIPPED_GIT);
});

test("a slow git grep times out without holding the event loop, and sends no request", { skip: WINDOWS }, async (t) => {
  const dir = checkout(t, { "AGENTS.md": `- one ${tag(marker("a"))}\n` });
  let ticks = 0;
  const timer = setInterval(() => ticks++, 50);
  try {
    assert.deepEqual(await syncThrough(t, dir, gitWrapper(t, "grep", "exec sleep 5")), SKIPPED_GIT);
  } finally {
    clearInterval(timer);
  }
  assert.ok(ticks > 5, `the timer ran ${ticks} times while git was slow`);
});

test("too many markers, or markers in too many folders, skip the sync with no request", async (t) => {
  const hex = (i) => i.toString(16).padStart(12, "0");
  const many = Array.from({ length: 2001 }, (_, i) => `- r${i} ${tag(`loom:${hex(i)}.11111111`)}`).join("\n");
  const crowded = checkout(t, { "AGENTS.md": `${many}\n` });
  const tooMany = { result: { ref: "refs/remotes/origin/main", skipped: "too_many" }, calls: [] };
  assert.deepEqual(await syncThrough(t, crowded), tooMany);
  const folders = Object.fromEntries(
    Array.from({ length: 501 }, (_, i) => [`d${i}/AGENTS.md`, `- one ${tag(marker("a"))}\n`]),
  );
  assert.deepEqual(await syncThrough(t, checkout(t, folders)), tooMany, "1,503 candidate paths");
  // review names the count, not git.
  const home = tempDir(t, "loom-instr-home-");
  git(crowded, ["branch", "rules"]);
  const server = await stub(t);
  const result = await run(crowded, home, ["review", "main", "rules", "main"], { LOOM_BASE_URL: server.url });
  assert.deepEqual(
    [result.code, result.stdout],
    [1, "Loom: main has more than 2,000 Loom markers; nothing was sent.\n"],
  );
  assert.equal(server.calls.length, 0);
});

// --- the sync and its saved outcomes ------------------------------------------------------

/** Run syncFromDefaultBranch for `dir` in process, with its own temp dir. */
function syncer(t, server) {
  const tmp = tempDir(t, "loom-instr-tmp-");
  const scope = { org: "o", namespace: "ns", repo: { id: REPO_ID, slug: "acme/app" } };
  const env = { LOOM_BASE_URL: server.url, LOOM_API_KEY: TOKEN, LOOM_NAMESPACES: undefined };
  return {
    sync: (dir, opts = {}) =>
      withEnv(env, () =>
        withTmpdir(tmp, () => lib.syncFromDefaultBranch(scope, dir, { serverUrl: server.url, ...opts })),
      ),
    last: (dir) => withEnv(env, () => withTmpdir(tmp, () => lib.lastSyncOutcome(dir, REPO_ID))),
    tmp,
  };
}

test("sync sends only when the commit changed, and saves every outcome", async (t) => {
  const dir = checkout(t, { "AGENTS.md": `- one ${tag(marker("a"))}\n` });
  let answer = [200, { applied: true, present: 1 }];
  const server = await stub(t, () => answer);
  const { sync, last } = syncer(t, server);
  const now = 1_000_000_000_000;
  const first = await sync(dir, { now });
  assert.equal(first.outcome.ok, true);
  const body = syncs(server)[0].body;
  assert.equal(body.repo, `repo:${REPO_ID}`);
  assert.equal(body.repo_name, "acme/app");
  assert.deepEqual(body.namespaces, ["ns"]);
  assert.equal(body.include_taken_up, true);
  assert.equal(body.markers.length, 1);
  assert.equal(await sync(dir, { now: now + 1 }), null, "an unchanged commit sends nothing");
  assert.equal(syncs(server).length, 1);
  assert.equal(
    (await sync(dir, { now: now + 2, force: true })).outcome.ok,
    true,
    "the sync command ignores the saved outcome",
  );

  // A failed sync saves its outcome; a refused one waits a day, an unreachable one does not.
  commit(dir, { "AGENTS.md": "changed\n" });
  git(dir, ["update-ref", "refs/remotes/origin/main", "HEAD"]);
  answer = [404, { detail: "Not Found" }];
  await sync(dir, { now });
  const saved = last(dir);
  assert.deepEqual(
    { ok: saved.ok, why: saved.why, ns: saved.ns, unwritable: saved.unwritable, ref: saved.ref, at: saved.at },
    { ok: false, why: "old_server", ns: "ns", unwritable: [], ref: "refs/remotes/origin/main", at: now },
  );
  assert.equal(saved.commit, git(dir, ["rev-parse", "HEAD"]));
  const before = syncs(server).length;
  assert.equal(await sync(dir, { now: now + DAY_MS - 1 }), null, "old_server waits a day");
  answer = [500, {}];
  assert.equal((await sync(dir, { now: now + DAY_MS })).outcome.why, "http_500");
  assert.equal(
    (await sync(dir, { now: now + DAY_MS + 1 })).outcome.why,
    "http_500",
    "an HTTP error is retried at once",
  );
  assert.equal(syncs(server).length, before + 2);
});

test("an ok sync with unwritable namespaces is retried after a day and keeps the partial line", async (t) => {
  const dir = checkout(t, { "AGENTS.md": `- one ${tag(marker("a"))}\n` });
  let answer = [200, { unwritable_namespaces: ["team-x"] }];
  const server = await stub(t, () => answer);
  const { sync, last } = syncer(t, server);
  const now = 1_000_000_000_000;
  await sync(dir, { now });
  assert.match(lib.syncGapLine(last(dir)), /^partial: repository rules sync — this token cannot write team-x;/);
  assert.equal(await sync(dir, { now: now + DAY_MS - 1 }), null, "the same commit waits a day");
  await sync(dir, { now: now + DAY_MS });
  assert.equal(last(dir).at, now + DAY_MS, "the retry's time is saved");
  assert.match(lib.syncGapLine(last(dir)), /^partial:/, "the daily retry keeps the partial line");
  assert.equal(await sync(dir, { now: now + 2 * DAY_MS - 1 }), null, "and waits another day");
  answer = [200, {}];
  await sync(dir, { now: now + 2 * DAY_MS });
  assert.equal(lib.syncGapLine(last(dir)), "", "a retry answered with none clears the line");
  assert.equal(await sync(dir, { now: now + 5 * DAY_MS }), null, "and the commit is not sent again");

  // A second checkout of the same repository at the same commit has its own state.
  answer = [200, { unwritable_namespaces: ["team-x"] }];
  const other = tempDir(t, "loom-instr-clone-");
  git(other, ["clone", "-q", dir, "."]);
  git(other, ["remote", "set-url", "origin", ORIGIN]);
  git(other, ["update-ref", "refs/remotes/origin/main", "HEAD"]);
  const sent = syncs(server).length;
  await sync(other, { now: now + 5 * DAY_MS });
  assert.equal(syncs(server).length, sent + 1);
  assert.match(lib.syncGapLine(last(other)), /^partial:/);
});

// --- the script: plan -------------------------------------------------------------------------

const RULE = marker("a");

test("plan edits the real text, sends redacted files, and numbers its entries", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const original = "# Rules\nPGPASSWORD=hunter2-very-secret\n";
  const dir = checkout(t, { "AGENTS.md": original });
  const edits = [{ op: "insert", line: 3, lines: [`- Run make check ${tag(RULE)}`] }];
  const added = [ruleLine(RULE, "Run make check", { own_namespace: true })];
  const server = await stub(t, planAnswer(edits, { added }));
  const result = await run(dir, home, ["plan"], { LOOM_BASE_URL: server.url });
  assert.equal(result.code, 0, result.stdout + result.stderr);
  assert.equal(
    read(dir, "AGENTS.md"),
    `${original}- Run make check ${tag(RULE)}\n`,
    "the secret line is kept byte for byte",
  );
  const body = server.calls[0].body;
  assert.equal(body.client, "claude-code");
  assert.equal(body.target_path, "AGENTS.md");
  assert.deepEqual([body.namespaces, body.optional_namespaces, body.include_taken_up], [["ns"], [], true]);
  const sent = body.files.find((file) => file.path === "AGENTS.md").text;
  assert.ok(!sent.includes("hunter2") && sent.includes("[redacted]"), sent);
  assert.ok(!JSON.stringify(body).includes("hunter2"));
  const lines = result.stdout.split("\n");
  assert.equal(lines[0], "Loom added 1 rule to AGENTS.md (acme/app). Nothing is committed.");
  assert.equal(lines[1], "  1 + Run make check");
  assert.match(
    result.stdout,
    /\n {2}! Rule 1 comes from your private namespace; anyone who reads the repository will see it\.\n/,
  );

  // decline 1: the decline is recorded, then the line goes.
  server.calls.length = 0;
  const declined = await run(dir, home, ["decline", "1"], { LOOM_BASE_URL: server.url });
  assert.equal(declined.code, 0, declined.stdout);
  assert.equal(read(dir, "AGENTS.md"), original);
  assert.deepEqual(syncs(server)[0].body.declined, [{ marker: RULE }]);
  assert.deepEqual(syncs(server)[0].body.namespaces, ["ns"]);
  assert.equal(syncs(server)[0].body.include_taken_up, false);
  assert.match(
    declined.stdout,
    /^Loom: rule 1 \("Run make check"\) is declined and removed from AGENTS.md; say "undecline 1" to undo\.\n$/,
  );

  // An unknown number: exit 2 and no request.
  server.calls.length = 0;
  const unknown = await run(dir, home, ["decline", "9"], { LOOM_BASE_URL: server.url });
  assert.deepEqual([unknown.code, server.calls.length], [2, 0]);
  assert.match(unknown.stdout, /no rule 9 in the last plan of AGENTS.md/);
});

test("a second plan continues the numbers, and plan --memory N adds a skipped rule", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const dir = checkout(t, { "AGENTS.md": "# Rules\nUse npm\n" });
  const close = [ruleLine(marker("c"), "Use pnpm", { path: "AGENTS.md", line: 2, line_text: "Use npm" })];
  let answer = planAnswer([], { reason: "only_close", close });
  const server = await stub(t, (op, body) => answer(op, body));
  const first = await run(dir, home, ["plan"], { LOOM_BASE_URL: server.url });
  assert.match(first.stdout, /\n {2}1 \? Skipped "Use pnpm"/);
  const missing = await run(dir, home, ["plan", "--memory", "7"], { LOOM_BASE_URL: server.url });
  assert.deepEqual([missing.code, server.calls.length], [2, 1], "a number that is not a ? entry sends nothing");
  assert.match(missing.stdout, /Loom: 7 is not a skipped rule of the last plan of AGENTS.md; run the plan again\./);
  answer = planAnswer([{ op: "insert", line: 3, lines: [`Use pnpm ${tag(marker("c"))}`] }], {
    added: [ruleLine(marker("c"), "Use pnpm")],
  });
  const second = await run(dir, home, ["plan", "--memory", "1"], { LOOM_BASE_URL: server.url });
  assert.equal(second.code, 0, second.stdout);
  assert.deepEqual(server.calls[1].body.memory_ids, [close[0].memory_id]);
  assert.match(second.stdout, /\n {2}2 \+ Use pnpm/, "numbers continue on the first plan's output");
  const dry = await run(dir, home, ["plan", "--dry-run"], { LOOM_BASE_URL: server.url });
  assert.match(dry.stdout, /\n {2}\+ Use pnpm/);
});

test("plan --dry-run saves no plan", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const dir = checkout(t, { "AGENTS.md": "# Rules\n" });
  const edits = [{ op: "insert", line: 2, lines: [`r ${tag(RULE)}`] }];
  const server = await stub(t, planAnswer(edits, { added: [ruleLine(RULE, "r")] }));
  const dry = await run(dir, home, ["plan", "--dry-run"], { LOOM_BASE_URL: server.url });
  assert.equal(dry.code, 0, dry.stdout);
  assert.equal(read(dir, "AGENTS.md"), "# Rules\n");
  const saved = () => withTmpdir(home, () => lib.readSavedPlan(REPO_ID, dir));
  assert.equal(saved(), null);
  assert.equal((await run(dir, home, ["plan"], { LOOM_BASE_URL: server.url })).code, 0);
  assert.equal(saved().entries["1"].marker, RULE, "the plan without --dry-run saves it there");
});

test("plan exits 3 for a key block, a text that changed, and edits that do not reproduce the server's", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const edits = [{ op: "insert", line: 1, lines: [`x ${tag(RULE)}`] }];
  // A fake key block, its marker split so the repository's secret scan does not take it for a key.
  const [begin, end] = ["BEGIN", "END"].map((word) => `-----${word} RSA ${"PRIVATE"} KEY-----`);
  const keyed = checkout(t, { "AGENTS.md": `a\n${begin}\nAAA\nBBB\n${end}\n` });
  const server = await stub(t, planAnswer(edits, { added: [ruleLine(RULE, "x")] }));
  const key = await run(keyed, home, ["plan"], { LOOM_BASE_URL: server.url });
  assert.deepEqual([key.code, server.calls.length], [3, 0]);
  assert.match(key.stdout, /holds a private key block; Loom will not edit it/);

  const dir = checkout(t, { "AGENTS.md": "a\n" });
  const changed = await stub(t, (op, body) => {
    const [status, out] = planAnswer(edits)(op, body);
    return [status, { ...out, base_sha256: "0".repeat(64) }];
  });
  const moved = await run(dir, home, ["plan"], { LOOM_BASE_URL: changed.url });
  assert.equal(moved.code, 3);
  assert.match(moved.stdout, /AGENTS.md changed while Loom planned; nothing was written/);
  const wrong = await stub(t, (op, body) => {
    const [status, out] = planAnswer(edits)(op, body);
    return [status, { ...out, new_text: "something else\n" }];
  });
  const mismatch = await run(dir, home, ["plan"], { LOOM_BASE_URL: wrong.url });
  assert.equal(mismatch.code, 3);
  assert.match(
    mismatch.stdout,
    /could not apply the edits to AGENTS.md exactly; nothing was written\. Please report this\./,
  );
  assert.doesNotMatch(mismatch.stdout, /changed while/);
  assert.equal(read(dir, "AGENTS.md"), "a\n");
});

test("plan exits 2 on no_namespace, not_readable, an unknown op and a target outside the loaded files", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const dir = checkout(t, { "AGENTS.md": "a\n", "README.md": "r\n" });
  const reason = (out) => async () => (await stub(t, () => [200, base(out)])).url;
  for (const [make, words] of [
    [reason({ reason: "no_namespace" }), /no namespace to read rules from; pass --namespace/],
    [
      reason({ reason: "not_readable", refused_namespace: "team" }),
      /cannot read team; ask its admin for viewer access/,
    ],
    [
      async () => (await stub(t, () => [404, { detail: "Not Found" }])).url,
      /does not have repository rules yet; it needs an update/,
    ],
  ]) {
    const result = await run(dir, home, ["plan"], { LOOM_BASE_URL: await make() });
    assert.equal(result.code, 2, result.stdout);
    assert.match(result.stdout, words);
  }
  const server = await stub(t);
  const outside = await run(dir, home, ["plan", "--target", "README.md"], { LOOM_BASE_URL: server.url });
  assert.deepEqual([outside.code, server.calls.length], [2, 0]);
  assert.match(outside.stdout, /README.md is not a file Claude Code or Codex loads; pass --target/);
});

test("a checkout with no remote that names a repository exits 2 and asks nothing", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const server = await stub(t);
  // No remote, and a remote with no repository identity.
  for (const remotes of [[], [["origin", "https://git.example/acme/api@v2"]]]) {
    const dir = checkout(t, { "AGENTS.md": "a\n" }, { remotes, track: "origin" });
    for (const args of [["plan"], ["sync"]]) {
      const out = await run(dir, home, args, { LOOM_BASE_URL: server.url });
      assert.equal(out.code, 2, args.join(" "));
      assert.equal(
        out.stdout,
        "Loom: this checkout has no git remote that names a repository; Loom files rules per repository.\n",
      );
    }
  }
  assert.deepEqual(server.calls, []);
});

test("plan --ci exits 1 on out_of_date_unread and writes nothing", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const dir = checkout(t, { "AGENTS.md": "# Rules\n" });
  const gap =
    "unavailable: out-of-date check — the server has not read its repository list since it started; " +
    "run the plan again in a minute (rules from team were left out)";
  const edits = [{ op: "insert", line: 2, lines: [`- Run make check ${tag(RULE)}`] }];
  const answer = planAnswer(edits, {
    added: [ruleLine(RULE, "Run make check")],
    unavailable: [gap],
    notes: ["out_of_date_unread"],
  });
  const server = await stub(t, answer);
  const ci = await run(dir, home, ["plan", "--ci"], { LOOM_BASE_URL: server.url, LOOM_NAMESPACES: "team" });
  assert.equal(ci.code, 1, ci.stdout);
  assert.equal(read(dir, "AGENTS.md"), "# Rules\n");
  assert.equal(
    ci.stdout,
    `${gap}\nLoom: the out-of-date check could not be read, so this plan is incomplete; nothing was written. ` +
      "Run the workflow again in a few minutes.\n",
  );

  const local = await run(dir, home, ["plan"], { LOOM_BASE_URL: server.url });
  assert.equal(local.code, 0, local.stdout);
  assert.equal(read(dir, "AGENTS.md"), `# Rules\n- Run make check ${tag(RULE)}\n`);
  assert.ok(local.stdout.split("\n").includes(gap), local.stdout);
});

test("symlinked CLAUDE.md targets AGENTS.md and the link survives the write", { skip: WINDOWS }, async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const dir = checkout(t, { "AGENTS.md": "# Rules\n" });
  fs.symlinkSync("AGENTS.md", path.join(dir, "CLAUDE.md"));
  const server = await stub(
    t,
    planAnswer([{ op: "insert", line: 2, lines: [`r ${tag(RULE)}`] }], { added: [ruleLine(RULE, "r")] }),
  );
  const result = await run(dir, home, ["plan"], { LOOM_BASE_URL: server.url });
  assert.equal(result.code, 0, result.stdout);
  assert.ok(fs.lstatSync(path.join(dir, "CLAUDE.md")).isSymbolicLink());
  assert.equal(read(dir, "AGENTS.md"), `# Rules\nr ${tag(RULE)}\n`);
  assert.deepEqual(
    server.calls[0].body.files.map((file) => file.path),
    ["AGENTS.md"],
  );

  const outside = tempDir(t, "loom-instr-outside-");
  fs.writeFileSync(path.join(outside, "rules.md"), "x\n");
  const linked = checkout(t, {});
  fs.symlinkSync(path.join(outside, "rules.md"), path.join(linked, "CLAUDE.md"));
  const out = await run(linked, home, ["plan", "--target", "CLAUDE.md"], { LOOM_BASE_URL: server.url });
  assert.equal(out.code, 2);
  assert.match(out.stdout, /CLAUDE.md links outside the repository; pass --target/);
});

test("with core.symlinks=false a CLAUDE.md link checked out as text targets AGENTS.md", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const dir = checkout(t, { "AGENTS.md": "# Rules\n" });
  git(dir, ["config", "core.symlinks", "false"]);
  const blob = execFileSync("git", ["hash-object", "-w", "--stdin"], {
    cwd: dir,
    input: "AGENTS.md",
    encoding: "utf8",
  });
  git(dir, ["update-index", "--add", "--cacheinfo", `120000,${blob.trim()},CLAUDE.md`]);
  git(dir, ["checkout", "--", "CLAUDE.md"]);
  assert.ok(!fs.lstatSync(path.join(dir, "CLAUDE.md")).isSymbolicLink());
  assert.equal(read(dir, "CLAUDE.md"), "AGENTS.md");
  assert.equal((await run(dir, home, ["target"])).stdout, "AGENTS.md\n");
  const server = await stub(
    t,
    planAnswer([{ op: "insert", line: 2, lines: [`r ${tag(RULE)}`] }], { added: [ruleLine(RULE, "r")] }),
  );
  const result = await run(dir, home, ["plan"], { LOOM_BASE_URL: server.url });
  assert.equal(result.code, 0, result.stdout);
  const body = server.calls[0].body;
  assert.deepEqual([body.target_path, body.files.map((file) => file.path)], ["AGENTS.md", ["AGENTS.md"]]);
  assert.equal(read(dir, "AGENTS.md"), `# Rules\nr ${tag(RULE)}\n`);
  assert.equal(read(dir, "CLAUDE.md"), "AGENTS.md");
});

test("a bare checkout targets AGENTS.md, and Codex with only AGENTS.override.md targets it", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const bare = checkout(t, {});
  for (const script of [BIN, CODEX_BIN])
    assert.equal((await run(bare, home, ["target"], {}, script)).stdout, "AGENTS.md\n");
  const empty = checkout(t, { "CLAUDE.md": "" });
  assert.equal((await run(empty, home, ["target"])).stdout, "CLAUDE.md\n", "one empty CLAUDE.md is still chosen");
  const override = checkout(t, { "AGENTS.override.md": "# Local\n" });
  assert.equal((await run(override, home, ["target"], {}, CODEX_BIN)).stdout, "AGENTS.override.md\n");
  assert.equal((await run(override, home, ["target"])).stdout, "AGENTS.md\n");
  const server = await stub(
    t,
    planAnswer([{ op: "insert", line: 2, lines: [`r ${tag(RULE)}`] }], { added: [ruleLine(RULE, "r")] }),
  );
  const result = await run(override, home, ["plan"], { LOOM_BASE_URL: server.url }, CODEX_BIN);
  assert.equal(result.code, 0, result.stdout);
  assert.deepEqual([server.calls[0].body.client, server.calls[0].body.target_path], ["codex", "AGENTS.override.md"]);
  assert.equal(read(override, "AGENTS.override.md"), `# Local\nr ${tag(RULE)}\n`);
  assert.ok(!fs.existsSync(path.join(override, "AGENTS.md")));
});

// --- the script: decline, keep, undecline -------------------------------------------------------

/** A checkout planned once: AGENTS.md holds `text`, the plan answered `answer`. */
async function planned(t, text, edits, extra) {
  const home = tempDir(t, "loom-instr-home-");
  const dir = checkout(t, { "AGENTS.md": text });
  let reply = planAnswer(edits, extra);
  const server = await stub(t, (op, body) => reply(op, body));
  const first = await run(dir, home, ["plan"], { LOOM_BASE_URL: server.url });
  assert.equal(first.code, 0, first.stdout);
  server.calls.length = 0;
  return {
    dir,
    server,
    answer: (fn) => (reply = fn),
    run: (args, env = {}) => run(dir, home, args, { LOOM_BASE_URL: server.url, ...env }),
  };
}

test("decline of a team rule with a viewer token prints the writer line and leaves the file as it is", async (t) => {
  const added = [ruleLine(RULE, "Team rule", { namespace: "team-x" })];
  const p = await planned(t, "a\n", [{ op: "insert", line: 2, lines: [`Team rule ${tag(RULE)}`] }], { added });
  const before = read(p.dir, "AGENTS.md");
  p.answer(() => [200, { reason: "not_writable", refused_namespace: "team-x" }]);
  const result = await p.run(["decline", "1", "--namespace", "other"]);
  assert.equal(result.code, 2);
  const body = syncs(p.server)[0].body;
  assert.deepEqual(
    [body.namespaces, body.optional_namespaces, body.include_taken_up],
    [["team-x"], [], false],
    "the entry's namespace wins",
  );
  assert.equal(
    result.stdout,
    "Loom: this token can read team-x but not write it; declines and syncs need writer access. Ask its admin, or in CI give LOOM_API_KEY writer on team-x.\n" +
      "Loom: nothing was recorded and AGENTS.md was not changed.\n",
  );
  assert.equal(read(p.dir, "AGENTS.md"), before);
  p.answer(() => [200, { unmatched: 1 }]);
  const gone = await p.run(["decline", "1"]);
  assert.equal(gone.code, 1);
  assert.match(
    gone.stdout,
    /^Loom: rule 1 no longer matches one active memory in team-x\.\nLoom: nothing was recorded/,
  );
  assert.equal(read(p.dir, "AGENTS.md"), before);
  p.answer(() => [200, { declined: 0, unmatched: 0 }]);
  assert.equal((await p.run(["decline", "1"])).code, 0, "a repeated decline still edits the file");
  assert.equal(read(p.dir, "AGENTS.md"), "a\n");
});

test("keep N restores the removed line, and decline N on a removal points to keep", async (t) => {
  const old = `old rule ${tag(marker("b"))}`;
  const removed = [ruleLine(marker("b"), old, { path: "AGENTS.md", line: 2, reason: "deleted in Loom" })];
  const p = await planned(t, `# Rules\n${old}\nlast\n`, [{ op: "remove", line: 2 }], { removed });
  assert.equal(read(p.dir, "AGENTS.md"), "# Rules\nlast\n");
  const wrong = await p.run(["decline", "1"]);
  assert.deepEqual([wrong.code, wrong.stdout], [2, 'Loom: 1 is a removal; say "keep 1" to keep the line.\n']);
  const kept = await p.run(["keep", "1"]);
  assert.equal(kept.code, 0, kept.stdout);
  assert.deepEqual(syncs(p.server)[0].body.kept, [{ marker: marker("b") }]);
  assert.equal(read(p.dir, "AGENTS.md"), `# Rules\n${old}\nlast\n`);
  assert.match(kept.stdout, /is back in AGENTS.md and kept/);
  // A target that moved on since the plan: kept, and the person puts the line back.
  write(p.dir, { "AGENTS.md": "rewritten\n" });
  const moved = await p.run(["keep", "1"]);
  assert.match(moved.stdout, /changed since the plan, so put the line back with git checkout -p AGENTS.md/);
  assert.equal(read(p.dir, "AGENTS.md"), "rewritten\n");
});

test("keep 2 3 restores both removed lines, in either order and in separate runs", async (t) => {
  const [a, b, r] = [marker("b"), marker("c"), marker("e")];
  const text = `# Rules\nA ${tag(a)}\nB ${tag(b)}\nlast\n`;
  // Descending, as the server sends them: both removed lines go back before "last" (line 2).
  const edits = [
    { op: "insert", line: 5, lines: [`R ${tag(r)}`] },
    { op: "remove", line: 3 },
    { op: "remove", line: 2 },
  ];
  const extra = {
    added: [ruleLine(r, "R")],
    removed: [
      ruleLine(a, "A", { path: "AGENTS.md", line: 2, reason: "deleted in Loom" }),
      ruleLine(b, "B", { path: "AGENTS.md", line: 3, reason: "deleted in Loom" }),
    ],
  };
  const restored = `${text}R ${tag(r)}\n`;
  for (const runs of [[["2", "3"]], [["3", "2"]], [["3"], ["2"]]]) {
    const p = await planned(t, text, edits, extra);
    assert.equal(read(p.dir, "AGENTS.md"), `# Rules\nlast\nR ${tag(r)}\n`);
    for (const numbers of runs) {
      const kept = await p.run(["keep", ...numbers]);
      assert.equal(kept.code, 0, kept.stdout);
      assert.doesNotMatch(kept.stdout, /git checkout -p/);
    }
    assert.equal(read(p.dir, "AGENTS.md"), restored, runs.map((n) => `keep ${n.join(" ")}`).join(", "));
  }
});

test("decline, then add N anyway, keeps the first plan's numbers", async (t) => {
  const [x, r, c] = [marker("b"), marker("e"), marker("c")];
  const added = [ruleLine(r, "R1")];
  const removed = [ruleLine(x, "X", { path: "AGENTS.md", line: 2, reason: "deleted in Loom" })];
  const close = [ruleLine(c, "C", { path: "AGENTS.md", line: 1, line_text: "# Rules" })];
  const edits = [
    { op: "insert", line: 4, lines: [`R1 ${tag(r)}`] },
    { op: "remove", line: 2 },
  ];
  const p = await planned(t, `# Rules\nX ${tag(x)}\nlast\n`, edits, { added, removed, close });
  assert.equal(read(p.dir, "AGENTS.md"), `# Rules\nlast\nR1 ${tag(r)}\n`);
  assert.equal((await p.run(["decline", "1"])).code, 0);
  assert.equal(read(p.dir, "AGENTS.md"), "# Rules\nlast\n");
  // "add 3 anyway": the plan of the declined file's text continues at 4, and line 2 moves down.
  p.answer(planAnswer([{ op: "insert", line: 2, lines: [`C ${tag(c)}`] }], { added: [ruleLine(c, "C")] }));
  const anyway = await p.run(["plan", "--memory", "3"]);
  assert.equal(anyway.code, 0, anyway.stdout);
  assert.match(anyway.stdout, /\n {2}4 \+ C /);
  const kept = await p.run(["keep", "2"]);
  assert.equal(kept.code, 0, kept.stdout);
  assert.match(kept.stdout, /^Loom: line 2 \("X"\) is back in AGENTS.md and kept;/);
  assert.equal(read(p.dir, "AGENTS.md"), `# Rules\nC ${tag(c)}\nX ${tag(x)}\nlast\n`);
  assert.match((await p.run(["decline", "1"])).stdout, /^Loom: rule 1 \("R1"\) is declined/, "1 still names R1");
});

test("decline N on a rewrite puts the old line back", async (t) => {
  const newMarker = marker("c", "44444444");
  const updated = [ruleLine(newMarker, "new", { path: "AGENTS.md", line: 2 })];
  const original = `a\nold ${tag(marker("c", "33333333"))}\n`;
  const p = await planned(t, original, [{ op: "replace", line: 2, lines: [`new ${tag(newMarker)}`] }], { updated });
  assert.equal(read(p.dir, "AGENTS.md"), `a\nnew ${tag(newMarker)}\n`);
  const result = await p.run(["decline", "1"]);
  assert.equal(result.code, 0, result.stdout);
  assert.deepEqual(syncs(p.server)[0].body.declined, [{ marker: newMarker }]);
  assert.equal(read(p.dir, "AGENTS.md"), original);
  assert.match(
    result.stdout,
    /^Loom: the rewrite of line 2 \("new"\) is declined and the old line is back in AGENTS.md/,
  );
});

test("undecline sends undeclined by number, marker and memory id, and names what went wrong", async (t) => {
  const added = [ruleLine(RULE, "r")];
  const p = await planned(t, "a\n", [{ op: "insert", line: 2, lines: [`r ${tag(RULE)}`] }], { added });
  p.answer(() => [200, { undeclined: 1 }]);
  for (const arg of ["1", RULE, added[0].memory_id]) {
    const result = await p.run(["undecline", arg]);
    assert.equal(result.code, 0, result.stdout);
    assert.match(result.stdout, /can be offered again; run the plan to add it/);
  }
  assert.deepEqual(
    syncs(p.server).map((call) => call.body.undeclined),
    [["aaaaaaaaaaaa"], ["aaaaaaaaaaaa"], ["aaaaaaaaaaaa"]],
  );
  p.answer(() => [200, { undeclined: 0 }]);
  assert.equal((await p.run(["undecline", "1"])).stdout, "Loom: rule 1 is not declined in ns; nothing to undo.\n");
  p.answer(() => [200, { unmatched: 1, unwritable_namespaces: ["team-x"] }]);
  const writer = await p.run(["undecline", RULE]);
  assert.equal(writer.code, 2);
  assert.match(writer.stdout, /^Loom: this token can read team-x but not write it;/);
  p.answer(() => [200, { unmatched: 1 }]);
  const outside = await p.run(["undecline", RULE]);
  assert.equal(outside.code, 2);
  assert.match(
    outside.stdout,
    /^Loom: no rule this token can change matches loom:aaaaaaaaaaaa\.11111111 in ns; for a team namespace, pass --namespace <ns> \(writer access needed\)\./,
  );
});

// --- the script: review, decline --branch, foreign-commits ------------------------------------------

/** main holds `kept` and `rewritten`; branch loom-rules has a Loom commit that adds
 *  `added`, removes `kept` and rewrites `rewritten`, then a person's commit. */
function rulesBranch(t) {
  const keptMarker = marker("d");
  const rewrittenOld = marker("f", "11111111");
  const rewrittenNew = marker("f", "22222222");
  const addedMarker = marker("e");
  const personMarker = marker("9");
  const dir = checkout(t, { "AGENTS.md": `# Rules\nkeep ${tag(keptMarker)}\nx ${tag(rewrittenOld)}\n` });
  git(dir, ["checkout", "-q", "-b", "loom-rules"]);
  commit(dir, { "AGENTS.md": `# Rules\nx2 ${tag(rewrittenNew)}\nnew ${tag(addedMarker)}\n` }, loomMessage, LOOM);
  commit(dir, { "sub/AGENTS.md": `mine ${tag(personMarker)}\n` }, "a person's rule");
  git(dir, ["checkout", "-q", "main"]);
  return { dir, keptMarker, rewrittenOld, rewrittenNew, addedMarker, personMarker };
}

test("review picks declined and kept markers from the trees", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const r = rulesBranch(t);
  // The end state: the reviewer dropped `new` and kept `keep` (main's text again).
  const server = await stub(t, () => [200, {}]);
  const result = await run(r.dir, home, ["review", "main", "loom-rules", "main"], { LOOM_BASE_URL: server.url });
  assert.equal(result.code, 0, result.stdout);
  const body = syncs(server)[0].body;
  // The reverted rewrite is declined too: its new text is not in the end state.
  const markers = (list) => list.map((entry) => entry.marker).sort();
  assert.deepEqual(
    markers(body.declined),
    [r.addedMarker, r.rewrittenNew].sort(),
    "a person's commit counts only with --all-commits",
  );
  assert.deepEqual(body.kept, [{ marker: r.keptMarker }], "a rewrite is not kept");
  const all = await stub(t, () => [200, {}]);
  await run(r.dir, home, ["review", "main", "loom-rules", "main", "--all-commits", "--declines-only"], {
    LOOM_BASE_URL: all.url,
  });
  const allBody = syncs(all)[0].body;
  assert.deepEqual(markers(allBody.declined), [r.addedMarker, r.rewrittenNew, r.personMarker].sort());
  assert.deepEqual(allBody.kept, []);
});

test("decline --branch declines personal-namespace markers with the local namespaces", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const r = rulesBranch(t);
  const server = await stub(t, () => [200, { declined: 3 }]);
  const result = await run(r.dir, home, ["decline", "--branch", "loom-rules", "--namespace", "mine"], {
    LOOM_BASE_URL: server.url,
  });
  assert.equal(result.code, 0, result.stdout);
  const body = syncs(server)[0].body;
  assert.deepEqual(body.namespaces, ["mine"]);
  assert.deepEqual(body.kept, []);
  assert.ok(body.declined.some((m) => m.marker === r.personMarker));
  assert.match(
    result.stdout,
    /^Loom: 3 rules from loom-rules are declined; Loom will not offer them again unless a memory changes\.\n$/,
  );
  const local = await stub(t, () => [200, { unmatched: 1 }]);
  const own = await run(r.dir, home, ["decline", "--branch", "loom-rules"], { LOOM_BASE_URL: local.url });
  const ownBody = syncs(local)[0].body;
  assert.deepEqual([ownBody.namespaces, ownBody.include_taken_up], [["ns"], true]);
  assert.match(own.stdout, / 1 is not a rule Loom can decline from this token\.\n$/);

  const none = await stub(t);
  const missing = await run(r.dir, home, ["decline", "--branch", "nope"], { LOOM_BASE_URL: none.url });
  assert.equal(missing.code, 2);
  assert.match(missing.stdout, /no branch nope in this checkout/);
  const ci = await run(r.dir, home, ["decline", "--branch", "loom-rules", "--ci"], {
    LOOM_BASE_URL: none.url,
    LOOM_NAMESPACES: "a",
  });
  assert.equal(ci.code, 2);
  assert.equal(none.calls.length, 0);
});

test("decline --branch on a conflicted branch and in a fork checkout", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const dir = checkout(
    t,
    { "AGENTS.md": "line\n" },
    {
      remotes: [
        ["origin", "https://github.com/me/app.git"],
        ["upstream", ORIGIN],
      ],
      track: "upstream",
    },
  );
  git(dir, ["checkout", "-q", "-b", "loom-rules"]);
  commit(dir, { "AGENTS.md": `line ${tag(RULE)}\n` }, loomMessage, LOOM);
  git(dir, ["checkout", "-q", "main"]);
  commit(dir, { "AGENTS.md": "line changed\n" });
  git(dir, ["update-ref", "refs/remotes/upstream/main", "HEAD"]);
  const server = await stub(t, () => [200, {}]);
  const result = await run(dir, home, ["decline", "--branch", "loom-rules"], { LOOM_BASE_URL: server.url });
  assert.equal(result.code, 0, result.stdout);
  assert.deepEqual(syncs(server)[0].body.declined, [{ marker: RULE }]);
});

test("foreign-commits and isLoomCommit agree", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const dir = checkout(t, { "AGENTS.md": "a\n", "other.md": "o\n" });
  git(dir, ["checkout", "-q", "-b", "loom-rules"]);
  commit(dir, { "AGENTS.md": `a\nr ${tag(RULE)}\n` }, loomMessage, LOOM);
  const amended = commit(dir, { "AGENTS.md": `a\nr2 ${tag(RULE)}\n` }, loomMessage, {
    author: { name: "Loom", email: BOT },
    committer: PERSON,
  });
  commit(dir, { "AGENTS.md": `a\nr3 ${tag(RULE)}\n` }, loomMessage, {
    author: { name: "Loom", email: BOT },
    committer: { name: "GitHub", email: "noreply@github.com" },
  });
  // An automatic merge of main ("Update branch"), and a merge that resolved a conflict.
  git(dir, ["checkout", "-q", "main"]);
  commit(dir, { "other.md": "o2\n" });
  git(dir, ["checkout", "-q", "loom-rules"]);
  git(dir, ["merge", "-q", "--no-edit", "main"]);
  git(dir, ["checkout", "-q", "main"]);
  commit(dir, { "AGENTS.md": "a\nmain's line\n" });
  git(dir, ["checkout", "-q", "loom-rules"]);
  // Through git(): a merge without a committer identity stops before it starts.
  assert.throws(
    () => git(dir, ["merge", "-q", "--no-edit", "main"]),
    (e) => /CONFLICT/.test(e.stdout),
  );
  write(dir, { "AGENTS.md": `a\nmain's line\nr3 ${tag(RULE)}\n` });
  git(dir, ["add", "AGENTS.md"]);
  git(dir, ["commit", "-q", "--no-edit"]);
  const conflictMerge = git(dir, ["rev-parse", "HEAD"]);
  const result = await run(dir, home, ["foreign-commits", "main", "loom-rules"]);
  assert.equal(result.code, 0, result.stdout);
  assert.deepEqual(result.stdout.trim().split("\n").sort(), [amended, conflictMerge].sort());
});

// --- the script: sync, --ci and the hooks' server ----------------------------------------------------

test("--ci sends LOOM_NAMESPACES with include_taken_up false, and exits 2 with no request when it is empty", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const r = rulesBranch(t);
  const server = await stub(t, () => [200, {}]);
  for (const args of [
    ["sync", "--ci"],
    ["decline", RULE, "--ci"],
    ["review", "main", "loom-rules", "main", "--ci"],
  ]) {
    const empty = await run(r.dir, home, args, { LOOM_BASE_URL: server.url, LOOM_NAMESPACES: "" });
    assert.equal(empty.code, 2, args.join(" "));
    assert.match(empty.stdout, /no namespace to read rules from/);
  }
  assert.equal(server.calls.length, 0);
  for (const args of [
    ["sync", "--ci"],
    ["decline", RULE, "--ci"],
    ["review", "main", "loom-rules", "main", "--ci"],
  ]) {
    const result = await run(r.dir, home, args, { LOOM_BASE_URL: server.url, LOOM_NAMESPACES: "ci-a,ci-b" });
    assert.equal(result.code, 0, `${args.join(" ")}: ${result.stdout}`);
  }
  for (const call of syncs(server)) {
    assert.deepEqual(
      [call.body.namespaces, call.body.optional_namespaces, call.body.include_taken_up],
      [["ci-a", "ci-b"], [], false],
    );
  }
});

test("sync prints the counts and the partial line, and an N-1 server exits 2", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const dir = checkout(t, { "AGENTS.md": `- one ${tag(RULE)}\n` });
  const server = await stub(t, () => [200, { present: 1, unwritable_namespaces: ["team-x"] }]);
  const result = await run(dir, home, ["sync"], { LOOM_BASE_URL: server.url });
  assert.equal(result.code, 0, result.stdout);
  assert.match(
    result.stdout,
    /^Loom: synced 1 marker from origin\/main at [0-9a-f]{12}: 1 recorded as present, 0 unmatched\.\npartial: repository rules sync — this token cannot write team-x;/,
  );
  const again = await run(dir, home, ["sync"], { LOOM_BASE_URL: server.url });
  assert.equal(again.code, 0);
  assert.equal(syncs(server).length, 2, "the sync command ignores the saved outcome");
  const old = await stub(t, () => [404, {}]);
  const n1 = await run(dir, home, ["sync"], { LOOM_BASE_URL: old.url });
  assert.equal(n1.code, 2);
  assert.match(n1.stdout, /does not have repository rules yet/);
});

test("the checkout's code namespace reaches optional_namespaces on plan, a marker decline and the sync", async (t) => {
  const { writeCache } = await import("../lib/repo-scope.mjs");
  const home = tempDir(t, "loom-instr-home-");
  const dir = checkout(t, { "AGENTS.md": `- one ${tag(RULE)}\n` });
  const server = await stub(t, planAnswer([], { reason: "all_stated" }));
  const lookup = { indexed: true, primaryNamespace: "team", org: "o" };
  writeCache(dir, lookup, home, { serverUrl: server.url, token: TOKEN });
  for (const args of [["plan"], ["decline", RULE], ["sync"]]) {
    const result = await run(dir, home, args, { LOOM_BASE_URL: server.url });
    assert.equal(result.code, 0, `${args.join(" ")}: ${result.stdout}`);
  }
  // SessionStart's sync names no namespaces: it reads the same cached lookup.
  const { sync, tmp } = syncer(t, server);
  writeCache(dir, lookup, tmp, { serverUrl: server.url, token: TOKEN });
  assert.equal((await sync(dir)).outcome.ok, true);
  assert.deepEqual(
    server.calls.map((call) => [call.op, call.body.namespaces, call.body.optional_namespaces]),
    [
      ["memory.instructions_plan", ["ns"], ["team"]],
      ["memory.instructions_sync", ["ns"], ["team"]],
      ["memory.instructions_sync", ["ns"], ["team"]],
      ["memory.instructions_sync", ["ns"], ["team"]],
    ],
  );
});

test("sync names a checkout with no remote of the repository apart from a ref git cannot read", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const dir = checkout(t, { "AGENTS.md": `- one ${tag(RULE)}\n` });
  const server = await stub(t);
  const missing = await run(dir, home, ["sync", "--ref", "refs/remotes/origin/nope"], { LOOM_BASE_URL: server.url });
  assert.deepEqual(
    [missing.code, missing.stdout],
    [1, "Loom: git could not read origin/nope; the sync was skipped.\n"],
  );
  git(dir, ["update-ref", "-d", "refs/remotes/origin/main"]);
  const none = await run(dir, home, ["sync"], { LOOM_BASE_URL: server.url });
  assert.deepEqual([none.code, none.stdout], [2, "Loom: no remote of this checkout is acme/app; nothing to sync.\n"]);
  assert.equal(server.calls.length, 0);
});

test("plan and decline from the agent's shell reach the server SessionStart saved", async (t) => {
  const { saveInstall } = await import("../lib/plugin-options.mjs");
  const home = tempDir(t, "loom-instr-home-");
  const r = rulesBranch(t);
  const hooks = await stub(t, planAnswer([], { reason: "all_stated" }));
  const other = await stub(t, () => [200, {}]);
  fs.mkdirSync(path.join(home, ".loom"));
  fs.writeFileSync(path.join(home, ".loom", "config.json"), JSON.stringify({ url: other.url, token: TOKEN }));
  const plugin = { CLAUDE_PLUGIN_ROOT: "/plugin" };
  saveInstall({ ...plugin, CLAUDE_PLUGIN_OPTION_SERVER_URL: `${hooks.url}/mcp?toolset=coding` }, { tmp: home });
  const shell = { LOOM_API_KEY: undefined };
  for (const args of [["plan"], ["decline", RULE], ["decline", "--branch", "loom-rules"]]) {
    const result = await run(r.dir, home, args, shell);
    assert.equal(result.code, 0, `${args.join(" ")}: ${result.stdout}`);
  }
  assert.deepEqual(
    hooks.calls.map((call) => call.op),
    ["memory.instructions_plan", "memory.instructions_sync", "memory.instructions_sync"],
  );
  assert.equal(other.calls.length, 0);
  const ci = await run(r.dir, home, ["sync", "--ci"], { ...shell, LOOM_BASE_URL: other.url, LOOM_NAMESPACES: "ci" });
  assert.equal(ci.code, 0, ci.stdout);
  assert.deepEqual(
    other.calls.map((call) => call.op),
    ["memory.instructions_sync"],
    "--ci skips the saved server",
  );

  // A saved invalid endpoint: the fixed message, exit 2, and no request.
  assert.throws(() => saveInstall({ ...plugin, CLAUDE_PLUGIN_OPTION_SERVER_URL: hooks.url }, { tmp: home }), {
    name: "EndpointError",
  });
  const before = hooks.calls.length + other.calls.length;
  const invalid = await run(r.dir, home, ["plan"], shell);
  assert.equal(invalid.code, 2);
  assert.match(invalid.stdout, /configure server_url as the full MCP URL/);
  assert.equal(hooks.calls.length + other.calls.length, before);
});

test("offer off persists per repository", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const dir = checkout(t, {});
  const off = await run(dir, home, ["offer", "off"]);
  assert.equal(off.stdout, 'Loom will not suggest rules for acme/app again; say "offer on" to undo.\n');
  const config = JSON.parse(fs.readFileSync(path.join(home, ".loom", "config.json"), "utf8"));
  assert.deepEqual(config.instructions_offer[REPO_ID], { off: true });
});

// --- the session-start offer ------------------------------------------------------------------

const WEEK_MS = 7 * DAY_MS;
const OFFER_KEY = `instructions_offer:${REPO_ID}`;
const OFFER_SCOPE = { org: "o", namespace: "ns", repo: { id: REPO_ID, slug: "acme/app" } };
const SHOWN_AT = 1765500000;
const fresh = (n, now, target = "AGENTS.md") => ({ pending: { n, target, at: now } });
// Higher-slot items (design 04's review lines) that fill the section's three lines.
const fullSection = [2, 2, 3].map((slot, i) => ({ slot, key: `review-${i}`, line: `review line ${i}`, noun: "x" }));

/** The offer's calls in process, with their own config file and temp dir;
 *  `mode` is LOOM_MODE. `spawned` lists the refreshes they started as
 *  {argv, job}: the spawn is recorded and nothing runs. */
function offerBox(t, mode = "both") {
  const dir = tempDir(t, "loom-instr-offer-");
  const config = path.join(dir, "config.json");
  const spawned = [];
  const spawnImpl = (exe, argv) => {
    spawned.push({ argv, job: JSON.parse(fs.readFileSync(argv.at(-1), "utf8")) });
    return { on() {}, unref() {} };
  };
  const env = {
    LOOM_CONFIG_FILE: config,
    LOOM_MODE: mode,
    CLAUDE_PLUGIN_ROOT: undefined,
    CLAUDE_PLUGIN_OPTION_SERVER_URL: undefined,
    CLAUDE_CODE_MCP_SERVER_URL: undefined,
  };
  const inBox = (fn) => withEnv(env, () => withTmpdir(dir, fn));
  const job = { root: "/checkout", client: "codex" };
  return {
    dir,
    spawned,
    seed: (state) => fs.writeFileSync(config, JSON.stringify({ instructions_offer: { [REPO_ID]: state } })),
    patch: (state) => inBox(() => lib.setOfferState(REPO_ID, state)),
    state: () => inBox(() => lib.offerState(REPO_ID)),
    provide: (now, scope = OFFER_SCOPE) =>
      inBox(() => lib.instructionsOfferProvider({ scope, ...job, now, spawnImpl })),
    yields: (items) => inBox(() => lib.offerYields(items, "s1")),
    note: (printed, now = Date.now()) =>
      inBox(() => lib.noteOfferPrinted(REPO_ID, printed, job, { sessionId: "s1", now, spawnImpl })),
    asked: () => inBox(() => attention.questionAsked("s1")),
    markAsked: () => inBox(() => attention.markQuestionAsked("s1")),
    compose: (items, now = Date.now()) => attention.compose({ items, now, tmp: dir, durable: dir }),
    jobs: () => fs.readdirSync(dir).filter((name) => name.startsWith("loom-instructions-offer-")),
  };
}

/** A PATH whose `git` logs every call to `log` and is the real git. */
function gitLogger(t) {
  const log = path.join(tempDir(t, "loom-instr-gitlog-"), "calls");
  const realGit = execFileSync("sh", ["-c", "command -v git"], { encoding: "utf8" }).trim();
  const wrap = tempDir(t, "loom-instr-git-");
  fs.writeFileSync(path.join(wrap, "git"), `#!/bin/sh\necho "$*" >> "${log}"\nexec "${realGit}" "$@"\n`, {
    mode: 0o755,
  });
  return { PATH: `${wrap}${path.delimiter}${process.env.PATH}`, called: () => fs.existsSync(log) };
}

test("the offer line stays within 40 tokens, names the file the agent loads, and counts 9+ above 9", () => {
  assert.equal(
    lib.offerLine(3, "acme/app", "AGENTS.md"),
    "3 memories for app could become rules in AGENTS.md. At a natural break, offer once to add them (loom-promote skill).",
  );
  const long = lib.offerLine(12, `acme/${"a".repeat(98)}`, ".claude/CLAUDE.md");
  assert.match(long, /^9\+ memories for this repository could become rules in CLAUDE\.md\. /);
  assert.ok(!long.startsWith("- "), "a line of the section carries no bullet");
  assert.ok(attention.tokensOf(long) <= attention.MAX_LINE_TOKENS, long);
  // The longest line: "9+", a 32-character name and AGENTS.override.md.
  const longest = lib.offerLine(10, `acme/${"b".repeat(32)}`, "AGENTS.override.md");
  assert.equal(longest.length, 155);
  assert.equal(attention.tokensOf(longest), 39);
});

test("offer provider makes no request, runs no git and writes no offer state while it offers", async (t) => {
  const box = offerBox(t);
  const now = Date.now();
  box.seed(fresh(3, now - DAY_MS));
  const before = box.state();
  const server = await stub(t);
  const logger = WINDOWS ? { PATH: process.env.PATH, called: () => false } : gitLogger(t);
  const items = await withEnv({ PATH: logger.PATH, LOOM_BASE_URL: server.url }, () => box.provide(now));
  assert.deepEqual([server.calls, logger.called()], [[], false]);
  assert.deepEqual(items, [
    {
      slot: 4,
      key: OFFER_KEY,
      line: lib.offerLine(3, "acme/app", "AGENTS.md"),
      noun: "memories that could become rules",
      count: 3,
    },
  ]);
  assert.deepEqual(box.state(), before);
  assert.deepEqual(box.spawned, []);
  // The item rides the composer's slot 4 and its count reads 9+ above 9.
  box.seed(fresh(12, now));
  const [twelve] = await box.provide(now);
  assert.equal(twelve.count, 12);
  assert.match(twelve.line, /^9\+ memories for app /);
  const folded = box.compose([...fullSection, twelve]);
  assert.match(folded.section, /\nAlso waiting: 9\+ memories that could become rules\.$/);
});

test("the provider needs 2 rules counted within a week, and refreshes the count at most daily", async (t) => {
  const box = offerBox(t);
  const now = Date.now();
  // One rule is not worth a question; the count is from today, so no refresh either.
  box.seed({ ...fresh(1, now), refreshing_at: now });
  assert.deepEqual(await box.provide(now), []);
  assert.deepEqual(box.spawned, []);
  // No count: one refresh, stamped, holding the checkout and the client.
  box.seed({});
  assert.deepEqual(await box.provide(now), []);
  assert.equal(box.spawned.length, 1);
  assert.deepEqual(box.spawned[0].job, { root: "/checkout", client: "codex" });
  assert.equal(path.basename(box.spawned[0].argv[0]), "loom-instructions.mjs");
  assert.equal(box.spawned[0].argv[1], "offer-refresh");
  assert.equal(box.state().refreshing_at, now);
  // An hour later nothing starts; a day later the next one does.
  await box.provide(now + 3600_000);
  assert.equal(box.spawned.length, 1);
  await box.provide(now + DAY_MS);
  assert.equal(box.spawned.length, 2);
  // A count older than a week is not offered: it is refreshed.
  box.seed(fresh(5, now - WEEK_MS));
  assert.deepEqual(await box.provide(now), []);
  assert.equal(box.spawned.length, 3);
  // Offers turned off: nothing at all.
  box.seed({ ...fresh(5, now), off: true });
  assert.deepEqual(await box.provide(now), []);
  box.seed({ off: true });
  assert.deepEqual(await box.provide(now), []);
  assert.equal(box.spawned.length, 3);
  // No repository: nothing.
  box.seed(fresh(5, now));
  assert.deepEqual(await box.provide(now, { ...OFFER_SCOPE, repo: null }), []);
});

test("a folded offer leaves the offer state unchanged, sets no shown_at and takes no question", async (t) => {
  const box = offerBox(t);
  const now = Date.now();
  box.seed(fresh(3, now));
  const before = box.state();
  const [offer] = await box.provide(now);
  const shown = box.compose([...fullSection, offer]);
  assert.deepEqual(shown.printed, ["review-0", "review-1", "review-2"]);
  assert.match(shown.section, /\nAlso waiting: 3 memories that could become rules\.$/);
  box.note(shown.printed, now);
  assert.deepEqual(box.state(), before);
  assert.equal(box.state().shown_at, undefined);
  assert.equal(box.asked(), false);
  assert.deepEqual(box.spawned, []);
  // The next session start makes the same offer.
  assert.deepEqual(await box.provide(now + 3600_000), [offer]);
});

test("a printed offer takes the session question and starts one count-only refresh with its shown_at", async (t) => {
  const box = offerBox(t);
  const now = Date.now();
  box.seed(fresh(3, now));
  const [offer] = await box.provide(now);
  const shown = box.compose([offer]);
  assert.deepEqual(shown.printed, [OFFER_KEY]);
  box.note(shown.printed, now);
  assert.equal(box.asked(), true);
  assert.deepEqual(box.state(), { last: now, shown_at: Math.floor(now / 1000), unanswered: 1, pending: null });
  assert.equal(box.spawned.length, 1);
  assert.deepEqual(box.spawned[0].job, { root: "/checkout", client: "codex" });
  assert.equal(box.spawned[0].argv[1], "offer-refresh");
});

test("a printed offer counts once toward the two-offer stop", async (t) => {
  const box = offerBox(t);
  const now = Date.now();
  const printOnce = async (at) => {
    box.patch(fresh(3, at)); // what the refresh saved
    const items = await box.provide(at);
    box.note(box.compose(items, at).printed, at);
    return items;
  };
  assert.equal((await printOnce(now)).length, 1);
  assert.equal(box.state().unanswered, 1);
  // A compaction's session start in the same week offers nothing.
  box.patch(fresh(3, now));
  assert.deepEqual(await box.provide(now + 3600_000), []);
  assert.equal(box.state().unanswered, 1);
  assert.equal(box.spawned.length, 1, "and starts no refresh");
  // A week later the second offer, then none.
  assert.equal((await printOnce(now + WEEK_MS)).length, 1);
  assert.equal(box.state().unanswered, 2);
  assert.deepEqual(await printOnce(now + 3 * WEEK_MS), []);
  // A plan resets it (bin/loom-instructions.mjs plan), and a week later the offer is back.
  box.patch({ unanswered: 0, last: now + 3 * WEEK_MS, pending: null });
  assert.equal((await printOnce(now + 4 * WEEK_MS)).length, 1);
});

test("slot 1 printed folds the offer, and an asked question folds it too", async (t) => {
  const box = offerBox(t);
  const now = Date.now();
  box.seed(fresh(3, now));
  const [offer] = await box.provide(now);
  // Nothing takes the question: the items are returned as they are.
  const quiet = [{ slot: 1, key: "outdated", line: "", noun: "x" }, offer];
  assert.equal(box.yields(quiet), quiet);
  // Design 06's slot-1 question has a line: the offer keeps its count and loses its line.
  const question = { slot: 1, key: "outdated", line: "Ask the user whether this is still true.", noun: "x" };
  const yielded = box.yields([question, offer]);
  assert.deepEqual(yielded, [question, { ...offer, line: "" }]);
  const shown = box.compose(yielded);
  assert.deepEqual(shown.printed, ["outdated"]);
  assert.match(shown.section, /\nAlso waiting: 3 memories that could become rules\.$/);
  // The session already asked its question.
  box.markAsked();
  assert.deepEqual(box.yields([offer]), [{ ...offer, line: "" }]);
  assert.deepEqual(box.compose(box.yields([offer])).printed, []);
});

test("a code-mode session offers nothing and spawns no refresh", async (t) => {
  const box = offerBox(t, "code");
  const now = Date.now();
  box.seed(fresh(3, now));
  assert.deepEqual(await box.provide(now), []);
  box.seed({}); // would start a refresh in the memory plane
  assert.deepEqual(await box.provide(now), []);
  box.note([OFFER_KEY], now);
  assert.deepEqual(box.state(), {});
  assert.deepEqual([box.spawned, box.jobs(), box.asked()], [[], [], false]);
});

test("in code mode the refresh runs no git and sends nothing", { skip: WINDOWS }, async (t) => {
  const dir = checkout(t, { "AGENTS.md": "# Rules\n" });
  const logger = gitLogger(t);
  const server = await stub(t);
  const env = { PATH: logger.PATH, LOOM_MODE: "code", LOOM_BASE_URL: server.url };
  assert.equal(await withEnv(env, () => lib.maybeRefreshOffer({ root: dir, client: "claude-code" })), null);
  assert.deepEqual([logger.called(), server.calls], [false, []]);
});

/** A local bare repository standing in for the checkout's origin: git reads
 *  `url.<bare>.insteadOf` so the remote's URL stays the repository's.
 *  `branches` are pushed to it. */
function localOrigin(t, dir, branches = []) {
  const bare = tempDir(t, "loom-instr-bare-");
  git(bare, ["init", "-q", "--bare"]);
  git(dir, ["config", `url.${pathToFileURL(bare).href}.insteadOf`, ORIGIN]);
  for (const branch of branches) git(dir, ["push", "-q", "origin", `HEAD:refs/heads/${branch}`]);
}

/** Run `offer-refresh` from the plugin's folder, as SessionStart's detached
 *  child does, with a job file for `dir`. */
async function offerRefresh(home, dir, env) {
  const job = path.join(home, `loom-instructions-offer-${Date.now()}-1.json`);
  fs.writeFileSync(job, JSON.stringify({ root: dir, client: "claude-code" }));
  const result = await run(home, home, ["offer-refresh", job], env);
  assert.equal(fs.existsSync(job), false, "the child removes its job file");
  return result;
}

const seedOffer = (home, state) => {
  fs.mkdirSync(path.join(home, ".loom"), { recursive: true });
  fs.writeFileSync(
    path.join(home, ".loom", "config.json"),
    JSON.stringify({ instructions_offer: { [REPO_ID]: state } }),
  );
};
const offerStateIn = (home) =>
  JSON.parse(fs.readFileSync(path.join(home, ".loom", "config.json"), "utf8")).instructions_offer[REPO_ID];
const plans = (server) => server.calls.filter((call) => call.op === "memory.instructions_plan");

test("offer refresh sends redacted files and saves the count; a private key block sends nothing", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const dir = checkout(t, { "AGENTS.md": "# Rules\nPGPASSWORD=hunter2-very-secret\n" });
  localOrigin(t, dir);
  seedOffer(home, { shown_at: SHOWN_AT, refreshing_at: 5 });
  const server = await stub(t, () => [200, { ...base({}), scanned: { addable: 4 } }]);
  const result = await offerRefresh(home, dir, { LOOM_BASE_URL: server.url });
  assert.equal(result.code, 0, result.stdout);
  const [plan] = plans(server);
  assert.ok(plan, "one plan");
  const sent = plan.body.files.find((file) => file.path === "AGENTS.md").text;
  assert.ok(!JSON.stringify(plan.body).includes("hunter2") && sent.includes("[redacted]"), sent);
  assert.deepEqual(
    [plan.body.count_only, plan.body.limit, plan.body.offer_shown_at, plan.body.target_path, plan.body.repo],
    [true, 10, SHOWN_AT, "AGENTS.md", `repo:${REPO_ID}`],
  );
  const state = offerStateIn(home);
  assert.deepEqual({ ...state.pending, at: 0 }, { n: 4, target: "AGENTS.md", at: 0 });
  assert.ok(Math.abs(state.pending.at - Date.now()) < 60_000);
  assert.deepEqual([state.shown_at, state.refreshing_at], [SHOWN_AT, 5], "the rest stays");

  const [begin, end] = ["BEGIN", "END"].map((word) => `-----${word} RSA ${"PRIVATE"} KEY-----`);
  const keyed = checkout(t, { "AGENTS.md": `a\n${begin}\nAAA\nBBB\n${end}\n` });
  localOrigin(t, keyed);
  server.calls.length = 0;
  assert.equal((await offerRefresh(home, keyed, { LOOM_BASE_URL: server.url })).code, 0);
  assert.deepEqual(server.calls, []);
});

test("offer skipped while branch exists: on the remote, or as last fetched when the remote does not answer", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const server = await stub(t, () => [200, { ...base({}), scanned: { addable: 3 } }]);
  const env = { LOOM_BASE_URL: server.url };
  // The remote holds the rules branch: no plan, and an earlier count is dropped.
  const open = checkout(t, { "AGENTS.md": "# Rules\n" });
  localOrigin(t, open, ["loom/instructions"]);
  seedOffer(home, fresh(3, Date.now()));
  assert.equal((await offerRefresh(home, open, env)).code, 0);
  assert.deepEqual([plans(server), offerStateIn(home).pending], [[], null]);
  // A branch whose name only ends the same is another branch.
  const other = checkout(t, { "AGENTS.md": "# Rules\n" });
  localOrigin(t, other, ["team/loom/instructions"]);
  await offerRefresh(home, other, env);
  assert.equal(plans(server).length, 1);
  // The remote does not answer: the last fetch decides.
  const offline = checkout(t, { "AGENTS.md": "# Rules\n" });
  git(offline, ["config", `url.${pathToFileURL(path.join(home, "missing.git")).href}.insteadOf`, ORIGIN]);
  git(offline, ["update-ref", "refs/remotes/origin/loom/instructions", "HEAD"]);
  await offerRefresh(home, offline, env);
  assert.equal(plans(server).length, 1);
  git(offline, ["update-ref", "-d", "refs/remotes/origin/loom/instructions"]);
  await offerRefresh(home, offline, env);
  assert.equal(plans(server).length, 2);
});

test("the branch check never asks for a credential", { skip: WINDOWS }, async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const dir = checkout(t, { "AGENTS.md": "# Rules\n" });
  localOrigin(t, dir);
  const log = path.join(home, "ls-remote");
  const PATH = gitWrapper(t, "ls-remote", `echo "$GIT_TERMINAL_PROMPT|$GCM_INTERACTIVE|$*" >> "${log}"`);
  const server = await stub(t, () => [200, base({})]);
  await offerRefresh(home, dir, { LOOM_BASE_URL: server.url, PATH });
  assert.equal(
    fs.readFileSync(log, "utf8"),
    "0|never|-c credential.helper= ls-remote --heads origin refs/heads/loom/instructions\n",
  );
});

test("plan and offer refresh send offer_shown_at from the offer state", async (t) => {
  const home = tempDir(t, "loom-instr-home-");
  const dir = checkout(t, { "AGENTS.md": "# Rules\n" });
  localOrigin(t, dir);
  const server = await stub(t, planAnswer([], { reason: "all_stated" }));
  const env = { LOOM_BASE_URL: server.url };
  const sentShownAt = () => plans(server).at(-1).body.offer_shown_at;
  // No offer state yet: 0.
  assert.equal((await run(dir, home, ["plan"], env)).code, 0);
  assert.equal(sentShownAt(), 0);
  seedOffer(home, { shown_at: SHOWN_AT, unanswered: 1, last: 7 });
  await offerRefresh(home, dir, env);
  assert.equal(sentShownAt(), SHOWN_AT);
  assert.equal(plans(server).at(-1).body.count_only, true);
  const planned = await run(dir, home, ["plan"], env);
  assert.equal(planned.code, 0, planned.stdout);
  assert.equal(sentShownAt(), SHOWN_AT);
  assert.equal(plans(server).at(-1).body.count_only, undefined);
  // The plan answers the offer: the stamp stays, so a second plan carries it too.
  const state = offerStateIn(home);
  assert.deepEqual([state.shown_at, state.unanswered, state.pending], [SHOWN_AT, 0, null]);
  assert.ok(state.last > 7);
  // CI is never offered anything.
  assert.equal((await run(dir, home, ["plan", "--ci"], { ...env, LOOM_NAMESPACES: "ci" })).code, 0);
  assert.equal(sentShownAt(), 0);
});
