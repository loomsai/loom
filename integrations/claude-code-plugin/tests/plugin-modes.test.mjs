// The plugin's three modes. Every hook script names the plane its work
// belongs to, and a session in one mode sends that plane's ops and the
// ledger's, nothing else.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  MODES,
  PLANES,
  planeEnabled,
  pluginMode,
  promptPointersMode,
  promptPointersSetting,
  promptRecallMode,
  recordSessions,
  unknownRecallValue,
} from "../lib/loom-client.mjs";
import { SWITCHES_LINE } from "../lib/session-switches.mjs";
import { LISTED, runSession } from "./mode-session.mjs";

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const hookScripts = fs
  .readdirSync(path.join(root, "hooks"))
  .filter((f) => /^loom-[a-z-]+\.mjs$/.test(f))
  .map((f) => f.replace(/\.mjs$/, ""));

/** The planes a hook script names in its `planeEnabled("<plane>")` checks. */
function declared(script) {
  const src = fs.readFileSync(path.join(root, "hooks", `${script}.mjs`), "utf8");
  return [...new Set([...src.matchAll(/planeEnabled\("([a-z]+)"\)/g)].map((m) => m[1]))].sort();
}

test("the endpoint selects Claude's mode; other clients read LOOM_MODE", () => {
  assert.deepEqual(MODES, ["both", "memory", "code"]);
  assert.equal(pluginMode({}), "both");
  assert.equal(pluginMode({ LOOM_MODE: "memory" }), "memory");
  assert.equal(
    pluginMode({
      CLAUDE_PLUGIN_OPTION_SERVER_URL: "https://loom.example/mcp?schema_profile=plugin&mode=MEMORY",
      LOOM_MODE: "code",
    }),
    "memory",
  );
  // A value that is no mode is the default, as the server reads an unknown `?mode=`.
  for (const value of ["", "all", "index"]) assert.equal(pluginMode({ LOOM_MODE: value }), "both", value);
  const runs = (mode) => PLANES.filter((plane) => planeEnabled(plane, { LOOM_MODE: mode }));
  assert.deepEqual(runs("both"), ["memory", "code", "ledger"]);
  assert.deepEqual(runs("memory"), ["memory", "ledger"]);
  assert.deepEqual(runs("code"), ["code", "ledger"]);
  assert.throws(() => planeEnabled("tracker", {}), /unknown plane/);
});

test("every hook script names its plane, and HOOKS.md lists the same planes for it", () => {
  assert.ok(hookScripts.length >= 19, `found only ${hookScripts.length} hook scripts; the scan is broken`);
  // A Windows checkout has CRLF.
  const doc = fs.readFileSync(path.join(root, "hooks", "HOOKS.md"), "utf8").replace(/\r\n/g, "\n");
  const section = doc.slice(doc.indexOf("\n## Modes\n")).split(/\n## /)[1] || "";
  const listed = {};
  for (const row of section.matchAll(/^\| (loom-[a-z-]+) +\| ([^|]+)\|/gm)) {
    listed[row[1]] = [...new Set(row[2].match(/\b(?:memory|code|ledger)\b/g) || [])].sort();
  }
  for (const script of hookScripts) {
    const planes = declared(script);
    assert.ok(planes.length, `${script} names no plane: gate it with planeEnabled("memory" | "code" | "ledger")`);
    for (const plane of planes) assert.ok(PLANES.includes(plane), `${script}: ${plane} is no plane`);
    assert.deepEqual(listed[script], planes, `${script}: the Modes table in HOOKS.md and the script disagree`);
  }
  assert.deepEqual(Object.keys(listed).sort(), [...hookScripts].sort(), "the Modes table lists a script that is gone");
});

// What the scripted session sends, by plane. The prompt's search is the code
// pointers' (`prompt_pack`): sent in an indexed checkout unless the install
// turns them off.
const CODE = ["code.hook_events", "code.impact", "code.index_status", "code.outline", "code.repos", "code.test_gate"];
const POINTERS = ["code.search"];
const LEDGER = ["cost.record_turns", "run.begin", "run.complete", "run.progress"];
const MEMORY = [
  "collection.list",
  "context.pack",
  "conversation.append",
  "conflicts.list",
  "memory.for_file",
  "memory.set_from_messages",
  "memory.suggestions",
  "memory.user_corrections.list",
  "namespace.audit",
  "namespace.get",
  "observe.crystallize",
  "observe.record",
  "session.brief_save",
  "task.counts",
  "working_memory.set",
];

test("a session sends its mode's ops and no other: prompt, read, grep, edit, test run, stop, session end", async () => {
  // The code run's rules offer would print from local state alone, and start
  // no refresh: the memory plane is off, so neither happens.
  const armed = { pending: { n: 3, target: "AGENTS.md", at: Date.now() } };
  const [both, unset, memory, code] = await Promise.all(
    ["both", undefined, "memory", "code"].map((mode) =>
      runSession({ mode, ...(mode === "code" ? { offerState: armed } : {}) }),
    ),
  );
  assert.deepEqual(both.ops, [...CODE, ...POINTERS, ...LEDGER, ...MEMORY].sort());
  assert.deepEqual(unset.ops, both.ops, "the default is both");
  // Index only: nothing of the session is captured, and nothing is handed to the server to extract.
  assert.deepEqual(code.ops, [...CODE, ...POINTERS, ...LEDGER].sort());
  // Memory only: no code request.
  assert.deepEqual(memory.ops, [...LEDGER, ...MEMORY].sort());
  // What the hooks add to the first request of a session with nothing to recall.
  // Where the session lists code tools, its MCP connection carries the indexed
  // checkout: the server names the namespace on a code call and tags a save, so
  // the session is told neither. A memory-only connection carries no checkout,
  // and its session is told the tag.
  // The scope line is redundant there but may come when the headers helper's note
  // arrives after SessionStart's short wait for it (the helper waits for the
  // context SessionStart publishes). A session with the memory plane also
  // hears the switches.
  // The code plane's first session in a repository is also told, once, what
  // its code hook records: SessionStart then prints JSON.
  const scopeLine =
    /^# Loom code index: example\/app @ main; pass namespace "code-app" on loom_code_\* calls\.[^\n]*\n\n?/;
  for (const s of [both, unset, code]) {
    assert.equal(s.promptContext, "");
    const out = JSON.parse(s.startText);
    assert.match(out.systemMessage, /^Loom records this session's code lookups and the paths and line ranges/);
    const context = out.hookSpecificOutput?.additionalContext ?? "";
    assert.equal(context.replace(scopeLine, ""), s === code ? "" : `${SWITCHES_LINE}\n`, s.startText);
  }
  const tagLine = /^# Loom memory primer: Save memory about this repository[^\n]*\n\n/;
  assert.equal(memory.startText.replace(tagLine, ""), `${SWITCHES_LINE}\n`, memory.startText);
  assert.equal(memory.promptContext, "");
});

test("the pointers setting is prompt_pack, auto unless set; prompt_context stops the lookup and leaves the setting as it is", () => {
  const option = (v) => ({ CLAUDE_PLUGIN_OPTION_PROMPT_PACK: v });
  // Nothing set, the option's default, a blank variable: auto.
  for (const env of [{}, option("auto"), option(" Auto "), { LOOM_PROMPT_PACK: "auto" }, { LOOM_PROMPT_PACK: " " }]) {
    assert.equal(promptPointersSetting(env), "auto", JSON.stringify(env));
    assert.equal(promptPointersMode(env), "auto", JSON.stringify(env));
  }
  // `true` and `false`, as a switch is set, read as `on` and `off`: Claude
  // Code exports `true` and `false`, and every on-word reads as on.
  for (const v of ["on", "ON", "true", "True", "1", "yes"]) {
    assert.equal(promptPointersSetting(option(v)), "on", v);
    assert.equal(promptPointersMode({ LOOM_PROMPT_PACK: v }), "on", v);
  }
  // Every other value is off: an off-word, and a word that names no setting.
  for (const v of ["off", "false", "0", "no", "No", "never", "atuo"]) {
    assert.equal(promptPointersSetting(option(v)), "off", v);
    assert.equal(promptPointersMode({ LOOM_PROMPT_PACK: v }), "off", v);
  }
  // The variable outranks the option; a blank one leaves the option in force.
  assert.equal(promptPointersSetting({ ...option("true"), LOOM_PROMPT_PACK: "off" }), "off");
  assert.equal(promptPointersSetting({ ...option("false"), LOOM_PROMPT_PACK: "auto" }), "auto");
  assert.equal(promptPointersSetting({ ...option("false"), LOOM_PROMPT_PACK: "on" }), "on");
  assert.equal(promptPointersSetting({ ...option("true"), LOOM_PROMPT_PACK: "" }), "on");
  // Silenced: no lookup runs, and what the instruction block follows is unchanged.
  for (const silenced of [{ LOOM_PROMPT_CONTEXT: "off" }, { CLAUDE_PLUGIN_OPTION_PROMPT_CONTEXT: "false" }]) {
    for (const [env, setting] of [
      [{}, "auto"],
      [option("true"), "on"],
      [option("false"), "off"],
    ]) {
      assert.equal(promptPointersSetting({ ...env, ...silenced }), setting);
      assert.equal(promptPointersMode({ ...env, ...silenced }), "off");
    }
  }
  assert.equal(promptPointersMode({ ...option("true"), LOOM_PROMPT_CONTEXT: "on" }), "on");
});

test("the recall's mode: first unless set, on for every on-word, off for the rest, which the status check names", () => {
  const option = (v) => ({ CLAUDE_PLUGIN_OPTION_PROMPT_RECALL: v });
  assert.equal(promptRecallMode({}), "first");
  assert.equal(promptRecallMode(option(" First ")), "first");
  // `prompt_recall` is free text at install: the words every other switch reads as on.
  for (const v of ["on", "ON", "true", "True", "1", "yes", " yes "]) {
    assert.equal(promptRecallMode(option(v)), "on", v);
    assert.equal(promptRecallMode({ LOOM_PROMPT_RECALL: v }), "on", v);
    assert.equal(unknownRecallValue(option(v)), "", v);
  }
  for (const v of ["off", "false", "0", "no", "No"]) {
    assert.equal(promptRecallMode(option(v)), "off", v);
    assert.equal(unknownRecallValue(option(v)), "", v);
  }
  // A value that names no mode sends nothing, and is named.
  for (const v of ["always", "fisrt", "every"]) {
    assert.equal(promptRecallMode(option(v)), "off", v);
    assert.equal(unknownRecallValue(option(v)), v, v);
    assert.equal(unknownRecallValue({ LOOM_PROMPT_RECALL: v }), v, v);
  }
  assert.equal(unknownRecallValue({}), "");
  assert.equal(unknownRecallValue(option("first")), "");
  // The variable outranks the option, as for the mode itself.
  assert.equal(unknownRecallValue({ LOOM_PROMPT_RECALL: "on", ...option("always") }), "");
  assert.equal(promptRecallMode({ LOOM_PROMPT_RECALL: "on", ...option("always") }), "on");
  // A blank variable is unset: the option stands, else the default.
  assert.equal(promptRecallMode({ LOOM_PROMPT_RECALL: "  " }), "first");
  assert.equal(promptRecallMode({ LOOM_PROMPT_RECALL: "  ", ...option("on") }), "on");
  assert.equal(promptRecallMode({ LOOM_PROMPT_RECALL: "  ", ...option("always") }), "off");
  assert.equal(unknownRecallValue({ LOOM_PROMPT_RECALL: "  ", ...option("always") }), "always");
  assert.equal(unknownRecallValue({ LOOM_PROMPT_RECALL: "  " }), "");
  // Only the first characters of the value are printed.
  assert.equal(unknownRecallValue(option("x".repeat(200))), "x".repeat(24));
  // The prompt's context off rules every mode out.
  assert.equal(promptRecallMode({ LOOM_PROMPT_RECALL: "yes", LOOM_PROMPT_CONTEXT: "off" }), "off");
});

test("record_sessions: LOOM_RECORD_SESSIONS, then the plugin option, then ~/.loom/config.json; off when none is set", () => {
  const option = (v) => ({ CLAUDE_PLUGIN_OPTION_RECORD_SESSIONS: v });
  const file = { record_sessions: true };
  assert.equal(recordSessions({}, {}), false);
  assert.equal(recordSessions({}, file), true);
  // Only a JSON true in the file turns it on.
  assert.equal(recordSessions({}, { record_sessions: "true" }), false);
  assert.equal(recordSessions(option("true"), {}), true);
  assert.equal(recordSessions(option("false"), file), false);
  // `loom install --record-sessions` writes the variable, which outranks the option's default.
  assert.equal(recordSessions({ ...option("false"), LOOM_RECORD_SESSIONS: "true" }, {}), true);
  assert.equal(recordSessions({ ...option("true"), LOOM_RECORD_SESSIONS: "off" }, file), false);
  // A blank variable is unset and leaves the option in force.
  assert.equal(recordSessions({ ...option("true"), LOOM_RECORD_SESSIONS: " " }, {}), true);
});

/** The memory rows the session's hooks read by key, each as its key names it under the repository, sorted: the reads start together. */
const rowReads = (s) =>
  s.requests
    .filter((r) => r.op === "memory.get")
    .map((r) => JSON.parse(r.raw).memory_key.replace(/^repo:\w+\//, ""))
    .sort();
// What a bug report reads in a session with no test report: the command
// cost row and the command conventions row, on a POSIX host only.
const CONVENTIONS = process.platform === "win32" ? [] : ["command-cost/shell", "command-flags/shell"];

test("in an indexed checkout the prompt's text goes to the code index unless the install or the mode rules it out, and a bug report reads the conventions row unless code mode or the prompt's context switched off rules it out", async () => {
  const [on, code, memory, memoryOn, silenced, off, codeOff] = await Promise.all([
    runSession({ pointers: "on" }),
    runSession({ mode: "code", pointers: "auto" }),
    runSession({ mode: "memory" }),
    runSession({ mode: "memory", pointers: "on" }),
    runSession({ env: { CLAUDE_PLUGIN_OPTION_PROMPT_CONTEXT: "false" } }),
    runSession({ pointers: "off" }),
    runSession({ mode: "code", pointers: "false" }),
  ]);
  assert.deepEqual(on.ops, [...CODE, ...POINTERS, ...LEDGER, ...MEMORY].sort());
  assert.deepEqual(code.ops, [...CODE, ...POINTERS, ...LEDGER].sort());
  // Memory mode sends no code request, whatever the option says.
  assert.deepEqual(memory.ops, [...LEDGER, ...MEMORY].sort());
  assert.deepEqual(memoryOn.ops, memory.ops);
  // The option that turns off everything a prompt gets outranks it.
  assert.deepEqual(silenced.ops, [...CODE, ...LEDGER, ...MEMORY].sort());
  // Off: the session keeps its other code requests and sends no search for the prompt.
  assert.deepEqual(off.ops, [...CODE, ...LEDGER, ...MEMORY].sort());
  assert.deepEqual(codeOff.ops, [...CODE, ...LEDGER].sort());
  // The prompt reads as a bug report: its repository's command conventions row is
  // read once wherever the memory plane runs, with the pointers on, off or ruled
  // out by the mode, and not where the prompt gets nothing or memory does not run.
  for (const s of [on, memory, memoryOn, off]) assert.deepEqual(rowReads(s), CONVENTIONS);
  for (const s of [code, codeOff, silenced]) assert.deepEqual(rowReads(s), []);
});

/** The session's code-plane requests in the order sent, each with its body. */
const codeRequests = (s) => s.requests.filter((r) => r.op.startsWith("code."));
/** The ops the prompt hook sends a prompt, or a name out of it, with. */
const PROMPT_OPS = ["code.search", "code.symbol", "code.callers", "code.impact"];
/** The requests to the code index that hold any of the scripted prompt's text. */
const withPromptText = (s) => codeRequests(s).filter((r) => /returns its index|public behaviour|Fix f1/.test(r.raw));

test("in a checkout no index holds, a session at the default sends the code requests of one with the pointers off, and each session reads the conventions row", async () => {
  const [auto, off, on, memory] = await Promise.all([
    runSession({ indexed: false }),
    runSession({ indexed: false, pointers: "off" }),
    runSession({ indexed: false, pointers: "on" }),
    runSession({ indexed: false, mode: "memory" }),
  ]);
  // The repository lookup, and nothing the prompt, a read, an edit or a test run asks an index.
  assert.deepEqual([...new Set(codeRequests(off).map((r) => r.op))], ["code.repos"]);
  // The default adds no request to those: each process that looks the checkout
  // up does so once. Whether both the hook and the headers helper ask depends
  // on timing (the helper starts beside SessionStart, and whichever asks first
  // fills the cache the other reads), so the count per asker is what is pinned.
  const consumers = (s) => {
    const byConsumer = {};
    for (const r of codeRequests(s)) {
      const { consumer } = JSON.parse(r.raw);
      byConsumer[consumer] = (byConsumer[consumer] || 0) + 1;
    }
    return byConsumer;
  };
  // SessionStart and the headers helper, which start together: whichever asks
  // first fills the cache the other reads, so either or both ask, each once.
  const askers = new Set(["claude-code-session-start", "claude-code-mcp-headers"]);
  const lookupsOnly = (s) => {
    assert.deepEqual([...new Set(codeRequests(s).map((r) => r.op))], ["code.repos"]);
    const byConsumer = consumers(s);
    assert.ok(
      Object.entries(byConsumer).every(([consumer, n]) => n === 1 && askers.has(consumer)),
      JSON.stringify(byConsumer),
    );
  };

  lookupsOnly(off);
  lookupsOnly(auto);
  // A lookup names the hook that asks and the checkout's remote, and holds none of the prompt.
  for (const { raw } of codeRequests(auto)) {
    const { consumer, repos, ...rest } = JSON.parse(raw);
    assert.match(consumer, /^claude-code-/);
    assert.deepEqual(repos, ["github.com/example/app"]);
    assert.deepEqual(rest, {});
  }
  for (const s of [auto, off, on]) assert.equal(s.promptContext, "");
  // Zero requests to the code index carry the prompt's text, at any setting.
  for (const s of [auto, off, on]) {
    assert.deepEqual(withPromptText(s), []);
    assert.deepEqual(
      codeRequests(s).filter((r) => PROMPT_OPS.includes(r.op)),
      [],
    );
  }
  // `on` sends no search there either: its hook reads the same answer.
  lookupsOnly(on);
  // Memory mode asks the code index nothing, not the lookup either.
  assert.deepEqual(codeRequests(memory), []);
  // The bug report still reads its repository's command conventions row, which needs no index.
  for (const s of [auto, off, on, memory]) assert.deepEqual(rowReads(s), CONVENTIONS);
});

test("at the default a session sends no prompt text to an index that is not its checkout's own repository", async () => {
  // The server lists example/app for a checkout whose origin is another
  // repository: one of the same owner and name on another host, and a fork.
  const otherHost = { origin: "https://git.example.com/example/app.git", own: false };
  const fork = {
    origin: "https://github.com/me/app.git",
    listed: { ...LISTED, matched_via: "fork_of", checkout_slug: "me/app" },
    own: false,
  };
  const [hostAuto, forkAuto, hostOn, forkOn, own] = await Promise.all([
    runSession(otherHost),
    runSession(fork),
    runSession({ ...otherHost, pointers: "on" }),
    runSession({ ...fork, pointers: "on" }),
    runSession(),
  ]);
  for (const s of [hostAuto, forkAuto]) {
    // The index still answers the session's reads, edits and test runs;
    // the prompt, and nothing out of it, goes to it.
    assert.deepEqual(s.ops, [...CODE, ...LEDGER, ...MEMORY].sort());
    assert.deepEqual(withPromptText(s), []);
    assert.equal(s.promptContext, "");
  }
  // `on` searches whatever index the lookup matched to the checkout.
  for (const s of [hostOn, forkOn]) {
    assert.deepEqual(s.ops, [...CODE, ...POINTERS, ...LEDGER, ...MEMORY].sort());
    assert.deepEqual(
      withPromptText(s).map((r) => r.op),
      ["code.search"],
    );
  }
  // The checkout's own repository: the one request with the prompt is the search.
  // The session's prompt has twelve words or more, which the search reads as a bug
  // report: it names the listwise pick and no model-backed leg.
  const searches = withPromptText(own);
  assert.deepEqual(
    searches.map((r) => r.op),
    ["code.search"],
  );
  const body = JSON.parse(searches[0].raw);
  assert.deepEqual([body.namespace, body.rerank, body.llm_legs], ["code-app", "builtin:pick", "none"]);
});

test("the other wirings name their mode in LOOM_MODE", async () => {
  const code = await runSession({ owned: false, env: { LOOM_MODE: "code" } });
  assert.deepEqual(code.ops, [...CODE, ...POINTERS, ...LEDGER].sort());
});
