/** After a cap save the Usage page shows the server's budget for the namespace it is on:
 *  a removed cap reads the global one, and a save that lands after a namespace switch
 *  leaves the new namespace's bar alone. */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../../api";
import type { BudgetStatus, CostRow, NamespaceInfo } from "../../api";
import { ApiError } from "../../lib/errors";
import { useStore } from "../../lib/state";
import { invalidateShared } from "../../lib/sharedReads";
import { Spending } from "./Spending";
import { COST_CAP_EFFECT } from "../../lib/costCap";

vi.mock("../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api")>();
  return {
    ...actual,
    listCostRollup: vi.fn(async () => ({ rows: [], total_ops: 0 })),
    getOrgBudgetStatus: vi.fn(),
    getBudgetStatus: vi.fn(),
    getNamespace: vi.fn(),
    reregisterNamespace: vi.fn(),
    listMine: vi.fn(async () => []),
    getAgentSpend: vi.fn(async () => ({ rows: [], total_cost_usd: 0, total_turns: 0, unpriced_turns: 0 })),
    listConnectedAgents: vi.fn(async () => ({ rows: [] })),
  };
});

function deferred<T>() {
  let resolve: (v: T) => void = () => undefined;
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

const budget = (namespace: string, spent: number, cap: number, source: BudgetStatus["cap_source"]): BudgetStatus => ({
  namespace,
  spent_24h_usd: spent,
  cap_usd: cap,
  cap_source: source,
  over_cap: false,
  pct_of_cap: spent / cap,
});

const nsRow = (namespace: string): NamespaceInfo => ({
  namespace,
  owner_email: "me@example.com",
  description: "",
  tags: [],
  active: true,
  daily_cost_cap_usd: 5,
  consolidation_enabled: false,
  conflict_threshold: null,
  created_at: "",
  updated_at: "",
});

const setNamespace = (namespace: string) =>
  useStore.setState({ identity: { org: "dev", namespace, agent: "loom-ui" } });

async function saveCap(value: string) {
  fireEvent.click(await screen.findByRole("button", { name: /Edit cap/ }));
  fireEvent.change(screen.getByLabelText("Daily cost cap in dollars"), { target: { value } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
}

beforeEach(() => {
  invalidateShared();
  // Auth off: the operator is the namespace admin, so the cap editor shows.
  useStore.setState({ whoami: { authenticated: false }, myNamespaces: null });
  setNamespace("team-a");
  vi.mocked(api.getOrgBudgetStatus).mockResolvedValue(budget("", 0, 1, "global"));
  vi.mocked(api.getNamespace).mockImplementation(async ({ namespace }) => nsRow(namespace));
});

afterEach(() => {
  cleanup();
  vi.mocked(api.getBudgetStatus).mockReset();
  vi.mocked(api.reregisterNamespace).mockReset();
});

describe("Spending budget cap editor", () => {
  it("shows withheld spend without a fabricated zero or a numeric progress bar", async () => {
    vi.mocked(api.getBudgetStatus).mockResolvedValue({
      ...budget("team-a", 1, 2, "namespace"),
      spent_24h_usd: null,
      pct_of_cap: null,
      over_cap: true,
    });
    vi.mocked(api.getOrgBudgetStatus).mockResolvedValue({
      ...budget("", 1, 2, "org"),
      spent_24h_usd: null,
      pct_of_cap: null,
    });
    render(<Spending />);
    expect(await screen.findByText("Spend withheld / $2.00 (namespace)")).toBeInTheDocument();
    expect(screen.getByText("Daily cost cap reached for this namespace")).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(screen.queryByText("Org-wide 24h spend")).toBeNull();
    expect(screen.queryByText("$0.0000 / $2.00 (namespace)")).toBeNull();
  });

  it("with no namespace picked reads no namespace's row or cap and offers no cap to edit", async () => {
    setNamespace("");
    vi.mocked(api.getNamespace).mockClear();
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("", 0.5, 5, "global"));
    vi.mocked(api.getOrgBudgetStatus).mockResolvedValue(budget("", 0.5, 5, "global"));
    render(<Spending />);
    expect(await screen.findByText("Org-wide 24h spend")).toBeInTheDocument();
    expect(api.getNamespace).not.toHaveBeenCalled();
    expect(api.getBudgetStatus).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: /Edit cap/ })).toBeNull();
  });

  it("re-reads the budget after removing a cap and shows the global cap", async () => {
    vi.mocked(api.getBudgetStatus)
      .mockResolvedValueOnce(budget("team-a", 0.5, 5, "namespace"))
      .mockResolvedValueOnce(budget("team-a", 0.5, 2, "global"));
    vi.mocked(api.reregisterNamespace).mockResolvedValue({ registered: true, namespace: "team-a", updated_at: "" });
    render(<Spending />);
    expect(await screen.findByText("$0.5000 / $5.00 (namespace)")).toBeInTheDocument();

    await saveCap("0");

    expect(await screen.findByText("$0.5000 / $2.00 (global)")).toBeInTheDocument();
    expect(screen.queryByText("$0.5000 / $5.00 (global)")).toBeNull();
    expect(api.reregisterNamespace).toHaveBeenCalledWith({ org: "dev", namespace: "team-a" }, nsRow("team-a"), {
      daily_cost_cap_usd: 0,
    });
    // The shared cache was dropped, so the second read reached the server.
    expect(api.getBudgetStatus).toHaveBeenCalledTimes(2);
  });

  it("a save that resolves after a namespace switch leaves the new namespace's budget", async () => {
    vi.mocked(api.getBudgetStatus).mockImplementation(async ({ namespace }) =>
      namespace === "team-a" ? budget("team-a", 0.1, 1, "namespace") : budget("team-b", 0.2, 7, "namespace"),
    );
    const write = deferred<Awaited<ReturnType<typeof api.reregisterNamespace>>>();
    vi.mocked(api.reregisterNamespace).mockReturnValue(write.promise);
    render(<Spending />);
    expect(await screen.findByText("$0.1000 / $1.00 (namespace)")).toBeInTheDocument();

    await saveCap("3");
    await waitFor(() => expect(api.reregisterNamespace).toHaveBeenCalled());
    act(() => setNamespace("team-b"));
    expect(await screen.findByText("$0.2000 / $7.00 (namespace)")).toBeInTheDocument();

    await act(async () => write.resolve({ registered: true, namespace: "team-a", updated_at: "" }));

    expect(await screen.findByText("$0.2000 / $7.00 (namespace)")).toBeInTheDocument();
    expect(screen.queryByText(/\$3\.00/)).toBeNull();
    expect(screen.queryByText("$0.1000 / $1.00 (namespace)")).toBeNull();
    expect(api.reregisterNamespace).toHaveBeenCalledWith({ org: "dev", namespace: "team-a" }, nsRow("team-a"), {
      daily_cost_cap_usd: 3,
    });
  });
});

describe("Spending cap editor on a restricted namespace", () => {
  // A token that names the namespace and carries ADMIN, but whose direct grant is VIEWER: it
  // reads the restricted row, and namespace.register refuses it.
  const namedAdmin = {
    authenticated: true,
    subject: "a@example.com",
    org: "dev",
    namespaces: ["team-a"],
    roles: ["ADMIN"],
  };
  const viewerGrant = {
    namespace: "team-a",
    role: "viewer" as const,
    visibility: "private" as const,
    description: "",
    joined_at: null,
    is_new: false,
  };

  it("shows Edit cap unavailable to an admin claim namespace.register would refuse, and says why", async () => {
    useStore.setState({ whoami: namedAdmin, myNamespaces: [viewerGrant] });
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0.1, 1, "namespace"));
    vi.mocked(api.getNamespace).mockResolvedValue({ ...nsRow("team-a"), classification: "restricted" });
    render(<Spending />);
    expect(await screen.findByText("$0.1000 / $1.00 (namespace)")).toBeInTheDocument();
    await waitFor(() => expect(api.getNamespace).toHaveBeenCalled());
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /Edit cap/ })).toHaveAccessibleDescription(
        "Changing its cap needs a direct admin grant on team-a.",
      ),
    );
    expect(screen.getByRole("button", { name: /Edit cap/ })).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(screen.getByRole("button", { name: /Edit cap/ }));
    expect(screen.queryByRole("spinbutton")).toBeNull();
  });

  it("leaves a restricted namespace's cap to the server for a scoped token holding the direct grant", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "a@example.com", org: "dev", roles: [], namespaces: ["team-a"] },
      myNamespaces: [{ ...viewerGrant, role: "admin" as never }],
    });
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0.1, 1, "namespace"));
    vi.mocked(api.getNamespace).mockResolvedValue({ ...nsRow("team-a"), classification: "restricted" });
    render(<Spending />);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /Edit cap/ })).toHaveAccessibleDescription(
        "The server decides this token's access to team-a; it does not show here.",
      ),
    );
  });

  it("says the grants are loading on a restricted namespace for an admin claim whose list_mine is unread", async () => {
    vi.mocked(api.listMine).mockImplementation(() => new Promise<never>(() => {}));
    useStore.setState({ whoami: namedAdmin, myNamespaces: null });
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0.1, 1, "namespace"));
    vi.mocked(api.getNamespace).mockResolvedValue({ ...nsRow("team-a"), classification: "restricted" });
    render(<Spending />);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /Edit cap/ })).toHaveAccessibleDescription(
        "Your role on this namespace is still loading.",
      ),
    );
    await userEvent.click(screen.getByRole("button", { name: /Edit cap/ }));
    expect(screen.queryByRole("spinbutton")).toBeNull();
    vi.mocked(api.listMine).mockImplementation(async () => []);
  });

  it("shows a viewer on a standard namespace Edit cap unavailable, with the role it needs", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "v@example.com", org: "dev", roles: ["VIEWER"], namespaces: ["team-a"] },
      myNamespaces: [viewerGrant],
    });
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0.1, 1, "namespace"));
    vi.mocked(api.getNamespace).mockResolvedValue({ ...nsRow("team-a"), classification: "standard" });
    render(<Spending />);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /Edit cap/ })).toHaveAccessibleDescription(
        "Needs admin on team-a. An admin of it can grant that.",
      ),
    );
    await userEvent.click(screen.getByRole("button", { name: /Edit cap/ }));
    expect(screen.queryByRole("spinbutton")).toBeNull();
  });

  it.each([
    ["loading", "restricted", () => new Promise<never>(() => {}), "Your role on this namespace is still loading."],
    ["failed", "restricted", () => Promise.reject(new Error("down")), "Couldn't check your access to team-a."],
    ["loading", "standard", () => new Promise<never>(() => {}), "Your role on this namespace is still loading."],
    ["failed", "standard", () => Promise.reject(new Error("down")), "Couldn't check your access to team-a."],
  ] as const)(
    "says the role is unread while list_mine is %s on a %s namespace, and opens nothing",
    async (_label, classification, read, line) => {
      vi.mocked(api.listMine).mockImplementation(read as never);
      useStore.setState({
        whoami: {
          authenticated: true,
          subject: "v@example.com",
          org: "dev",
          roles: ["VIEWER"],
          namespaces: ["team-a"],
        },
        myNamespaces: null,
      });
      vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0.1, 1, "namespace"));
      vi.mocked(api.getNamespace).mockResolvedValue({ ...nsRow("team-a"), classification });
      render(<Spending />);
      await waitFor(() => expect(screen.getByRole("button", { name: /Edit cap/ })).toHaveAccessibleDescription(line));
      await userEvent.click(screen.getByRole("button", { name: /Edit cap/ }));
      expect(screen.queryByRole("spinbutton")).toBeNull();
      expect(api.reregisterNamespace).not.toHaveBeenCalled();
      vi.mocked(api.listMine).mockImplementation(async () => []);
    },
  );

  it("says the access could not be checked when the namespace's row cannot be read", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "v@example.com", org: "dev", roles: ["VIEWER"], namespaces: ["team-a"] },
      myNamespaces: [viewerGrant],
    });
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0.1, 1, "namespace"));
    vi.mocked(api.getNamespace).mockRejectedValue(new Error("down"));
    render(<Spending />);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /Edit cap/ })).toHaveAccessibleDescription(
        "Couldn't check your access to team-a.",
      ),
    );
  });

  it("reads the role from the page's own list_mine when the store holds none", async () => {
    vi.mocked(api.listMine).mockResolvedValue([viewerGrant] as never);
    useStore.setState({
      whoami: { authenticated: true, subject: "v@example.com", org: "dev", roles: ["VIEWER"], namespaces: ["team-a"] },
      myNamespaces: null,
    });
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0.1, 1, "namespace"));
    vi.mocked(api.getNamespace).mockResolvedValue({ ...nsRow("team-a"), classification: "standard" });
    render(<Spending />);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /Edit cap/ })).toHaveAccessibleDescription(
        "Needs admin on team-a. An admin of it can grant that.",
      ),
    );
    await userEvent.click(screen.getByRole("button", { name: /Edit cap/ }));
    expect(screen.queryByRole("spinbutton")).toBeNull();
    vi.mocked(api.listMine).mockImplementation(async () => []);
  });

  it("forgets the last namespace's row on a switch until the next one is read", async () => {
    const grants = [
      { ...viewerGrant, role: "admin" as never },
      { ...viewerGrant, namespace: "team-b", role: "admin" as never },
    ];
    vi.mocked(api.listMine).mockResolvedValue(grants as never);
    useStore.setState({
      whoami: { authenticated: true, subject: "a@example.com", org: "dev", namespaces: ["*"], roles: ["ADMIN"] },
      myNamespaces: [
        { ...viewerGrant, role: "admin" as never },
        { ...viewerGrant, namespace: "team-b", role: "admin" as never },
      ],
    });
    vi.mocked(api.getBudgetStatus).mockImplementation(async ({ namespace }) =>
      namespace === "team-a" ? budget("team-a", 0.1, 1, "namespace") : budget("team-b", 0.2, 7, "namespace"),
    );
    const rowB = deferred<NamespaceInfo>();
    vi.mocked(api.getNamespace).mockImplementation(async ({ namespace }) =>
      namespace === "team-a" ? { ...nsRow("team-a"), classification: "standard" } : rowB.promise,
    );
    render(<Spending />);
    expect(await screen.findByText("$0.1000 / $1.00 (namespace)")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: /Edit cap/ })).not.toHaveAttribute("aria-disabled"));
    act(() => setNamespace("team-b"));
    expect(await screen.findByText("$0.2000 / $7.00 (namespace)")).toBeInTheDocument();
    // team-a's standard row no longer stands in for team-b's, which has not answered.
    const edit = screen.getByRole("button", { name: /Edit cap/ });
    expect(edit).toHaveAccessibleDescription("Reading the settings of team-b.");
    await userEvent.click(edit);
    expect(screen.queryByRole("spinbutton")).toBeNull();
    await act(async () => rowB.resolve({ ...nsRow("team-b"), classification: "standard" }));
    vi.mocked(api.listMine).mockImplementation(async () => []);
  });

  it("treats a namespace with no row as answered: an admin edits the cap, a viewer needs admin", async () => {
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0.1, 1, "namespace"));
    vi.mocked(api.getNamespace).mockResolvedValue(null);
    useStore.setState({
      whoami: { authenticated: true, subject: "a@example.com", org: "dev", roles: ["ADMIN"], namespaces: ["team-a"] },
      myNamespaces: [],
    });
    render(<Spending />);
    await waitFor(() => expect(screen.getByRole("button", { name: /Edit cap/ })).not.toHaveAttribute("aria-disabled"));
    await userEvent.click(screen.getByRole("button", { name: /Edit cap/ }));
    expect(await screen.findByRole("spinbutton")).toBeInTheDocument();
    cleanup();
    useStore.setState({
      whoami: { authenticated: true, subject: "v@example.com", org: "dev", roles: ["VIEWER"], namespaces: ["team-a"] },
      myNamespaces: [viewerGrant],
    });
    render(<Spending />);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /Edit cap/ })).toHaveAccessibleDescription(
        "Needs admin on team-a. An admin of it can grant that.",
      ),
    );
  });

  it("keeps it for the owner of an auto-registered namespace whose role the grant list cannot show", async () => {
    vi.mocked(api.listMine).mockResolvedValue([] as never);
    useStore.setState({
      whoami: { authenticated: true, subject: "me@example.com", org: "dev", roles: ["WRITER"], namespaces: ["*"] },
      myNamespaces: [],
    });
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0.1, 1, "namespace"));
    vi.mocked(api.getNamespace).mockResolvedValue({
      ...nsRow("team-a"),
      classification: "standard",
      tags: ["auto-registered"],
      // namespace.get's answer for the owner a first write named, until someone else joins.
      completes_registration: true,
    });
    render(<Spending />);
    await waitFor(() => expect(screen.getByRole("button", { name: /Edit cap/ })).not.toHaveAttribute("aria-disabled"));
    await userEvent.click(screen.getByRole("button", { name: /Edit cap/ }));
    expect(screen.getByRole("spinbutton")).toBeInTheDocument();
    vi.mocked(api.listMine).mockImplementation(async () => []);
  });

  it("closes an open cap editor when the role falls short, and sends nothing", async () => {
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0.1, 1, "namespace"));
    vi.mocked(api.getNamespace).mockResolvedValue({ ...nsRow("team-a"), classification: "standard" });
    render(<Spending />);
    fireEvent.click(await screen.findByRole("button", { name: /Edit cap/ }));
    expect(screen.getByLabelText("Daily cost cap in dollars")).toBeInTheDocument();
    act(() =>
      useStore.setState({
        whoami: {
          authenticated: true,
          subject: "v@example.com",
          org: "dev",
          roles: ["VIEWER"],
          namespaces: ["team-a"],
        },
        myNamespaces: [viewerGrant],
      }),
    );
    await waitFor(() => expect(screen.queryByLabelText("Daily cost cap in dollars")).toBeNull());
    expect(screen.getByRole("button", { name: /Edit cap/ })).toHaveAccessibleDescription(
      "Needs admin on team-a. An admin of it can grant that.",
    );
    expect(api.reregisterNamespace).not.toHaveBeenCalled();
  });

  it("offers Edit cap on a restricted namespace with auth off, reading no grants", async () => {
    vi.mocked(api.listMine).mockClear();
    useStore.setState({ whoami: { authenticated: false }, myNamespaces: null });
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0.1, 1, "namespace"));
    vi.mocked(api.getNamespace).mockResolvedValue({ ...nsRow("team-a"), classification: "restricted" });
    render(<Spending />);
    await waitFor(() => expect(api.getNamespace).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByRole("button", { name: /Edit cap/ })).not.toHaveAttribute("aria-disabled"));
    expect(api.listMine).not.toHaveBeenCalled();
  });

  it("keeps it for the same admin on a standard namespace", async () => {
    useStore.setState({ whoami: namedAdmin, myNamespaces: [viewerGrant] });
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0.1, 1, "namespace"));
    vi.mocked(api.getNamespace).mockResolvedValue({ ...nsRow("team-a"), classification: "standard" });
    render(<Spending />);
    expect(await screen.findByRole("button", { name: /Edit cap/ })).toBeInTheDocument();
  });
});

describe("Spending daily budget meter", () => {
  it("is named once, clamps its value at the cap and speaks the real figure", async () => {
    vi.mocked(api.getBudgetStatus).mockResolvedValue({ ...budget("team-a", 1.3, 1, "namespace"), over_cap: true });
    render(<Spending />);
    const meter = await screen.findByRole("progressbar", { name: "Daily cost cap used" });
    expect(meter).toHaveAttribute("aria-valuenow", "100");
    expect(meter).toHaveAttribute("aria-valuetext", "130% — $1.3000 of the $1.00 cap");
  });
});

const cost = (operation: string, cost_usd: number): CostRow => ({
  day: "2026-09-20",
  agent: "claude-code",
  namespace: "team-a",
  user_id: "-",
  model: null,
  operation,
  ops: 3,
  errors: 0,
  tokens: cost_usd > 0 ? 100 : 0,
  embed_tokens: 0,
  cost_usd,
  latency_p50_ms: 10,
  latency_p95_ms: 20,
  latency_p99_ms: 30,
});

// A summary answer as the server gives it: `total_ops` counts each op once.
const read = (rows: CostRow[], total_ops = rows.reduce((n, r) => n + r.ops, 0)) => ({ rows, total_ops });

describe("Spending table count and failure", () => {
  beforeEach(() => {
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0, 1, "uncapped"));
  });

  it("counts the rows the table shows at the end of the toolbar", async () => {
    vi.mocked(api.listCostRollup).mockResolvedValueOnce(
      read([cost("memory.set", 0.01), cost("memory.ask", 0.02), cost("memory.list", 0)]),
    );
    render(<Spending />);
    await screen.findByText("memory.set");
    const bar = document.querySelector<HTMLElement>('[role="group"][aria-label="Usage breakdown"]');
    expect(bar).toHaveTextContent("2 rows");
  });

  it("keeps the toolbar and its Select while another breakdown reads, and draws none of the old rows", async () => {
    vi.mocked(api.listCostRollup)
      .mockResolvedValueOnce(read([cost("memory.set", 0.01)]))
      .mockReturnValueOnce(new Promise(() => {}));
    render(<Spending />);
    await screen.findByText("memory.set");
    fireEvent.click(screen.getByRole("button", { name: "Break down by" }));
    await waitFor(() => expect(document.querySelector('[cui-select-item][data-value="agent"]')).not.toBeNull());
    fireEvent.click(document.querySelector('[cui-select-item][data-value="agent"]') as HTMLElement);
    await waitFor(() => expect(screen.queryByText("memory.set")).toBeNull());
    expect(screen.getByRole("button", { name: "Break down by" })).toBeInTheDocument();
    expect(document.querySelector('[role="group"][aria-label="Usage breakdown"]')).not.toHaveTextContent(/\d+ rows?/);
  });

  it("says a failed read failed, with Retry, never 'No operations recorded'", async () => {
    vi.mocked(api.listCostRollup).mockRejectedValueOnce(
      new ApiError({ status: 503, message: "down", requestId: "r-1" }),
    );
    render(<Spending />);
    expect(await screen.findByText("Couldn't load usage")).toBeInTheDocument();
    expect(screen.getByText(/r-1/)).toBeInTheDocument();
    expect(screen.queryByText("No operations recorded")).toBeNull();
    vi.mocked(api.listCostRollup).mockResolvedValueOnce(read([cost("memory.set", 0.01)]));
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("memory.set")).toBeInTheDocument();
  });
});

describe("Spending by model", () => {
  beforeEach(() => {
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0, 1, "uncapped"));
  });

  it("reads each model's own cost by day and counts an op of two models once", async () => {
    vi.mocked(api.listCostRollup)
      .mockResolvedValueOnce(read([cost("memory.ask", 0.3)]))
      .mockResolvedValueOnce(
        read(
          [
            { ...cost("memory.ask", 0.25), model: "model-large" },
            { ...cost("memory.ask", 0.05), model: "model-small" },
          ],
          3,
        ),
      );
    render(<Spending />);
    await screen.findByText("memory.ask");
    fireEvent.click(screen.getByRole("button", { name: "Break down by" }));
    await waitFor(() => expect(document.querySelector('[cui-select-item][data-value="model"]')).not.toBeNull());
    fireEvent.click(document.querySelector('[cui-select-item][data-value="model"]') as HTMLElement);
    expect(await screen.findByText("model-large")).toBeInTheDocument();
    expect(screen.getByText("model-small")).toBeInTheDocument();
    expect(vi.mocked(api.listCostRollup).mock.lastCall?.[1]).toMatchObject({ groupBy: ["day", "model"] });
    // Each row counts the op's 3 calls; the op count is the server's, once per op.
    expect(screen.getByText("Operations (7d)").parentElement).toHaveTextContent("3");
    expect(screen.getByText("Operations (7d)").parentElement).not.toHaveTextContent("6");
  });
});

async function pick(breakdown: string) {
  fireEvent.click(screen.getByRole("button", { name: "Break down by" }));
  await waitFor(() => expect(document.querySelector(`[cui-select-item][data-value="${breakdown}"]`)).not.toBeNull());
  fireEvent.click(document.querySelector(`[cui-select-item][data-value="${breakdown}"]`) as HTMLElement);
}

describe("Spending by bot, source and identity-provider group", () => {
  beforeEach(() => {
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0, 1, "uncapped"));
  });

  it("reads the bot and the source breakdowns, naming a source and marking an unknown one", async () => {
    vi.mocked(api.listCostRollup)
      .mockResolvedValueOnce(read([cost("memory.ask", 0.3)]))
      .mockResolvedValueOnce(read([{ ...cost("memory.ask", 0.3), bot: "triage-bot" }]))
      .mockResolvedValueOnce(
        read([
          { ...cost("worker.sync", 0.2), source: "src-1", source_name: "design-docs" },
          { ...cost("worker.sync", 0.1), source: "src-2", source_name: "" },
        ]),
      );
    render(<Spending />);
    await screen.findByText("memory.ask");
    await pick("bot");
    expect(await screen.findByText("triage-bot")).toBeInTheDocument();
    expect(vi.mocked(api.listCostRollup).mock.lastCall?.[1]).toMatchObject({ groupBy: ["day", "bot"] });
    await pick("source");
    expect(await screen.findByText("design-docs")).toHaveAttribute("title", "src-1");
    expect(screen.getByText("unknown source")).toHaveAttribute("title", "src-2");
    expect(vi.mocked(api.listCostRollup).mock.lastCall?.[1]).toMatchObject({ groupBy: ["day", "source"] });
  });

  it("says a group's rows overlap and takes the totals from the answer, not the rows' sum", async () => {
    vi.mocked(api.listCostRollup)
      .mockResolvedValueOnce(read([cost("memory.ask", 0.3)]))
      .mockResolvedValueOnce({
        rows: [
          { ...cost("memory.ask", 0.25), idp_group: "group:eng" },
          { ...cost("memory.ask", 0.25), idp_group: "group:ops" },
        ],
        total_ops: 3,
        total_cost_usd: 0.25,
      });
    render(<Spending />);
    await screen.findByText("memory.ask");
    await pick("group");
    expect(await screen.findByText("group:eng")).toBeInTheDocument();
    expect(vi.mocked(api.listCostRollup).mock.lastCall?.[1]).toMatchObject({ groupBy: ["day", "idp_group"] });
    expect(
      screen.getByText(
        "A call counts once for each of its caller's groups, so rows overlap; the total counts each call once.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Total cost").parentElement).toHaveTextContent("$0.2500");
    expect(screen.getByText("Operations (7d)").parentElement).toHaveTextContent("3");
    expect(screen.queryByText("Cost by day")).toBeNull();
  });
});

describe("Spending storage, index memory and compute", () => {
  beforeEach(() => {
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0, 1, "uncapped"));
  });

  const measured = (estimated: boolean) => ({
    rows: [
      {
        ...cost("", 0),
        storage_bytes: 3 * 1024 ** 3,
        index_memory_bytes: 512 * 1024 ** 2,
        compute_cpu_s: 12.5,
        estimated_cost_usd: estimated ? 1.25 : null,
      },
    ],
    total_ops: 3,
    total_storage_bytes: 3 * 1024 ** 3,
    total_index_memory_bytes: 512 * 1024 ** 2,
    total_compute_cpu_s: 12.5,
    total_estimated_cost_usd: estimated ? 1.25 : null,
    estimated,
  });

  it("reads the measures on request and shows bytes and CPU seconds, unpriced", async () => {
    vi.mocked(api.listCostRollup).mockResolvedValueOnce(read([cost("memory.ask", 0.3)]));
    render(<Spending />);
    await screen.findByText("memory.ask");
    vi.mocked(api.listCostRollup).mockResolvedValueOnce(measured(false));
    fireEvent.click(screen.getByRole("button", { name: "Measure" }));
    const table = await screen.findByRole("table", { name: "Storage, index memory and compute by namespace" });
    expect(vi.mocked(api.listCostRollup).mock.lastCall?.[1]).toMatchObject({
      groupBy: ["namespace"],
      measures: ["storage", "index_memory", "compute"],
    });
    expect(table).toHaveTextContent("3.0 GiB");
    expect(table).toHaveTextContent("512.0 MiB");
    expect(table).toHaveTextContent("12.50");
    expect(screen.queryByText("Estimated at this deployment's unit prices.")).toBeNull();
    expect(table).not.toHaveTextContent("Est. $");
  });

  it("labels the cost estimated when the deployment sets unit prices", async () => {
    vi.mocked(api.listCostRollup).mockResolvedValueOnce(read([cost("memory.ask", 0.3)]));
    render(<Spending />);
    await screen.findByText("memory.ask");
    vi.mocked(api.listCostRollup).mockResolvedValueOnce(measured(true));
    fireEvent.click(screen.getByRole("button", { name: "Measure" }));
    expect(await screen.findByText("Estimated at this deployment's unit prices.")).toBeInTheDocument();
    expect(screen.getByRole("table", { name: "Storage, index memory and compute by namespace" })).toHaveTextContent(
      "$1.2500",
    );
  });

  it("says a server a release behind does not support the measures, and shows no figures", async () => {
    vi.mocked(api.listCostRollup).mockResolvedValueOnce(read([cost("memory.ask", 0.3)]));
    render(<Spending />);
    await screen.findByText("memory.ask");
    // An older server answers the ledger sums alone and names the field it did not apply.
    vi.mocked(api.listCostRollup).mockResolvedValueOnce({ ...read([cost("", 0)]), ignored_args: ["measures"] });
    fireEvent.click(screen.getByRole("button", { name: "Measure" }));
    expect(await screen.findByText("This server does not support measures; nothing was listed.")).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Storage, index memory and compute by namespace" })).toBeNull();
  });
});

describe("Spending totals", () => {
  it("says Total cost sums the upstream model and embedding calls on priced models", async () => {
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0.25, 5, "namespace"));
    vi.mocked(api.listCostRollup).mockResolvedValueOnce(read([cost("memory.ask", 0.25)]));
    render(<Spending />);
    expect(await screen.findByText("upstream model and embedding calls, on priced models")).toBeInTheDocument();
  });

  it("says embed tokens at $0 mean the embedding model has no price", async () => {
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0, 5, "namespace"));
    vi.mocked(api.listCostRollup).mockResolvedValueOnce(
      read([{ ...cost("memory.set", 0), tokens: 0, embed_tokens: 1200 }]),
    );
    render(<Spending />);
    expect(
      await screen.findByText(/Embedding calls here were recorded at \$0: the model has no price in Loom's table/),
    ).toBeInTheDocument();
  });

  it("says what the cost cap stops, in the same words as the namespace settings", async () => {
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0.25, 5, "namespace"));
    render(<Spending />);
    expect(await screen.findByText(COST_CAP_EFFECT, { exact: false })).toHaveTextContent(COST_CAP_EFFECT);
  });
});

describe("Spending unpriced models", () => {
  beforeEach(() => {
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0.25, 5, "namespace"));
  });

  const unpricedAlert = () => screen.findByText(/called a model with no price\./);

  it("says how many operations had no price, and offers the Model breakdown that names the models", async () => {
    vi.mocked(api.listCostRollup)
      .mockResolvedValueOnce({ ...read([{ ...cost("memory.ask", 0.25), unpriced_ops: 2 }]), total_unpriced_ops: 2 })
      .mockResolvedValueOnce({
        ...read(
          [
            { ...cost("memory.ask", 0.25), model: "model-priced", unpriced_ops: 0 },
            { ...cost("memory.ask", 0), tokens: 900, model: "model-unpriced", unpriced_ops: 2 },
            { ...cost("memory.ask", 0), tokens: 50, model: "embed-unpriced", unpriced_ops: 1 },
          ],
          3,
        ),
        total_unpriced_ops: 2,
      });
    render(<Spending />);
    const alert = (await unpricedAlert()).closest("div") as HTMLElement;
    expect(alert).toHaveTextContent("2 operations called a model with no price.");
    expect(alert).toHaveTextContent("Their cost is missing from these totals.");
    // It says what an operator can do, never to edit code.
    expect(alert).toHaveTextContent("assistant_price_model");
    expect(alert).toHaveTextContent("Any other model is priced by a Loom release that adds it.");
    expect(alert.textContent).not.toMatch(/\.py\b|\/|PRICE_PER/);
    fireEvent.click(screen.getByRole("button", { name: "Show by model" }));
    await waitFor(() =>
      expect(vi.mocked(api.listCostRollup).mock.lastCall?.[1]).toMatchObject({ groupBy: ["day", "model"] }),
    );
    expect(await screen.findByText(/Models with no price:/)).toHaveTextContent(
      "Models with no price: model-unpriced, embed-unpriced.",
    );
    expect(screen.queryByRole("button", { name: "Show by model" })).toBeNull();
    // Each unpriced model is marked in its $ cell, and the priced one is not.
    const marked = (model: string) => screen.getByText(model).closest("tr")?.textContent ?? "";
    expect(marked("model-unpriced")).toContain("no price");
    expect(marked("embed-unpriced")).toContain("no price");
    expect(marked("model-priced")).not.toContain("no price");
  });

  it("replaces the $0 alert when both would show", async () => {
    vi.mocked(api.listCostRollup).mockResolvedValueOnce({
      ...read([{ ...cost("memory.set", 0), tokens: 0, embed_tokens: 1200, unpriced_ops: 3 }]),
      total_unpriced_ops: 3,
    });
    render(<Spending />);
    expect(await unpricedAlert()).toHaveTextContent("3 operations called a model with no price.");
    expect(screen.queryByText(/embed tokens but \$0 cost/)).toBeNull();
  });

  it("renders an answer without the unpriced fields as before", async () => {
    vi.mocked(api.listCostRollup).mockResolvedValueOnce(read([cost("memory.ask", 0.25)]));
    render(<Spending />);
    await screen.findByText("memory.ask");
    expect(screen.queryByText(/with no price/)).toBeNull();
    expect(screen.queryByText(/Spend is a lower bound/)).toBeNull();
  });

  it("says on the budget card and the org's spend that they are lower bounds", async () => {
    vi.mocked(api.getBudgetStatus).mockResolvedValue({
      ...budget("team-a", 0.25, 5, "namespace"),
      partial: true,
      unpriced_ops: 2,
    });
    vi.mocked(api.getOrgBudgetStatus).mockResolvedValue({
      ...budget("", 0.5, 1, "org"),
      namespaces_with_spend: 2,
      partial: true,
      unpriced_ops: 1,
    });
    render(<Spending />);
    expect(await screen.findByText("Spend is a lower bound: 2 operations had no price")).toBeInTheDocument();
    expect(screen.getByText("Spend is a lower bound: 1 operation had no price")).toBeInTheDocument();
  });

  it("shows the org's spend when every model call in the window had no price", async () => {
    vi.mocked(api.getOrgBudgetStatus).mockResolvedValue({
      ...budget("", 0, 1, "org"),
      namespaces_with_spend: 0,
      partial: true,
      unpriced_ops: 4,
    });
    render(<Spending />);
    expect(await screen.findByText("Org-wide 24h spend")).toBeInTheDocument();
    expect(screen.getByText("Spend is a lower bound: 4 operations had no price")).toBeInTheDocument();
  });

  it("offers no Model breakdown under the org-wide one, whose ops can lie in another namespace", async () => {
    vi.mocked(api.listCostRollup)
      .mockResolvedValueOnce(read([cost("memory.ask", 0.25)]))
      .mockResolvedValueOnce({
        ...read([{ ...cost("memory.ask", 0.25), namespace: "team-b", unpriced_ops: 2 }]),
        total_unpriced_ops: 2,
      });
    render(<Spending />);
    await screen.findByText("memory.ask");
    fireEvent.click(screen.getByRole("button", { name: "Break down by" }));
    await waitFor(() => expect(document.querySelector('[cui-select-item][data-value="namespace"]')).not.toBeNull());
    fireEvent.click(document.querySelector('[cui-select-item][data-value="namespace"]') as HTMLElement);
    expect(await unpricedAlert()).toHaveTextContent("2 operations called a model with no price.");
    expect(screen.getByText("team-b")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Show by model" })).toBeNull();
  });
});

// A turn, run or session spans namespaces, so the page reads it org-wide and says so; it is
// offered only when the server lists it, and its rows are never dropped for costing $0.
describe("Spending by turn, run and session", () => {
  const SERVED = ["operation", "prompt_id", "run_id", "session_id"];
  const turn = (prompt_id: string, over: Partial<CostRow> = {}): CostRow => ({
    ...cost("", 0),
    day: null,
    agent: null,
    namespace: null,
    user_id: null,
    operation: null as unknown as string,
    prompt_id,
    started_at: "2026-09-20T10:00:00Z",
    calls: 4,
    calls_empty: 1,
    response_tokens: 310,
    response_tokens_basis: "estimated_bytes_by_class",
    loom_ms: 120,
    provider_wait_ms: 30,
    first_evidence_ms: 450,
    top_ops: [
      { op: "memory.search", n: 3 },
      { op: "memory.get", n: 1 },
    ],
    ...over,
  });
  const turns = [
    turn("t-alpha", { cost_usd: 0.02, tokens: 50 }),
    turn("t-beta", { first_evidence_ms: null }),
    turn("", { calls: 9, first_evidence_ms: null }),
  ];

  beforeEach(() => {
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0, 1, "uncapped"));
  });

  const pick = async (value: string) => {
    fireEvent.click(screen.getByRole("button", { name: "Break down by" }));
    await waitFor(() => expect(document.querySelector(`[cui-select-item][data-value="${value}"]`)).not.toBeNull());
    fireEvent.click(document.querySelector(`[cui-select-item][data-value="${value}"]`) as HTMLElement);
  };

  const byTurn = async () => {
    vi.mocked(api.listCostRollup)
      .mockResolvedValueOnce({ ...read([cost("memory.ask", 0.25)]), group_by_values: SERVED })
      .mockResolvedValueOnce({ ...read(turns), group_by_values: SERVED });
    render(<Spending />);
    await screen.findByText("memory.ask");
    await pick("turn");
    return screen.findByRole("table", { name: "Usage by turn" });
  };

  it("offers none of them to a server that does not list them", async () => {
    vi.mocked(api.listCostRollup).mockResolvedValueOnce(read([cost("memory.ask", 0.25)]));
    render(<Spending />);
    await screen.findByText("memory.ask");
    fireEvent.click(screen.getByRole("button", { name: "Break down by" }));
    await waitFor(() => expect(document.querySelector('[cui-select-item][data-value="model"]')).not.toBeNull());
    for (const value of ["turn", "run", "session"])
      expect(document.querySelector(`[cui-select-item][data-value="${value}"]`)).toBeNull();
  });

  it("reads by prompt id across the namespaces the caller reads, and says so", async () => {
    vi.mocked(api.listCostRollup).mockResolvedValueOnce({
      ...read([cost("memory.ask", 0.25)]),
      group_by_values: SERVED,
    });
    render(<Spending />);
    await screen.findByText("memory.ask");
    fireEvent.click(screen.getByRole("button", { name: "Break down by" }));
    await waitFor(() => expect(document.querySelector('[cui-select-item][data-value="turn"]')).not.toBeNull());
    expect(document.querySelector('[cui-select-item][data-value="turn"]')).toHaveTextContent(
      "By turn (all namespaces you read)",
    );
    expect(document.querySelector('[cui-select-item][data-value="session"]')).toHaveTextContent(
      "By session (all namespaces you read)",
    );
    vi.mocked(api.listCostRollup).mockResolvedValueOnce({ ...read(turns), group_by_values: SERVED });
    fireEvent.click(document.querySelector('[cui-select-item][data-value="turn"]') as HTMLElement);
    const table = await screen.findByRole("table", { name: "Usage by turn" });
    expect(vi.mocked(api.listCostRollup).mock.lastCall?.[1]).toMatchObject({ groupBy: ["prompt_id"], orgWide: true });
    // The badge over the figures names the org and the caller's reach, not the picked namespace.
    const scope = screen.getByText("namespaces you read").parentElement as HTMLElement;
    expect(scope).toHaveTextContent("organization devnamespaces you read");
    expect(scope).not.toHaveTextContent("team-a");
    expect(table).toBeInTheDocument();
  });

  it("shows every turn, the free one and the undeclared group included", async () => {
    const table = await byTurn();
    expect(within(table).getAllByRole("row")).toHaveLength(4);
    expect(
      within(table)
        .getAllByRole("columnheader")
        .map((h) => h.textContent),
    ).toContain("Response tokens (estimated)");
    const row = (text: string) => within(table).getByText(text).closest("tr") as HTMLElement;
    expect(row("t-beta")).toHaveTextContent("—");
    // A $0 turn still shows, with no amount.
    expect(row("t-beta").textContent).not.toMatch(/\$\d/);
    expect(row("undeclared")).toHaveTextContent("9");
    expect(row("t-alpha")).toHaveTextContent("450");
    expect(row("t-alpha")).toHaveTextContent("memory.search ×3, memory.get ×1");
    expect(row("t-alpha")).toHaveTextContent("$0.0200");
    // No zero-cost switch: a turn with free calls is still a turn.
    expect(screen.queryByRole("checkbox", { name: /Show all operations/ })).toBeNull();
  });

  it("finds a turn by part of its id, and the undeclared group by its name", async () => {
    const table = await byTurn();
    const search = screen.getByRole("textbox", { name: "Find a turn" });
    // The toolbar holding the field is a search landmark.
    expect(document.querySelector("search")).toContainElement(search);
    await userEvent.type(search, "ALP");
    expect(within(table).getAllByRole("row")).toHaveLength(2);
    expect(within(table).getByText("t-alpha")).toBeInTheDocument();
    await userEvent.clear(search);
    await userEvent.type(search, "undecl");
    expect(within(table).getAllByRole("row")).toHaveLength(2);
    expect(within(table).getByText("undeclared")).toBeInTheDocument();
    await userEvent.clear(search);
    await userEvent.type(search, "zzz");
    expect(await screen.findByText(/No turns match/)).toHaveTextContent("No turns match zzz");
    expect(screen.queryByRole("table", { name: "Usage by turn" })).toBeNull();
  });

  it("shows the id, Started, Calls and $ on a phone, the rest under the id", async () => {
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: query === "(max-width: 639px)",
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
    try {
      const table = await byTurn();
      const headers = within(table)
        .getAllByRole("columnheader")
        .map((h) => h.textContent);
      expect(headers).toEqual(["Started", "Turn", "Calls", "$"]);
      expect(within(table).getByText("t-alpha").closest("tr")).toHaveTextContent("1 empty · first evidence 450 ms");
      // The search sits under the toolbar, which holds the breakdown alone and so is no search.
      expect(screen.getByRole("textbox", { name: "Find a turn" })).toBeInTheDocument();
      expect(document.querySelector("search")).toBeNull();
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

// Fails if the clients that write to Loom are a page of their own again, if the address does
// not open the tab it names, or if a tab another page left there stays.
describe("Usage tabs", () => {
  beforeEach(() => {
    vi.mocked(api.getBudgetStatus).mockResolvedValue(budget("team-a", 0, 1, "global"));
  });
  afterEach(() => window.history.replaceState(null, "", "/"));

  it("opens on Spend, beside Clients, and reads no client until Clients is picked", async () => {
    window.history.replaceState(null, "", "/admin/usage");
    render(<Spending />);
    const tabs = screen.getByRole("tablist", { name: "Usage" });
    expect([...tabs.querySelectorAll('[role="tab"]')].map((t) => t.textContent)).toEqual(["Spend", "Clients"]);
    expect(screen.getByRole("tab", { name: "Spend" })).toHaveAttribute("aria-selected", "true");
    expect(api.listConnectedAgents).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("tab", { name: "Clients" }));
    expect(await screen.findByText("No client has written in this window")).toBeInTheDocument();
    expect(new URLSearchParams(window.location.search).get("tab")).toBe("clients");
    await userEvent.click(screen.getByRole("tab", { name: "Spend" }));
    expect(new URLSearchParams(window.location.search).get("tab")).toBeNull();
  });

  it("opens the Clients tab the address names", async () => {
    window.history.replaceState(null, "", "/admin/usage?tab=clients");
    render(<Spending />);
    expect(screen.getByRole("tab", { name: "Clients" })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText("No client has written in this window")).toBeInTheDocument();
  });

  it("drops a tab another page left in the address as it opens", async () => {
    window.history.replaceState(null, "", "/admin/usage?tab=reports");
    render(<Spending />);
    expect(screen.getByRole("tab", { name: "Spend" })).toHaveAttribute("aria-selected", "true");
    await waitFor(() => expect(new URLSearchParams(window.location.search).get("tab")).toBeNull());
  });
});
