// The file hook's checkout comparison (lib/doc-context.mjs): the verdict table
// shared with `loom docs stale` (tests/fixtures/checkout_compare/cases.json,
// which tests/unit/test_checkout_compare_conformance.py holds the SDK to), and
// the four worktrees of a repository whose trunk marked a section: a branch
// that changed it and dropped the gone name, one that changed it and still
// names it, one branched before the marking commit, and an equal copy.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  BASES_KEPT,
  checkoutVerdict,
  citedName,
  docKey,
  documentsBlock,
  withBases,
  withCheckout,
} from "../lib/doc-context.mjs";
import { sectionFinder, textSha256 } from "../lib/doc-sections.mjs";

const { cases: CASES, cited: CITED } = JSON.parse(
  fs.readFileSync(new URL("../../../tests/fixtures/checkout_compare/cases.json", import.meta.url), "utf8"),
);

for (const c of CASES) {
  test(`checkoutVerdict: ${c.name}`, () => {
    const verdict = checkoutVerdict({
      localSha: c.local_sha,
      trunkSha: c.trunk_sha,
      marked: c.marked,
      containsMarking: c.contains_marking,
      baseSha: c.base_sha,
      citesGone: c.cites_gone,
    });
    assert.equal(verdict, c.verdict);
  });
}

for (const c of CITED) {
  test(`citedName: ${c.name}`, () => {
    assert.equal(citedName(c.text, c.names), c.cited);
  });
}

test("citedName: no names cite nothing", () => {
  assert.equal(citedName("anything", undefined), "");
});

const DOC = "docs/specs/auth.md";
const CODE = "src/auth.ts";
const PATH = ["Auth", "Token validation"];
const doc = (body) => `# Auth\n\nHow tokens work.\n\n## Token validation\n\n${body}\n\n## Refresh\n\nRotate on use.\n`;
const V1 = "Call `validateToken` before reading claims.";
const V2 = "Call `validateToken` first; it rejects expired tokens.";
const DROPPED = "Call `verifyToken` first; it rejects expired tokens and bad signatures.";
const STILL = "Call `validateToken` first; it rejects expired tokens and bad signatures.";

/** A repository whose trunk wrote the section (V1), reworded it (V2) and then
 *  renamed the function it names, the commit that marked it; {base, git, A, B, C, done}. */
function repository() {
  const base = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-checkout-")));
  const dir = path.join(base, "trunk");
  fs.mkdirSync(dir);
  const env = { ...process.env, GIT_CONFIG_GLOBAL: os.devnull, GIT_CONFIG_SYSTEM: os.devnull };
  const git = (cwd, ...a) =>
    execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...a], { cwd, env, encoding: "utf8" }).trim();
  const commit = (files, message) => {
    for (const [rel, text] of Object.entries(files)) {
      fs.mkdirSync(path.dirname(path.join(dir, rel)), { recursive: true });
      fs.writeFileSync(path.join(dir, rel), text);
    }
    git(dir, "add", ".");
    git(dir, "commit", "-qm", message);
    return git(dir, "rev-parse", "HEAD");
  };
  git(dir, "init", "-q", "-b", "main");
  const A = commit({ [DOC]: doc(V1), [CODE]: "export function validateToken(t) {}\n" }, "write the spec");
  const B = commit({ [DOC]: doc(V2) }, "reword the spec");
  const C = commit({ [CODE]: "export function verifyToken(t) {}\n" }, "rename validateToken");
  /** A worktree of branch `name` at `at`, whose section reads `body` when given. */
  const worktree = (name, at, body) => {
    const wt = path.join(base, name);
    git(dir, "worktree", "add", "-q", "-b", name, wt, at);
    if (body) {
      fs.writeFileSync(path.join(wt, DOC), doc(body));
      git(wt, "commit", "-qam", `change the spec on ${name}`);
    }
    return wt;
  };
  return { base, git, A, B, C, worktree, done: () => fs.rmSync(base, { recursive: true, force: true }) };
}

const LOCATION = "docs/specs/auth.md › Token validation";

/** The covering row trunk serves for the section at C, as the server renders it. */
function served(C) {
  return {
    namespace: "code-widgets",
    source_uri: `repo-doc:gh1:${DOC}`,
    title: "Auth",
    text_owner: { kind: "repository", repo_path: DOC },
    location: LOCATION,
    section: "Token validation",
    section_path: PATH,
    section_ordinal: 1,
    section_sha256: textSha256(sectionFinder(doc(V2))(PATH, 1)),
    mark: { mark_id: "m1", trust: "code_changed_body" },
    line: `  - ${LOCATION} (describes validateToken)`,
    short_line: `  - ${LOCATION}`,
    text: `    ${V2}`,
    substituted: "",
    pointer: `    Read it in your checkout: ${LOCATION}`,
    note: "    validateToken is gone from src/auth.ts: rename it to verifyToken",
    local_path: DOC,
    checkout: {
      marking_commit: C,
      gone_names: ["validateToken"],
      changes: `    ${LOCATION}: your checkout changes this section; the mark clears when your change reaches trunk, no confirm needed`,
      still_names: {
        validateToken: `    ${LOCATION}: your checkout changes this section but still names validateToken: rename validateToken to verifyToken`,
      },
      predates: `    ${LOCATION}: your checkout predates ${C.slice(0, 12)}, which marked this section: validateToken is gone`,
    },
  };
}

const HEADER = `Docs covering ${CODE} (Loom):`;
const answerOf = (row) => ({
  documents: [row],
  documentsHeader: HEADER,
  documentsMore: "",
  documentsRendered: [HEADER, row.line, row.text, row.note].join("\n"),
  documentMarks: [],
  documentMarksHeader: "",
  documentMarksMore: "",
});
const ON = { on: true, tokens: 300, sessionTokens: 3000, editShortMax: 40 };
const OPTS = { agentId: "", fileAbs: "/r/src/auth.ts", now: 1, ttlMs: Infinity, settings: ON };

/** The documents part of a read of CODE in the checkout at `root`, and the state after. */
async function printed(root, row, state = {}, deadline = Date.now() + 10_000) {
  const compared = await withCheckout([{ abs: OPTS.fileAbs, rel: CODE, answer: answerOf(row) }], {
    root,
    state,
    deadline,
    ...OPTS,
  });
  return {
    lines: documentsBlock(compared.files[0].answer, state, OPTS).text.split("\n"),
    state: withBases(state, compared.bases),
    rows: compared.files[0].answer.documents,
  };
}

test("four worktrees: changes, still names, predates and an equal copy", async () => {
  const repo = repository();
  try {
    const row = served(repo.C);
    const dropped = await printed(repo.worktree("dropped", repo.C, DROPPED), row);
    assert.deepEqual(dropped.lines, [HEADER, row.line, row.pointer, row.checkout.changes], "no trunk text");
    const still = await printed(repo.worktree("still", repo.C, STILL), row);
    assert.deepEqual(still.lines, [HEADER, row.line, row.pointer, row.checkout.still_names.validateToken]);
    const older = await printed(repo.worktree("older", repo.A), row);
    assert.deepEqual(older.lines, [HEADER, row.line, row.pointer, row.checkout.predates]);
    assert.deepEqual(Object.values(older.state.bases), [repo.A], "the merge base with the marking commit is kept");
    const equal = await printed(repo.worktree("equal", repo.C), row);
    assert.deepEqual(equal.lines, [HEADER, row.line, row.text, row.note], "the row as served: trunk's text");
    assert.equal(equal.state.bases, undefined, "an equal copy asks git nothing");
  } finally {
    repo.done();
  }
});

test("a branch off an older trunk that changed the section changes it", async () => {
  const repo = repository();
  try {
    const row = served(repo.C);
    const out = await printed(repo.worktree("old-change", repo.A, DROPPED), row);
    assert.deepEqual(out.lines, [HEADER, row.line, row.pointer, row.checkout.changes]);
  } finally {
    repo.done();
  }
});

test("the merge base is read from the state for this HEAD, and the newest are kept", async () => {
  const repo = repository();
  try {
    const row = served(repo.C);
    const wt = repo.worktree("older", repo.A);
    const head = repo.git(wt, "rev-parse", "HEAD");
    // Kept as B, where the section reads V2: the copy (V1, which names validateToken) then
    // differs from its base, where the merge base git reads (A) would say it predates.
    const kept = { [`${head}\n${repo.C}`]: repo.B };
    const out = await printed(wt, row, { bases: kept });
    assert.deepEqual(out.lines, [HEADER, row.line, row.pointer, row.checkout.still_names.validateToken]);
    const full = Object.fromEntries(Array.from({ length: BASES_KEPT }, (_, i) => [`h${i}\nc`, `b${i}`]));
    const after = await printed(wt, row, { bases: full });
    const keys = Object.keys(after.state.bases);
    assert.equal(keys.length, BASES_KEPT);
    assert.equal(keys.at(-1), `${head}\n${repo.C}`);
    assert.ok(!keys.includes("h0\nc"), "the oldest goes");
  } finally {
    repo.done();
  }
});

test("an unmarked section whose copy differs points to the local file", async () => {
  const repo = repository();
  try {
    const { checkout, ...unmarked } = { ...served(repo.C), mark: null, note: "" };
    assert.ok(checkout);
    const out = await printed(repo.worktree("dropped", repo.C, DROPPED), unmarked);
    assert.deepEqual(out.lines, [HEADER, unmarked.line, unmarked.pointer]);
  } finally {
    repo.done();
  }
});

test("a file the hook does not read is not compared: the row prints as served", async () => {
  const repo = repository();
  try {
    const row = served(repo.C);
    const asServed = [HEADER, row.line, row.text, row.note];
    const wt = repo.worktree("unread", repo.C);
    const gone = await printed(wt, { ...row, local_path: "docs/none.md" });
    assert.deepEqual(gone.lines, asServed, "a missing file");
    const outside = await printed(wt, { ...row, local_path: "../trunk/" + DOC });
    assert.deepEqual(outside.lines, asServed, "a path out of the checkout");
    fs.writeFileSync(path.join(repo.base, "outside.md"), doc(DROPPED));
    fs.symlinkSync(path.join(repo.base, "outside.md"), path.join(wt, "docs/link.md"));
    const linked = await printed(wt, { ...row, local_path: "docs/link.md" });
    assert.deepEqual(linked.lines, asServed, "a link out of the checkout");
    fs.writeFileSync(path.join(wt, DOC), "x".repeat(1024 * 1024 + 1));
    const large = await printed(wt, row);
    assert.deepEqual(large.lines, asServed, "a file over 1 MiB");
    assert.equal(large.state.bases, undefined, "git is asked nothing");
  } finally {
    repo.done();
  }
});

test("the document level and a row served without trunk's hash are not compared", async () => {
  const repo = repository();
  try {
    const row = served(repo.C);
    // The checkout holds the marking commit, which would read any copy that differs as `changes`.
    const wt = repo.worktree("equal", repo.C);
    const documentLevel = { ...row, section: "", section_path: [], section_sha256: "" };
    const unhashed = { ...row, section_sha256: "" };
    for (const [what, served] of [
      ["the document level", documentLevel],
      ["no hash", unhashed],
    ]) {
      const out = await printed(wt, served);
      assert.equal(out.rows[0].compared, undefined, what);
      assert.deepEqual(out.lines, [HEADER, served.line, served.text, served.note], what);
    }
    const mark = { ...documentLevel, line: `  - ${DOC}: src/auth.ts is gone` };
    const header = `Marked sections in ${DOC} (Loom):`;
    const answer = { ...answerOf(row), documents: [], documentMarks: [mark], documentMarksHeader: header };
    const files = [{ abs: path.join(wt, DOC), rel: DOC, answer }];
    const out = await withCheckout(files, { root: wt, state: {}, deadline: Date.now() + 10_000, ...OPTS });
    assert.equal(out.files[0].answer.documentMarks[0].compared, undefined, "a document-level mark");
  } finally {
    repo.done();
  }
});

test("rows of one file read and split it once", async (t) => {
  const repo = repository();
  try {
    const row = served(repo.C);
    const sha = textSha256(sectionFinder(doc(V2))(["Auth", "Refresh"]));
    const refresh = {
      ...row,
      source_uri: `${row.source_uri}#2`,
      section_path: ["Auth", "Refresh"],
      section_sha256: sha,
    };
    const wt = repo.worktree("dropped", repo.C, DROPPED);
    const reads = t.mock.method(fs, "readFileSync");
    const answer = { ...answerOf(row), documents: [row, refresh] };
    const files = [{ abs: OPTS.fileAbs, rel: CODE, answer }];
    const out = await withCheckout(files, { root: wt, state: {}, deadline: Date.now() + 10_000, ...OPTS });
    const compared = out.files[0].answer.documents.map((r) => r.compared?.verdict);
    assert.deepEqual(compared, ["changes", "equal"]);
    const local = reads.mock.calls.filter((c) => c.arguments[0] === path.join(wt, DOC));
    assert.equal(local.length, 1);
  } finally {
    repo.done();
  }
});

test("a marked copy git says nothing of in time is only different", async () => {
  const repo = repository();
  try {
    const row = served(repo.C);
    const out = await printed(repo.worktree("older", repo.A), row, {}, Date.now() - 1);
    assert.deepEqual(out.lines, [HEADER, row.line, row.pointer, row.note], "no predates line");
  } finally {
    repo.done();
  }
});

test("a marking commit that is not 7 to 40 hex characters never reaches git", async () => {
  const repo = repository();
  try {
    const wt = repo.worktree("older", repo.A);
    // With origin/HEAD at trunk, git would read this copy as predating any commit it was given.
    repo.git(wt, "update-ref", "refs/remotes/origin/HEAD", repo.C);
    const written = path.join(repo.base, "git.out");
    for (const commit of [`--output=${written}`, "c".repeat(64)]) {
      const row = served(repo.C);
      const out = await printed(wt, { ...row, checkout: { ...row.checkout, marking_commit: commit } });
      assert.equal(out.rows[0].compared.verdict, "different", commit);
      assert.equal(out.state.bases, undefined, `${commit}: git is asked nothing`);
    }
    assert.equal(fs.existsSync(written), false);
  } finally {
    repo.done();
  }
});

test("a row this agent context was shown is not compared", async () => {
  const repo = repository();
  try {
    const row = served(repo.C);
    const held = { held: { [docKey(OPTS.agentId, row)]: OPTS.now } };
    const out = await printed(repo.worktree("older", repo.A), row, held);
    assert.equal(out.rows[0].compared, undefined);
    assert.equal(out.state.bases, undefined, "git is asked nothing");
  } finally {
    repo.done();
  }
});

test("an open mark of the repository document read: its checkout line replaces its line", async () => {
  const repo = repository();
  try {
    const row = served(repo.C);
    const mark = {
      location: LOCATION,
      section: "Token validation",
      section_path: PATH,
      section_ordinal: 1,
      section_sha256: row.section_sha256,
      line: `  - ${LOCATION}: validateToken is gone from src/auth.ts`,
      short_line: `  - ${LOCATION}`,
      mark: row.mark,
      checkout: row.checkout,
    };
    const header = `Marked sections in ${DOC} (Loom):`;
    const answer = {
      ...answerOf(row),
      documents: [],
      documentsRendered: [header, mark.line].join("\n"),
      documentMarks: [mark],
      documentMarksHeader: header,
    };
    const read = async (root) => {
      const files = [{ abs: path.join(root, DOC), rel: DOC, answer }];
      const compared = await withCheckout(files, { root, state: {}, deadline: Date.now() + 10_000, ...OPTS });
      return documentsBlock(compared.files[0].answer, {}, OPTS).text.split("\n");
    };
    assert.deepEqual(await read(repo.worktree("dropped", repo.C, DROPPED)), [header, row.checkout.changes]);
    assert.deepEqual(await read(repo.worktree("equal", repo.C)), [header, mark.line]);
  } finally {
    repo.done();
  }
});
