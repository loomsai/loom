import { act, cleanup, render, screen, waitFor, within } from "../../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  MyNamespaceEntry,
  NamespaceAuditResult,
  NamespaceFindingsHistory,
  NamespaceWorklist,
  StoredFindingCode,
  StoredFindingDay,
  WhoAmI,
} from "../../../api";
import { ApiError } from "../../../lib/errors";
import { utcDay } from "../../../lib/format";
import { useStore } from "../../../lib/state";
import { resetNamespaceRoleCache } from "../../../lib/namespaceRole";
import { axeViolations } from "../../../test/axe";
import { InsightsHarness, resetInsights } from "../../../test/insights";
import { useChat, type Turn } from "../chatStore";
import { overTime } from "./overTime";

// The audit starter's card. Choosing "How is this namespace being used?" runs
// `namespace.audit` for the current org/namespace over the last 7 days (the window select
// reads again); the findings render critical → warning → info with the code humanised, a
// severity badge, count, share and the first sample (a key sample opens that memory in the
// drawer). Nothing runs until the starter is chosen. Beside the audit the card reads the
// finding counts stored by day and shows them as "Over time".

const AUDIT: NamespaceAuditResult = {
  org: "dev",
  namespace: "team-alerts",
  computed_at: "2026-09-19T08:00:00Z",
  window_seconds: 7 * 86_400,
  summary: {
    live_rows: 786,
    live_bytes: 21_000_000,
    excerpt_bytes: 900_000,
    version_rows: 3_100,
    version_bytes: 51_000_000,
    unembedded_rows: 179,
    gets: 6606,
    searches: 52,
    sets: 910,
    get_search_ratio: 127.0,
    inspector_calls: 12,
  },
  findings: [
    // Deliberately out of order: the panel sorts by severity.
    {
      code: "version_churn",
      severity: "info",
      count: 3100,
      share: 0.9,
      bytes: 51_000_000,
      samples: [{ memory_key: "sre/case/1", versions: 41 }],
      detail: "Version rows outnumber live rows 4×.",
      remedy: "Write less often; memory.update on change.",
      kind: "usage_heuristic" as const,
      rule_version: 1,
      source_op: "namespace.audit",
      window_seconds: null,
      population: 100,
      sample_limit: 5,
      samples_complete: false,
      evidence: [],
      exceptions: "",
      uncertainty: "A legitimate design matches too.",
    },
    {
      code: "oversized_values",
      severity: "warning",
      count: 3,
      share: 0.02,
      bytes: 3_000_000,
      samples: [
        { memory_key: "sre/case/1/notes", memory_id: "00000000-0000-0000-0000-000000000001", value_chars: 40_000 },
      ],
      detail: "Three values past the advisory.",
      remedy: "knowledge.upsert for documents.",
      kind: "usage_heuristic" as const,
      rule_version: 1,
      source_op: "namespace.audit",
      window_seconds: null,
      population: 100,
      sample_limit: 5,
      samples_complete: false,
      evidence: [],
      exceptions: "",
      uncertainty: "A legitimate design matches too.",
    },
    {
      code: "exact_key_store",
      severity: "critical",
      count: 6606,
      share: 0.992,
      bytes: 0,
      samples: [
        { memory_key: "sre/lease/main", reads: 116 },
        { memory_key: "sre/index/cases", reads: 40 },
      ],
      detail: "6606 gets against 52 searches.",
      remedy: "Use memory.search for recall; keep leases out of memory.",
      kind: "usage_heuristic" as const,
      rule_version: 1,
      source_op: "namespace.audit",
      window_seconds: 7 * 86_400,
      population: 100,
      sample_limit: 5,
      samples_complete: false,
      evidence: [],
      exceptions: "",
      uncertainty: "A legitimate design matches too.",
    },
  ],
  skipped: ["hand_rolled_index_rows: 24,000 rows exceed the 20k scan cap"],
  healthy: false,
  criticals: 1,
  warnings: 1,
  infos: 1,
};

// The stored counts by default: the namespace's curator mode is off and no day is stored.
const HISTORY_OFF: NamespaceFindingsHistory = {
  org: "dev",
  namespace: "team-alerts",
  window_days: 30,
  scheduled: false,
  cadence_seconds: 86_400,
  codes: [],
  days: [],
  not_shown: [],
};

const WORKLIST: NamespaceWorklist = {
  org: "dev",
  namespace: "team-alerts",
  computed_at: "2026-09-19T08:00:00Z",
  window_days: 30,
  kinds: [],
  items: [],
  entries: [],
  not_listed: [],
  served_recorded: true,
  served_covers: "",
};

vi.mock("../../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../api")>();
  return {
    ...actual,
    listMine: vi.fn(async () => []),
    isAuthDisabled: () => false,
    auditNamespace: vi.fn(async () => AUDIT),
    namespaceFindingsHistory: vi.fn(async () => HISTORY_OFF),
    namespaceWorklist: vi.fn(async () => WORKLIST),
  };
});
import { auditNamespace, namespaceFindingsHistory, namespaceWorklist } from "../../../api";

/** A UTC day `n` days back: the card writes a day of another year with its year, so the
 *  stored days are counted back from today. */
const daysAgo = (n: number) => new Date(Date.now() - n * 86_400_000).toISOString().slice(0, 10);

const stored = (source: string, name: string, meaning = ""): StoredFindingCode => ({
  key: `${source}.${name}`,
  source,
  code: name,
  severity: source === "worklist" ? "" : "warning",
  meaning,
  rule_version: 1,
});

const storedDay = (
  date: string,
  counts: Record<string, number>,
  more: Partial<StoredFindingDay> = {},
): StoredFindingDay => ({
  day: date,
  computed_at: `${date}T03:00:00Z`,
  complete: true,
  counts,
  not_run: [],
  rules_skipped: [],
  rose: [],
  rule_changed: [],
  ...more,
});

const CHECK_SENTENCE = "Chunks whose memory is no longer live.";
const [NEWEST, MIDDLE, FIRST] = [daysAgo(1), daysAgo(4), daysAgo(9)];

// Three stored days of thirty. `exact_key_store` is a finding of the audit above;
// `hash_keys` counted on earlier days only; `unembedded_rows` was zero on every day.
const HISTORY: NamespaceFindingsHistory = {
  ...HISTORY_OFF,
  scheduled: true,
  codes: [
    stored("audit", "exact_key_store"),
    stored("audit", "hash_keys"),
    stored("audit", "unembedded_rows"),
    stored("validate", "orphan_chunks", CHECK_SENTENCE),
    stored("worklist", "conflict"),
  ],
  days: [
    storedDay(
      NEWEST,
      { "audit.exact_key_store": 9, "validate.orphan_chunks": 2, "worklist.conflict": 4 },
      { rose: ["audit.exact_key_store"] },
    ),
    storedDay(
      MIDDLE,
      { "audit.exact_key_store": 6, "audit.hash_keys": 3, "validate.orphan_chunks": 2, "worklist.conflict": 6 },
      { rose: ["audit.hash_keys", "worklist.conflict"] },
    ),
    storedDay(FIRST, {
      "audit.exact_key_store": 6,
      "audit.hash_keys": 1,
      "validate.orphan_chunks": 2,
      "worklist.conflict": 5,
    }),
  ],
};

const overTimeSection = () => screen.getByTestId("audit-over-time");

/** A row of the "Over time" table, by its key. */
const overTimeRow = (key: string) =>
  screen.getAllByTestId("over-time-row").find((r) => r.getAttribute("data-key") === key) as HTMLElement;

/** A row's cells after its label: Newest, First, Change, Last rose. */
const cells = (key: string) =>
  within(overTimeRow(key))
    .getAllByRole("cell")
    .slice(1)
    .map((c) => c.textContent);

// A signed-in token with these claims; the card reads its scope from them, unverified.
const b64 = (o: object) => btoa(JSON.stringify(o)).replace(/=+$/, "");
const token = (claims: object) => `${b64({ alg: "HS256" })}.${b64({ sub: "ada", ...claims })}.sig`;

const row = (namespace: string, role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace,
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

const owner: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "dev",
  roles: ["USER"],
  namespaces: ["team-alerts"],
};

const STARTER = "How is this namespace being used?";

/** Open a select and choose the option of `value`: Click UI's items carry no option role
 *  and two selects of the card show the same words, so an item is addressed by its value. */
async function pick(select: HTMLElement, value: string) {
  await userEvent.click(select);
  const option = () => document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`);
  await waitFor(() => expect(option()).not.toBeNull());
  await userEvent.click(option() as HTMLElement);
}

const overTimeSelect = (card: HTMLElement) => within(card).queryByLabelText("Over time window");

/** Choose the audit starter; the card, once its read landed. */
async function openAudit() {
  render(<InsightsHarness />);
  await userEvent.click(await screen.findByRole("button", { name: STARTER }));
  await screen.findByTestId("audit-summary");
  return screen.getByTestId("assistant-card");
}

describe("Assistant: the audit card", () => {
  beforeEach(() => {
    resetInsights();
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    useStore.setState({
      authed: true,
      whoami: owner,
      myNamespaces: [row("team-alerts", "admin")],
      identity: { org: "dev", namespace: "team-alerts", agent: "loom-ui" },
      view: "memories",
      inspectedMemoryKey: null,
    });
  });
  afterEach(() => {
    cleanup();
    resetInsights();
    localStorage.clear();
    useChat.setState({ answering: false });
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
  });

  it("runs when chosen, not on mount, over 7 days and five samples, the window select reading again; findings sort critical → warning → info", async () => {
    render(<InsightsHarness />);
    await screen.findByRole("button", { name: STARTER });
    expect(auditNamespace).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: STARTER }));
    await waitFor(() => expect(auditNamespace).toHaveBeenCalledTimes(1));
    const [scope, opts] = vi.mocked(auditNamespace).mock.calls[0];
    expect(scope).toEqual({ org: "dev", namespace: "team-alerts" });
    expect(opts).toMatchObject({ windowSeconds: 7 * 86_400, sampleLimit: 5 });
    const panel = await screen.findByTestId("assistant-card");
    expect(within(panel).getByRole("heading", { name: "Audit" })).toBeInTheDocument();
    // The card's own provenance: Loom's read, not the model's.
    expect(await within(panel).findByTestId("assistant-card-provenance")).toHaveTextContent("Loom's own read");

    // The closed Over time select shows "30 days" too: the option is picked by its value.
    await pick(within(panel).getByLabelText("Audit window"), String(30 * 86_400));
    await waitFor(() => expect(auditNamespace).toHaveBeenCalledTimes(2));
    expect(vi.mocked(auditNamespace).mock.calls[1][1]).toMatchObject({ windowSeconds: 30 * 86_400 });

    // Summary line.
    const summary = await screen.findByTestId("audit-summary");
    expect(summary).toHaveTextContent("Needs attention");
    expect(summary).toHaveTextContent("1 critical, 1 warning, 1 info");
    expect(summary).toHaveTextContent("live 786 rows");
    expect(summary).toHaveTextContent("gets 6,606 / searches 52 / sets 910");
    expect(summary).toHaveTextContent("ratio 127");
    expect(summary).toHaveTextContent("12 dashboard, assistant and command-line inspection calls not counted");

    // Sorted by severity, humanised codes, share as a percentage.
    const rows = screen.getAllByTestId("audit-finding");
    expect(rows.map((r) => r.getAttribute("data-severity"))).toEqual(["critical", "warning", "info"]);
    expect(rows.map((r) => r.getAttribute("data-code"))).toEqual([
      "exact_key_store",
      "oversized_values",
      "version_churn",
    ]);
    expect(within(rows[0]).getByText("Exact-key store")).toBeInTheDocument();
    expect(within(rows[0]).getByText("99%")).toBeInTheDocument();
    expect(within(rows[0]).getByText("6,606")).toBeInTheDocument();
    expect(within(rows[1]).getByText("Oversized values")).toBeInTheDocument();

    // The skipped check is a muted note; the remedy points at the recipe.
    expect(screen.getByTestId("audit-skipped")).toHaveTextContent(
      "hand_rolled_index_rows: 24,000 rows exceed the 20k scan cap",
    );
    expect(panel).toHaveTextContent("run loom-optimize with your agent");
    expect(panel).toHaveTextContent("docs/guides/optimize-namespace.md");
    // Never an "optimize now" control (the agent applies), and the page that owns it.
    expect(within(panel).queryByRole("button", { name: /optimi[sz]e/i })).toBeNull();
    expect(within(panel).getByRole("button", { name: "Open in Memories" })).toBeInTheDocument();
  });

  it("a key sample opens that memory; the expandable row shows detail, remedy and every sample", async () => {
    await openAudit();
    const rows = await screen.findAllByTestId("audit-finding");

    await userEvent.click(within(rows[0]).getByRole("button", { name: "Open memory sre/lease/main" }));
    expect(useStore.getState().inspectedMemoryKey).toBe("sre/lease/main");

    expect(screen.queryByTestId("audit-finding-detail")).toBeNull();
    const toggle = within(rows[0]).getByRole("button", { name: "Show details for Exact-key store" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await userEvent.click(toggle);
    const detail = await screen.findByTestId("audit-finding-detail");
    expect(detail).toHaveTextContent("6606 gets against 52 searches.");
    expect(detail).toHaveTextContent("Remedy: Use memory.search for recall; keep leases out of memory.");
    expect(within(detail).getByRole("button", { name: "Open memory sre/lease/main" })).toBeInTheDocument();
    expect(within(detail).getByRole("button", { name: "Open memory sre/index/cases" })).toBeInTheDocument();
    expect(detail).toHaveTextContent("reads 116");
    expect(detail).toHaveTextContent("not every match is listed");
    expect(within(detail).getByTestId("audit-finding-kind")).toHaveTextContent(
      "Usage heuristic: a hit is not proof of misuse · rule v1 · May still be fine: A legitimate design matches too.",
    );
    expect(within(rows[0]).getByRole("button", { name: "Hide details for Exact-key store" })).toHaveAttribute(
      "aria-expanded",
      "true",
    );

    // A sample's memory_id joins it to its evidence entry; the detail does not print it.
    await userEvent.click(within(rows[0]).getByRole("button", { name: "Hide details for Exact-key store" }));
    await userEvent.click(within(rows[1]).getByRole("button", { name: /Show details for/ }));
    const oversized = await screen.findByTestId("audit-finding-detail");
    expect(oversized).toHaveTextContent("value_chars 40000");
    expect(oversized).not.toHaveTextContent("00000000-0000-0000-0000-000000000001");
  });

  it("no findings → the empty copy; a healthy summary", async () => {
    vi.mocked(auditNamespace).mockResolvedValueOnce({
      ...AUDIT,
      findings: [],
      skipped: [],
      healthy: true,
      criticals: 0,
      warnings: 0,
      infos: 0,
    });
    await openAudit();
    expect(await screen.findByText("Nothing to flag in this window.")).toBeInTheDocument();
    expect(screen.getByTestId("audit-summary")).toHaveTextContent("Healthy");
    expect(screen.queryAllByTestId("audit-finding")).toHaveLength(0);
    expect(screen.queryByTestId("audit-skipped")).toBeNull();
  });

  it("a failed audit says so in the card, which offers another read", async () => {
    vi.mocked(auditNamespace).mockRejectedValueOnce(new Error("upstream timed out"));
    render(<InsightsHarness />);
    await userEvent.click(await screen.findByRole("button", { name: STARTER }));
    expect(await screen.findByTestId("assistant-card-refused")).toHaveTextContent("Couldn't read the audit");
    await userEvent.click(screen.getByRole("button", { name: "Read again" }));
    expect(await screen.findByTestId("audit-summary")).toBeInTheDocument();
  });

  it("joins the kind line with separators, and an older server's finding shows none of it", async () => {
    const [churn, oversized, exact] = AUDIT.findings;
    vi.mocked(auditNamespace).mockResolvedValueOnce({
      ...AUDIT,
      findings: [
        { ...exact, kind: "contract_violation", uncertainty: "", exceptions: "Non-searchable types are not checked." },
        // A finding from a server one release older carries none of the evidence fields.
        {
          code: oversized.code,
          severity: oversized.severity,
          count: oversized.count,
          share: oversized.share,
          bytes: oversized.bytes,
          samples: oversized.samples,
          detail: oversized.detail,
          remedy: oversized.remedy,
        },
        churn,
      ],
    });
    await openAudit();
    const rows = await screen.findAllByTestId("audit-finding");

    await userEvent.click(within(rows[0]).getByRole("button", { name: "Show details for Exact-key store" }));
    expect(screen.getByTestId("audit-finding-kind")).toHaveTextContent(
      "Contract violation · rule v1 · Scope: Non-searchable types are not checked.",
    );
    await userEvent.click(within(rows[0]).getByRole("button", { name: "Hide details for Exact-key store" }));

    await userEvent.click(within(rows[1]).getByRole("button", { name: /Show details for/ }));
    const detail = await screen.findByTestId("audit-finding-detail");
    expect(within(detail).queryByTestId("audit-finding-kind")).toBeNull();
    expect(detail).not.toHaveTextContent("not every match is listed");
  });

  it("labels the deployment's state, and says how many procedure reads the ratio leaves out", async () => {
    const [churn] = AUDIT.findings;
    vi.mocked(auditNamespace).mockResolvedValueOnce({
      ...AUDIT,
      summary: { ...AUDIT.summary, typed_gets: 250 },
      findings: [
        {
          ...churn,
          code: "index_backlog",
          severity: "warning",
          kind: "system_state" as const,
          exceptions: "",
          uncertainty: "",
        },
      ],
    });
    await openAudit();
    const [backlog] = await screen.findAllByTestId("audit-finding");
    expect(screen.getByText(/250 procedure reads left out of the ratio/)).toBeInTheDocument();
    await userEvent.click(within(backlog).getByRole("button", { name: "Show details for Indexing backlog" }));
    expect(screen.getByTestId("audit-finding-kind")).toHaveTextContent(
      "The deployment's state, not the writer's doing",
    );
  });

  it("an unknown role on the namespace offers no read and sends nothing", async () => {
    useStore.setState({ myNamespaces: [] });
    render(<InsightsHarness />);
    const starter = await screen.findByRole("button", { name: STARTER });
    expect(starter).toHaveAttribute("aria-disabled", "true");
    expect(starter).toHaveAccessibleDescription("Needs viewer on team-alerts. An admin of it can grant that.");
    await userEvent.click(starter);
    expect(screen.queryByTestId("assistant-card")).toBeNull();
    expect(auditNamespace).not.toHaveBeenCalled();
  });

  it("asks the assistant beside the card: the card is still read, and refused shows in its place", async () => {
    useStore.setState({ myNamespaces: [] });
    // The assistant can answer, but this person's role does not allow the audit read.
    render(<InsightsHarness cannotAnswer={null} />);
    expect(screen.getByRole("checkbox", { name: "Also ask the model" })).toBeChecked();
    expect(await screen.findByRole("button", { name: STARTER })).not.toHaveAttribute("aria-disabled");
  });

  it("lists a row per code with its change and the day it last rose", async () => {
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce(HISTORY);
    await openAudit();
    // The read carries the card's org and namespace and no window: the op's 30 days.
    expect(vi.mocked(namespaceFindingsHistory).mock.calls[0][0]).toEqual({ org: "dev", namespace: "team-alerts" });
    const section = overTimeSection();
    expect(within(section).getByRole("heading", { name: "Over time" })).toBeInTheDocument();
    const table = within(section).getByRole("table", {
      name: "Stored finding counts on the newest and the first stored day",
    });
    expect(
      within(table)
        .getAllByRole("columnheader")
        .map((h) => h.textContent),
    ).toEqual(["Finding", `Newest · ${utcDay(NEWEST)}`, `First · ${utcDay(FIRST)}`, "Change", "Last rose"]);
    // By source, then newest count; a code that was zero on every stored day has no row.
    expect(screen.getAllByTestId("over-time-row").map((r) => r.getAttribute("data-key"))).toEqual([
      "audit.exact_key_store",
      "audit.hash_keys",
      "validate.orphan_chunks",
      "worklist.conflict",
    ]);
    expect(overTimeRow("audit.exact_key_store")).toHaveTextContent("Exact-key store");
    expect(overTimeRow("audit.exact_key_store")).toHaveTextContent("audit");
    expect(overTimeRow("validate.orphan_chunks")).toHaveTextContent("Orphan chunks");
    expect(overTimeRow("validate.orphan_chunks")).toHaveTextContent("validation");
    expect(overTimeRow("worklist.conflict")).toHaveTextContent("Conflicts");
    expect(overTimeRow("worklist.conflict")).toHaveTextContent("worklist");
    // Newest, First, Change (newest minus first), Last rose.
    expect(cells("audit.exact_key_store")).toEqual(["9", "6", "+3", utcDay(NEWEST)]);
    // Counted zero on the newest day: a stored zero, with the day it last rose.
    expect(cells("audit.hash_keys")).toEqual(["0", "1", "-1", utcDay(MIDDLE)]);
    expect(cells("validate.orphan_chunks")).toEqual(["2", "2", "no change", "—"]);
    expect(cells("worklist.conflict")).toEqual(["4", "5", "-1", utcDay(MIDDLE)]);
    expect(section).toHaveTextContent("The weekly reminder speaks for critical audit findings and validation errors.");
    // Counts are being stored: nothing says how to turn them on.
    expect(section).not.toHaveTextContent("Daily counts are stored when");
  });

  it("shows a day without a stored count as a gap, never zero", async () => {
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce({
      ...HISTORY,
      codes: [stored("audit", "exact_key_store"), stored("worklist", "conflict")],
    });
    await openAudit();
    expect(screen.getByTestId("over-time-stored")).toHaveTextContent(/^3 of 30 days stored$/);
    // The 27 days without a count draw no cell: every cell is a count of a stored day.
    const all = within(overTimeSection())
      .getAllByRole("cell")
      .map((c) => c.textContent);
    expect(all).toHaveLength(2 * 5);
    expect(all).not.toContain("0");
    expect(screen.queryByTestId("over-time-incomplete")).toBeNull();
  });

  it("marks an incomplete day", async () => {
    const days = [1, 2, 3, 4, 5].map((n) =>
      storedDay(daysAgo(n), { "audit.exact_key_store": n }, { complete: n === 2 }),
    );
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce({ ...HISTORY, days });
    await openAudit();
    // The three newest are named; the rest are counted.
    expect(screen.getByTestId("over-time-incomplete")).toHaveTextContent(
      `Incomplete on ${utcDay(daysAgo(1))}, ${utcDay(daysAgo(3))}, ${utcDay(daysAgo(4))} and 1 more: a report did not finish that day.`,
    );
    expect(screen.getByTestId("over-time-stored")).toHaveTextContent("5 of 30 days stored");
  });

  it("says earlier counts are not comparable after a rule change", async () => {
    const [newest, middle, first] = HISTORY.days;
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce({
      ...HISTORY,
      days: [
        { ...newest, rose: [] },
        { ...middle, rule_changed: ["audit.exact_key_store"] },
        { ...first, rose: ["audit.exact_key_store"] },
      ],
    });
    await openAudit();
    // First and Change are blank, and a rise before the change is not kept.
    expect(cells("audit.exact_key_store")).toEqual(["9", "—", "—", "—"]);
    expect(overTimeRow("audit.exact_key_store")).toHaveTextContent(
      `Rule changed on ${utcDay(MIDDLE)}; earlier counts are not comparable.`,
    );
    // Another code's counts still compare.
    expect(cells("worklist.conflict")).toEqual(["4", "5", "-1", utcDay(MIDDLE)]);
    expect(overTimeRow("worklist.conflict")).not.toHaveTextContent("Rule changed");
  });

  it("says how to turn the counts on", async () => {
    await openAudit();
    const section = overTimeSection();
    expect(section).toHaveTextContent(
      "Daily counts are stored when the curator worker runs and this namespace's curator mode is on. Namespaces Set the mode under this namespace's Settings there.",
    );
    expect(section).not.toHaveTextContent("Counts are not being stored now.");
    expect(within(section).queryByRole("table")).toBeNull();
    expect(screen.queryByTestId("over-time-stored")).toBeNull();
    await userEvent.click(within(section).getByRole("button", { name: "Namespaces" }));
    expect(useStore.getState().view).toBe("browse");
  });

  it("keeps the stored days and says counts are not being stored now", async () => {
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce({ ...HISTORY, scheduled: false });
    await openAudit();
    const section = overTimeSection();
    expect(cells("audit.exact_key_store")).toEqual(["9", "6", "+3", utcDay(NEWEST)]);
    expect(screen.getByTestId("over-time-stored")).toHaveTextContent("3 of 30 days stored");
    expect(section).toHaveTextContent(
      "Counts are not being stored now. Daily counts are stored when the curator worker runs and this namespace's curator mode is on.",
    );
    expect(within(section).getByRole("button", { name: "Namespaces" })).toBeInTheDocument();
  });

  it("says the first count is stored within a day", async () => {
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce({ ...HISTORY, codes: [], days: [] });
    await openAudit();
    const section = overTimeSection();
    expect(section).toHaveTextContent("The first count is stored within a day.");
    expect(within(section).queryByRole("table")).toBeNull();
    expect(section).not.toHaveTextContent("Daily counts are stored when");
  });

  it("says within three days at a three-day cadence", async () => {
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce({
      ...HISTORY,
      codes: [],
      days: [],
      // Past two days: rounded up.
      cadence_seconds: 2 * 86_400 + 1,
    });
    await openAudit();
    expect(overTimeSection()).toHaveTextContent("The first count is stored within 3 days.");
  });

  it("shows one stored day without a change", async () => {
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce({ ...HISTORY, days: [HISTORY.days[0]] });
    await openAudit();
    expect(cells("audit.exact_key_store")).toEqual(["9", "—", "—", utcDay(NEWEST)]);
    expect(
      within(overTimeSection())
        .getAllByRole("columnheader")
        .map((h) => h.textContent),
    ).toEqual(["Finding", `Newest · ${utcDay(NEWEST)}`, "First", "Change", "Last rose"]);
    expect(screen.getByTestId("over-time-stored")).toHaveTextContent(/^1 of 30 days stored$/);
  });

  it("says no finding was above zero on the days stored", async () => {
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce({
      ...HISTORY,
      days: HISTORY.days.map((d) => ({ ...d, counts: {}, rose: [] })),
    });
    await openAudit();
    const section = overTimeSection();
    expect(section).toHaveTextContent("No finding was above zero on the 3 days stored.");
    expect(within(section).queryByRole("table")).toBeNull();
    expect(screen.getByTestId("over-time-stored")).toHaveTextContent("3 of 30 days stored");
  });

  it("names the kinds not shown to the role", async () => {
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce({
      ...HISTORY,
      not_shown: ["worklist.proposal", "worklist.a_later_kind"],
    });
    await openAudit();
    // A kind the card knows by its label, another by its words.
    expect(screen.getByTestId("over-time-not-shown")).toHaveTextContent(
      /^Not shown to your role: Proposals, A later kind\.$/,
    );
    // A hidden kind is a name: it has no row and no count.
    const keys = screen.getAllByTestId("over-time-row").map((r) => r.getAttribute("data-key"));
    expect(keys).not.toContain("worklist.proposal");
    expect(keys).not.toContain("worklist.a_later_kind");
    expect(within(overTimeSection()).getByRole("table")).not.toHaveTextContent("Proposals");
  });

  it("reads not counted for a code that did not run on the newest day", async () => {
    const [newest, middle, first] = HISTORY.days;
    const { "audit.exact_key_store": _left, ...counted } = newest.counts;
    const { "worklist.conflict": _out, ...before } = first.counts;
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce({
      ...HISTORY,
      days: [
        { ...newest, counts: counted, not_run: ["audit.exact_key_store"], rose: [], complete: false },
        middle,
        { ...first, counts: before, not_run: ["worklist.conflict"] },
      ],
    });
    await openAudit();
    // Not a zero, and nothing to subtract.
    expect(cells("audit.exact_key_store")).toEqual(["not counted", "6", "—", "—"]);
    expect(cells("worklist.conflict")).toEqual(["4", "not counted", "—", utcDay(MIDDLE)]);
  });

  it("a validation row shows its sentence and links to the checks page", async () => {
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce(HISTORY);
    await openAudit();
    const row = overTimeRow("validate.orphan_chunks");
    expect(row).not.toHaveTextContent(CHECK_SENTENCE);
    const label = within(row).getByRole("button", { name: "Orphan chunks" });
    expect(label).toHaveAttribute("aria-expanded", "false");
    await userEvent.click(label);
    expect(label).toHaveAttribute("aria-expanded", "true");
    expect(within(row).getByTestId("over-time-check")).toHaveTextContent(CHECK_SENTENCE);
    const link = within(row).getByRole("link", { name: /About the checks/ });
    expect(link.getAttribute("href")).toMatch(/\/features\/namespaces-and-sharing#reading-a-namespaces-health$/);
    // The table with a sentence open: a caption, column headers and named buttons.
    expect(await axeViolations(overTimeSection())).toEqual([]);
    await userEvent.click(label);
    expect(within(row).queryByTestId("over-time-check")).toBeNull();
  });

  it("an audit row opens its finding in the card", async () => {
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce(HISTORY);
    await openAudit();
    expect(screen.queryByTestId("audit-finding-detail")).toBeNull();
    await userEvent.click(
      within(overTimeRow("audit.exact_key_store")).getByRole("button", {
        name: "Show Exact-key store in the findings",
      }),
    );
    expect(await screen.findByTestId("audit-finding-detail")).toHaveTextContent("6606 gets against 52 searches.");
    // The focus is on the finding's toggle, which says the row is open.
    expect(screen.getByRole("button", { name: "Hide details for Exact-key store" })).toHaveFocus();
    // A code the audit above does not list is text: there is no finding to open.
    expect(within(overTimeRow("audit.hash_keys")).queryByRole("button")).toBeNull();
    expect(overTimeRow("audit.hash_keys")).toHaveTextContent("Hash keys");
  });

  it("a worklist row opens the worklist card", async () => {
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce(HISTORY);
    await openAudit();
    expect(namespaceWorklist).not.toHaveBeenCalled();
    await userEvent.click(
      within(overTimeRow("worklist.conflict")).getByRole("button", { name: "Open the worklist: Conflicts" }),
    );
    await waitFor(() => expect(namespaceWorklist).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(screen.getAllByTestId("assistant-card").map((c) => c.getAttribute("data-card"))).toEqual([
        "namespace.audit",
        "namespace.worklist",
      ]),
    );
  });

  it("a blocked worklist row is off with its reason", async () => {
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce(HISTORY);
    await openAudit();
    // The worklist starter is off while an answer comes in, and so is the row.
    act(() => useChat.setState({ answering: true }));
    const label = within(overTimeRow("worklist.conflict")).getByRole("button", {
      name: "Open the worklist: Conflicts",
    });
    expect(label).toHaveAttribute("aria-disabled", "true");
    expect(label).toHaveAccessibleDescription("An answer is still coming in.");
    await userEvent.click(label);
    expect(namespaceWorklist).not.toHaveBeenCalled();
    expect(screen.getAllByTestId("assistant-card")).toHaveLength(1);
  });

  it("a card read in another namespace shows its rows as text", async () => {
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce({ ...HISTORY, scheduled: false });
    await openAudit();
    act(() => useStore.setState({ identity: { org: "dev", namespace: "other", agent: "loom-ui" } }));
    const section = overTimeSection();
    expect(within(section).queryByRole("button")).toBeNull();
    expect(overTimeRow("worklist.conflict")).toHaveTextContent("Conflicts");
    // The sentence stays; the link to the page of the header's namespace goes.
    expect(section).toHaveTextContent("Counts are not being stored now.");
    expect(section).not.toHaveTextContent("Set the mode under");
  });

  it("a narrowed token is not asked for the history and the card says why", async () => {
    localStorage.setItem("loom_token_v1", token({ read_user_id: "ada" }));
    await openAudit();
    expect(namespaceFindingsHistory).not.toHaveBeenCalled();
    const section = overTimeSection();
    expect(section).toHaveTextContent("Stored counts need a token for the whole namespace.");
    expect(within(section).queryByRole("table")).toBeNull();
    // The audit is read and shown.
    expect(auditNamespace).toHaveBeenCalledTimes(1);
    expect(screen.getAllByTestId("audit-finding")).toHaveLength(3);
  });

  it("leaves the section out when the server does not serve the op", async () => {
    vi.mocked(namespaceFindingsHistory).mockRejectedValueOnce(new ApiError({ status: 404, code: "UNKNOWN_OP" }));
    const card = await openAudit();
    await within(card).findByTestId("assistant-card-provenance");
    expect(screen.queryByTestId("audit-over-time")).toBeNull();
    expect(within(card).queryByRole("heading", { name: "Over time" })).toBeNull();
    expect(screen.getAllByTestId("audit-finding")).toHaveLength(3);
    expect(card).not.toHaveTextContent("could not be read");
  });

  it("a restored card shows its stored table without a read", async () => {
    // A stored conversation's card, read in another visit: the audit with the compact table.
    const readAt = Date.now() - 3 * 86_400_000;
    const turn: Turn = {
      id: "restored",
      question: STARTER,
      answer: "",
      state: "card",
      card: { op: "namespace.audit", args: {}, data: { ...AUDIT, over_time: overTime(HISTORY) }, readAt },
      at: readAt,
    };
    useChat.setState({ id: "c1", namespace: "team-alerts", turns: [turn] });
    render(<InsightsHarness />);
    const card = await screen.findByTestId("assistant-card");
    expect(within(card).getByTestId("assistant-card-provenance")).toHaveTextContent(/^Read /);
    expect(cells("audit.exact_key_store")).toEqual(["9", "6", "+3", utcDay(NEWEST)]);
    expect(screen.getByTestId("over-time-stored")).toHaveTextContent("3 of 30 days stored");
    expect(auditNamespace).not.toHaveBeenCalled();
    expect(namespaceFindingsHistory).not.toHaveBeenCalled();
  });

  it("a card stored without the counts shows no section", async () => {
    const readAt = Date.now() - 3 * 86_400_000;
    const turn: Turn = {
      id: "restored",
      question: STARTER,
      answer: "",
      state: "card",
      card: { op: "namespace.audit", args: {}, data: AUDIT, readAt },
      at: readAt,
    };
    useChat.setState({ id: "c1", namespace: "team-alerts", turns: [turn] });
    render(<InsightsHarness />);
    await screen.findByTestId("audit-summary");
    expect(screen.queryByTestId("audit-over-time")).toBeNull();
  });

  it("keeps the audit when the history fails to load", async () => {
    vi.mocked(namespaceFindingsHistory).mockRejectedValueOnce(new Error("upstream timed out"));
    const card = await openAudit();
    // The audit's summary and findings are the card's; the failed read is said, never
    // drawn as an empty or zero table.
    expect(screen.getByTestId("audit-summary")).toHaveTextContent("1 critical, 1 warning, 1 info");
    expect(screen.getAllByTestId("audit-finding")).toHaveLength(3);
    expect(within(card).queryByTestId("assistant-card-refused")).toBeNull();
    const section = overTimeSection();
    expect(section).toHaveTextContent("The stored counts could not be read. Read again to retry.");
    expect(within(section).queryByRole("table")).toBeNull();
    expect(screen.queryByTestId("over-time-stored")).toBeNull();

    // Read again reads both again; the counts that answer now are shown.
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce(HISTORY);
    await userEvent.click(within(card).getByRole("button", { name: "Read again" }));
    await waitFor(() => expect(auditNamespace).toHaveBeenCalledTimes(2));
    expect(namespaceFindingsHistory).toHaveBeenCalledTimes(2);
    await waitFor(() => expect(cells("audit.exact_key_store")).toEqual(["9", "6", "+3", utcDay(NEWEST)]));
    expect(overTimeSection()).not.toHaveTextContent("could not be read");
  });

  // Fails when the choice is not sent, is sent before it is made, resets the audit's
  // window, or is lost by the audit's window or a Read again.
  it("the Over time select reads the stored counts again over 90 days", async () => {
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce(HISTORY);
    const card = await openAudit();
    // The first read names no window: the op's default.
    expect(vi.mocked(namespaceFindingsHistory).mock.calls[0][1]?.days).toBeUndefined();
    expect(screen.getByTestId("over-time-stored")).toHaveTextContent("3 of 30 days stored");
    const select = overTimeSelect(card) as HTMLElement;
    expect(select).toHaveTextContent("30 days");
    // It follows the audit's window in the card's controls, above the body it reads again.
    const audit = within(card).getByLabelText("Audit window");
    expect(audit.compareDocumentPosition(select) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(select.compareDocumentPosition(overTimeSection()) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    // The three reads that follow answer over 90 days; a later test reads the default.
    const ninety = { ...HISTORY, window_days: 90 };
    vi.mocked(namespaceFindingsHistory)
      .mockResolvedValueOnce(ninety)
      .mockResolvedValueOnce(ninety)
      .mockResolvedValueOnce(ninety);
    await pick(select, "90");
    await waitFor(() => expect(namespaceFindingsHistory).toHaveBeenCalledTimes(2));
    expect(vi.mocked(namespaceFindingsHistory).mock.calls[1][0]).toEqual({ org: "dev", namespace: "team-alerts" });
    expect(vi.mocked(namespaceFindingsHistory).mock.calls[1][1]).toMatchObject({ days: 90 });
    // The whole card is read again, the audit over the window it had.
    expect(auditNamespace).toHaveBeenCalledTimes(2);
    expect(vi.mocked(auditNamespace).mock.calls[1][1]).toMatchObject({ windowSeconds: 7 * 86_400 });
    await waitFor(() => expect(screen.getByTestId("over-time-stored")).toHaveTextContent("3 of 90 days stored"));
    expect(overTimeSelect(card)).toHaveTextContent("90 days");

    // The audit's window keeps the chosen days, and the choice kept the audit's window.
    await pick(within(card).getByLabelText("Audit window"), String(30 * 86_400));
    await waitFor(() => expect(namespaceFindingsHistory).toHaveBeenCalledTimes(3));
    expect(vi.mocked(namespaceFindingsHistory).mock.calls[2][1]).toMatchObject({ days: 90 });
    expect(vi.mocked(auditNamespace).mock.calls[2][1]).toMatchObject({ windowSeconds: 30 * 86_400 });
    await userEvent.click(within(card).getByRole("button", { name: "Read again" }));
    await waitFor(() => expect(namespaceFindingsHistory).toHaveBeenCalledTimes(4));
    expect(vi.mocked(namespaceFindingsHistory).mock.calls[3][1]).toMatchObject({ days: 90 });
    expect(vi.mocked(auditNamespace).mock.calls[3][1]).toMatchObject({ windowSeconds: 30 * 86_400 });
    await waitFor(() => expect(overTimeSelect(card)).toHaveTextContent("90 days"));
    expect(await axeViolations(card)).toEqual([]);
  });

  // Fails when the select is offered where no stored count was read: its choice would
  // read nothing the card shows.
  it("no Over time select where the counts were not read", async () => {
    // Where the counts were read the select is offered: each absence below is the card's choice.
    expect(overTimeSelect(await openAudit())).not.toBeNull();
    cleanup();
    resetInsights();

    // A token narrowed to one user: the server refuses it the stored counts.
    localStorage.setItem("loom_token_v1", token({ read_user_id: "ada" }));
    const narrowed = await openAudit();
    expect(overTimeSection()).toHaveTextContent("Stored counts need a token for the whole namespace.");
    expect(overTimeSelect(narrowed)).toBeNull();
    expect(within(narrowed).getByLabelText("Audit window")).toBeInTheDocument();
    cleanup();
    resetInsights();
    localStorage.clear();

    // A server that does not serve the op.
    vi.mocked(namespaceFindingsHistory).mockRejectedValueOnce(new ApiError({ status: 404, code: "UNKNOWN_OP" }));
    const absent = await openAudit();
    await within(absent).findByTestId("assistant-card-provenance");
    expect(screen.queryByTestId("audit-over-time")).toBeNull();
    expect(overTimeSelect(absent)).toBeNull();
    cleanup();
    resetInsights();

    // A card stored without the counts.
    const readAt = Date.now() - 3 * 86_400_000;
    const turn: Turn = {
      id: "restored",
      question: STARTER,
      answer: "",
      state: "card",
      card: { op: "namespace.audit", args: {}, data: AUDIT, readAt },
      at: readAt,
    };
    useChat.setState({ id: "c1", namespace: "team-alerts", turns: [turn] });
    render(<InsightsHarness />);
    await screen.findByTestId("audit-summary");
    expect(overTimeSelect(screen.getByTestId("assistant-card"))).toBeNull();
    cleanup();
    resetInsights();

    // A first read that failed: the card holds no answer.
    vi.mocked(auditNamespace).mockRejectedValueOnce(new Error("upstream timed out"));
    render(<InsightsHarness />);
    await userEvent.click(await screen.findByRole("button", { name: STARTER }));
    await screen.findByTestId("assistant-card-refused");
    const failed = screen.getByTestId("assistant-card");
    expect(overTimeSelect(failed)).toBeNull();
    expect(within(failed).getByLabelText("Audit window")).toBeInTheDocument();
  });

  // Fails when stored counts that could not be read leave no way to choose their window.
  it("offers the Over time select where the stored counts failed to load", async () => {
    vi.mocked(namespaceFindingsHistory).mockRejectedValueOnce(new Error("upstream timed out"));
    const card = await openAudit();
    expect(overTimeSection()).toHaveTextContent("The stored counts could not be read. Read again to retry.");
    expect(overTimeSelect(card)).toHaveTextContent("30 days");
  });

  // Fails when a stored card reads again to show its window, shows the default over a
  // stored choice, or sends a stored value the card does not offer.
  it("a restored card shows the window it was read with", async () => {
    const readAt = Date.now() - 3 * 86_400_000;
    const data = { ...AUDIT, over_time: overTime({ ...HISTORY, window_days: 90 }) };
    const restored = (overTimeDays: number): Turn => ({
      id: "restored",
      question: STARTER,
      answer: "",
      state: "card",
      card: { op: "namespace.audit", args: { overTimeDays }, data, readAt },
      at: readAt,
    });
    useChat.setState({ id: "c1", namespace: "team-alerts", turns: [restored(90)] });
    render(<InsightsHarness />);
    const card = await screen.findByTestId("assistant-card");
    expect(overTimeSelect(card)).toHaveTextContent("90 days");
    expect(screen.getByTestId("over-time-stored")).toHaveTextContent("3 of 90 days stored");
    expect(auditNamespace).not.toHaveBeenCalled();
    expect(namespaceFindingsHistory).not.toHaveBeenCalled();
    cleanup();
    resetInsights();

    // A stored value that is not one of the card's windows reads as unset.
    useChat.setState({ id: "c1", namespace: "team-alerts", turns: [restored(45)] });
    render(<InsightsHarness />);
    const other = await screen.findByTestId("assistant-card");
    expect(overTimeSelect(other)).toHaveTextContent("30 days");
    const again = within(other).getByRole("button", { name: "Read again" });
    await waitFor(() => expect(again).not.toHaveAttribute("aria-disabled"));
    await userEvent.click(again);
    await waitFor(() => expect(namespaceFindingsHistory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(namespaceFindingsHistory).mock.calls[0][1]?.days).toBeUndefined();
  });

  it("a failed audit fails the card whatever the history answered, and the window reads both again", async () => {
    vi.mocked(auditNamespace).mockRejectedValueOnce(new Error("upstream timed out"));
    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce(HISTORY);
    render(<InsightsHarness />);
    await userEvent.click(await screen.findByRole("button", { name: STARTER }));
    expect(await screen.findByTestId("assistant-card-refused")).toHaveTextContent("Couldn't read the audit");
    expect(screen.queryByTestId("audit-over-time")).toBeNull();

    vi.mocked(namespaceFindingsHistory).mockResolvedValueOnce(HISTORY);
    await userEvent.click(screen.getByLabelText("Audit window"));
    await userEvent.click(await screen.findByText("30 days"));
    await screen.findByTestId("audit-summary");
    expect(namespaceFindingsHistory).toHaveBeenCalledTimes(2);
    // The audit's window does not reach the stored counts: the same scope, nothing else.
    expect(vi.mocked(namespaceFindingsHistory).mock.calls[1][0]).toEqual({ org: "dev", namespace: "team-alerts" });
    expect(cells("audit.exact_key_store")).toEqual(["9", "6", "+3", utcDay(NEWEST)]);
  });
});
