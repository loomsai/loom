import { cleanup, fireEvent, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, SearchHit, WhoAmI } from "../api";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { RecallLab } from "./RecallLab";

// "Report missing knowledge…" on the Recall page: a search that abstained or found nothing
// offers it, and the report names that search by the id of its response and its verdict.

const searchMemory = vi.fn();
const listMemories = vi.fn();
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    searchMemory: (...args: unknown[]) => searchMemory(...args),
    listMemories: (...args: unknown[]) => listMemories(...args),
    listSearchTraceLog: vi.fn(async () => ({ rows: [] })),
    isAuthDisabled: () => false,
  };
});
vi.mock("../lib/sharedReads", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/sharedReads")>();
  return { ...actual, sharedMine: vi.fn(async () => []) };
});

const REQUEST_ID = "5f0c2a1e-7b3d-4e9a-8c61-0d2f4a6b8c1e";
// A memory version is a nanosecond timestamp, above 2^53: a number would round it.
const VERSION = "1796308329123456789";
const ENTRY = "Report missing knowledge…";
const ABSTAINED = { abstain: true, abstain_code: "below_threshold", retrieval_risk: "abstain", term_leg: "empty" };

const hit = (key: string): SearchHit => ({
  memory_key: key,
  memory_type: "semantic",
  content_excerpt: `excerpt of ${key}`,
  distance: 0.8,
  similarity: 0.2,
  rank_score: 0.2,
  confidence: 1,
  version_text: VERSION,
});

/** The search answers `body`, under the response header `requestId` when one is given. */
function answers(body: Record<string, unknown>, requestId = REQUEST_ID) {
  searchMemory.mockImplementation(async (_id: unknown, _q: unknown, opts: { onRequestId?: (id: string) => void }) => {
    opts.onRequestId?.(requestId);
    return { results: [], embedding_model: "m", ...body };
  });
}

const whoami = (role: string): WhoAmI => ({
  authenticated: true,
  subject: "ada@example.com",
  org: "dev",
  roles: [role],
  namespaces: ["ns"],
});
const member = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "ns",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

/** The bodies of the reports the page filed. */
let filed: Record<string, unknown>[] = [];

function ask(text = "refund policy") {
  fireEvent.change(screen.getByLabelText("Recall query"), { target: { value: text } });
}

/** Open the dialog from the entry, say what is missing and file it. */
async function report(words: string) {
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: ENTRY }));
  await screen.findByRole("dialog", { name: "Report missing knowledge" });
  await user.click(await screen.findByLabelText("What is missing (required)"));
  await user.paste(words);
  await user.click(await screen.findByRole("button", { name: "File report" }));
  expect(await screen.findByText("Problem report filed")).toBeVisible();
}

describe("Recall Lab: reporting missing knowledge", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    filed = [];
    resetNamespaceRoleCache();
    window.history.replaceState(null, "", "/recall");
    listMemories.mockResolvedValue({ entries: [], total: 0, today: 0, truncated: false });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        if (!String(url).endsWith("/v1/knowledge.reports.submit")) throw new Error(`the page sent ${url}`);
        const { consumer: _every, ...body } = JSON.parse(String(init?.body));
        filed.push(body);
        return Response.json({ report_id: "rep-1", state: "open", version: 1 });
      }),
    );
    useStore.setState({
      authed: true,
      whoami: whoami("WRITER"),
      identity: { org: "dev", namespace: "ns", agent: "loom-ui" },
      myNamespaces: [member("writer")],
      view: "recall",
      recallRunFilter: null,
      inspectedMemoryKey: null,
    });
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    window.history.replaceState(null, "", "/");
    useStore.setState({ whoami: null, identity: null, myNamespaces: null, inspectedMemoryKey: null });
  });

  // Fails when a search that found nothing offers no report, or the report lacks the id of
  // the search's response or its verdict, names a target, or carries the query.
  it("files a report of a search that found nothing, with its request id and verdict", async () => {
    answers({ abstain: true, abstain_code: "no_match", retrieval_risk: "abstain", term_leg: "empty" });
    render(<RecallLab />);
    ask("zebra crossing");
    expect(await screen.findByText("No candidates")).toBeVisible();
    await report("No page on the refund policy of the annual plan.");
    expect(filed).toEqual([
      {
        org: "dev",
        namespace: "ns",
        kind: "missing",
        problem: "No page on the refund policy of the annual plan.",
        search: {
          request_id: REQUEST_ID,
          op: "memory.search",
          abstain_code: "no_match",
          term_leg: "empty",
          retrieval_risk: "abstain",
          degraded: [],
          hits: [],
        },
      },
    ]);
    // The words searched for are in no field of it.
    expect(JSON.stringify(filed)).not.toContain("zebra");
  });

  // Fails when an abstained search offers no report, or its hits lose their version text.
  it("files a report of a search that abstained, with the memories it served", async () => {
    answers({ ...ABSTAINED, results: [hit("refunds/monthly")], degraded: ["rerank: input_order_kept (ReadTimeout)"] });
    render(<RecallLab />);
    ask();
    expect(await screen.findByText(/the search abstained on this query/)).toBeVisible();
    await report("No refund policy for the annual plan.");
    expect(filed).toHaveLength(1);
    expect(filed[0].search).toEqual({
      request_id: REQUEST_ID,
      op: "memory.search",
      abstain_code: "below_threshold",
      term_leg: "empty",
      retrieval_risk: "abstain",
      degraded: ["rerank: input_order_kept (ReadTimeout)"],
      hits: [{ kind: "memory", key: "refunds/monthly", version: VERSION }],
    });
  });

  // Fails when the id of the search on screen is not shown, or its link opens another page,
  // another namespace or another request; a search with no id has no line.
  it("the request id links to what the request served", async () => {
    answers({ results: [hit("refunds/monthly")], retrieval_risk: "low" });
    render(<RecallLab />);
    ask();
    await screen.findByRole("table", { name: "Recall scores" });
    expect(screen.getByText(REQUEST_ID)).toHaveClass("font-mono");
    const link = screen.getByRole("link", { name: "What this request served" });
    const to = new URL(link.getAttribute("href") ?? "", window.location.origin);
    expect(to.pathname).toBe("/runs");
    expect(Object.fromEntries(to.searchParams)).toEqual({ namespace: "ns", request: REQUEST_ID });
    cleanup();

    answers({ results: [hit("refunds/monthly")], retrieval_risk: "low" }, "");
    render(<RecallLab />);
    ask();
    await screen.findByRole("table", { name: "Recall scores" });
    expect(screen.queryByRole("link", { name: "What this request served" })).toBeNull();
    cleanup();

    // A search that found no row draws no line: the report entry is the way on there.
    answers({ abstain: true, abstain_code: "no_match" });
    render(<RecallLab />);
    ask();
    expect(await screen.findByText("No candidates")).toBeVisible();
    expect(screen.queryByRole("link", { name: "What this request served" })).toBeNull();
    cleanup();

    // An abstained search holds its rows back: the line comes with them, not before.
    answers({ ...ABSTAINED, results: [hit("refunds/monthly")] });
    render(<RecallLab />);
    ask();
    expect(await screen.findByText(/the search abstained on this query/)).toBeVisible();
    expect(screen.queryByRole("link", { name: "What this request served" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show 1 anyway" }));
    await screen.findByRole("table", { name: "Recall scores" });
    expect(screen.getByRole("link", { name: "What this request served" })).toBeVisible();
  });

  // Fails when a search with a usable answer offers a report, or one is offered with no
  // request id to name.
  it("offers no report under a usable answer, and none without a request id", async () => {
    answers({ results: [hit("refunds/monthly")], retrieval_risk: "low" });
    render(<RecallLab />);
    ask();
    await screen.findByRole("table", { name: "Recall scores" });
    expect(screen.queryByRole("button", { name: ENTRY })).toBeNull();
    cleanup();

    answers({ abstain: true, abstain_code: "no_match" }, "");
    render(<RecallLab />);
    ask();
    expect(await screen.findByText("No candidates")).toBeVisible();
    expect(screen.queryByRole("button", { name: ENTRY })).toBeNull();
  });
});
