#!/usr/bin/env node
// What the code hook does in a checkout (lib/code-check.mjs): the switch that
// turns it off, the repository and indexed commit, the base of its unchanged
// check, the files that run locally, the principal and the events still to
// post. `loom doctor --client` runs it from the code hook bundle or the plugin.
// From a terminal, the Claude Code plugin's copy checks with the server and
// mode its hooks' last SessionStart saved (lib/plugin-options.mjs).
//
// Usage: node loom-code-check.mjs [--json] [--cwd <dir>]
//   --json  the result with its status lines as `checks`; else the lines
// Exits 0 always: a check that could not run is a line, never a failure.

import { codeCheck, codeCheckLines } from "../lib/code-check.mjs";
import { useHooksServer } from "../lib/plugin-options.mjs";

async function main(argv) {
  const json = argv.includes("--json");
  const at = argv.indexOf("--cwd");
  const cwd = at >= 0 && argv[at + 1] ? argv[at + 1] : process.cwd();
  let out;
  try {
    // A saved endpoint that is not valid throws: the checkout line says so.
    useHooksServer();
    const result = await codeCheck({ cwd });
    out = { ...result, checks: codeCheckLines(result) };
  } catch (error) {
    out = {
      checks: [{ name: "checkout", grade: "WARN", detail: `the check did not run: ${error?.message || error}` }],
    };
  }
  process.stdout.write(
    json
      ? `${JSON.stringify(out, null, 2)}\n`
      : out.checks.map((c) => `[${c.grade}] ${c.name}: ${c.detail}\n`).join(""),
  );
}

await main(process.argv.slice(2));
