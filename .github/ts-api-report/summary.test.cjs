const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { test } = require("node:test");
const { PREVIEW_BYTES, renderSummary } = require("./summary.cjs");

test("keeps the entry-point count and declaration changes", () => {
  const report = "TypeScript declaration changes in 1 of 2 package entry points.\n- name: string\n+ name: number\n";
  const summary = renderSummary(Buffer.from(report));
  assert.ok(summary.includes(report));
  assert.ok(!summary.includes("clipped"));
});

test("renders declarations and comment markup as literal text", () => {
  const report = "Map<string, A & B>\n</pre><script>alert(1)</script>\n```\n# comment";
  const summary = renderSummary(Buffer.from(report));
  assert.ok(summary.includes("Map&lt;string, A &amp; B&gt;"));
  assert.ok(summary.includes("&lt;/pre&gt;&lt;script&gt;alert(1)&lt;/script&gt;"));
  assert.equal(summary.match(/<pre>/g).length, 1);
  assert.equal(summary.match(/<\/pre>/g).length, 1);
});

test("clips only reports beyond the exact byte limit and labels the preview", () => {
  assert.equal(PREVIEW_BYTES, 96 * 1024);
  const exact = renderSummary(Buffer.alloc(PREVIEW_BYTES, "x"));
  assert.ok(!exact.includes("clipped"));
  const clipped = renderSummary(Buffer.from("x".repeat(PREVIEW_BYTES) + "HIDDEN_TAIL"));
  assert.ok(clipped.includes("Preview clipped at 96 KiB"));
  assert.ok(!clipped.includes("HIDDEN_TAIL"));
  assert.ok(clipped.includes("x".repeat(PREVIEW_BYTES)));
});

test("does not split a multibyte character at the boundary", () => {
  const summary = renderSummary(Buffer.from("x".repeat(PREVIEW_BYTES - 1) + "😀tail"));
  assert.ok(summary.includes("x".repeat(PREVIEW_BYTES - 1) + "</pre>"));
  assert.ok(!summary.includes("�"));
  assert.ok(!summary.includes("tail"));
  assert.ok(renderSummary(Buffer.from("😀".repeat(PREVIEW_BYTES / 4))).includes("😀"));
});

test("worst-case escaping stays below the step-summary byte limit", () => {
  const summary = renderSummary(Buffer.alloc(PREVIEW_BYTES + 1, "&"));
  assert.ok(Buffer.byteLength(summary) < 1024 * 1024);
  assert.ok(summary.endsWith("</pre>\n"));
});

test("rejects malformed UTF-8 within the displayed prefix", () => {
  assert.throws(() => renderSummary(Buffer.from([0xff])), /encoded data/);
});

test("the workflow CLI appends a bounded summary and leaves the full report intact", () => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), "ts-api-summary-"));
  try {
    const input = path.join(directory, "report.diff");
    const output = path.join(directory, "summary.md");
    const report = Buffer.from(
      "TypeScript declaration changes in 1 of 2 package entry points.\n" + "&".repeat(PREVIEW_BYTES) + "HIDDEN_TAIL",
    );
    fs.writeFileSync(input, report);
    fs.writeFileSync(output, "Existing step text.\n");
    const result = spawnSync(process.execPath, [path.join(__dirname, "summary.cjs"), input], {
      env: { ...process.env, GITHUB_STEP_SUMMARY: output },
      encoding: "utf8",
    });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(fs.readFileSync(output, "utf8"), "Existing step text.\n" + renderSummary(report));
    assert.deepEqual(fs.readFileSync(input), report);
  } finally {
    fs.rmSync(directory, { recursive: true });
  }
});
