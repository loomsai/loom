// An agent with no Loom token of its own: its workload token is exchanged for
// a Loom token, saved 0600 for that proof only, and renewed when it is due.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { assertMode } from "./host-env.mjs";

const { agentToken, agentTokenPath, exchangeAgentToken, proofHash, resolveToken } = await import(
  "../lib/loom-client.mjs"
);
// A copy of lib/loom-client.mjs of its own marked as a host's process, as
// OpenCode's plugin marks it, so the other tests keep a hook's renewal.
const host = await import("../lib/loom-client.mjs?host");
host.markHostProcess();

const SERVER = "https://loom.example";

function jwt(claims) {
  const part = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
  return `${part({ alg: "ES256" })}.${part(claims)}.sig`;
}
const A1 = jwt({ iss: "https://issuer.example", sub: "tenants/t/agents/a1" });

function agentEnv() {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "loom-agent-"));
  process.env.LOOM_BASE_URL = SERVER;
  return { HOME: home, LOOM_CLIENT_ID: "fleet", LOOM_WORKLOAD_TOKEN: A1 };
}

function save(env, saved) {
  fs.mkdirSync(path.dirname(agentTokenPath(env)), { recursive: true });
  fs.writeFileSync(agentTokenPath(env), JSON.stringify({ proof: proofHash(env), ...saved }));
}

const now = () => Date.now() / 1000;

test("no client id or workload token: not an agent", () => {
  const env = agentEnv();
  assert.equal(agentToken({ env: { HOME: env.HOME, LOOM_CLIENT_ID: "fleet" }, renew: assert.fail }), "");
});

test("a saved token with time left is used as it is", () => {
  const env = agentEnv();
  save(env, { server: SERVER, client_id: "fleet", token: "t1", exp: now() + 3000 });
  assert.equal(agentToken({ env, renew: assert.fail }), "t1");
});

test("one about to run out is renewed first", () => {
  const env = agentEnv();
  save(env, { server: SERVER, client_id: "fleet", token: "t1", exp: now() + 60 });
  const renew = () => save(env, { server: SERVER, client_id: "fleet", token: "t2", exp: now() + 3600 });
  assert.equal(agentToken({ env, renew }), "t2");
});

test("a five-minute token is renewed halfway, not on every call", () => {
  const env = agentEnv();
  const t = now();
  save(env, { server: SERVER, client_id: "fleet", token: "t1", exp: t + 200, ttl: 300 });
  assert.equal(agentToken({ env, renew: assert.fail }), "t1");
  save(env, { server: SERVER, client_id: "fleet", token: "t1", exp: t + 100, ttl: 300 });
  const renew = () => save(env, { server: SERVER, client_id: "fleet", token: "t2", exp: t + 300, ttl: 300 });
  assert.equal(agentToken({ env, renew }), "t2");
});

test("a renewal that fails keeps the token until its last half-minute", () => {
  const env = agentEnv();
  save(env, { server: SERVER, client_id: "fleet", token: "t1", exp: now() + 60 });
  assert.equal(agentToken({ env, renew: () => {} }), "t1");
  save(env, { server: SERVER, client_id: "fleet", token: "t1", exp: now() + 10 });
  assert.equal(agentToken({ env, renew: () => {} }), "");
});

test("a failed renewal is not tried again on every call", () => {
  const env = agentEnv();
  const t = now();
  save(env, { server: SERVER, client_id: "fleet", token: "t1", exp: t + 20 });
  let tries = 0;
  const renew = () => tries++;
  for (let i = 0; i < 5; i++) agentToken({ env, renew, now: t });
  assert.equal(tries, 1);
  agentToken({ env, renew, now: t + 31 });
  assert.equal(tries, 2);
});

test("a token saved for another server or trust is never sent here", () => {
  const env = agentEnv();
  save(env, { server: "https://elsewhere.example", client_id: "fleet", token: "x", exp: now() + 3000 });
  assert.equal(agentToken({ env, renew: () => {} }), "");
  save(env, { server: SERVER, client_id: "other", token: "x", exp: now() + 3000 });
  assert.equal(agentToken({ env, renew: () => {} }), "");
});

test("a trailing slash on the saved server names the same server", () => {
  const env = agentEnv();
  save(env, { server: `${SERVER}/`, client_id: "fleet", token: "t1", exp: now() + 3000 });
  assert.equal(agentToken({ env, renew: assert.fail }), "t1");
});

test("a saved token serves only the proof it was exchanged for", () => {
  const env = agentEnv();
  save(env, { server: SERVER, client_id: "fleet", token: "of-a1", exp: now() + 3000 });
  // Another agent sharing the home, even one with the same iss and sub (a
  // trust telling agents apart by agent_id), exchanges its own proof.
  const b = {
    ...env,
    LOOM_WORKLOAD_TOKEN: jwt({ iss: "https://issuer.example", sub: "tenants/t/agents/a1", agent_id: "b" }),
  };
  let renewed = 0;
  assert.equal(agentToken({ env: b, renew: () => renewed++ }), "");
  assert.equal(renewed, 1);
  // Its failed exchange marks a retry for its own proof: A's token stays A's.
  assert.equal(agentToken({ env: b, renew: () => renewed++ }), "");
  assert.equal(agentToken({ env, renew: assert.fail }), "of-a1");
});

/** A stand-in for the exchange that settles when the test says: `calls`
 *  counts its starts, `settle(token)` saves `token` and resolves true, or
 *  with no token resolves false, and `fail()` rejects. */
function heldExchange(env) {
  const held = { calls: 0 };
  held.exchange = () => {
    held.calls++;
    return new Promise((resolve, reject) => {
      held.settle = (token) => {
        if (token) save(env, { server: SERVER, client_id: "fleet", token, exp: now() + 3600, ttl: 3600 });
        resolve(Boolean(token));
      };
      held.fail = () => reject(new Error("socket hang up"));
    });
  };
  return held;
}
const settled = () => new Promise((resolve) => setImmediate(resolve));

test("in a host's process a token that is due is renewed in the process, one exchange at a time, and serves meanwhile", async () => {
  const env = agentEnv();
  save(env, { server: SERVER, client_id: "fleet", token: "t1", exp: now() + 60 });
  const held = heldExchange(env);
  const renew = assert.fail; // never a child of the host's binary
  assert.equal(host.agentToken({ env, renew, exchange: held.exchange }), "t1");
  assert.equal(host.agentToken({ env, renew, exchange: held.exchange }), "t1");
  assert.equal(held.calls, 1);
  held.settle("t2");
  await settled();
  assert.equal(host.agentToken({ env, renew, exchange: assert.fail }), "t2");
});

test("in a host's process a failed exchange marks a retry for its proof, and the first call with none saved runs signed out", async () => {
  const env = agentEnv();
  const t = now();
  for (const end of ["settle", "fail"]) {
    const held = heldExchange(env);
    assert.equal(host.agentToken({ env, renew: assert.fail, exchange: held.exchange, now: t }), "");
    held[end]();
    await settled();
    const saved = JSON.parse(fs.readFileSync(agentTokenPath(env), "utf8"));
    assert.deepEqual([saved.retry_proof, saved.retry_at], [proofHash(env), t + 30]);
    assert.equal(host.agentToken({ env, renew: assert.fail, exchange: assert.fail, now: t + 29 }), "");
    fs.rmSync(agentTokenPath(env));
  }
});

test("an agent whose exchange fails signs in as no one, not as a person", () => {
  const env = agentEnv();
  const cfg = path.join(env.HOME, ".loom", "config.json");
  fs.mkdirSync(path.dirname(cfg), { recursive: true });
  fs.writeFileSync(cfg, JSON.stringify({ token: "a-persons-token" }));
  const set = { ...env, LOOM_CONFIG_FILE: cfg, LOOM_CLIENT_ID: "fleet-unknown" };
  for (const [k, v] of Object.entries(set)) process.env[k] = v;
  try {
    assert.equal(resolveToken(), "");
  } finally {
    for (const k of ["LOOM_CLIENT_ID", "LOOM_WORKLOAD_TOKEN", "LOOM_CONFIG_FILE"]) delete process.env[k];
  }
});

test("the exchange sends the workload token and saves the answer 0600", async () => {
  const env = agentEnv();
  let sent;
  const fetchImpl = async (url, init) => {
    sent = { url, form: Object.fromEntries(new URLSearchParams(init.body)) };
    return new Response(JSON.stringify({ access_token: "t1", expires_in: 3600 }), { status: 200 });
  };
  assert.equal(await exchangeAgentToken({ env, fetchImpl, now: 1000 }), true);
  assert.equal(sent.url, `${SERVER}/oauth/token`);
  assert.equal(sent.form.grant_type, "urn:ietf:params:oauth:grant-type:token-exchange");
  assert.equal(sent.form.client_id, "fleet");
  assert.equal(sent.form.subject_token, A1);
  const saved = JSON.parse(fs.readFileSync(agentTokenPath(env), "utf8"));
  assert.deepEqual(saved, {
    server: SERVER,
    client_id: "fleet",
    proof: proofHash(env),
    token: "t1",
    exp: 4600,
    ttl: 3600,
  });
  assertMode(agentTokenPath(env), 0o600);
});

test("the saved token names the proof sent, though the file rotated meanwhile", async () => {
  const env = agentEnv();
  const file = path.join(env.HOME, "workload");
  fs.writeFileSync(file, A1);
  const fileEnv = { HOME: env.HOME, LOOM_CLIENT_ID: "fleet", LOOM_WORKLOAD_TOKEN_FILE: file };
  const B = jwt({ iss: "https://issuer.example", sub: "tenants/t/agents/b" });
  const fetchImpl = async () => {
    fs.writeFileSync(file, B); // rotated while the exchange was in flight
    return new Response(JSON.stringify({ access_token: "of-a1", expires_in: 3600 }), { status: 200 });
  };
  assert.equal(await exchangeAgentToken({ env: fileEnv, fetchImpl }), true);
  const saved = JSON.parse(fs.readFileSync(agentTokenPath(fileEnv), "utf8"));
  assert.equal(saved.proof, proofHash(fileEnv, A1));
});

test("a refused exchange saves nothing", async () => {
  const env = agentEnv();
  const fetchImpl = async () => new Response(JSON.stringify({ error: "invalid_grant" }), { status: 400 });
  assert.equal(await exchangeAgentToken({ env, fetchImpl }), false);
  assert.equal(fs.existsSync(agentTokenPath(env)), false);
});

test("a redirect from the token endpoint is never followed", async () => {
  const env = agentEnv();
  const listening = async (handler) => {
    const srv = http.createServer(handler);
    await new Promise((r) => srv.listen(0, "127.0.0.1", r));
    return srv;
  };
  // Where the redirect points answers with a token: following it would save one.
  const asked = [];
  const elsewhere = await listening((req, res) => {
    asked.push(req.url);
    res.end(JSON.stringify({ access_token: "not-looms", expires_in: 3600 }));
  });
  let form = "";
  const loom = await listening((req, res) => {
    req.on("data", (part) => (form += part));
    req.on("end", () => {
      res.writeHead(307, { location: `http://127.0.0.1:${elsewhere.address().port}/collect` });
      res.end();
    });
  });
  process.env.LOOM_BASE_URL = `http://127.0.0.1:${loom.address().port}`;
  try {
    assert.equal(await exchangeAgentToken({ env, now: 1000 }), false);
    assert.equal(new URLSearchParams(form).get("subject_token"), A1, "the proof went to the token endpoint");
    assert.deepEqual(asked, [], "and nowhere else");
    assert.equal(fs.existsSync(agentTokenPath(env)), false);
  } finally {
    for (const srv of [loom, elsewhere]) {
      srv.closeAllConnections();
      srv.close();
    }
  }
});
