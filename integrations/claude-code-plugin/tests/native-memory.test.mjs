import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { MAX_LINE_TOKENS, WEEK_MS, compose, tokensOf } from "../lib/attention.mjs";
import {
  NO_NATIVE,
  nativeAttention,
  nativeFiles,
  nativeMarkPath,
  nativeMemoryMode,
  nativeState,
  nativeStatusLine,
  tilde,
} from "../lib/native-memory.mjs";

const FIXTURE = JSON.parse(
  fs.readFileSync(fileURLToPath(new URL("./fixtures/native-memory-wire.json", import.meta.url)), "utf8"),
);
const WINDOWS = process.platform === "win32";
const NOW = 1_800_000_000_000;
const DAY = 24 * 3600 * 1000;

/** A fixture case's tree under a fresh home, removed after the test. */
function build(t, c = {}) {
  const home = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-native-")));
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const start = path.join(home, c.start ?? "work/acme");
  const slug = start.replace(/[^A-Za-z0-9]/g, "-");
  const fill = (s) =>
    s
      .replaceAll("{home}", home)
      .replaceAll("{start}", start)
      .replaceAll("{slug200}", slug.slice(0, 200))
      .replaceAll("{slug}", slug);
  fs.mkdirSync(start, { recursive: true });
  for (const d of c.dirs ?? []) fs.mkdirSync(path.join(home, fill(d)), { recursive: true });
  for (const [rel, body] of Object.entries(c.files ?? {})) {
    const file = path.join(home, fill(rel));
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, typeof body === "string" ? fill(body) : JSON.stringify(body));
  }
  const env = {
    HOME: home,
    LOOM_CLAUDE_MANAGED_DIR: path.join(home, "managed"),
    ...Object.fromEntries(Object.entries(c.env ?? {}).map(([k, v]) => [k, fill(v)])),
  };
  const durable = path.join(home, ".loom", "state");
  /** nativeAttention for this tree's start at `now`, as a new session start: a
   *  fresh env, which nativeState's per-process memo has not read. */
  const attend = (now = NOW, opts = {}) =>
    nativeAttention(
      { cwd: start },
      { client: c.client ?? "claude-code", env: { ...env }, now, durable, mode: "", ...opts },
    );
  return { home, start, slug, env, fill, durable, attend };
}

/** A note file in `dir` written at `ms`. */
function note(dir, name, ms) {
  fs.mkdirSync(dir, { recursive: true });
  const file = path.join(dir, name);
  fs.writeFileSync(file, "x");
  fs.utimesSync(file, ms / 1000, ms / 1000);
}

const memDir = (b) => path.join(b.home, ".claude", "projects", b.slug, "memory");
function setOff(b, off) {
  fs.mkdirSync(path.join(b.home, ".claude"), { recursive: true });
  fs.writeFileSync(path.join(b.home, ".claude", "settings.json"), JSON.stringify({ autoMemoryEnabled: !off }));
}

for (const c of FIXTURE.cases) {
  test(`fixture ${c.name}: the plugin agrees with the Python twin`, { skip: WINDOWS }, (t) => {
    const b = build(t, c);
    const client = c.client ?? "claude-code";
    const state = nativeState(client, { start: b.start, env: b.env });
    const mode = nativeMemoryMode(b.env, {});
    const got = {
      known: state.known,
      enabled: state.enabled,
      decided_kind: state.decidedBy.kind,
      decided_label: state.decidedBy.label,
      dir: state.dir ? tilde(state.dir, b.home) : "",
      count: state.count,
      line: nativeStatusLine(state, { home: b.home, mode }),
      notice: b.attend(NOW, { mode }).notices[0]?.text ?? null,
    };
    const want = Object.fromEntries(
      Object.entries({ ...c.expect, ...c.expect_node }).map(([k, v]) => [k, typeof v === "string" ? b.fill(v) : v]),
    );
    assert.deepEqual(got, want);
  });
}

test("claude on with N files gives one slot-6 item with N", (t) => {
  const b = build(t);
  for (const name of ["a.md", "b.md", "c.md"]) note(memDir(b), name, NOW - DAY);
  const { items, notices } = b.attend();
  assert.equal(items.length, 1);
  assert.equal(items[0].slot, 6);
  assert.equal(items[0].count, 3);
  assert.equal(items[0].weekly, true);
  assert.equal(items[0].key, `native-memory:claude-code:${memDir(b)}`);
  assert.deepEqual(items[0].noun, ["Claude Code auto memory note", "Claude Code auto memory notes"]);
  assert.match(items[0].line, /^3 Claude Code auto memory notes for this project sit beside Loom; /);
  assert.equal(notices.length, 1);
  assert.equal(notices[0].priority, 4);
  assert.equal(notices[0].once, true);
  assert.equal(notices[0].key, items[0].key);
});

test("off or empty gives nothing", (t) => {
  const b = build(t);
  assert.deepEqual(b.attend(), NO_NATIVE, "on with no notes");
  note(memDir(b), "a.md", NOW - DAY);
  setOff(b, true);
  assert.deepEqual(b.attend(), NO_NATIVE, "off, the notes written before");
  assert.deepEqual(
    nativeAttention({ cwd: b.start }, { client: "generic", env: b.env, now: NOW, durable: b.durable }),
    NO_NATIVE,
  );
});

test("notice names the switch-off step and the how-to", (t) => {
  const b = build(t);
  note(memDir(b), "a.md", NOW - DAY);
  const [notice] = b.attend().notices;
  assert.match(notice.text, / To switch it off, set "autoMemoryEnabled": false in ~\/\.claude\/settings\.json\./);
  assert.match(notice.text, / How-to: https:\/\/loom\.clickhouse\.com\/docs\/guides\/use-loom-with-native-memory$/);
  assert.doesNotMatch(notice.text, /\bunset\b|import/i);
});

test("the notice shows once per folder on this machine, whatever the Loom scope", (t) => {
  const b = build(t);
  note(memDir(b), "a.md", NOW - DAY);
  const { notices } = b.attend();
  const shown = (scopeKey) =>
    compose({ notices, scopeKey, now: NOW, durable: b.durable, tmp: b.home, systemMessage: true }).notice;
  assert.match(shown("http://loom.test|acme|app"), /keeps 1 note/);
  assert.equal(shown("http://loom.test|acme|other"), "", "another namespace");
  assert.equal(shown("http://other.test|acme|app"), "", "another server");
});

test("words that name no setting decide nothing, inherited object keys included", (t) => {
  const b = build(t);
  for (const raw of ["constructor", "toString", "maybe", ""]) {
    const env = { ...b.env, CLAUDE_CODE_DISABLE_AUTO_MEMORY: raw };
    const state = nativeState("claude-code", { start: b.start, env });
    assert.deepEqual([state.enabled, state.decidedBy.kind], [true, "default"], raw);
  }
  const codex = build(t, { client: "codex" });
  fs.mkdirSync(path.join(codex.home, ".codex"));
  const toml = '[features]\nmemories = true\n\n[memories]\nversion = "toString"\n';
  fs.writeFileSync(path.join(codex.home, ".codex", "config.toml"), toml);
  assert.equal(nativeState("codex", { start: codex.start, env: codex.env }).known, false);
});

test("agent lines fit MAX_LINE_TOKENS at 1000", (t) => {
  const b = build(t);
  const dir = memDir(b);
  fs.mkdirSync(dir, { recursive: true });
  for (let i = 0; i < 1001; i++) fs.writeFileSync(path.join(dir, `n${String(i).padStart(4, "0")}.md`), "x");
  const [item] = b.attend().items;
  assert.equal(item.count, 1000, "the scan stops at 1000");
  assert.ok(tokensOf(item.line) <= MAX_LINE_TOKENS, item.line);
  const codex = build(t, { client: "codex" });
  const summaries = path.join(codex.home, ".codex", "memories_v2", "rollout_summaries");
  fs.mkdirSync(summaries, { recursive: true });
  fs.writeFileSync(path.join(codex.home, ".codex", "config.toml"), "[features]\nmemories = true\n");
  for (let i = 0; i < 1000; i++) fs.writeFileSync(path.join(summaries, `r${i}.md`), "x");
  const [line] = codex.attend().items;
  assert.match(line.line, /^1000 Codex memory summaries \(all projects\) sit beside Loom; /);
  assert.ok(tokensOf(line.line) <= MAX_LINE_TOKENS, line.line);
  const off = build(t);
  setOff(off, true);
  off.attend(NOW - DAY);
  note(memDir(off), "late.md", NOW);
  const [raised] = off.attend().items;
  assert.ok(tokensOf(raised.line) <= MAX_LINE_TOKENS, raised.line);
});

test("notice once per folder; a count rise reprints only the agent line", (t) => {
  const b = build(t);
  note(memDir(b), "a.md", NOW - DAY);
  const start = (now, native = b.attend(now)) =>
    compose({
      items: native.items,
      notices: native.notices,
      systemMessage: true,
      now,
      durable: b.durable,
      tmp: b.home,
    });
  const first = start(NOW);
  assert.match(first.notice, /keeps 1 note/);
  assert.match(first.section, /1 Claude Code auto memory note for this project sits beside Loom;/);
  const again = start(NOW + DAY);
  assert.equal(again.notice, "", "the notice shows once");
  assert.equal(again.section, "", "the weekly line waits a week");
  note(memDir(b), "b.md", NOW + DAY);
  const rose = start(NOW + 2 * DAY);
  assert.equal(rose.notice, "", "a rise is no new version");
  assert.match(rose.section, /^## Loom: needs attention\n2 Claude Code auto memory notes/);
  assert.match(start(NOW + 2 * DAY + WEEK_MS).section, /2 Claude Code auto memory notes/, "weekly again");
});

test("both: no agent line, and the notice once for a turn-on after it was set", (t) => {
  const b = build(t);
  note(memDir(b), "a.md", NOW - DAY);
  const both = (now) => b.attend(now, { mode: "both" });
  const shown = (native, now) =>
    compose({ ...native, now, durable: b.durable, tmp: b.home, systemMessage: true }).notice;
  assert.deepEqual(both(NOW), NO_NATIVE, "on when both was set");
  setOff(b, true);
  assert.deepEqual(both(NOW + DAY), NO_NATIVE);
  setOff(b, false);
  const on = both(NOW + 2 * DAY);
  assert.deepEqual(on.items, [], "no agent line");
  assert.equal(on.notices[0].version, NOW + 2 * DAY, "newly turned on");
  assert.match(shown(on, NOW + 2 * DAY), /keeps 1 note/);
  const later = both(NOW + 2 * DAY + WEEK_MS);
  assert.deepEqual(later.items, [], "no weekly line either");
  assert.equal(shown(later, NOW + 2 * DAY + WEEK_MS), "", "the notice showed once");
  assert.equal(b.attend(NOW + 3 * DAY + WEEK_MS).items.length, 1, "both unset: the line is back");
  assert.deepEqual(both(NOW + 4 * DAY + WEEK_MS), NO_NATIVE, "both set again: quiet from then");
});

test("written although settings say off raises once", (t) => {
  const b = build(t);
  note(memDir(b), "a.md", NOW - 2 * DAY);
  setOff(b, true);
  assert.deepEqual(b.attend(NOW - DAY), NO_NATIVE, "notes written before it went off");
  note(memDir(b), "b.md", NOW - 1000);
  const raised = b.attend(NOW);
  assert.equal(
    raised.items[0].line,
    "Claude Code auto memory was written although settings say off; if asked where memories go, explain, but never change that setting.",
  );
  assert.equal(raised.notices[0].version, Math.floor(NOW - 1000));
  assert.match(
    raised.notices[0].text,
    /^Loom: Claude Code auto memory was written in ~\/\.claude\/projects\/[^ ]+\/memory although settings say off\. How-to: /,
  );
  const shown = compose({ notices: raised.notices, now: NOW, durable: b.durable, tmp: b.home, systemMessage: true });
  assert.match(shown.notice, /although settings say off/);
  const later = b.attend(NOW + DAY);
  assert.equal(later.notices[0].version, raised.notices[0].version, "the same write is the same version");
  const again = compose({
    notices: later.notices,
    now: NOW + DAY,
    durable: b.durable,
    tmp: b.home,
    systemMessage: true,
  });
  assert.equal(again.notice, "", "shown once");
  const mark = JSON.parse(fs.readFileSync(nativeMarkPath({ client: "claude-code", dir: memDir(b) }, { env: b.env })));
  assert.equal(
    nativeStatusLine(nativeState("claude-code", { start: b.start, env: b.env }), { home: b.home, mark, mode: "" }),
    "Claude Code auto memory is off for this project (decided by ~/.claude/settings.json); notes were written after it was switched off",
  );
});

test("off, on with writes, off again: no raise", (t) => {
  const b = build(t);
  setOff(b, true);
  b.attend(NOW);
  setOff(b, false);
  note(memDir(b), "a.md", NOW + DAY);
  assert.equal(b.attend(NOW + 2 * DAY).items.length, 1, "on with a note");
  setOff(b, true);
  assert.deepEqual(b.attend(NOW + 3 * DAY), NO_NATIVE, "the note was written while on");
});

test("mark write failure still composes", { skip: WINDOWS || process.getuid?.() === 0 }, (t) => {
  const b = build(t);
  note(memDir(b), "a.md", NOW - DAY);
  fs.mkdirSync(b.durable, { recursive: true });
  fs.chmodSync(b.durable, 0o500);
  const native = b.attend();
  fs.chmodSync(b.durable, 0o700);
  assert.equal(native.items.length, 1);
  assert.equal(native.notices.length, 1);
  assert.equal(fs.existsSync(nativeMarkPath({ client: "claude-code", dir: memDir(b) }, { durable: b.durable })), false);
});

test("the mark is named by sha1 of client|folder, as the doctor reads it", () => {
  const state = { client: "codex", dir: "/h/.codex/memories_v2" };
  const name = crypto.createHash("sha1").update("codex|/h/.codex/memories_v2").digest("hex").slice(0, 12);
  assert.equal(
    nativeMarkPath(state, { durable: "/h/.loom/state" }),
    path.join("/h/.loom/state", `loom-native-memory-${name}.json`),
  );
});

test("start and status write no harness file", (t) => {
  const b = build(t);
  note(memDir(b), "a.md", NOW - DAY);
  setOff(b, false);
  fs.mkdirSync(path.join(b.start, ".claude"), { recursive: true });
  fs.writeFileSync(path.join(b.start, ".claude", "settings.local.json"), "{}");
  fs.mkdirSync(path.join(b.home, ".codex", "memories_v2", "rollout_summaries"), { recursive: true });
  fs.writeFileSync(path.join(b.home, ".codex", "config.toml"), "[features]\nmemories = true\n");
  const harness = [path.join(b.home, ".claude"), path.join(b.home, ".codex"), path.join(b.start, ".claude")];
  const digest = () =>
    harness
      .flatMap((dir) => fs.readdirSync(dir, { recursive: true }).map((rel) => path.join(dir, rel)))
      .sort()
      .map((file) => {
        const st = fs.statSync(file);
        return `${file}:${st.mtimeMs}:${st.isFile() ? crypto.createHash("sha256").update(fs.readFileSync(file)).digest("hex") : "dir"}`;
      })
      .join("\n");
  const before = digest();
  for (const client of ["claude-code", "codex"]) {
    b.attend(NOW, { client });
    nativeStatusLine(nativeState(client, { start: b.start, env: b.env }), { home: b.home, mode: "" });
  }
  assert.equal(digest(), before);
});

test("worktree uses the main root's folder and its own settings", { skip: WINDOWS }, (t) => {
  const b = build(t);
  const main = path.join(b.home, "work", "main");
  fs.mkdirSync(main, { recursive: true });
  const git = (...args) => execFileSync("git", args, { cwd: main, stdio: "ignore" });
  git("init", "-q");
  git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "x");
  const tree = path.join(b.home, "work", "tree");
  git("worktree", "add", "-q", tree);
  // Claude Code reads settings.local.json in the start directory only.
  const off = JSON.stringify({ autoMemoryEnabled: false });
  fs.mkdirSync(path.join(main, ".claude"), { recursive: true });
  fs.writeFileSync(path.join(main, ".claude", "settings.local.json"), off);
  const sub = path.join(tree, "src");
  fs.mkdirSync(path.join(sub, ".claude"), { recursive: true });
  fs.writeFileSync(path.join(sub, ".claude", "settings.local.json"), off);
  const folder = path.join(b.home, ".claude", "projects", main.replace(/[^A-Za-z0-9]/g, "-"), "memory");
  const atTree = nativeState("claude-code", { start: tree, env: b.env });
  assert.deepEqual([atTree.dir, atTree.enabled, atTree.decidedBy.kind], [folder, true, "default"]);
  const inSub = nativeState("claude-code", { start: sub, env: b.env });
  assert.deepEqual(
    [inSub.dir, inSub.enabled, inSub.decidedBy.label],
    [folder, false, "~/work/tree/src/.claude/settings.local.json"],
  );
});

test("nativeFiles lists regular, non-hidden notes by name, at most the limit", (t) => {
  const b = build(t);
  const dir = memDir(b);
  for (const name of ["b.md", "a.md", "MEMORY.md", ".x.md", "c.txt"]) note(dir, name, NOW);
  fs.mkdirSync(path.join(dir, "d.md"));
  if (!WINDOWS) fs.symlinkSync(path.join(dir, "a.md"), path.join(dir, "e.md"));
  const state = nativeState("claude-code", { start: b.start, env: b.env });
  assert.deepEqual(
    nativeFiles(state).map((f) => [f.rel, f.mtimeMs, f.size]),
    [
      ["a.md", NOW, 1],
      ["b.md", NOW, 1],
    ],
  );
  assert.deepEqual(
    nativeFiles(state, { limit: 1 }).map((f) => f.rel),
    ["a.md"],
  );
});

test("nativeState reads a folder once per environment, one note past the cap kept", (t) => {
  const b = build(t);
  note(memDir(b), "a.md", NOW);
  const first = nativeState("claude-code", { start: b.start, env: b.env });
  note(memDir(b), "b.md", NOW);
  assert.equal(nativeState("claude-code", { start: b.start, env: b.env }), first, "one read per process");
  assert.deepEqual(
    first.files.map((f) => [f.rel, f.mtimeMs, f.size]),
    [["a.md", NOW, 1]],
  );
  assert.equal(nativeState("claude-code", { start: b.start, env: { ...b.env } }).count, 2, "a fresh env reads again");
  for (let i = 0; i < 1001; i++) fs.writeFileSync(path.join(memDir(b), `n${String(i).padStart(4, "0")}.md`), "x");
  const full = nativeState("claude-code", { start: b.start, env: { ...b.env } });
  assert.deepEqual([full.count, full.files.length], [1000, 1001]);
});

test("nativeMemoryMode: the variable, then the plugin option, then the config file", () => {
  assert.equal(nativeMemoryMode({ LOOM_NATIVE_MEMORY: " BOTH " }, {}), "both");
  assert.equal(nativeMemoryMode({ CLAUDE_PLUGIN_OPTION_NATIVE_MEMORY: "both" }, {}), "both");
  assert.equal(nativeMemoryMode({}, { native_memory: "both" }), "both");
  assert.equal(
    nativeMemoryMode({ LOOM_NATIVE_MEMORY: "loom" }, { native_memory: "both" }),
    "",
    "the first set decides",
  );
  assert.equal(nativeMemoryMode({}, {}), "");
});
