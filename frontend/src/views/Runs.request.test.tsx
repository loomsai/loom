import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  type Coverage,
  getRequestServed,
  listRunsPage,
  type RunRelianceItem,
  type RunRelianceResponse,
  type RunRow,
} from "../api";
import { useStore } from "../lib/state";
import { Runs } from "./Runs";

// What one request served is the page's address: `?request=<id>` draws the request's chip
// and its panel over the list of runs, which it does not filter. Removing the chip drops
// the key, and a search that found no run can be looked for as a request id.

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listRunsPage: vi.fn(async () => ({ runs: [listed], total: 1, paged: true })),
    getRun: vi.fn(async () => ({ found: false, run: null })),
    getRunReliance: vi.fn(async () => ({ found: true, items: [], truncated: false })),
    getRequestServed: vi.fn(),
    listMine: vi.fn(async () => []),
    isAuthDisabled: () => false,
  };
});
vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const listed: RunRow = {
  run_id: "r-listed",
  agent: "claude-code",
  user_id: "-",
  session_id: "s-1",
  goal: "fix the thing",
  user_request: "",
  expected_outcome: "",
  environment: "",
  model: "",
  consumer: "",
  status: "completed",
  started_at: "2026-09-21T17:00:00Z",
  completed_at: "2026-09-21T17:01:30Z",
  duration_ms: 90_000,
  final_response: "",
  confidence: 0,
  memories_used: ["fact_a"],
  memories_written: [],
  metadata: {},
  budget_usd: 0,
  budget_seconds: 0,
  grade: "",
  grade_source: "",
  grade_reason: "",
  graded_at: "",
};

const COVERAGE: Coverage = {
  clock: "record",
  known_as_of: "2026-09-21T17:00:00Z",
  namespace: "ns",
  complete: true,
  gaps: [],
  summary: "Receipts of the request as recorded now in namespace ns: complete.",
};

const item = (over: Partial<RunRelianceItem> = {}): RunRelianceItem => ({
  kind: "memory",
  key: "deploy/window",
  state: "returned",
  revisions: [{ versions: ["1796308329123456789"] }],
  last_served_at: "2026-09-21T17:00:30Z",
  ...over,
});

const served = (items: RunRelianceItem[], over: Partial<RunRelianceResponse> = {}): RunRelianceResponse => ({
  found: true,
  items,
  truncated: false,
  coverage: COVERAGE,
  ...over,
});

const SCOPE = { org: "dev", namespace: "ns" };
const HOME = "/runs?namespace=ns&runs_tab=history";
const ID = "req-0123456789";
const address = () => window.location.pathname + window.location.search;
const NOTHING = "This request served nothing that was recorded.";
const LOOK = "Look for a request with this id";

function show(at: string) {
  window.history.replaceState(null, "", at);
  // The page's search field is found under `main`, as the app lays it out.
  return render(
    <main>
      <Runs />
    </main>,
  );
}

const search = () => screen.getByRole("textbox", { name: "Search runs" });
const heading = () => screen.findByRole("heading", { name: "Served by request req-0123…" });

describe("Runs shows what the request its address names served", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listRunsPage).mockImplementation(async () => ({ runs: [listed], total: 1, paged: true }));
    vi.mocked(getRequestServed).mockImplementation(async () => served([item()]));
    useStore.setState({
      authed: true,
      whoami: null,
      identity: { ...SCOPE, agent: "loom-ui" },
      deniedNamespace: null,
      view: "runs",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ identity: null });
  });

  // Fails when the address's request draws nothing, when the panel waits for the list, or
  // when the request filters the runs: the list is read as it is without the key.
  it("a request in the address draws its chip and the loading panel, and the list of runs stays", async () => {
    vi.mocked(getRequestServed).mockImplementation(() => new Promise(() => {}));
    show(`${HOME}&request=${ID}`);
    expect(await heading()).toBeInTheDocument();
    expect(await screen.findByText("Loading what this request served")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Remove Request req-0123…" })).toBeInTheDocument();
    // The whole id stands under the heading.
    expect(screen.getByText(ID)).toBeInTheDocument();
    await screen.findByRole("button", { name: "fix the thing" });
    expect(vi.mocked(getRequestServed).mock.calls[0]).toEqual([SCOPE, ID, false]);
    const opts = vi.mocked(listRunsPage).mock.calls.at(-1)?.[1];
    expect(opts).toMatchObject({ servedKey: "", memoryActivity: "with" });
    expect(address()).toBe(`${HOME}&request=${ID}`);
  });

  // Fails when a request with no receipt here is drawn as a run that was not found, or
  // without what the answer covers.
  it("a request that served nothing says so, with the server's coverage line", async () => {
    vi.mocked(getRequestServed).mockImplementation(async () => served([], { found: false }));
    show(`${HOME}&request=${ID}`);
    expect(await screen.findByText(NOTHING)).toBeInTheDocument();
    expect(screen.getByText(COVERAGE.summary)).toBeInTheDocument();
    expect(screen.queryByText("This run was not found in this namespace.")).toBeNull();
    // A request that answers found with no item reads the same.
    cleanup();
    vi.mocked(getRequestServed).mockImplementation(async () => served([]));
    show(`${HOME}&request=${ID}`);
    expect(await screen.findByText(NOTHING)).toBeInTheDocument();
  });

  // Fails when a failed read is drawn as a request that served nothing, when Retry does not
  // read again, or when the focus is left on the page once the button is gone.
  it("a failed read says the request could not be read; Retry reads again and focus is on the panel's heading", async () => {
    vi.mocked(getRequestServed).mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    show(`${HOME}&request=${ID}`);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("The request could not be read.");
    expect(screen.queryByText(NOTHING)).toBeNull();
    expect(screen.queryByRole("button", { name: "Read this namespace alone" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("table", { name: "Served by request req-0123…" })).toBeInTheDocument();
    expect(vi.mocked(getRequestServed)).toHaveBeenCalledTimes(2);
    expect(await heading()).toHaveFocus();
  });

  // Fails when the table keeps a run's name, or the rows are not the request's items.
  it("a request's items are a table named by the request", async () => {
    vi.mocked(getRequestServed).mockImplementation(async () =>
      served([item(), item({ kind: "document", key: "docs://runbook", revisions: [{ versions: ["3"] }] })]),
    );
    show(`${HOME}&request=${ID}`);
    const table = await screen.findByRole("table", { name: "Served by request req-0123…" });
    expect(within(table).getByRole("button", { name: "deploy/window" })).toBeInTheDocument();
    expect(within(table).getByRole("button", { name: "docs://runbook" })).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "What this run read" })).toBeNull();
  });

  // Fails when the chip leaves the key in the address, the panel on the page, or the focus
  // on the page once its button is gone.
  it("removing the chip drops the request from the address, removes the panel and focuses the search field", async () => {
    show(`${HOME}&request=${ID}`);
    await heading();
    await userEvent.click(screen.getByRole("button", { name: "Remove Request req-0123…" }));
    await waitFor(() => expect(screen.queryByRole("heading", { name: "Served by request req-0123…" })).toBeNull());
    expect(address()).toBe(HOME);
    expect(search()).toHaveFocus();
    // The list stays: the request filtered nothing.
    expect(screen.getByRole("button", { name: "fix the thing" })).toBeInTheDocument();
  });

  // Fails when the word is not offered as a request id, when the press leaves it in the
  // search or drops the status filter, or when the focus stays on the page.
  it("an empty search of one word offers to look for a request; the press moves the word into the address, empties the search, keeps the status filter and focuses the panel's heading", async () => {
    vi.mocked(listRunsPage).mockImplementation(async (_id, opts) => ({
      runs: opts?.q ? [] : [listed],
      total: opts?.q ? 0 : 1,
      paged: true,
    }));
    show(HOME);
    await screen.findByRole("button", { name: "fix the thing" });
    await userEvent.click(screen.getByRole("button", { name: "Failed" }));
    await userEvent.type(search(), ID);
    await userEvent.click(await screen.findByRole("button", { name: LOOK }));
    expect(await heading()).toHaveFocus();
    expect(address()).toBe(`${HOME}&request=${ID}`);
    expect(search()).toHaveValue("");
    expect(vi.mocked(getRequestServed).mock.calls[0]).toEqual([SCOPE, ID, false]);
    await waitFor(() => expect(vi.mocked(listRunsPage).mock.calls.at(-1)?.[1]).toMatchObject({ q: "" }));
    expect(vi.mocked(listRunsPage).mock.calls.at(-1)?.[1]).toMatchObject({ status: "failed" });
    expect(screen.queryByRole("button", { name: LOOK })).toBeNull();
  });

  // Fails when words that cannot be one id are offered as one.
  it("a search of two words offers none", async () => {
    vi.mocked(listRunsPage).mockImplementation(async (_id, opts) => ({
      runs: opts?.q ? [] : [listed],
      total: opts?.q ? 0 : 1,
      paged: true,
    }));
    show(HOME);
    await screen.findByRole("button", { name: "fix the thing" });
    await userEvent.type(search(), "two words");
    expect(await screen.findByRole("button", { name: "Clear filters" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: LOOK })).toBeNull();
  });

  // Fails when the empty state of a filter alone, which has no word to look for, offers one.
  it("a status filter with no search offers none", async () => {
    vi.mocked(listRunsPage).mockImplementation(async (_id, opts) => ({
      runs: opts?.status ? [] : [listed],
      total: opts?.status ? 0 : 1,
      paged: true,
    }));
    show(HOME);
    await screen.findByRole("button", { name: "fix the thing" });
    await userEvent.click(screen.getByRole("button", { name: "Failed" }));
    expect(await screen.findByRole("button", { name: "Clear filters" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: LOOK })).toBeNull();
  });

  // Fails when a value of spaces is sent as a request id, which the op refuses.
  it("a request that is only spaces draws no chip and reads nothing", async () => {
    show(`${HOME}&request=%20%20`);
    await screen.findByRole("button", { name: "fix the thing" });
    expect(screen.queryByRole("button", { name: /^Remove Request/ })).toBeNull();
    expect(screen.queryByRole("heading", { name: /^Served by request/ })).toBeNull();
    expect(vi.mocked(getRequestServed)).not.toHaveBeenCalled();
  });

  // Fails when the request of the namespace left is asked of the one switched to.
  it("a namespace switch drops the request", async () => {
    show(`${HOME}&request=${ID}`);
    await heading();
    act(() => useStore.getState().setIdentity({ org: "dev", namespace: "other", agent: "loom-ui" }));
    await waitFor(() => expect(screen.queryByRole("heading", { name: "Served by request req-0123…" })).toBeNull());
    expect(address()).toBe("/runs?namespace=other&runs_tab=history");
    expect(vi.mocked(getRequestServed).mock.calls.every(([id]) => id.namespace === "ns")).toBe(true);
  });
});
