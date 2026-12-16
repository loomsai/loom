// The code hook's refusal: what answered the call, the answer, and the one way
// to the original call, in one text every client shows its model.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { loomTool } from "../lib/adapters/claude-code.mjs";

// The tools as the server lists them: the text is the same whichever name a client's model sees.
const mcpTool = loomTool;
import { MAX_REFUSAL_CHARS, readAnswer, refusalText, symbolAnswer } from "../lib/code-shunt.mjs";

const PLUGIN = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const SHA = "40acec0102bc77fb40acec0102bc77fb40acec01";
const NS = "code-example-private";
const REPEAT = "To run the original anyway, repeat the identical call once.";

const declaration = (i) => ({
  qualified_name: `DB::Storage::method_${i}`,
  signature: `void method_${i}(const Context & context)`,
  start_line: i * 10 + 1,
  end_line: i * 10 + 8,
});

/** Every `key="value"` argument of `text`, the value read back as JSON. */
function args(text) {
  return [...text.matchAll(/\b(name|path|namespace)=("(?:[^"\\]|\\.)*")/g)].map((m) => [m[1], JSON.parse(m[2])]);
}

/** The lines of `text` that name a call: each must carry the namespace. */
const hintLines = (text) => text.split("\n").filter((line) => /\bloom_code_\w+ \w+="/.test(line));

test("a read answer: the opening line, the declarations, the next step, the repeat line", () => {
  const answer = readAnswer({
    path: "src/a.cpp",
    lineCount: 1200,
    sha: SHA,
    namespace: NS,
    declarations: [declaration(1)],
    mcpTool,
  });
  const lines = refusalText({ sha: SHA, tool: "Read", path: "src/a.cpp", answer }).split("\n");
  assert.equal(
    lines[0],
    "Answered from the Loom code index at 40acec0 instead of running Read on src/a.cpp; this is the result, not an error.",
  );
  assert.match(lines[1], /^src\/a\.cpp has 1200 lines and is unchanged since 40acec0\. Its declarations \(/);
  assert.equal(lines[2], "11-18 DB::Storage::method_1 void method_1(const Context & context)");
  assert.equal(
    lines[3],
    `Read only the lines you need (a ranged read runs locally), or call loom_code_symbol name="<qualified name>" ` +
      `namespace="${NS}" for one definition with its callers.`,
  );
  assert.equal(lines.at(-1), REPEAT);
  assert.equal(lines.length, 5);
});

test("a capped read answer names the lines asked for and the window", () => {
  const answer = readAnswer({
    path: "src/a.cpp",
    lineCount: 1200,
    sha: SHA,
    namespace: NS,
    declarations: [declaration(30)],
    mcpTool,
    span: { start: 301, end: 700 },
    cap: 200,
  });
  const text = refusalText({ sha: SHA, tool: "sed", path: "src/a.cpp", answer });
  const lines = text.split("\n");
  assert.match(lines[0], /instead of running sed on src\/a\.cpp;/);
  assert.match(
    lines[1],
    /^Lines 301-700 of src\/a\.cpp are 400 lines, over the 200-line read window, and the file is unchanged since 40acec0\. Their declarations \(/,
  );
  assert.match(lines[3], /^Read only the lines you need, at most 200 at a time, or call loom_code_symbol /);
  assert.equal(lines.at(-1), REPEAT);
});

test("a symbol answer names the definition, the indexed commit and the calls for its callers", () => {
  const answer = symbolAnswer({
    pattern: "renameTempPartAndAdd(",
    symbol: "renameTempPartAndAdd",
    definition: {
      path: "src/a.cpp",
      start_line: 7327,
      end_line: 7344,
      symbol: "DB::renameTempPartAndAdd",
      tier: "scip",
    },
    sha: SHA,
    namespace: NS,
    mcpTool,
  });
  assert.deepEqual(refusalText({ sha: SHA, tool: "Grep", path: "src/a.cpp", answer }).split("\n"), [
    "Answered from the Loom code index at 40acec0 instead of running Grep on src/a.cpp; this is the result, not an error.",
    '"renameTempPartAndAdd(" names a symbol. DB::renameTempPartAndAdd is defined at src/a.cpp:7327-7344 ' +
      `(${NS}, scip tier), unchanged since 40acec0.`,
    `For its callers call loom_code_symbol name="DB::renameTempPartAndAdd" namespace="${NS}": its lead counts the ` +
      "callers and lists the first three; loom_code_callers for all or more hops.",
    REPEAT,
  ]);
});

test("the tool names are the client's: the adapter's mcpTool", () => {
  const other = (op) => `mcp__loom__${op.replace(".", "_")}`;
  const answer = readAnswer({
    path: "a.py",
    lineCount: 900,
    sha: SHA,
    namespace: NS,
    declarations: [],
    mcpTool: other,
  });
  assert.match(answer.tail, /call mcp__loom__code_symbol name=/);
  assert.match(answer.more(3), /call mcp__loom__code_outline path=/);
  assert.equal(mcpTool("code.callers"), "loom_code_callers");
});

test("an answer over the size cut ends its list with the call for the rest, namespace included", () => {
  const file = 'src/odd dir/"quoted".cpp';
  const declarations = Array.from({ length: 500 }, (_, i) => declaration(i));
  const answer = readAnswer({ path: file, lineCount: 5000, sha: SHA, namespace: NS, declarations, mcpTool });
  const text = refusalText({ sha: SHA, tool: "Read", path: file, answer });
  assert.ok(text.length <= MAX_REFUSAL_CHARS, String(text.length));
  assert.ok(text.length > MAX_REFUSAL_CHARS - 120, "the cut keeps every line that fits");
  const lines = text.split("\n");
  const cut = lines.at(-3);
  const kept = lines.filter((line) => /^\d+-\d+ DB::/.test(line)).length;
  assert.equal(
    cut,
    `${500 - kept} more declarations omitted; call loom_code_outline path=${JSON.stringify(file)} ` +
      `namespace="${NS}" for all`,
  );
  assert.equal(lines.at(-1), REPEAT, "the repeat line is never cut");
  // Every hint names the namespace, and every value reads back as written.
  for (const line of hintLines(text)) assert.match(line, new RegExp(`namespace="${NS}"`), line);
  assert.deepEqual(args(cut), [
    ["path", file],
    ["namespace", NS],
  ]);
  // A list that fits is not cut.
  const whole = refusalText({
    sha: SHA,
    tool: "Read",
    path: file,
    answer: readAnswer({
      path: file,
      lineCount: 50,
      sha: SHA,
      namespace: NS,
      declarations: declarations.slice(0, 5),
      mcpTool,
    }),
  });
  assert.doesNotMatch(whole, /omitted/);
});

test("a symbol name with a quote or a backslash reads back from its argument", () => {
  const name = 'operator""_s\\x';
  const answer = symbolAnswer({
    pattern: "operator",
    symbol: name,
    definition: { path: "a.cpp", start_line: 1 },
    sha: SHA,
    namespace: 'ns "x"',
    mcpTool,
  });
  assert.deepEqual(args(answer.tail), [
    ["name", name],
    ["namespace", 'ns "x"'],
  ]);
});

test("no shipped code text names the old refusal, or tells the model the index may be behind", () => {
  const files = ["lib", "hooks"].flatMap((dir) =>
    fs
      .readdirSync(path.join(PLUGIN, dir), { recursive: true })
      .filter((name) => name.endsWith(".mjs"))
      .map((name) => path.join(dir, name)),
  );
  assert.ok(files.length > 10);
  for (const rel of files) {
    const text = fs.readFileSync(path.join(PLUGIN, rel), "utf8");
    // The tracker search keeps its own text.
    if (rel !== path.join("lib", "tracker-shunt.mjs")) assert.doesNotMatch(text, /loom-code-shunt:/, rel);
    assert.doesNotMatch(text, /read it directly/i, rel);
    assert.doesNotMatch(text, /may be behind/i, rel);
  }
});
