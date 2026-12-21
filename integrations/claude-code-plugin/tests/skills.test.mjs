import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { tokenRefusal } from "../lib/loom-client.mjs";
import { confirmationText } from "../lib/session-switches.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const skill = fs.readFileSync(path.join(here, "..", "skills", "loom-code", "SKILL.md"), "utf8");

test("Claude can load the code guidance without a manual slash command", () => {
  const frontmatter = skill.split("---")[1];
  assert.doesNotMatch(frontmatter, /^disable-model-invocation:\s*true\s*$/m);
});

test("Claude can discover general Loom routing when the needed capability is unclear", () => {
  const mentor = fs.readFileSync(path.join(here, "..", "skills", "loom-mentor", "SKILL.md"), "utf8");
  assert.doesNotMatch(mentor.split("---")[1], /^disable-model-invocation:\s*true\s*$/m);
  for (const purpose of ["documents", "issue history", "queued work", "typed records", "decisions", "procedures"]) {
    assert.ok(mentor.includes(purpose), purpose);
  }
  assert.match(mentor, /fitting listed tool directly/);
  assert.match(mentor, /reuse sufficient context/);
  assert.match(mentor, /Writes require the user's intent and permission/);
});

test("automatic code guidance defers to LOCAL-FIRST sessions", () => {
  const frontmatter = skill.split("---")[1];
  assert.match(frontmatter, /NOT for LOCAL-FIRST sessions/);
  assert.match(skill, /primer says LOCAL-FIRST, use local grep\/Read/);
  assert.match(skill, /Use Loom only when asked about upstream/);
});

test("the loom-code skill stays short and names the MCP tools; the tables live in reference.md", () => {
  // Codex loads a skill by reading SKILL.md whole (`sed -n 1,240p`): a
  // definition question pays for the whole file before the one
  // loom_code_symbol call, and Claude Code pays it on invocation too. The file
  // is about 5,710 chars and 90 lines (about 1,430 tokens), of which the section
  // on other runs is about 1,130 chars, the rows for code.why, review briefs
  // and catch-up about 490, the row that sends a person's own runs and
  // questions to the dashboard or their terminal about 190, and the row for a
  // module's drafted document about 160. Keep the short form short.
  assert.ok(skill.length <= 5720, `SKILL.md is ${skill.length} chars`);
  assert.ok(skill.split("\n").length <= 90, "SKILL.md is over 90 lines");
  for (const tool of [
    "loom_code_symbol",
    "loom_code_callers",
    "loom_code_search",
    "loom_code_grep",
    "loom_code_outline",
    "loom_code_enclosing",
    "loom_code_ask",
    "loom_code_context_pack",
  ]) {
    assert.ok(skill.includes(tool), `SKILL.md names ${tool}`);
  }
  assert.match(skill, /reference\.md/);
  assert.ok(fs.existsSync(path.join(here, "..", "skills", "loom-code", "reference.md")));
  assert.match(skill, /^---\nname: loom-code\n/, "frontmatter first");
});

test("the loom-code skill routes why a line exists, PR review evidence and catch-up through loom_op", () => {
  const row = (op) => skill.split("\n").find((line) => line.includes(`| \`${op}\` through \`loom_op\``)) ?? "";
  // The checkout's line numbers are read at the newest commit of HEAD the default
  // branch holds, which the server places at the indexed head.
  assert.match(row("code.why"), /^\| why this line or code exists \|/);
  assert.match(row("code.why"), /`path`, `start_line`, `end_line`, `at_commit`: `git merge-base HEAD origin\/HEAD`/);
  // An answer with no run names none the caller can read, not that none exists.
  assert.match(row("code.why"), /no run you can read is linked, not that none exists/);
  assert.match(row("code.review_brief"), /`pr_number`; `open: true` while open/);
  // An agent's catch-up must not move the person's position.
  assert.match(row("code.catch_up"), /`remember: true` only if the person asks/);
  // "Show my runs" loads no skill (loom-runs is the person's to run), so this row
  // keeps the agent from answering it with another op.
  assert.match(
    skill,
    /^\| the person asks to see their runs or the questions waiting for them \| no tool: point them to the Runs page of the Loom dashboard, or `loom runs` \/ `loom questions` in their own terminal \|$/m,
  );
  // The pointer to reference.md names these rows, so an agent opens it for them.
  assert.match(skill, /module\sdrafts, why, review briefs, catch-up\)/);
  const reference = fs.readFileSync(path.join(here, "..", "skills", "loom-code", "reference.md"), "utf8");
  const referenceRow = (op) => reference.split("\n").find((line) => line.includes(`| \`${op}\` with`)) ?? "";
  for (const op of ["code.why", "code.review_brief", "code.catch_up"]) {
    assert.ok(referenceRow(op), `reference.md has a row for ${op}`);
  }
  assert.match(
    referenceRow("code.why"),
    /`at_commit`: the newest commit of HEAD that the default branch holds \(`git merge-base HEAD origin\/HEAD`\)/,
  );
  // The index has not reached that commit yet: the lines are read at the head, and the answer says so.
  assert.match(referenceRow("code.why"), /On `outside_indexed_head` call again without it/);
  // Marking the area as read ends at the read's list, so a PR merged after it stays unread.
  assert.match(
    referenceRow("code.catch_up"),
    /repeat the read's call \(same scope and `since`\) with `until: <the read's until_at>` and `remember: true`/,
  );
});

test("every plugin skill's SKILL.md stays under the size a host reads whole; long ones carry a reference.md", () => {
  // Codex loads a skill by reading SKILL.md in full: a long loom-mentor skill
  // costs ~4,000 tokens on a single duplicate-check question.
  const caps = {
    "loom-code": 5720,
    "loom-mentor": 4800,
    "loom-memory": 8000,
    "loom-status": 4400,
    "improve-loom-for-my-repo": 4200,
    "loom-optimize": 9000,
    "loom-session": 4200,
    "loom-setup": 2000,
    "loom-promote": 2400,
    "loom-switch": 1200,
    "loom-runs": 2400,
  };
  for (const [name, cap] of Object.entries(caps)) {
    const dir = path.join(here, "..", "skills", name);
    const text = fs.readFileSync(path.join(dir, "SKILL.md"), "utf8");
    assert.ok(text.length <= cap, `${name}/SKILL.md is ${text.length} chars (cap ${cap})`);
    assert.match(text, /^---\nname: /, `${name}: frontmatter first`);
    if (["loom-code", "loom-mentor", "loom-memory"].includes(name)) {
      assert.ok(fs.existsSync(path.join(dir, "reference.md")), `${name} has a reference.md`);
      assert.match(text, /reference\.md/, `${name} points at its reference`);
    }
  }
  const mentor = fs.readFileSync(path.join(here, "..", "skills", "loom-mentor", "SKILL.md"), "utf8");
  // The plugin's entry does not list the duplicate check, so the skill names its op.
  for (const tool of [
    "tracker.duplicate_check",
    "loom_tracker_similar",
    "loom_code_bisect_candidates",
    "loom_code_pr_check",
  ]) {
    assert.ok(mentor.includes(tool), `mentor names ${tool}`);
  }
  assert.match(mentor, /toolset=tracker/);
});

test("loom-switch is user only, and its body carries the marker the capture filters drop", () => {
  const dir = path.join(here, "..", "skills", "loom-switch");
  const text = fs.readFileSync(path.join(dir, "SKILL.md"), "utf8");
  const frontmatter = text.split("\n---\n")[0];
  assert.match(frontmatter, /^disable-model-invocation: true$/m);
  assert.match(
    frontmatter,
    /^argument-hint: off-record \| on-record \| no-recall <prompt> \| save \["<sentence>"\] \| work \[new <name> \| close \| <name>\] \| help$/m,
  );
  assert.ok(text.split("\n---\n")[1].startsWith("<!-- loom-switch skill body -->\n"));
  assert.equal(
    fs.readFileSync(path.join(dir, "agents", "openai.yaml"), "utf8"),
    "policy:\n  allow_implicit_invocation: false\n",
  );
  // The skill tells the agent how to name the switches the person types.
  const memory = fs.readFileSync(path.join(here, "..", "skills", "loom-memory", "SKILL.md"), "utf8");
  assert.match(memory, /`loom: off-record` keeps the rest of the session\nout of Loom/);
});

test("loom-runs is user only and reads: its script, the places to answer, and no write", () => {
  // A listed skill's description goes into every session's first request, and this one
  // would put other runs' data into an agent's context unasked.
  const dir = path.join(here, "..", "skills", "loom-runs");
  const text = fs.readFileSync(path.join(dir, "SKILL.md"), "utf8");
  const frontmatter = text.split("\n---\n")[0];
  assert.match(frontmatter, /^disable-model-invocation: true$/m);
  assert.match(frontmatter, /^argument-hint: list \| questions \[--all\]$/m);
  assert.equal(
    fs.readFileSync(path.join(dir, "agents", "openai.yaml"), "utf8"),
    "policy:\n  allow_implicit_invocation: false\n",
  );
  assert.ok(fs.existsSync(path.join(here, "..", "bin", "loom-runs.mjs")));
  assert.match(text, /LU="\$\{LR%\/\}\/bin\/loom-runs\.mjs"/);
  assert.match(text, /sh "\$LN" "\$LU" list/);
  assert.match(text, /sh "\$LN" "\$LU" questions/);
  // The agent relays the listing as printed and never answers a question itself.
  assert.match(text, /add, drop, reorder or reword no line/);
  for (const op of ["question.answer", "task.cancel", "task.complete", "decision.record"]) {
    assert.ok(text.includes(`\`${op}\``), `names ${op} as a call it never makes`);
  }
  assert.match(text, /`loom questions answer <id> <option>` in their own\s+terminal/);
});

test("loom-switch answers the prompt after the switch only when Loom's line does not say it was not run", () => {
  // Codex cannot block the prompt of an off-record kept nowhere, and it loads
  // this body beside the hook's "do not carry out the user's prompt". A verbatim
  // save's sentence is kept, never carried out, even with no lines after it.
  const text = fs.readFileSync(path.join(here, "..", "skills", "loom-switch", "SKILL.md"), "utf8");
  assert.match(
    text,
    /unless Loom says this prompt was not run, if text other than a save's quoted sentence follows the switch word/,
  );
  assert.match(confirmationText("T-DOUBLE"), /this prompt was not run/);
});

test("loom-memory names the report op and the fields of the memory a report is about", () => {
  // Agents act on SKILL.md and seldom open reference.md: a bullet that names no
  // op or field leaves the agent to guess the call, or to reach for another op.
  const memory = fs.readFileSync(path.join(here, "..", "skills", "loom-memory", "SKILL.md"), "utf8");
  const bullet = memory.match(/^- A fact or passage that is wrong[^]*?(?=^- )/m);
  assert.ok(bullet, "loom-memory has a bullet for a fact that is not yours to change");
  for (const name of ["knowledge.reports.submit", "target_kind", "target_key", "target_version", "version_text"]) {
    assert.ok(bullet[0].includes(`\`${name}`), `the bullet names ${name}`);
  }
});

test("loom-memory saves a stated fact without waiting for the word remember", () => {
  // The skill sits near its size cap: a trim must keep this sentence, or the
  // pasted-transcript and off-record cues read as if a save needs "remember".
  const memory = fs.readFileSync(path.join(here, "..", "skills", "loom-memory", "SKILL.md"), "utf8");
  assert.match(memory.replace(/\s+/g, " "), /without waiting for "remember"/);
});

test("the skill listing stays within its bytes: four listed skills, one short line each", () => {
  // The client puts every listed skill's description in the first request of
  // every session, in every mode, whether or not the skill is used. So a
  // description holds when to load the skill and nothing else. Detail
  // belongs in the body, which loads on use.
  const root = path.join(here, "..", "skills");
  const listed = {};
  for (const name of fs.readdirSync(root)) {
    const frontmatter = fs.readFileSync(path.join(root, name, "SKILL.md"), "utf8").split("\n---\n")[0];
    if (/^disable-model-invocation:\s*true\s*$/m.test(frontmatter)) continue;
    const folded = frontmatter.match(/^description: >\n((?: {2}.*\n?)+)/m);
    assert.ok(folded, `${name}: a folded description`);
    listed[name] = folded[1].trim().replace(/\s*\n\s*/g, " ");
  }
  assert.deepEqual(Object.keys(listed).sort(), ["loom-code", "loom-memory", "loom-mentor", "loom-promote"]);
  let total = 0;
  for (const [name, text] of Object.entries(listed)) {
    const bytes = Buffer.byteLength(text);
    assert.ok(bytes <= 160, `${name}: description is ${bytes} bytes (cap 160)`);
    assert.match(text, /\bUse (when|before)\b/, `${name}: the description says when to load the skill`);
    total += bytes;
  }
  assert.ok(total <= 640, `listed descriptions are ${total} bytes (cap 640)`);
});

test("loom-status names every row the client check emits, in its order, and reference.md explains each", () => {
  // A row the skill does not name is a line the agent reads with no next action.
  const script = fs.readFileSync(path.join(here, "..", "bin", "loom-client-status.mjs"), "utf8");
  const rows = [...new Set([...script.matchAll(/\badd\(\s*"([^"]+)"/g)].map((m) => m[1]))];
  const dir = path.join(here, "..", "skills", "loom-status");
  const skillText = fs.readFileSync(path.join(dir, "SKILL.md"), "utf8");
  // The heading also says "in this order"; the list follows the `checks` sentence.
  const order = skillText.match(/`checks`[^`:]*in this order[^`:]*:([^]*?)\(`ok` is false/);
  assert.ok(order, "SKILL.md lists the check rows in order");
  assert.deepEqual(
    [...order[1].matchAll(/`([^`]+)`/g)].map((m) => m[1]),
    rows,
  );
  const reference = fs.readFileSync(path.join(dir, "reference.md"), "utf8");
  for (const row of rows) {
    assert.ok(reference.includes(`\n| \`${row}\``), `reference.md has a row for ${row}`);
  }
});

test("the status reference says what to do about a token that is not printable ASCII", () => {
  // The words of the line the `token` check fails with and the principal check warns with.
  const words = "must be printable ASCII";
  assert.ok(tokenRefusal("sk-made\tup-key", "env").includes(words));
  const reference = fs.readFileSync(path.join(here, "..", "skills", "loom-status", "reference.md"), "utf8");
  const cells = (name) =>
    reference
      .split("\n")
      .find((line) => line.startsWith(`| \`${name}\``))
      .split(" | ");
  const [, means, action] = cells("token");
  assert.ok(means.includes(words), "the token row names the line");
  // The fix for that line is the source it names: a new token from the same source fails the same way.
  const fix = action.split(";").find((part) => part.includes("printable ASCII"));
  assert.ok(fix, "the token row has a next action for the line");
  assert.match(fix, /correct the token at the source the line names/);
  assert.doesNotMatch(fix, /new (writer )?token/);
  assert.ok(cells("code hook: principal")[1].includes(words), "the principal row names the line");
});
