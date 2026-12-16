// lib/fleet.mjs: the namespaces the loom-runs script reads, by the rule every person
// surface applies. tests/fixtures/fleet_namespaces.json at the repository root holds the
// cases the dashboard's and the CLI's copies answer too.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";

import { FLEET_LIMIT, fleetNamespaces, fleetNote } from "../lib/fleet.mjs";

const FIXTURE = new URL("../../../tests/fixtures/fleet_namespaces.json", import.meta.url);
// A checkout of the plugin alone has no repository fixtures.
const skip = fs.existsSync(FIXTURE) ? false : "no repository fixture in a plugin-only checkout";
const { limit, cases } = skip ? { limit: FLEET_LIMIT, cases: [] } : JSON.parse(fs.readFileSync(FIXTURE, "utf8"));

test("the limit is the fixture's", { skip }, () => {
  assert.equal(FLEET_LIMIT, limit);
});

for (const c of cases) {
  test(`fleetNamespaces: ${c.name}`, () => {
    assert.deepEqual(fleetNamespaces(c.rows, c.selected, { limit }), c.want);
  });
}

test("names sort by code point, never by a locale's order", () => {
  const rows = ["b-2", "b10", "a", "b1"].map((namespace) => ({ namespace }));
  assert.deepEqual(fleetNamespaces(rows, "").namespaces, ["a", "b-2", "b1", "b10"]);
});

test("fleetNote: only a cut fleet says so", () => {
  const rows = Array.from({ length: 25 }, (_, i) => ({ namespace: `ns-${String(i).padStart(2, "0")}` }));
  const fleet = fleetNamespaces(rows, "ns-24");
  assert.deepEqual([fleet.namespaces.length, fleet.total, fleet.namespaces[0]], [20, 25, "ns-24"]);
  assert.equal(fleetNote(fleet), "Showing 20 of 25 namespaces.");
  assert.equal(fleetNote(fleetNamespaces(rows.slice(0, 3), "")), "");
  assert.equal(fleetNote(fleetNamespaces([], "")), "");
});
