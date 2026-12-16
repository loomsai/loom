import assert from "node:assert/strict";
import { test } from "node:test";

import { createAdoptionReader, loadPublishedAdoption } from "./adoption-data.mjs";
import { summarizeOss } from "./adoption-view.mjs";

test("calls the saved aggregate endpoint and reports monthly coverage and missing data", async (t) => {
  const queried = [];
  const registries = [];
  t.mock.method(globalThis, "fetch", async (input, init) => {
    const url = new URL(input);
    if (url.hostname === "queries.clickhouse.cloud") {
      queried.push(url.href);
      assert.equal(init.redirect, "error");
      assert.equal(init.headers.Authorization, `Basic ${Buffer.from("fixture-id:fixture-secret").toString("base64")}`);
      assert.equal(init.body, undefined);
      return Response.json({
        data: [
          {
            totals: [],
            versions: [],
            retention: [],
            activity: [],
            lifecycle: [],
            domains: ["company.example", "other.example", { domain: "private.example", accounts: 7 }],
            oss: [
              { day: "2025-01-01", source: "pypi", metric: "sdk_downloads", value: 2 },
              { day: "2026-10-01", source: "pypi", metric: "sdk_downloads", value: 3 },
              { day: "2026-11-03", source: "pypi", metric: "sdk_downloads", value: 4 },
              { day: "2026-09-03", source: "crates.io", metric: "sdk_downloads", value: 20 },
              { day: "2026-11-03", source: "crates.io", metric: "sdk_downloads", value: 100 },
              { day: "2026-11-08", source: "github", metric: "stars", value: 60 },
              { day: "2026-11-10", source: "github", metric: "stars", value: 64 },
              { day: "2026-11-07", source: "github", metric: "stars", value: 51 },
            ].map((row) => JSON.stringify(row)),
          },
        ],
      });
    }
    registries.push(url.hostname);
    assert.equal(init.headers?.Authorization, undefined);
    if (url.hostname === "crates.io") {
      assert.equal(url.pathname, "/api/v1/crates/clickhouse-loom/downloads");
      assert.match(init.headers["User-Agent"], /ClickHouse Loom/);
      return Response.json({
        version_downloads: [
          { version: 1, date: "2026-11-03", downloads: 6 },
          { version: 2, date: "2026-11-03", downloads: 2 },
          { version: 2, date: "2026-11-10", downloads: 5 },
        ],
        meta: {
          extra_downloads: [
            { date: "2026-11-03", downloads: 3 },
            { date: "2026-11-09", downloads: 0 },
          ],
        },
      });
    }
    if (url.hostname === "github.com") {
      return new Response('<span class="label">Total downloads</span><h3 title="1869">1.87K</h3>');
    }
    if (url.pathname.endsWith("/loom")) return Response.json({ stargazers_count: 77, forks_count: 20 });
    if (url.hostname === "pypistats.org") {
      return Response.json({
        data: [
          { date: "2026-11-03", category: "without_mirrors", downloads: 6 },
          { date: "2026-11-09", category: "without_mirrors", downloads: 2 },
          { date: "2026-11-09", category: "with_mirrors", downloads: 700 },
          { date: "2026-11-10", category: "without_mirrors", downloads: 5 },
        ],
      });
    }
    return new Response(null, { status: 502 });
  });
  const read = createAdoptionReader(
    {
      LOOM_ADOPTION_QUERY_ENDPOINT_URL:
        "https://queries.clickhouse.cloud/run/00000000-0000-0000-0000-000000000001?format=CSV",
      LOOM_ADOPTION_QUERY_KEY_ID: "fixture-id",
      LOOM_ADOPTION_QUERY_KEY_SECRET: "fixture-secret",
    },
    new Date("2026-11-10T08:00:00Z"),
  );
  const selfHosted = await read("self-hosted");
  assert.deepEqual(selfHosted.selfHosted.domains, ["company.example", "other.example"]);
  assert.equal(selfHosted.selfHosted.domainDirectories, null);
  assert.equal(selfHosted.selfHosted.domainAccounts, null);
  assert.equal(selfHosted.selfHosted.firstObservation, null);
  assert.equal(selfHosted.selfHosted.companyTrends, null);
  assert.equal(selfHosted.selfHosted.growth, null);
  assert.equal(selfHosted.selfHosted.growthCoverage, null);
  assert.deepEqual(selfHosted.openSource, []);
  assert.deepEqual(registries, []);

  const published = read("oss");
  assert.equal(read("oss"), published);
  const result = await published;

  assert.deepEqual(queried, ["https://queries.clickhouse.cloud/run/00000000-0000-0000-0000-000000000001?format=JSON"]);
  assert.deepEqual(result.selfHosted.domains, ["company.example", "other.example"]);
  const archived = result.openSource.find(({ id }) => id === "pypi");
  assert.equal(archived.history[0].day, "2025-01-01");
  const byLabel = Object.fromEntries(
    summarizeOss(result.openSource, 90, result.today).map((metric) => [metric.label, metric]),
  );
  const python = byLabel["Python SDK downloads"];
  assert.equal(python.value, 11);
  assert.equal(python.day, "2026-11-09");
  assert.deepEqual(python.monthly, [
    { day: "2026-10-01", value: 3, days: 1 },
    { day: "2026-11-01", value: 8, days: 2 },
  ]);
  assert.equal(byLabel["TypeScript SDK downloads"].value, null);
  assert.deepEqual(byLabel["Rust SDK downloads"].history, [
    { day: "2026-09-03", value: 20 },
    { day: "2026-11-03", value: 11 },
    { day: "2026-11-09", value: 0 },
  ]);
  assert.equal(byLabel["Rust SDK downloads"].value, 31);
  assert.equal(byLabel["Container pulls"].value, 1869);
  assert.deepEqual(byLabel["GitHub stars"].history, [
    { day: "2026-11-07", value: 51 },
    { day: "2026-11-08", value: 60 },
    { day: "2026-11-10", value: 77 },
  ]);
});

test("extends the star chart with dated GitHub history and keeps snapshot counts authoritative", async (t) => {
  const requests = [];
  let complete = true;
  let currentCount = 10;
  const recorded = [
    { day: "2026-11-07", source: "github", metric: "stars", value: 7 },
    { day: "2026-11-09", source: "github", metric: "stars", value: 11 },
    { day: "2026-11-10", source: "github", metric: "stars", value: 9 },
  ];
  t.mock.method(globalThis, "fetch", async (input, init) => {
    const url = new URL(input);
    if (url.hostname === "queries.clickhouse.cloud") {
      return Response.json({
        data: [
          { totals: [], versions: [], retention: [], activity: [], lifecycle: [], oss: recorded.map(JSON.stringify) },
        ],
      });
    }
    if (url.pathname === "/repos/ClickHouse/loom") {
      return Response.json({ stargazers_count: currentCount, created_at: "2026-11-03T13:00:00Z" });
    }
    if (url.pathname === "/repos/ClickHouse/loom/stargazers/history") {
      requests.push({ url: url.href, signal: init.signal, headers: init.headers });
      if (url.searchParams.get("page") === "1") {
        return Response.json([{ week: Date.parse("2026-11-08") / 1000, total: 4, days: [1, 2, 1, 0, 0, 0, 0] }], {
          headers: { Link: '<https://untrusted.example/history?page=2>; rel="next"' },
        });
      }
      if (!complete) return new Response(null, { status: 503 });
      return Response.json([{ week: Date.parse("2026-11-01") / 1000, total: 6, days: [0, 0, 1, 1, 0, 2, 2] }]);
    }
    return new Response(null, { status: 503 });
  });
  const read = async () => {
    const { openSource } = await createAdoptionReader(
      {
        LOOM_ADOPTION_QUERY_ENDPOINT_URL: "https://queries.clickhouse.cloud/run/00000000-0000-0000-0000-000000000001",
        LOOM_ADOPTION_QUERY_KEY_ID: "fixture-id",
        LOOM_ADOPTION_QUERY_KEY_SECRET: "fixture-secret",
      },
      new Date("2026-11-10T08:00:00Z"),
    )("oss");
    return openSource.find(({ id }) => id === "stars");
  };
  const stars = await read();
  assert.deepEqual(
    requests.map(({ url }) => url),
    [
      "https://api.github.com/repos/ClickHouse/loom/stargazers/history?per_page=30&page=1",
      "https://api.github.com/repos/ClickHouse/loom/stargazers/history?per_page=30&page=2",
    ],
  );
  assert.equal(requests[0].signal, requests[1].signal);
  assert.equal(requests[0].headers["X-GitHub-Api-Version"], "2026-03-10");
  assert.equal(requests[0].headers.Authorization, undefined);
  assert.equal(stars.value, 10);
  assert.deepEqual(stars.history, [
    { day: "2026-11-03", value: 1, reconstructed: true },
    { day: "2026-11-04", value: 2, reconstructed: true },
    { day: "2026-11-05", value: 2, reconstructed: true },
    { day: "2026-11-06", value: 4, reconstructed: true },
    { day: "2026-11-07", value: 7 },
    { day: "2026-11-09", value: 11 },
    { day: "2026-11-10", value: 10 },
  ]);

  const expectedSnapshots = [
    { day: "2026-11-07", value: 7 },
    { day: "2026-11-09", value: 11 },
    { day: "2026-11-10", value: 10 },
  ];
  complete = false;
  assert.deepEqual((await read()).history, expectedSnapshots);
  complete = true;
  currentCount = 12;
  assert.deepEqual((await read()).history, [...expectedSnapshots.slice(0, -1), { day: "2026-11-10", value: 12 }]);
});

test("reads the names-only directory and retained deployment growth from the aggregate query", async (t) => {
  const start = { grain: "day", period: "2026-10-27", period_end: "2026-10-28", first_active: 1, cumulative_active: 1 };
  const latest = {
    grain: "day",
    period: "2026-11-09",
    period_end: "2026-11-10",
    first_active: 0,
    cumulative_active: 1,
  };
  const activity = { grain: "week", period: "2026-11-02", mcp_requests: 27, median_active_orgs: 2 };
  const response = {
    totals: [],
    versions: [],
    retention: [],
    activity: [JSON.stringify(activity)],
    lifecycle: [],
    oss: [],
    growth: [latest, { ...start, installation_id: "private-installation" }].map((row) => JSON.stringify(row)),
    domains: ["company.example", "other.example"],
    domain_directories: [
      { range_days: 30, domains: ["other.example"] },
      { range_days: 90, domains: ["other.example", "company.example"] },
    ].map((row) => JSON.stringify(row)),
  };
  t.mock.method(globalThis, "fetch", async () => Response.json({ data: [response] }));
  const env = {
    LOOM_ADOPTION_QUERY_ENDPOINT_URL: "https://queries.clickhouse.cloud/run/00000000-0000-0000-0000-000000000001",
    LOOM_ADOPTION_QUERY_KEY_ID: "fixture-id",
    LOOM_ADOPTION_QUERY_KEY_SECRET: "fixture-secret",
  };
  const read = () => createAdoptionReader(env, new Date("2026-11-10T08:00:00Z"))("self-hosted");
  const { selfHosted } = await read();
  assert.deepEqual(selfHosted.domainDirectories, { 30: ["other.example"], 90: ["other.example", "company.example"] });
  assert.deepEqual(selfHosted.growth, [start, latest]);
  assert.deepEqual(selfHosted.growthCoverage, { first_day: start.period, last_day: latest.period });
  assert.deepEqual(selfHosted.activity, [activity]);

  response.growth = ["invalid"];
  response.domain_directories = [
    JSON.stringify({ range_days: 30, domains: [{ domain: "private.example", requests: 123 }] }),
  ];
  const fallback = (await read()).selfHosted;
  assert.deepEqual(fallback.domains, ["company.example", "other.example"]);
  assert.deepEqual(fallback.activity, [activity]);
  assert.equal(fallback.domainDirectories, null);
  assert.equal(fallback.growth, null);
  assert.equal(fallback.growthCoverage, null);
});

test("reads selected-window domain counts and excludes smoke versions and private fields", async (t) => {
  const day = "2026-11-09";
  const period = { grain: "day", period: day, period_end: "2026-11-10" };
  const total = { range_days: 30, comparison: "current", reporting: 6 };
  const versions = { loom_version: "1.2.3", clickhouse_version: "26.1", active_installations: 4 };
  const firstObservation = { day: "2026-09-11", loom_version: "1.0.0", clickhouse_version: "25.12" };
  const companyTrend = { ...period, companies: 0, days_reported: 1, complete_days_reported: 1 };
  const activeDomainTrend = { ...companyTrend, companies: 1 };
  const measurements = {
    day,
    active_accounts: 0,
    account_reporting_installations: 2,
    successful_requests: 13,
    active_installations: 2,
    loom_version: "1.2.3",
    first_seen: "2026-10-01",
    last_seen: "2026-11-07",
  };
  const databaseVersions = {
    clickhouse_versions: [
      ["", "25.12"],
      ["cloud", "26.1"],
    ],
    postgres_versions: [
      ["", "16.8"],
      ["cloud", ""],
      ["oss", "17.5"],
    ],
  };
  const installations = [
    {
      successful_requests: 8,
      active_accounts: 0,
      loom_version: "1.2.3",
      clickhouse: ["cloud", "26.1"],
      postgres: ["oss", "17.5"],
      first_seen: "2026-10-01",
      last_seen: "2026-11-07",
    },
    {
      successful_requests: 5,
      active_accounts: 0,
      loom_version: "1.1.0",
      clickhouse: ["oss", "25.12"],
      postgres: ["", ""],
      first_seen: "2026-10-02",
      last_seen: "2026-11-06",
    },
  ];
  const namesOnly = {
    ...measurements,
    day: null,
    active_accounts: null,
    account_reporting_installations: 0,
    ...databaseVersions,
  };
  const activity = { ...period, active_accounts: 0, accounts_days_reported: 1, account_reporting_installations: 2 };
  const rows = {
    totals: [{ ...total, verified_companies: 5 }],
    versions: [
      versions,
      { loom_version: "1.2.2", clickhouse_version: "26.1", installations: 5 },
      { ...versions, loom_version: "0.0.0-smoke" },
      { ...versions, clickhouse_version: "0.0.0-smoke" },
    ],
    activity: [activity],
    retention: [],
    lifecycle: [],
    oss: [],
    domain_directories: [
      {
        range_days: 30,
        domains: ["measured.example", "names-only.example"],
        active_domain_trends: [JSON.stringify({ ...activeDomainTrend, installation_id: "private" })],
      },
      { range_days: 90, domains: ["measured.example", "earlier.example"] },
      { range_days: 365, domains: ["measured.example"] },
    ],
    domain_accounts: [
      {
        range_days: 30,
        domain: "measured.example",
        ...measurements,
        ...databaseVersions,
        installations: installations.map((row) => ({ ...row, installation_id: "private", serving_processes: 7 })),
        serving_processes: 7,
        installation_id: "private",
      },
      { range_days: 30, domain: "names-only.example", ...namesOnly },
      { range_days: 30, domain: "earlier.example", ...measurements },
      { range_days: 90, domain: "earlier.example", ...measurements },
      { range_days: 90, domain: "private.example", ...measurements },
      { range_days: 365, domain: "measured.example", ...measurements, active_accounts: 7 },
    ],
    first_observation: [{ ...firstObservation, installation_id: "private" }],
    company_trends: [{ ...companyTrend, domains: ["private.example"] }],
  };
  t.mock.method(globalThis, "fetch", async () =>
    Response.json({
      data: [Object.fromEntries(Object.entries(rows).map(([key, items]) => [key, items.map(JSON.stringify)]))],
    }),
  );
  const read = () =>
    createAdoptionReader(
      {
        LOOM_ADOPTION_QUERY_ENDPOINT_URL: "https://queries.clickhouse.cloud/run/00000000-0000-0000-0000-000000000001",
        LOOM_ADOPTION_QUERY_KEY_ID: "fixture-id",
        LOOM_ADOPTION_QUERY_KEY_SECRET: "fixture-secret",
      },
      new Date("2026-11-10T08:00:00Z"),
    )("self-hosted");
  const { selfHosted } = await read();
  assert.deepEqual(selfHosted.totals, [total]);
  assert.deepEqual(selfHosted.versions, [versions]);
  assert.deepEqual(selfHosted.activity, [activity]);
  assert.deepEqual(selfHosted.domainAccounts, {
    30: {
      "measured.example": { ...measurements, ...databaseVersions, installations },
      "names-only.example": namesOnly,
    },
    90: { "earlier.example": { ...measurements, clickhouse_versions: [], postgres_versions: [] } },
    365: {
      "measured.example": { ...measurements, active_accounts: 7, clickhouse_versions: [], postgres_versions: [] },
    },
  });
  assert.deepEqual(selfHosted.firstObservation, firstObservation);
  assert.deepEqual(selfHosted.companyTrends, [companyTrend]);
  assert.deepEqual(selfHosted.activeDomainTrends, { 30: [activeDomainTrend], 90: null, 365: null });

  rows.domain_accounts[0].installations[0].loom_version = "0.0.0-smoke";
  assert.deepEqual((await read()).selfHosted.domainAccounts[30]["measured.example"], {
    ...measurements,
    ...databaseVersions,
  });

  delete rows.domain_accounts[0].account_reporting_installations;
  assert.equal((await read()).selfHosted.domainAccounts[30]["measured.example"].active_accounts, null);

  rows.domain_accounts[0].clickhouse_versions = [["custom.example", "26.1"]];
  rows.company_trends[0].period_end = day;
  rows.domain_directories[0].active_domain_trends = ["invalid"];
  const malformed = (await read()).selfHosted;
  assert.equal(malformed.domainAccounts, null);
  assert.equal(malformed.companyTrends, null);
  assert.equal(malformed.activeDomainTrends[30], null);
  assert.deepEqual(malformed.domainDirectories[30], ["measured.example", "names-only.example"]);
  assert.deepEqual(malformed.firstObservation, firstObservation);
});

test("keeps Query API credentials off unrecognized endpoint URLs", async (t) => {
  const requests = [];
  t.mock.method(console, "warn", () => {});
  t.mock.method(globalThis, "fetch", async (input, init) => {
    requests.push([new URL(input).hostname, init.headers?.Authorization]);
    return new Response(null, { status: 502 });
  });
  const read = createAdoptionReader(
    {
      LOOM_ADOPTION_QUERY_ENDPOINT_URL: "https://external.example/run/00000000-0000-0000-0000-000000000001",
      LOOM_ADOPTION_QUERY_KEY_ID: "fixture-id",
      LOOM_ADOPTION_QUERY_KEY_SECRET: "fixture-secret",
    },
    new Date("2026-11-10T08:00:00Z"),
  );
  const result = await read("oss");
  assert.ok(requests.every(([host, authorization]) => host !== "external.example" && authorization === undefined));
  assert.equal(result.selfHosted.totals, undefined);
  assert.equal(result.selfHosted.domains, null);
});

test("refreshes warehouse data within thirty seconds and reuses registry metrics", async (t) => {
  let now = Date.UTC(2026, 10, 27, 18);
  t.mock.method(Date, "now", () => now);
  const originalEnv = process.env;
  t.after(() => {
    process.env = originalEnv;
  });
  process.env = {
    ...originalEnv,
    LOOM_ADOPTION_QUERY_ENDPOINT_URL: "https://queries.clickhouse.cloud/run/00000000-0000-0000-0000-000000000001",
    LOOM_ADOPTION_QUERY_KEY_ID: "fixture-id",
    LOOM_ADOPTION_QUERY_KEY_SECRET: "fixture-secret",
  };
  t.mock.method(console, "warn", () => {});
  const timeoutBySignal = new Map();
  t.mock.method(AbortSignal, "timeout", (delay) => {
    const { signal } = new AbortController();
    timeoutBySignal.set(signal, delay);
    return signal;
  });
  const warehouseTimeouts = [];
  const registryTimeouts = [];
  t.mock.method(globalThis, "fetch", async (input, init) => {
    if (new URL(input).hostname !== "queries.clickhouse.cloud") {
      registryTimeouts.push(timeoutBySignal.get(init.signal));
      return new Response(null, { status: 502 });
    }
    warehouseTimeouts.push(timeoutBySignal.get(init.signal));
    const attempt = warehouseTimeouts.length;
    if (attempt === 2) throw new DOMException("Warehouse timed out", "TimeoutError");
    const directory =
      attempt === 1
        ? { domain_directories: [30, 90].map((range_days) => JSON.stringify({ range_days, domains: [] })) }
        : attempt === 3
          ? { domain_directories: [JSON.stringify({ range_days: 30, domains: [] })] }
          : { domains: ["today.example"] };
    return Response.json({
      data: [
        {
          totals: [],
          versions: [],
          retention: [],
          activity: [],
          lifecycle: [],
          oss: [],
          ...directory,
        },
      ],
    });
  });

  const first = loadPublishedAdoption("oss");
  assert.equal((await first).warehouseAvailable, true);
  assert.deepEqual((await first).selfHosted.domainDirectories, { 30: [], 90: [] });
  now += 29_999;
  assert.equal(loadPublishedAdoption("oss"), first);
  now += 1;
  const timedOut = loadPublishedAdoption("self-hosted");
  assert.equal(loadPublishedAdoption("self-hosted"), timedOut);
  assert.equal((await timedOut).selfHosted.domains, null);
  assert.equal((await timedOut).warehouseAvailable, false);
  now += 14_999;
  assert.equal(loadPublishedAdoption("self-hosted"), timedOut);
  now += 1;
  const partial = loadPublishedAdoption("self-hosted");
  assert.equal((await partial).warehouseAvailable, false);
  now += 14_999;
  assert.equal(loadPublishedAdoption("self-hosted"), partial);
  now += 1;
  const older = await loadPublishedAdoption("oss");
  assert.equal(older.warehouseAvailable, true);
  assert.deepEqual(older.selfHosted.domains, ["today.example"]);
  assert.deepEqual(warehouseTimeouts, [30_000, 30_000, 30_000, 30_000]);
  assert.deepEqual(registryTimeouts, Array(8).fill(5_000));
});
