// The one request path: bounds, headers, and what callers see on failure.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import zlib from "node:zlib";
import { postBounded, postBoundedResult, postFireAndForget, repoHeader, requestJson } from "../lib/loom-client.mjs";
import { EndpointError } from "../lib/mcp-endpoint.mjs";

// No credential from this machine may reach the fake servers below.
process.env.LOOM_CONFIG_FILE = "/nonexistent/loom-config.json";
process.env.LOOM_API_KEY_FILE = "/nonexistent/loom-token";
delete process.env.LOOM_API_KEY;
delete process.env.CLAUDE_PLUGIN_OPTION_TOKEN;

async function server(handler) {
  const seen = [];
  const sockets = new Set();
  const srv = http.createServer((req, res) => {
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      seen.push({ url: req.url, method: req.method, headers: req.headers, body });
      handler(req, res);
    });
  });
  srv.on("connection", (s) => {
    sockets.add(s);
    s.on("close", () => sockets.delete(s));
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  const close = () =>
    new Promise((r) => {
      for (const s of sockets) s.destroy();
      srv.close(() => r());
    });
  return { url: `http://127.0.0.1:${srv.address().port}`, seen, close };
}

const json = (status, body) => (req, res) => {
  res.writeHead(status, { "content-type": "application/json" });
  res.end(JSON.stringify(body));
};

test("postBounded returns the body of a 2xx answer and sends the bearer", async () => {
  const s = await server(json(200, { ok: 1 }));
  try {
    assert.deepEqual(await postBounded("x.y", { a: 1 }, { token: "t0k", serverUrl: s.url }), { ok: 1 });
    assert.equal(s.seen[0].url, "/v1/x.y");
    assert.equal(s.seen[0].headers.authorization, "Bearer t0k");
    assert.deepEqual(JSON.parse(s.seen[0].body), { a: 1 });
  } finally {
    await s.close();
  }
});

test("repoHeader names the scope's repository, and the client only for one whose instruction files the server reads", () => {
  const scope = { repo: { id: "0123456789", slug: "o/r" } };
  assert.deepEqual(repoHeader(scope, "claude-code"), {
    "X-Loom-Repo": "repo:0123456789",
    "X-Loom-Client": "claude-code",
  });
  assert.deepEqual(repoHeader(scope, "codex"), { "X-Loom-Repo": "repo:0123456789", "X-Loom-Client": "codex" });
  assert.deepEqual(repoHeader(scope, "cursor"), { "X-Loom-Repo": "repo:0123456789" });
  // No repository (outside a checkout, or a checkout with no remote): nothing to name.
  assert.deepEqual(repoHeader({ repo: null }, "claude-code"), {});
  assert.deepEqual(repoHeader(null), {});
});

test("postBounded and postBoundedResult add the headers a caller passes to that request alone", async () => {
  const s = await server(json(200, { ok: 1 }));
  try {
    const headers = repoHeader({ repo: { id: "0123456789" } }, "codex");
    await postBounded("x.y", {}, { token: "t", serverUrl: s.url, headers });
    await postBoundedResult("x.y", {}, { token: "t", serverUrl: s.url, headers });
    await postBounded("x.y", {}, { token: "t", serverUrl: s.url });
    assert.deepEqual(
      s.seen.map((r) => [r.headers["x-loom-repo"], r.headers["x-loom-client"], r.headers.authorization]),
      [
        ["repo:0123456789", "codex", "Bearer t"],
        ["repo:0123456789", "codex", "Bearer t"],
        [undefined, undefined, "Bearer t"],
      ],
    );
  } finally {
    await s.close();
  }
});

test("postBounded is null on an error status, a non-JSON 2xx, a refused connection and a timeout", async () => {
  const err = await server(json(401, { error: "no" }));
  const html = await server((req, res) => {
    res.writeHead(200, { "content-type": "text/html" });
    res.end("<html>proxy</html>");
  });
  const hang = await server(() => {});
  try {
    assert.equal(await postBounded("x", {}, { token: "t", serverUrl: err.url }), null);
    assert.equal(await postBounded("x", {}, { token: "t", serverUrl: html.url }), null);
    assert.equal(await postBounded("x", {}, { token: "t", serverUrl: "http://127.0.0.1:9" }), null);
    const t0 = Date.now();
    assert.equal(await postBounded("x", {}, { token: "t", serverUrl: hang.url, timeoutMs: 300 }), null);
    assert.ok(Date.now() - t0 < 2000, "the bound held");
  } finally {
    await Promise.all([err.close(), html.close(), hang.close()]);
  }
});

test("requestJson reports the status and a readable error, never throws", async () => {
  const r = await requestJson("http://127.0.0.1:9/v1/health", { method: "GET", timeoutMs: 1000 });
  assert.equal(r.status, 0);
  assert.equal(r.body, null);
  assert.equal(typeof r.error, "string");
  const bad = await requestJson("not a url", { timeoutMs: 1000 });
  assert.equal(bad.status, 0);
});

test("a request goes out over node:http, with a length and the headers a proxy looks for, and never through fetch", async () => {
  const s = await server(json(200, { ok: 1 }));
  const real = globalThis.fetch;
  let fetched = 0;
  globalThis.fetch = (...args) => {
    fetched++;
    return real(...args);
  };
  try {
    assert.deepEqual(await requestJson(`${s.url}/v1/x.y`, { body: { a: "é" } }), { status: 200, body: { ok: 1 } });
    assert.equal(fetched, 0);
    const sent = s.seen[0].headers;
    assert.equal(sent["content-type"], "application/json");
    assert.equal(sent["content-length"], "10");
    assert.equal(sent["transfer-encoding"], undefined);
    assert.deepEqual([sent.accept, sent["accept-encoding"], sent["user-agent"]], ["*/*", "gzip", "node"]);
    assert.equal(s.seen[0].body, '{"a":"é"}');
  } finally {
    globalThis.fetch = real;
    await s.close();
  }
});

test("a gzip answer is read", async () => {
  const s = await server((req, res) => {
    const packed = zlib.gzipSync(JSON.stringify({ ok: 1 }));
    res.writeHead(200, { "content-type": "application/json", "content-encoding": "gzip" });
    res.end(packed);
  });
  try {
    assert.deepEqual(await postBounded("x", {}, { token: "t", serverUrl: s.url }), { ok: 1 });
  } finally {
    await s.close();
  }
});

test("a redirect is answered as its status and never followed", async () => {
  const elsewhere = await server(json(200, { ok: 1 }));
  const s = await server((req, res) => {
    res.writeHead(307, { location: `${elsewhere.url}/v1/x` });
    res.end();
  });
  try {
    assert.deepEqual(await requestJson(`${s.url}/v1/x`, { body: { prompt: "p" }, token: "t" }), {
      status: 307,
      body: null,
    });
    assert.equal(await postBounded("x", { prompt: "p" }, { token: "t", serverUrl: s.url }), null);
    assert.equal(elsewhere.seen.length, 0, "neither the body nor the bearer left the server asked");
  } finally {
    await Promise.all([s.close(), elsewhere.close()]);
  }
});

test("an error names its cause, and a body that stops arriving ends at the bound with its status", async () => {
  const hang = await server(() => {});
  const stall = await server((req, res) => {
    res.writeHead(200, { "content-type": "application/json", "content-length": 100 });
    res.write('{"a":');
  });
  try {
    const refused = await requestJson("http://127.0.0.1:9/v1/x", { timeoutMs: 1000 });
    assert.match(refused.error, /ECONNREFUSED/);
    // A name with two addresses: node reports both refusals in one error that has no message.
    const refusedTwice = await requestJson("http://localhost:9/v1/x", { timeoutMs: 1000 });
    assert.match(refusedTwice.error, /ECONNREFUSED/);
    assert.deepEqual(await requestJson(`${hang.url}/v1/x`, { timeoutMs: 300 }), {
      status: 0,
      body: null,
      error: "The operation was aborted due to timeout",
      code: "TIMEOUT",
    });
    const t0 = Date.now();
    assert.deepEqual(await requestJson(`${stall.url}/v1/x`, { timeoutMs: 300 }), { status: 200, body: null });
    assert.ok(Date.now() - t0 < 2000, "the bound held");
  } finally {
    await Promise.all([hang.close(), stall.close()]);
  }
});

test("requestJson names ECONNREFUSED for a closed port", async () => {
  assert.equal((await requestJson("http://127.0.0.1:9/v1/x", { timeoutMs: 1000 })).code, "ECONNREFUSED");
  // Every address of the name refused: the code is the first refusal's.
  assert.equal((await requestJson("http://localhost:9/v1/x", { timeoutMs: 1000 })).code, "ECONNREFUSED");
});

test("requestJson names TIMEOUT for an aborted request", async () => {
  const hang = await server(() => {});
  try {
    const r = await requestJson(`${hang.url}/v1/x`, { timeoutMs: 200 });
    assert.deepEqual([r.status, r.code], [0, "TIMEOUT"]);
  } finally {
    await hang.close();
  }
});

test("requestJson names the code of a server URL or header Node refuses, and sends nothing", async () => {
  // A base URL with no scheme: its host reads as the scheme.
  assert.equal((await requestJson("localhost:9/v1/x", { timeoutMs: 1000 })).code, "ERR_INVALID_PROTOCOL");
  assert.equal((await requestJson("/v1/x", { timeoutMs: 1000 })).code, "ERR_INVALID_URL");
  const s = await server(json(200, {}));
  try {
    const send = (headers) => requestJson(`${s.url}/v1/x`, { body: {}, headers, timeoutMs: 1000 });
    assert.equal((await send({ "x-loom-hook-name": "a\nb" })).code, "ERR_INVALID_CHAR");
    assert.equal((await send({ "x loom": "a" })).code, "ERR_INVALID_HTTP_TOKEN");
    assert.equal((await send({ "x-loom-hook-name": undefined })).code, "ERR_HTTP_INVALID_HEADER_VALUE");
    assert.equal(s.seen.length, 0);
  } finally {
    await s.close();
  }
});

test("postBoundedResult without a token answers NO_TOKEN and sends nothing", async () => {
  const s = await server(json(200, {}));
  try {
    assert.deepEqual(await postBoundedResult("x", {}, { token: "", serverUrl: s.url }), {
      status: 0,
      body: null,
      code: "NO_TOKEN",
    });
    assert.equal(s.seen.length, 0);
  } finally {
    await s.close();
  }
});

test("the bound of an answered request does not end a later one on its connection", async () => {
  const s = await server((req, res) =>
    setTimeout(() => json(200, { ok: 1 })(req, res), req.url === "/v1/slow" ? 1000 : 0),
  );
  try {
    assert.equal((await requestJson(`${s.url}/v1/quick`, { timeoutMs: 500 })).status, 200);
    assert.deepEqual(await requestJson(`${s.url}/v1/slow`, { timeoutMs: 2000 }), { status: 200, body: { ok: 1 } });
  } finally {
    await s.close();
  }
});

test("no credential means no request", async () => {
  const s = await server(json(200, {}));
  try {
    assert.equal(await postBounded("x", {}, { token: "", serverUrl: s.url }), null);
    postFireAndForget("x", {}, { token: "", serverUrl: s.url });
    await new Promise((r) => setTimeout(r, 200));
    assert.equal(s.seen.length, 0);
  } finally {
    await s.close();
  }
});

test("a token that is not printable ASCII is put on no request, and no request goes without a bearer in its place", async () => {
  const s = await server(json(200, { ok: 1 }));
  const write = process.stderr.write;
  process.stderr.write = () => true;
  try {
    for (const odd of ["sk-madeéup-key", "sk-made\u0001up-key"]) {
      process.env.LOOM_API_KEY = odd;
      assert.equal(await postBounded("x.y", {}, { serverUrl: s.url }), null, JSON.stringify(odd));
      assert.deepEqual(await postBoundedResult("x.y", {}, { serverUrl: s.url }), {
        status: 0,
        body: null,
        code: "NO_TOKEN",
      });
      postFireAndForget("x.y", {}, { serverUrl: s.url });
    }
    // A request with a token of its own lands after them: the server saw it alone.
    assert.deepEqual(await postBounded("x.after", {}, { token: "t", serverUrl: s.url }), { ok: 1 });
    assert.deepEqual(
      s.seen.map((r) => r.url),
      ["/v1/x.after"],
    );
  } finally {
    process.stderr.write = write;
    delete process.env.LOOM_API_KEY;
    await s.close();
  }
});

test("a fire-and-forget post carries a request id and returns before the answer", async () => {
  const s = await server(() => {});
  try {
    postFireAndForget("obs.x", { n: 1 }, { token: "t", serverUrl: s.url });
    assert.equal(s.seen.length, 0);
    for (let i = 0; i < 40 && !s.seen.length; i++) await new Promise((r) => setTimeout(r, 25));
    assert.equal(s.seen.length, 1);
    assert.match(s.seen[0].headers["x-request-id"], /^loomhook-\d+-[a-z0-9]+$/);
  } finally {
    await s.close();
  }
});

test("an installed endpoint refuses another destination and invalid origin-only values", async () => {
  const configured = await server(json(200, {}));
  const stale = await server(json(200, {}));
  const old = process.env.CLAUDE_PLUGIN_OPTION_SERVER_URL;
  try {
    process.env.CLAUDE_PLUGIN_OPTION_SERVER_URL = `${configured.url}/proxy/mcp?toolset=coding`;
    await assert.rejects(postBounded("memory.set", {}, { token: "dummy", serverUrl: stale.url }), EndpointError);
    assert.throws(() => postFireAndForget("memory.set", {}, { token: "dummy", serverUrl: stale.url }), EndpointError);
    process.env.CLAUDE_PLUGIN_OPTION_SERVER_URL = configured.url;
    await assert.rejects(postBounded("memory.set", {}, { token: "dummy" }), EndpointError);
    assert.deepEqual(configured.seen, []);
    assert.deepEqual(stale.seen, []);
  } finally {
    if (old === undefined) delete process.env.CLAUDE_PLUGIN_OPTION_SERVER_URL;
    else process.env.CLAUDE_PLUGIN_OPTION_SERVER_URL = old;
    await Promise.all([configured.close(), stale.close()]);
  }
});
