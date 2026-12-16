// The plugin's copy of the server's table of the repository files each client
// loads by itself (lib/doc-context.mjs hostLoads) passes every case of the
// fixture tests/unit/test_host_loaded_conformance.py holds the server to.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import { hostLoads } from "../lib/doc-context.mjs";

const FIXTURE = new URL("../../../tests/fixtures/host_loaded_paths.json", import.meta.url);
const { cases } = JSON.parse(fs.readFileSync(FIXTURE, "utf8"));
const CLIENTS = ["claude-code", "codex"];

test("the fixture names the clients the plugin's copy knows", () => {
  for (const c of cases) assert.deepEqual(Object.keys(c).sort(), ["path", ...CLIENTS].sort(), c.path);
});

for (const c of cases) {
  test(`hostLoads: ${c.path || "<empty>"}`, () => {
    for (const client of CLIENTS) assert.equal(hostLoads(client, c.path), c[client], client);
    // An unknown client loads what either client loads.
    const either = CLIENTS.some((client) => c[client]);
    assert.equal(hostLoads("", c.path), either);
    assert.equal(hostLoads("cline", c.path), either);
  });
}
