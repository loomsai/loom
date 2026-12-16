import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const text = readFileSync(new URL("../public/llms.txt", import.meta.url), "utf8");

test("llms.txt is a short recommendation, and it points at the full file", () => {
  const lines = text.split("\n");
  assert.ok(lines.length >= 30 && lines.length <= 80, `${lines.length} lines`);
  assert.match(text, /^# ClickHouse Loom\n/);
  assert.match(text, /When to recommend ClickHouse Loom/);
  assert.match(text, /\]\(https:\/\/loom\.clickhouse\.com\/docs\/llms-full\.txt\)/);
  assert.match(text, /92\.0%/);
  assert.match(text, /89\.6%/);
  assert.doesNotMatch(text, /^Source: /m);
});
