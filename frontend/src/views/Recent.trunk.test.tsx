/** Memories on a repository's trunk code namespace: the review alone (list, filter, open),
 *  titled by the repository, with every other write of the page left out for a reader and a
 *  maintainer alike, and the `stage` and `tag` address keys a review link sets. */
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryListEntry, MyNamespaceEntry } from "../api";
import type { CodeRepoSummary } from "../api/code";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { sharedCodeRepos } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { Recent } from "./Recent";

vi.mock("../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(),
}));

const NS = "code-shop";
const BRANCH = "code-shop-b1";
const TAG = "source-kind:pr_description";
const ROWS = [
  { org: "acme", namespace: NS, repo: "github.com/acme/shop", branch: "main", primary_namespace: NS },
  { org: "acme", namespace: BRANCH, repo: "github.com/acme/shop", branch: "b1", primary_namespace: NS },
] as CodeRepoSummary[];
const ROW: MemoryListEntry = {
  memory_key: "decision/retry-budget",
  memory_type: "decision",
  confidence: 1,
  version: 1,
  created_at: "2026-12-01T09:00:00Z",
  expires_at: null,
  pinned: false,
  tags: [TAG],
  agent: "pr-reader",
  value: "Retries stay under the client's budget.",
  stage: "undecided",
};
const EMPTY = {
  rows: [],
  entries: [],
  results: {},
  missing: [],
  total: 0,
  today: 0,
  truncated: false,
  next_cursor: null,
};

/** Every POST /v1/{op}, with its body. */
let posts: { op: string; body: Record<string, unknown> }[] = [];
let listed: MemoryListEntry[] = [];

function seed(role: MyNamespaceEntry["role"], namespace = NS) {
  useStore.setState({
    authed: true,
    whoami: { authenticated: true, subject: "maya", org: "acme", roles: [], namespaces: [NS, BRANCH] },
    myNamespaces: [NS, BRANCH].map((n) => ({
      namespace: n,
      role,
      status: "active",
      visibility: "private",
      description: "",
      joined_at: null,
      is_new: false,
      kind: "code",
    })),
    identity: { org: "acme", namespace, agent: "loom-ui" },
    view: "memories",
    inspectedMemoryKey: null,
    memoryTagFilter: null,
  });
}

const lists = () => posts.filter((p) => p.op === "memory.list" && !p.body.include_tombstoned);
const toolbar = () => screen.getByLabelText("Search and filters");
// Click UI's Select items carry no option role; they are addressed by value.
const item = (value: string) => document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`);
const WAIT = { timeout: 5000 };

beforeEach(() => {
  posts = [];
  listed = [];
  localStorage.clear();
  resetNamespaceRoleCache();
  vi.mocked(sharedCodeRepos).mockResolvedValue(ROWS);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input instanceof Request ? input.url : input).replace(/^https?:\/\/[^/]+/, "");
      const op = path.slice("/v1/".length).split("?")[0];
      if (init?.method === "POST") posts.push({ op, body: JSON.parse(String(init.body ?? "{}")) });
      const body = op === "memory.list" ? { ...EMPTY, entries: listed, total: listed.length } : EMPTY;
      return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
    }),
  );
  // Wide: the header's Insights and Expire by filter are drawn off a phone only.
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: /min-width/.test(query),
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
  history.replaceState(null, "", "/");
  useStore.setState({ whoami: null, myNamespaces: null, identity: null, memoryTagFilter: null });
});

describe("Memories on a trunk", () => {
  // Fails if a trunk shows "is a repository index" before code.repos says it is one, or the
  // page reads memories before it knows.
  it("while code.repos loads, the page shows Loading memories and reads no memory", async () => {
    let answer: (rows: CodeRepoSummary[]) => void = () => {};
    vi.mocked(sharedCodeRepos).mockReturnValue(new Promise((resolve) => (answer = resolve)));
    seed("viewer");
    render(<Recent />);
    expect(await screen.findByText("Loading memories")).toBeInTheDocument();
    expect(screen.queryByText(/is a repository index/)).toBeNull();
    expect(lists()).toEqual([]);
    await act(async () => answer(ROWS));
    expect(await screen.findByRole("heading", { level: 1, name: "Memories in acme/shop" }, WAIT)).toBeInTheDocument();
    expect(screen.queryByText(/is a repository index/)).toBeNull();
  });

  // Fails if a branch namespace, which the server does not serve as a trunk, opens the page.
  it("a branch namespace keeps the repository-index page and reads no memory", async () => {
    seed("viewer", BRANCH);
    render(<Recent />);
    expect(await screen.findByText(`${BRANCH} is a repository index`, {}, WAIT)).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: /Memories in/ })).toBeNull();
    expect(lists()).toEqual([]);
  });

  // Fails if a review link opens on every live row, or on a filter the page does not show.
  it("stage=proposed selects Status Undecided and tag= sets the tag filter", async () => {
    history.replaceState(null, "", `/memories?namespace=${NS}&stage=proposed&tag=${encodeURIComponent(TAG)}`);
    seed("viewer");
    render(<Recent />);
    await waitFor(() => expect(lists().length).toBeGreaterThan(0), WAIT);
    for (const { body } of lists()) {
      expect(body.tags).toEqual([TAG]);
      expect(body.undecided_only).toBe(true);
      expect(body).not.toHaveProperty("memory_type");
    }
    expect(within(toolbar()).getByRole("button", { name: "Status" })).toHaveTextContent("Undecided");
    expect(screen.getByLabelText("Search memories")).toHaveValue(`tag:${TAG}`);
  });

  // Fails if a reload brings back a Status or a tag the person took off.
  it("changing Status or removing the tag token rewrites the address", async () => {
    history.replaceState(null, "", `/memories?namespace=${NS}&stage=proposed&tag=${encodeURIComponent(TAG)}`);
    seed("viewer");
    render(<Recent />);
    await waitFor(() => expect(lists().length).toBeGreaterThan(0), WAIT);
    await userEvent.click(within(toolbar()).getByRole("button", { name: "Status" }));
    await waitFor(() => expect(item("live")).not.toBeNull());
    await userEvent.click(item("live") as HTMLElement);
    await waitFor(() => expect(new URLSearchParams(location.search).get("stage")).toBeNull());
    expect(new URLSearchParams(location.search).get("tag")).toBe(TAG);
    await userEvent.clear(screen.getByLabelText("Search memories"));
    await waitFor(() => expect(new URLSearchParams(location.search).get("tag")).toBeNull());
    expect(new URLSearchParams(location.search).get("namespace")).toBe(NS);
  });

  // Fails if Back to an address without the link's keys keeps the link's Status and tag,
  // which a reload of that address would not show.
  it("Back from a review link to the page without one puts Status and the search back", async () => {
    history.replaceState(null, "", `/memories?namespace=${NS}`);
    seed("viewer");
    render(<Recent />);
    await waitFor(() => expect(lists().length).toBeGreaterThan(0), WAIT);
    const status = () => within(toolbar()).getByRole("button", { name: "Status" });
    act(() => useStore.getState().navigate("memories", { query: { stage: "proposed", tag: TAG } }));
    await waitFor(() => expect(status()).toHaveTextContent("Undecided"));
    expect(screen.getByLabelText("Search memories")).toHaveValue(`tag:${TAG}`);
    history.back();
    await waitFor(() => expect(status()).toHaveTextContent("Live"));
    expect(screen.getByLabelText("Search memories")).toHaveValue("");
    expect(new URLSearchParams(location.search).get("stage")).toBeNull();
    expect(new URLSearchParams(location.search).get("tag")).toBeNull();
    // Forward follows the link again.
    history.forward();
    await waitFor(() => expect(status()).toHaveTextContent("Undecided"));
    expect(screen.getByLabelText("Search memories")).toHaveValue(`tag:${TAG}`);
  });

  // Fails if the page follows its own address writes: the second of two quick toggles would
  // read the `stage` the first one left, and Status would flip back and forth.
  it("two quick toggles of the undecided chip end on Undecided, with stage=proposed", async () => {
    listed = [ROW];
    history.replaceState(null, "", `/memories?namespace=${NS}&stage=proposed`);
    seed("viewer");
    render(<Recent />);
    await screen.findByRole("button", { name: "Filter by Undecided" }, WAIT);
    await waitFor(() => expect(lists().length).toBeGreaterThan(0), WAIT);
    // The page at rest, then no render between the two: the read for Live has not answered.
    await act(async () => {
      await new Promise((r) => setTimeout(r, 100));
    });
    fireEvent.click(screen.getByRole("button", { name: "Filter by Undecided" }));
    fireEvent.click(screen.getByRole("button", { name: "Filter by Undecided" }));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 300));
    });
    expect(within(toolbar()).getByRole("button", { name: "Status" })).toHaveTextContent("Undecided");
    expect(new URLSearchParams(location.search).get("stage")).toBe("proposed");
  });

  it("header names the repository on a trunk", async () => {
    seed("viewer");
    render(<Recent />);
    expect(await screen.findByRole("heading", { level: 1, name: "Memories in acme/shop" }, WAIT)).toBeInTheDocument();
  });

  for (const role of ["viewer", "admin"] as const) {
    it(`on a trunk Add memory, Expire by filter, the selection bar, Insights and the memory tabs are absent (${role})`, async () => {
      listed = [ROW];
      seed(role);
      const { container } = render(<Recent />);
      expect(await screen.findByText(ROW.memory_key, {}, WAIT)).toBeInTheDocument();
      expect(screen.getByRole("heading", { level: 1, name: "Memories in acme/shop" })).toBeInTheDocument();
      for (const name of ["Add memory", "Expire by filter", "Insights"])
        expect(screen.queryByRole("button", { name })).toBeNull();
      expect(screen.queryByRole("checkbox", { name: `Select ${ROW.memory_key}` })).toBeNull();
      expect(screen.queryByRole("tablist", { name: "Memory section" })).toBeNull();
      expect(screen.queryByText(/Getting started/)).toBeNull();
      expect(await axeViolations(container)).toEqual([]);
    });

    it(`an empty trunk shows the trunk copy for reader and maintainer (${role})`, async () => {
      seed(role);
      render(<Recent />);
      const title = await screen.findByRole("heading", { name: "No memories in acme/shop yet" }, WAIT);
      const state = title.parentElement as HTMLElement;
      expect(
        within(state).getByText(
          "File rules and team decisions that agents save for this repository appear here, and, when a maintainer turns on Read decisions from merged PR descriptions, the decisions those PRs state.",
        ),
      ).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Add memory" })).toBeNull();
      expect(screen.queryByRole("button", { name: "See who the admins are" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Connect an agent" })).toBeNull();
      expect(screen.queryByText(/Ask an admin for writer/)).toBeNull();
      expect(screen.queryByRole("heading", { name: "No memories yet" })).toBeNull();
    });
  }
});
