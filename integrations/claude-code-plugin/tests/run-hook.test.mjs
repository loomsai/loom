import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  appendRecalledStash,
  beginBody,
  completeBody,
  lastAssistantText,
  markedBegin,
  readRecalledStash,
  readRunState,
  relayContext,
  retainFor,
  runIdFor,
  servedMemoryKeys,
  statusFor,
  writeRunBegun,
} from "../lib/run-hook.mjs";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { OFF_GOAL, offAllows } from "../lib/off-record-gate.mjs";

const scope = { org: "o", namespace: "coding", agent: "claude-code", project: "loom", tags: ["project:loom"] };

test("runIdFor derives a stable ledger key from the session", () => {
  assert.equal(runIdFor("abc-123"), "cc-abc-123");
  assert.equal(runIdFor(""), "");
  assert.equal(runIdFor(undefined), "");
});

test("beginBody uses the first prompt as the goal, bounded", () => {
  const long = "x".repeat(9000);
  const b = beginBody(scope, { session_id: "s1", cwd: "/repo" }, long);
  assert.equal(b.run_id, "cc-s1");
  assert.equal(b.session_id, "s1");
  assert.equal(b.goal.length, 2000);
  assert.equal(b.user_request.length, 8000);
  assert.equal(b.environment, "claude-code");
  assert.equal(b.metadata.project, "loom");
  assert.equal(beginBody(scope, { session_id: "s1" }, "   ").goal, "(empty prompt)");
});

test("completeBody never credits memories and maps the end reason", () => {
  const c = completeBody(scope, { session_id: "s1", reason: "clear" }, "Done: pinned the image.");
  assert.equal(c.run_id, "cc-s1");
  assert.equal(c.status, "completed");
  assert.equal(c.outcome, "none");
  assert.equal(c.final_response, "Done: pinned the image.");
  assert.equal(c.metadata.session_end_reason, "clear");
  assert.equal(c.memories_used, undefined);
  assert.equal(statusFor("error"), "failed");
  assert.equal(statusFor("prompt_input_exit"), "completed");
});

test("completeBody carries store_writes", () => {
  // The counts lib/store-writes.mjs kept, which loom-run reads at SessionEnd.
  const counts = { client: "claude-code", loom: 1, native: null, harness: null };
  const on = { off: false, everOff: false, spans: [] };
  const end = { session_id: "sw1", reason: "exit" };
  assert.deepEqual(completeBody(scope, end, "x", {}, [], on, counts).metadata.store_writes, counts);
  assert.equal("store_writes" in completeBody(scope, end, "x", {}, [], on, null).metadata, false);
  // A session that ever went off sends none.
  const once = { off: false, everOff: true, spans: [[1, 2]] };
  assert.equal("store_writes" in completeBody(scope, end, "x", {}, [], once, counts).metadata, false);
});

test("lastAssistantText picks the final non-sidechain text block", () => {
  const objs = [
    { type: "user", message: { content: "hi" } },
    { type: "assistant", message: { content: [{ type: "text", text: "first" }] } },
    { type: "assistant", isSidechain: true, message: { content: [{ type: "text", text: "subagent" }] } },
    { type: "assistant", message: { content: [{ type: "tool_use", name: "Bash" }] } },
    {
      type: "assistant",
      message: {
        content: [
          { type: "text", text: " last  " },
          { type: "text", text: "line2" },
        ],
      },
    },
  ];
  assert.equal(lastAssistantText(objs), "last\nline2");
  // The client's report of a failed request is not the model's reply.
  const failed = {
    type: "assistant",
    isApiErrorMessage: true,
    message: { content: [{ type: "text", text: "API Error: 529" }] },
  };
  assert.equal(lastAssistantText([...objs, failed]), "last\nline2");
  assert.equal(lastAssistantText([]), "");
  assert.equal(lastAssistantText([{ type: "assistant", message: { content: "plain string" } }]), "plain string");
});

test("completeBody passes LOOM_PLUGIN_RUN_RETAIN through only when it names a mode", () => {
  const scope = { org: "o", namespace: "n" };
  const none = completeBody(scope, { session_id: "s1", reason: "clear" }, "", {});
  assert.equal("retain" in none, false);
  const bad = completeBody(scope, { session_id: "s1", reason: "clear" }, "", { LOOM_PLUGIN_RUN_RETAIN: "delete" });
  assert.equal("retain" in bad, false);
  const ok = completeBody(scope, { session_id: "s1", reason: "clear" }, "", { LOOM_PLUGIN_RUN_RETAIN: " Expire " });
  assert.equal(ok.retain, "expire");
  assert.equal(retainFor({ LOOM_PLUGIN_RUN_RETAIN: "demote" }), "demote");
});

test("run.complete carries what the session's tools SERVED as recalled_keys, never as memories_used", () => {
  const c = completeBody(scope, { session_id: "s1", reason: "exit" }, "Espresso.", {}, [
    "coffee_type",
    "coffee_type",
    " ",
    "where_i_live",
  ]);
  assert.deepEqual(c.recalled_keys, ["coffee_type", "where_i_live"]);
  assert.equal(c.memories_used, undefined, "reliance stays the agent's own label");
  assert.equal(
    completeBody(scope, { session_id: "s1", reason: "exit" }, "x").recalled_keys,
    undefined,
    "nothing served: no field",
  );
});

test("servedMemoryKeys reads a loom_search payload, a memory.get result, or a bare list; chunks are not memories", () => {
  const search = {
    structuredContent: {
      memory: {
        results: [
          { memory_key: "coffee_type", source: "fact" },
          { memory_key: "chunk:df59:0", source: "chunk" },
          { memory_key: "coffee_type" },
        ],
      },
    },
  };
  assert.deepEqual(servedMemoryKeys(search), ["coffee_type"]);
  assert.deepEqual(servedMemoryKeys({ found: true, memory_key: "where_i_live", value: "xyz" }), ["where_i_live"]);
  assert.deepEqual(servedMemoryKeys({ found: false }), []);
  assert.deepEqual(servedMemoryKeys({ results: [{ memory_key: "a" }, { memory_key: "b" }] }), ["a", "b"]);
  assert.deepEqual(servedMemoryKeys(null), []);
});

test("the recalled stash accumulates per session and reads back deduped", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-recalled-"));
  assert.deepEqual(readRecalledStash("sess-1", tmp), []);
  appendRecalledStash("sess-1", ["coffee_type"], tmp);
  appendRecalledStash("sess-1", ["where_i_live", "coffee_type"], tmp);
  assert.deepEqual(readRecalledStash("sess-1", tmp), ["coffee_type", "where_i_live"]);
  assert.deepEqual(readRecalledStash("sess-2", tmp), [], "another session sees nothing");
});

test("run.begin and run.complete bodies carry no secret the session typed", () => {
  const secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8";
  const begin = JSON.stringify(beginBody(scope, { session_id: "s1" }, `deploy with ${secret}`));
  const done = JSON.stringify(completeBody(scope, { session_id: "s1", reason: "exit" }, `used ${secret}`));
  for (const body of [begin, done]) {
    assert.ok(!body.includes(secret.slice(4)), body);
    assert.ok(body.includes("[redacted]"), body);
  }
});

const offNow = { off: true, everOff: true, spans: [[1, null]] };
const wasOff = {
  off: false,
  everOff: true,
  spans: [
    [1, 2],
    [3, 4],
  ],
};

test("withheld begin and marked complete", () => {
  const begin = beginBody(scope, { session_id: "s1", cwd: "/repo" }, "loom: off-record\nfix the secret parser", offNow);
  assert.equal(begin.goal, OFF_GOAL);
  assert.equal(begin.user_request, "");
  assert.equal(begin.metadata.off_record, true);
  assert.equal(begin.metadata.off_record_spans, 1);
  assert.ok(offAllows("run.begin", begin));
  const done = completeBody(scope, { session_id: "s1", reason: "exit" }, "the secret answer", {}, ["k1"], offNow);
  assert.equal(done.final_response, "");
  assert.equal("recalled_keys" in done, false);
  assert.equal(done.metadata.off_record, true);
  assert.ok(offAllows("run.complete", done));
  // The gate lets nothing else out: a body that names what was said is refused.
  assert.equal(offAllows("run.complete", { ...done, final_response: "x" }), false);
  assert.equal(offAllows("run.begin", { ...begin, goal: "fix it" }), false);
  assert.equal(offAllows("memory.set", { metadata: { off_record: true } }), false);
});

test("a resumed ever-off session's begin keeps the mark", () => {
  const begin = beginBody(scope, { session_id: "s1" }, "loom: on-record\nfix the parser", wasOff);
  assert.equal(begin.goal, "fix the parser");
  assert.equal(begin.metadata.off_record, true);
  assert.equal(begin.metadata.off_record_spans, 2);
  const done = completeBody(scope, { session_id: "s1", reason: "exit" }, "Fixed.", {}, [], wasOff);
  assert.equal(done.final_response, "Fixed.");
  assert.equal(done.metadata.off_record, true);
  // A session that never went off is sent as it always was.
  const plain = beginBody(scope, { session_id: "s1" }, "fix the parser");
  assert.equal("off_record" in plain.metadata, false);
});

test("the SessionEnd re-ask is withheld while off", () => {
  // The body a prompt kept before the session went off still names its prompt.
  const kept = beginBody(scope, { session_id: "s1" }, "fix the secret parser");
  const reasked = markedBegin(kept, offNow);
  assert.equal(reasked.goal, OFF_GOAL);
  assert.equal(reasked.user_request, "");
  assert.ok(offAllows("run.begin", reasked));
  assert.equal(markedBegin(kept, null), kept);
});

test("a begin names the checkout's repository and keeps presence off", () => {
  const repo = { canonical: "github.com/acme/api", id: "e1dcaa3496", slug: "acme/api" };
  const b = beginBody({ ...scope, repo }, { session_id: "s1" }, "fix the parser");
  assert.equal(b.repo, "github.com/acme/api");
  // A begin that leaves presence out publishes the run beyond its namespace.
  assert.equal(b.presence, "off");
  assert.equal(beginBody(scope, { session_id: "s1" }, "fix the parser").repo, "");
});

test("an off session's begin withholds the checkout and keeps presence off", () => {
  const kept = {
    ...beginBody(scope, { session_id: "s1" }, "fix the parser"),
    presence: "on",
    branch: "fix/parser",
    head_sha: "a".repeat(40),
    base_commit: "b".repeat(40),
  };
  const off = markedBegin(kept, offNow);
  assert.equal(off.presence, "off");
  for (const key of ["branch", "head_sha", "base_commit"]) assert.equal(key in off, false, key);
  assert.ok(offAllows("run.begin", off));
  assert.equal(offAllows("run.begin", { ...off, branch: "fix/parser" }), false);
  assert.equal(offAllows("run.begin", { ...off, presence: "on" }), false);
  // A session that was off and is on again sends its checkout.
  assert.equal(markedBegin(kept, wasOff).branch, "fix/parser");
});

test("the run's state keeps the commit its begin started from, when it is a full commit id", (t) => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "loom-run-begun-"));
  t.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const sha = "c".repeat(40);
  writeRunBegun("s1", "cc-s1", { tmp, startHead: sha });
  assert.equal(readRunState("s1", tmp).start_head, sha);
  for (const bad of ["", "HEAD", "c".repeat(39), "--upload-pack=x", undefined]) {
    writeRunBegun("s2", "cc-s2", { tmp, startHead: bad });
    assert.equal("start_head" in readRunState("s2", tmp), false, String(bad));
  }
});

test("relayContext puts a workstream brief after the person's line, or after the agent's line when there is none", () => {
  const sw = { kind: "work" };
  const brief = "Loom workstream brief work/ledger-move (revision 3, saved 2 hours ago).";
  const only = "The user's prompt is only a Loom switch. Reply with this line, word for word, and nothing else: ";
  assert.equal(
    relayContext({ sw, person: "Loom: this session continues ledger-move.", agent: "", briefs: [brief] }, "codex"),
    `${only}Loom: this session continues ledger-move.\n${brief}`,
  );
  // A prompt with text after the switch and a due save line for the agent.
  assert.equal(
    relayContext({ sw: { ...sw, rest: "fix it" }, person: "P.", agent: "A.", briefs: [brief] }, "codex"),
    `A.\nStart your reply with this line, word for word, then answer the rest of the prompt: P.\n${brief}`,
  );
  assert.equal(relayContext({ sw: {}, person: "", agent: "A.", briefs: [brief] }, "codex"), `A.\n${brief}`);
  assert.equal(relayContext({ sw: {}, person: "", agent: "", briefs: [brief] }, "codex"), brief);
  assert.equal(relayContext({ sw: {}, person: "", agent: "" }, "codex"), "");
});

test("relayContext asks for every line of a person's line of several, under each lead", () => {
  const list = "Loom: open workstreams, most recently saved first.\nledger-move · 2 hours ago\nparser · 5 hours ago";
  const these = (lead) => `${lead.replace("this line", "these lines")}${list}`;
  assert.equal(
    relayContext({ sw: { kind: "work" }, person: list, agent: "" }, "codex"),
    these("The user's prompt is only a Loom switch. Reply with this line, word for word, and nothing else: "),
  );
  assert.equal(
    relayContext({ sw: { kind: "work", rest: "fix it" }, person: list, agent: "" }, "codex"),
    these("Start your reply with this line, word for word, then answer the rest of the prompt: "),
  );
  assert.equal(
    relayContext({ sw: { kind: "work", rest: "fix it" }, person: list, agent: "" }, "cline"),
    these("Tell the user this line, word for word: "),
  );
  assert.equal(
    relayContext({ sw: { kind: "work", rest: "fix it" }, block: true, person: list, agent: "" }, "codex"),
    these("Do not carry out the user's prompt. Reply with this line, word for word, and nothing else: "),
  );
});
