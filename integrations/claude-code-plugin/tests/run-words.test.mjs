// lib/run-words.mjs: a run's state and checks in the words `loom runs` and the dashboard
// print (tests/fixtures/run_words.json at the repository root), its short id and
// worktree, whom a question is for, and the table the rows go in.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";

import {
  PLUGIN_CLIENTS,
  checksText,
  forWhom,
  shortRunIds,
  stateText,
  stateWords,
  table,
  worktree,
} from "../lib/run-words.mjs";

const FIXTURE = new URL("../../../tests/fixtures/run_words.json", import.meta.url);
// A checkout of the plugin alone has no repository fixtures.
const skip = fs.existsSync(FIXTURE) ? false : "no repository fixture in a plugin-only checkout";
const WORDS = skip ? { states: [], checks: [] } : JSON.parse(fs.readFileSync(FIXTURE, "utf8"));
const NOW = Date.parse(WORDS.now);

test("the plugin clients are the fixture's", { skip }, () => {
  assert.deepEqual([...PLUGIN_CLIENTS], WORDS.plugin_clients);
});

for (const c of WORDS.states) {
  test(`stateText: ${c.name}`, () => {
    const [lead, detail] = stateWords(c.row, { own: c.own, now: NOW });
    assert.deepEqual([lead, detail], [c.lead, c.detail]);
    assert.equal(stateText(c.row, { own: c.own, now: NOW }), c.want);
  });
}

for (const c of WORDS.checks) {
  test(`checksText: ${c.name}`, () => {
    assert.equal(checksText(c.checks), c.want);
  });
}

test("checksText: no checks read as none", () => {
  assert.equal(checksText([]), "");
  assert.equal(checksText(undefined), "");
});

test("shortRunIds: a plugin run keeps its prefix and 8 more, any other 12, longer where two share one", () => {
  const ids = ["cc-1a2b3c4d-5e6f", "run-2026-01-10-alpha", "sdk-run-0001-a", "sdk-run-0001-b"];
  assert.deepEqual([...shortRunIds(ids).values()], ["cc-1a2b3c4d", "run-2026-01-", "sdk-run-0001-a", "sdk-run-0001-b"]);
  // Two plugin runs whose first 11 characters agree.
  const twins = shortRunIds(["cx-0b9d3c1e-aa", "cx-0b9d3c1e-ab"]);
  assert.deepEqual([...twins.values()], ["cx-0b9d3c1e-aa", "cx-0b9d3c1e-ab"]);
  assert.equal(shortRunIds(["cc-1"]).get("cc-1"), "cc-1");
});

test("table: columns padded to the widest cell, two spaces apart, no trailing space", () => {
  assert.deepEqual(
    table(
      ["ID", "STATE"],
      [
        ["cc-1", "Working"],
        ["run-long-id", "-"],
      ],
    ),
    ["ID           STATE", "cc-1         Working", "run-long-id  -"],
  );
  assert.deepEqual(table(["A", "B"], [["x", ""]]), ["A  B", "x"]);
});

test("forWhom: anyone, you by the server's word only, a teammate, a row without the name", () => {
  const row = (to) => ({ task_id: "t1", q_addressed_to: to });
  assert.equal(forWhom(row(""), { forMe: true }), "For anyone");
  assert.equal(forWhom(row(""), { forMe: new Set() }), "For anyone");
  assert.equal(forWhom(row("human:sam"), { forMe: true }), "For you");
  assert.equal(forWhom(row("human:sam"), { forMe: new Set(["t1"]) }), "For you");
  assert.equal(forWhom(row("human:maya"), { forMe: new Set(["t2"]) }), "For maya");
  assert.equal(forWhom({ task_id: "t1" }, { forMe: true }), "");
});

test("worktree: the home directory written ~, and - for none", () => {
  assert.equal(worktree({ cwd: "/home/sam/src/api" }), "~/src/api");
  assert.equal(worktree({ cwd: "/Users/sam/src/api" }), "~/src/api");
  assert.equal(worktree({ cwd: "C:\\Users\\sam\\src\\api" }), "~\\src\\api");
  assert.equal(worktree({ cwd: "/srv/build/api" }), "/srv/build/api");
  assert.equal(worktree({ cwd: "" }), "-");
  assert.equal(worktree({}), "-");
});
