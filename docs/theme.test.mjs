import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const theme = readFileSync(new URL("./theme.css", import.meta.url), "utf8");
const defaultDark = ':root:not([data-theme="light"], [data-cui-theme="light"])';

test("applies dark documentation tokens until light mode is explicit", () => {
  assert.ok(theme.includes(`${defaultDark} {\n  --blume-background:`));
  assert.ok(theme.includes(`${defaultDark} .loom-logo-background,`));
});

// Article text shares the article column with code and tables, so a page has one right edge.
test("keeps the reading-measure cap out of the docs theme", () => {
  assert.doesNotMatch(theme, /--loom-docs-measure|max-inline-size:\s*60ch/);
});

// The docs header and landing layout exist only in this file.
test("keeps the docs header and landing rules", () => {
  assert.ok(theme.includes("--loom-docs-header-height:"));
  assert.ok(theme.includes(":root:has([data-docs-index])"));
});
