import { afterEach, describe, expect, it, vi } from "vitest";
import {
  AGENT_SESSIONS_PAGE,
  AGENT_USE_DEFAULT_DAYS,
  codeAgentSessions,
  codeAgentUse,
  codeSessionTimeline,
  TIMELINE_DEFAULT_HOURS,
  TIMELINE_PAGE,
} from "./agentUse";

// What the adoption report, session list and session timeline clients send.

function stubFetch(body: unknown) {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => new Response(JSON.stringify(body)));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

// The request's path and body, without the `consumer` every dashboard call carries.
function sent(fetchMock: ReturnType<typeof stubFetch>): { url: string; body: Record<string, unknown> } {
  const [url, init] = fetchMock.mock.calls[0];
  const { consumer: _, ...body } = JSON.parse(String(init?.body)) as Record<string, unknown>;
  return { url: String(url), body };
}

const REPORT = {
  summary: "acme/api, 28 days: no reads or searches checked by a code hook; 0 direct code calls.",
  scope: "repository",
  since: "2026-11-15",
  first_event: null,
  rows: [],
  totals: [],
  top_paths: [],
  sessions_visible: "own",
  empty_reason: "no_hook_events",
  notes: [],
  method: "Est. tokens saved (net): ...",
};

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("the adoption report client", () => {
  // Fails if a field is left out: the body names the tab's window, branch and client
  // explicitly rather than relying on the server's defaults.
  it("asks for one repository over the default window", async () => {
    const fetchMock = stubFetch(REPORT);
    expect(await codeAgentUse({ org: "acme", namespace: "code-api" })).toEqual(REPORT);
    expect(sent(fetchMock)).toEqual({
      url: expect.stringMatching(/\/v1\/code\.agent_use$/),
      body: { org: "acme", namespace: "code-api", branch: "", since_days: AGENT_USE_DEFAULT_DAYS, client: "" },
    });
  });

  // Fails if a filter is dropped: the report would cover every branch and client.
  it("sends a branch, a window and a client", async () => {
    const fetchMock = stubFetch(REPORT);
    await codeAgentUse({ org: "acme", namespace: "code-api", branch: "code-api-rel", since_days: 7, client: "codex" });
    expect(sent(fetchMock).body).toEqual({
      org: "acme",
      namespace: "code-api",
      branch: "code-api-rel",
      since_days: 7,
      client: "codex",
    });
  });
});

const SESSIONS = { sessions: [], next_cursor: "", visible: "own", empty_reason: "no_own_sessions" };

describe("the session list client", () => {
  // Fails if a field is left out: a missing since_days or limit would not be the tab's
  // window or page, and a missing namespace lets the server fill in its default.
  it("asks for page 1 of every readable repository over the default window", async () => {
    const fetchMock = stubFetch(SESSIONS);
    expect(await codeAgentSessions({ org: "acme" })).toEqual(SESSIONS);
    expect(sent(fetchMock)).toEqual({
      url: expect.stringMatching(/\/v1\/code\.agent_sessions$/),
      body: {
        org: "acme",
        namespace: "",
        branch: "",
        since_days: AGENT_USE_DEFAULT_DAYS,
        client: "",
        limit: AGENT_SESSIONS_PAGE,
        cursor: "",
      },
    });
  });

  // Fails if a filter or the cursor is dropped: page 2 would repeat page 1 or be refused.
  it("sends a repository, a branch, a window, a client and the next page's cursor", async () => {
    const fetchMock = stubFetch(SESSIONS);
    await codeAgentSessions({
      org: "acme",
      namespace: "code-api",
      branch: "code-api-rel",
      since_days: 7,
      client: "codex",
      cursor: "eyJ2IjoxfQ",
    });
    expect(sent(fetchMock).body).toEqual({
      org: "acme",
      namespace: "code-api",
      branch: "code-api-rel",
      since_days: 7,
      client: "codex",
      limit: AGENT_SESSIONS_PAGE,
      cursor: "eyJ2IjoxfQ",
    });
  });
});

const TIMELINE = {
  session_id: "sess-1",
  client: "claude-code",
  actor: "user:alice",
  own: true,
  first_ts: null,
  last_ts: null,
  steps: [],
  next_cursor: "",
  total_steps: 0,
  truncated: false,
  unattributed: [],
  compare: null,
  empty_reason: "no_such_session",
};

describe("the session timeline client", () => {
  // Fails if a field is left out: a missing since_hours or limit would not be the page's
  // window or size, and a run_id or client the server filled in would change the answer.
  it("asks for page 1 of one session over the default window", async () => {
    const fetchMock = stubFetch(TIMELINE);
    expect(await codeSessionTimeline({ org: "acme", session_id: "sess-1" })).toEqual(TIMELINE);
    expect(sent(fetchMock)).toEqual({
      url: expect.stringMatching(/\/v1\/code\.session_timeline$/),
      body: {
        org: "acme",
        session_id: "sess-1",
        run_id: "",
        client: "",
        since_hours: TIMELINE_DEFAULT_HOURS,
        compare_with: "",
        limit: TIMELINE_PAGE,
        cursor: "",
      },
    });
  });

  // Fails if the compare, the window or the cursor is dropped: page 2 would repeat page 1
  // or be refused, and the compare marks would be missing.
  it("sends a compared session, a window and the next page's cursor", async () => {
    const fetchMock = stubFetch(TIMELINE);
    await codeSessionTimeline({
      org: "acme",
      session_id: "sess-1",
      compare_with: "sess-2",
      since_hours: 48,
      cursor: "eyJ2IjoxfQ",
    });
    expect(sent(fetchMock).body).toEqual({
      org: "acme",
      session_id: "sess-1",
      run_id: "",
      client: "",
      since_hours: 48,
      compare_with: "sess-2",
      limit: TIMELINE_PAGE,
      cursor: "eyJ2IjoxfQ",
    });
  });
});
