// What a hook hands its host: every character that is not drawn as its escape.
import "./temp-home.mjs";
import { bestOfThree } from "./best-of-three.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import { loomTool } from "../lib/adapters/claude-code.mjs";
import { readAnswer, refusalText } from "../lib/code-shunt.mjs";
import { escaped, hostAnswer, hostText } from "../lib/host-text.mjs";
import { INVISIBLE_RANGES } from "../lib/invisible-ranges.mjs";

// The table that holds the plugin's rule to the server's MCP transport
// (tests/unit/test_plugin_agrees_with_server.py reads the same file): [text, shown] rows.
const TEXT_ROWS = JSON.parse(
  fs.readFileSync(new URL("../../../tests/fixtures/hook_text_rows.json", import.meta.url), "utf8"),
).rows;

test("text a hook hands its host shows what is not drawn as an escape and keeps tabs, line feeds and a carriage return before one", () => {
  assert.ok(TEXT_ROWS.length > 25);
  for (const [text, shown] of TEXT_ROWS) assert.equal(hostText(text), shown, JSON.stringify(text));
  // Writing a shown text again changes nothing more.
  for (const [, shown] of TEXT_ROWS) assert.equal(hostText(shown), shown, JSON.stringify(shown));
  // Rows of both kinds: one a hook rewrites, one it leaves as written.
  assert.ok(TEXT_ROWS.some(([text, shown]) => text !== shown));
  assert.ok(TEXT_ROWS.some(([text, shown]) => text === shown && /[^\x20-\x7e]/.test(text)));
  // A shown text is no shorter than the text: nothing is cut.
  for (const [text, shown] of TEXT_ROWS) assert.ok(shown.length >= text.length, JSON.stringify(text));
  assert.equal(escaped("\u202e"), "\\u202e");
  assert.equal(escaped("\t"), "\\u0009");
  // Past U+FFFF: the two UTF-16 units, as JSON writes the character.
  assert.equal(escaped("\u{e0049}"), "\\udb40\\udc49");
  // A carriage return stays only where a line feed follows it.
  assert.equal(hostText("a\r\nb\rc\r"), "a\r\nb\\u000dc\\u000d");
});

test("every range of characters that render as nothing is written as escapes, from its first code point to its last", () => {
  assert.ok(INVISIBLE_RANGES.length > 20);
  for (const range of INVISIBLE_RANGES) {
    for (const point of range) {
      const c = String.fromCodePoint(point);
      const shown = escaped(c);
      assert.match(shown, /^(\\u[0-9a-f]{4}){1,2}$/, point.toString(16));
      assert.equal(JSON.parse(`"${shown}"`), c, point.toString(16));
      assert.equal(hostText(`a${c}b`), `a${shown}b`, point.toString(16));
    }
  }
});

test("a call a refusal names parses as JSON to the path sent, a character past U+FFFF in it too", () => {
  const path = "src/a\u{e0049}\u200b.cpp";
  const declarations = Array.from({ length: 900 }, (_, i) => ({
    qualified_name: `f${i}`,
    signature: `int f${i}()`,
    start_line: i + 1,
    end_line: i + 1,
  }));
  const answer = readAnswer({
    path,
    lineCount: 900,
    sha: "abc123d",
    namespace: "code-x",
    declarations,
    mcpTool: loomTool,
  });
  const text = hostText(refusalText({ sha: "abc123d", tool: "Read", path, answer }));
  assert.doesNotMatch(text, /[\u200b\u{e0049}]/u);
  const call = text.match(
    / more declarations omitted; call loom_code_outline path=("[^"]*") namespace="code-x" for all\n/,
  );
  assert.ok(call, text.slice(-400));
  assert.equal(call[1], '"src/a\\udb40\\udc49\\u200b.cpp"');
  assert.equal(JSON.parse(call[1]), path);
});

test("a hook's answer is escaped in every text it holds and not in the tool input it replaces", () => {
  const odd = "a\u200bb\u202e\u{e0049}";
  const shown = "a\\u200bb\\u202e\\udb40\\udc49";
  const input = { file_path: `src/${odd}.py`, changed_paths: [`docs/${odd}.md`], nested: { note: odd } };
  const answer = {
    systemMessage: `notice ${odd}`,
    decision: "block",
    reason: `reason ${odd}`,
    continue: true,
    hookSpecificOutput: {
      hookEventName: "PreToolUse",
      additionalContext: `context ${odd}\n\tkept`,
      permissionDecision: "deny",
      permissionDecisionReason: `refused ${odd}`,
      updatedInput: input,
      lines: [`line ${odd}`, 3, null, { deep: odd }],
    },
  };
  const before = JSON.stringify(answer);
  assert.deepEqual(hostAnswer(answer), {
    systemMessage: `notice ${shown}`,
    decision: "block",
    reason: `reason ${shown}`,
    continue: true,
    hookSpecificOutput: {
      hookEventName: "PreToolUse",
      additionalContext: `context ${shown}\n\tkept`,
      permissionDecision: "deny",
      permissionDecisionReason: `refused ${shown}`,
      updatedInput: input,
      lines: [`line ${shown}`, 3, null, { deep: shown }],
    },
  });
  // The answer handed in is not changed, and an answer written twice is the answer written once.
  assert.equal(JSON.stringify(answer), before);
  assert.deepEqual(hostAnswer(hostAnswer(answer)), hostAnswer(answer));
  for (const none of [null, undefined, 0, false]) assert.equal(hostAnswer(none), none);
});

test("200,000 characters are read once", () => {
  for (const unit of ["\u200b", "\u{e0049}", "\u001b", "a\u202e", "\\u202e", "a"]) {
    const text = unit.repeat(200_000 / unit.length);
    const shown = [...unit].map((c) => (/[\x20-\x7e]/.test(c) ? c : escaped(c))).join("");
    const best = bestOfThree(() => assert.equal(hostText(text), shown.repeat(200_000 / unit.length)));
    assert.ok(best < 500, `${JSON.stringify(unit)}: the text is read more than once`);
  }
});
