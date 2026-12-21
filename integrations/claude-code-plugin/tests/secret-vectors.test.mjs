// The shared secret vectors: redactSecrets removes every case's secrets and keeps the
// rest, as the server detector, the CLI and the SDKs do.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import { redactSecrets } from "../lib/loom-client.mjs";

const FIXTURE = new URL("../../../sdk/testdata/secret_vectors.json", import.meta.url);
// `password_clients`: each client and the flag a test puts its password after.
const { cases, password_clients: clients } = JSON.parse(fs.readFileSync(FIXTURE, "utf8"));
// A password a client's flag carries; joined with it only while a test runs.
const CLIENT_PASSWORD = "Hq4mT8vW2zRk";

test("the fixture holds the cases", () => assert.ok(cases.length > 20));

for (const c of cases) {
  test(`redactSecrets: ${c.id}`, () => {
    // The case's text exists only here: no committed line holds a secret whole.
    const out = redactSecrets(c.parts.join(""), "");
    const held = c.secret.filter((s) => out.includes(s));
    const lost = c.keep.filter((k) => !out.includes(k));
    assert.deepEqual({ held, lost }, { held: [], lost: [] }, out);
  });
}

for (const [client, flag] of Object.entries(clients)) {
  test(`redactSecrets: the password ${client} carries after ${flag}`, () => {
    const out = redactSecrets(`${client} -h db.internal ${flag}${CLIENT_PASSWORD} app`, "");
    assert.equal(out, `${client} -h db.internal ${flag}[redacted] app`);
  });
}
