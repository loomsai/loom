import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import https from "node:https";
import { Readable } from "node:stream";
import { claudeEndpoint, EndpointError, parseEndpoint } from "../lib/mcp-endpoint.mjs";
import { planeEnabled, pluginMode, postBoundedResult, resolveServerUrl } from "../lib/loom-client.mjs";

/** For this test, node:https answers every request 200 with `answer` and keeps the bodies sent. */
function answering(t, answer) {
  const bodies = [];
  const sent = t.mock.method(https, "request", (url, options, answered) => ({
    on() {},
    destroy() {},
    end(body) {
      bodies.push(body);
      const text = Buffer.from(JSON.stringify(answer));
      answered(Object.assign(Readable.from([text]), { statusCode: 200, headers: {} }));
    },
  }));
  return { sent, bodies };
}

test("the endpoint keeps a proxy base and the server's union spelling", () => {
  for (const query of ["coding+tracker", "coding%2Btracker", "Coding%20Tracker", "coding,tracker,coding"]) {
    const endpoint = parseEndpoint(`https://loom.example/proxy/mcp?toolset=${query}`);
    assert.equal(endpoint.base, "https://loom.example/proxy");
    assert.equal(endpoint.toolset, "coding+tracker");
  }
  assert.equal(parseEndpoint("http://[::1]:7777/mcp?toolset=readonly").base, "http://[::1]:7777");
});

test("the server selects absent, empty and unknown rosters", () => {
  for (const suffix of ["", "?toolset=", "?toolset=unknown", "?toolset=readonly+coding"]) {
    assert.equal(parseEndpoint("https://loom.example/mcp" + suffix).toolset, null);
  }
});

test("the endpoint trims encoded toolset part boundaries like the server", () => {
  for (const [query, expected] of [
    ["%09coding%09", "coding"],
    ["%09readonly%0A", "readonly"],
    ["coding%2B%09tracker", "coding+tracker"],
    ["tracker%2C%C2%A0coding", "tracker+coding"],
    ["%1Ccoding%C2%85", "coding"],
    ["%1Ccoding%85", null],
    ["coding%09tracker", null],
    ["%EF%BB%BFcoding", null],
  ]) {
    const url = `https://loom.example/proxy/mcp?toolset=${query}`;
    assert.deepEqual(parseEndpoint(url), {
      url,
      base: "https://loom.example/proxy",
      toolset: expected,
      schemaProfile: null,
      mode: "both",
    });
  }
});

test("invalid endpoints yield an actionable notice without their credentials", () => {
  const recommendedUrl = claudeEndpoint({ LOOM_BASE_URL: "https://example.invalid/proxy" }).url;
  const recommendedPath = recommendedUrl.slice("https://example.invalid/proxy".length);
  for (const value of [
    "",
    "https://loom.example",
    "https://loom.example/prefix",
    "ftp://loom.example/mcp",
    "https://secret:password@loom.example/mcp",
    "https://loom.example/mcp#secret",
    "https://loom.example/mcp?toolset=coding&toolset=readonly",
    "https://loom.example/mcp?token=secret&token=other",
    "https://loom.example/a%2fmcp",
    "https://loom.example/a\\mcp",
  ]) {
    assert.throws(
      () => parseEndpoint(value),
      (error) =>
        error instanceof EndpointError &&
        error.message.includes("full MCP URL") &&
        error.message.includes(`"https://<loom>${recommendedPath}"`) &&
        !error.message.includes("secret") &&
        !error.message.includes("password"),
    );
  }
});

test("an explicitly empty endpoint does not select another destination", () => {
  assert.throws(
    () => claudeEndpoint({ CLAUDE_PLUGIN_OPTION_SERVER_URL: "", LOOM_BASE_URL: "https://other" }),
    EndpointError,
  );
});

test("the Claude endpoint selects the same plane for hooks and MCP without rewriting its query", () => {
  for (const [query, expected] of [
    ["schema_profile=plugin&mode=MEMORY", "memory"],
    ["schema_profile=plugin&mode=code", "code"],
    ["schema_profile=plugin&mode=both", "both"],
    ["schema_profile=plugin-code&mode=memory", "both"],
    ["schema_profile=plugin-memory", "both"],
    ["schema_profile=compact&mode=memory", "both"],
    ["schema_profile=plugin&mode=%20code%20", "code"],
    ["schema_profile=plugin&mode=%1Fmemory", "memory"],
    ["schema_profile=plugin&mode=%EF%BB%BFcode", "both"],
    ["mode=memory", "both"],
  ]) {
    const url = `https://loom.example/proxy/mcp?toolset=coding%2Btracker&${query}`;
    const env = { CLAUDE_PLUGIN_OPTION_SERVER_URL: url, LOOM_MODE: "code", LOOM_CLIENT: "claude-code" };
    assert.equal(claudeEndpoint(env).url, url);
    assert.equal(claudeEndpoint(env).mode, expected);
    assert.equal(pluginMode(env), expected);
    assert.equal(planeEnabled("memory", env), expected !== "code");
    assert.equal(planeEnabled("code", env), expected !== "memory");
    assert.equal(planeEnabled("ledger", env), true);
  }
  assert.equal(planeEnabled("memory", { CLAUDE_PLUGIN_OPTION_SERVER_URL: "", LOOM_MODE: "memory" }), false);
  assert.equal(pluginMode({ LOOM_MODE: "memory", LOOM_CLIENT: "codex" }), "memory");
});

test("the installed endpoint wins over the environment's default base", () => {
  assert.equal(
    claudeEndpoint({
      CLAUDE_PLUGIN_OPTION_SERVER_URL: "https://opt/proxy/mcp?toolset=tracker",
      LOOM_BASE_URL: "https://env",
    }).base,
    "https://opt/proxy",
  );
  assert.equal(claudeEndpoint({ CLAUDE_CODE_MCP_SERVER_URL: "https://helper/mcp" }).base, "https://helper");
});

test("the environment default preserves the manifest's literal proxy path", () => {
  for (const base of ["https://env/proxy", "https://env/proxy/", "https://env/proxy//"]) {
    const endpoint = claudeEndpoint({ LOOM_BASE_URL: base });
    assert.equal(endpoint.url, `${base}/mcp?toolset=coding&schema_profile=plugin`);
    assert.equal(endpoint.base, base);
    assert.equal(endpoint.schemaProfile, "plugin");
  }
});

test("an accepted endpoint can send to its own derived base without changing the request path", async (t) => {
  const previous = {
    LOOM_CLIENT: process.env.LOOM_CLIENT,
    CLAUDE_PLUGIN_OPTION_SERVER_URL: process.env.CLAUDE_PLUGIN_OPTION_SERVER_URL,
  };
  t.after(() => {
    for (const [name, value] of Object.entries(previous)) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
    }
  });
  process.env.LOOM_CLIENT = "claude-code";
  for (const [endpoint, base, expectedUrl] of [
    [
      "https://loom.example/proxy/mcp?toolset=coding",
      "https://loom.example/proxy",
      "https://loom.example/proxy/v1/context.pack",
    ],
    [
      "https://loom.example/proxy//mcp?toolset=coding",
      "https://loom.example/proxy/",
      "https://loom.example/proxy//v1/context.pack",
    ],
    [
      "https://loom.example/proxy///mcp?toolset=coding",
      "https://loom.example/proxy//",
      "https://loom.example/proxy///v1/context.pack",
    ],
  ]) {
    await t.test(endpoint, async (t) => {
      process.env.CLAUDE_PLUGIN_OPTION_SERVER_URL = endpoint;
      const { sent, bodies } = answering(t, { rendered: "primer" });
      assert.equal(parseEndpoint(endpoint).base, base);
      assert.equal(resolveServerUrl(), base);
      assert.deepEqual(
        await postBoundedResult(
          "context.pack",
          { query: "checkout" },
          { token: "dummy", serverUrl: base, timeoutMs: 100 },
        ),
        { status: 200, body: { rendered: "primer" } },
      );
      assert.equal(sent.mock.callCount(), 1);
      const [url, options] = sent.mock.calls[0].arguments;
      assert.equal(String(url), expectedUrl);
      assert.equal(options.headers.authorization, "Bearer dummy");
      assert.deepEqual(JSON.parse(bodies[0]), { query: "checkout" });
    });
  }
});

test("an endpoint with a trailing-slash base still rejects other destinations before a request", async (t) => {
  const previous = {
    LOOM_CLIENT: process.env.LOOM_CLIENT,
    CLAUDE_PLUGIN_OPTION_SERVER_URL: process.env.CLAUDE_PLUGIN_OPTION_SERVER_URL,
  };
  t.after(() => {
    for (const [name, value] of Object.entries(previous)) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
    }
  });
  process.env.LOOM_CLIENT = "claude-code";
  process.env.CLAUDE_PLUGIN_OPTION_SERVER_URL = "https://loom.example/proxy//mcp?toolset=coding";
  const { sent } = answering(t, {});
  for (const serverUrl of [
    "https://other.example/proxy/",
    "https://loom.example/other/",
    "https://loom.example/proxy/other/",
    "https://loom.example/proxy",
    "https://loom.example/proxy//",
  ]) {
    await assert.rejects(
      postBoundedResult("context.pack", {}, { token: "dummy", serverUrl, timeoutMs: 100 }),
      EndpointError,
    );
  }
  assert.equal(sent.mock.callCount(), 0);
});
