import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  draftSkillFromMemories,
  getMemory,
  getMemoryById,
  listMemories,
  listRunsPage,
  type Identity,
  type MemoryById,
  type MemoryDetail,
  type MemoryListEntry,
  type MemoryListResponse,
  type MyNamespaceEntry,
  type RunRow,
  type SkillDraftResponse,
  type SkillMemoryRef,
  type WhoAmI,
} from "../../api";
import {
  curatorStatus,
  type CuratorCorrectionLink,
  type CuratorDraft,
  type CuratorFinding,
  type CuratorFlagged,
  type CuratorLastPass,
  type CuratorProposals,
  type CuratorReports,
  type CuratorSetup,
  type CuratorStatus,
  type CuratorStewardship,
} from "../../api/curator";
import { ApiError } from "../../lib/errors";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { STATE_LABEL } from "../../lib/stewardship";
import { axeViolations } from "../../test/axe";
import { must } from "../../test/must";
import { generatedOpsText } from "../../test/opNames";
import { CuratorPanel } from "./Curator";

// The module's constants stay real: the panel reads how many findings it asks for from it.
vi.mock("../../api/curator", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/curator")>()),
  curatorStatus: vi.fn(),
}));
// The read by id that names the identity holding a finding's fact, the run list a role
// below admin is shown the newest pass from, and what a start of a skill draft reads.
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  getMemory: vi.fn(),
  getMemoryById: vi.fn(),
  listRunsPage: vi.fn(),
  listMemories: vi.fn(),
  draftSkillFromMemories: vi.fn(),
  checkSkill: vi.fn(async () => ({ ok: false, refusals: [], findings: [], operations: [] })),
}));

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "acme",
  roles: ["USER"],
  namespaces: ["team"],
};

const member = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

/** The signed-in person's role on the namespace the panel reads. */
function seed(role: MyNamespaceEntry["role"]) {
  act(() => {
    useStore.setState({
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      whoami: person,
      myNamespaces: [member(role)],
      inspectedMemoryKey: null,
    });
  });
}

const finding = (key: string, code: string, title: string, over: Partial<CuratorFinding> = {}): CuratorFinding => ({
  memory_id: `id-${key}`,
  memory_key: key,
  code,
  title,
  count: 0,
  ref: "",
  ...over,
});

/** The row a read by id answers: the fact, and the identity that holds it under its key. */
const held = (id: string, key: string, over: Partial<MemoryById> = {}): MemoryById => ({
  found: true,
  memory_id: id,
  namespace: "team",
  memory_key: key,
  value: null,
  version: 1,
  pinned: false,
  created_at: null,
  agent: "support",
  user_id: "-",
  session_id: "-",
  ...over,
});

const PIN_TITLE =
  "Served on 3 or more of the last 7 days, or to 3 or more readers in them; a pin stamps the fact with the person who pins it";
const BREADTH_UNREAD = {
  code: "breadth_unread",
  title: "Facts read by many readers are not listed: the read record could not be counted",
};
/** A pin candidate as the server lists it. */
const candidate = (key: string, over: Partial<CuratorFinding>) => finding(key, "served_often", PIN_TITLE, over);

/** Every section, as a server on this build answers an admin. One finding carries a code
 *  and a title this build has no words for. */
const FULL: CuratorStatus = {
  proposals: { pending: 3, oldest_days: 12, filed_7d: 5, decided_7d: 2, unavailable: "" },
  flagged: {
    items: [
      finding("refund-window", "harm_reported", "Reported harmful", { count: 4 }),
      finding("sla-hours", "escalated_twice", "Escalated by two reviewers", { count: 2 }),
    ],
    unavailable: "",
  },
  stale: {
    items: [
      finding("upload-backoff", "stale_link", "Linked code changed", { ref: "src/uploads/retry.py::retry_upload" }),
    ],
    unavailable: "",
  },
  primer: {
    guide_tokens: 120,
    guide_budget_tokens: 200,
    pinned: 3,
    pinned_tokens: 620,
    pinned_budget_tokens: 500,
    over: true,
    unavailable: "",
  },
  pin: { items: [finding("deploy-checklist", "served_often", PIN_TITLE, { count: 5 })], unavailable: "" },
  unpin: {
    items: [finding("spring-sale-banner", "unused_pin", "Pinned, with no use labelled in 30 days")],
    unavailable: "",
  },
};

const CARDS = ["Proposals", "Needs a second look", "Out of date", "Startup budget", "Worth pinning", "Pins to remove"];

/** A namespace's reports as the server answers them when it read them and none is open. */
const NO_REPORTS: CuratorReports = {
  missing: 0,
  incorrect: 0,
  outdated: 0,
  oldest_at: null,
  documents: [],
  not_listed: 0,
  unavailable: "",
};
/** Reports the server did not read: it sends the code and no count. */
const unread = (code: string): CuratorReports => ({ ...NO_REPORTS, unavailable: code });
const REPORTED = "Reported incorrect or outdated";
/** A fact with `count` open reports, the newest of them `ref`. */
const problem = (key: string, count: number, ref: string) => finding(key, "problem_reported", REPORTED, { count, ref });
/** The newest correction on a report as the server sends it: closed, with no plan, opened
 *  by the curator's pass. */
const correction = (over: Partial<CuratorCorrectionLink> = {}): CuratorCorrectionLink => ({
  correction_id: "cor-41",
  state: "closed",
  result: "",
  plan_state: "",
  by_curator: true,
  ...over,
});
/** A fact with one open report and `link` as the newest correction on it. */
const corrected = (key: string, link: CuratorCorrectionLink | null) => ({
  ...problem(key, 1, "r-1"),
  correction: link,
});
/** The address of one correction in the Corrections tab for the namespace on screen. */
const correctionHref = (id: string) => `/admin/review_queue?namespace=team&tab=corrections&correction=${id}`;
const OPEN_CORRECTION = "Open the correction on refund-window";
/** Every section, with `flagged` as given over a section that lists nothing. */
const reported = (flagged: Partial<CuratorFlagged>): CuratorStatus => ({
  ...FULL,
  flagged: { items: [], unavailable: "", ...flagged },
});
/** A time `hours` from now (before it when negative), as the server serves one. */
const at = (hours: number) => new Date(Date.now() + hours * 3_600_000).toISOString();

beforeEach(() => {
  window.history.replaceState(null, "", "/admin/review_queue?tab=curator");
  resetNamespaceRoleCache();
  // A test that opens a finding says what the read by id answers.
  vi.mocked(getMemoryById).mockReset();
  // No pass has run unless a test says so.
  vi.mocked(listRunsPage).mockReset();
  vi.mocked(listRunsPage).mockResolvedValue({ runs: [], total: 0, paged: true });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useStore.setState({
    whoami: null,
    myNamespaces: null,
    inspectedMemoryKey: null,
    inspectedAgent: "",
    inspectedOwner: null,
  });
});

/** Renders the panel for an admin over `status`, as its read on open answers it. */
async function show(status: CuratorStatus) {
  vi.mocked(curatorStatus).mockResolvedValueOnce(status);
  seed("admin");
  const view = render(<CuratorPanel />);
  await waitFor(() => expect(curatorStatus).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  return view;
}

/** Renders the panel over `status` in place of the one a test drew before. */
async function showNext(status: CuratorStatus) {
  cleanup();
  vi.mocked(curatorStatus).mockClear();
  return show(status);
}

/** The address of the Reports tab for the namespace on screen, with `rest` of its query. */
const reportsHref = (rest = "") => `/admin/review_queue?namespace=team&tab=reports${rest}`;

const card = (title: string) => screen.getByRole("region", { name: title });
const cards = () => screen.queryAllByRole("heading", { level: 2 }).map((h) => h.textContent);
/** `n` flagged findings, keyed `fact-0` onwards. */
const many = (n: number) =>
  Array.from({ length: n }, (_, i) => finding(`fact-${i}`, "harm_reported", "Reported harmful"));
/** The keys the card `title` draws, one a row. */
const keysOf = (title: string) => within(card(title)).queryAllByRole("button", { name: /^fact-\d+$/ });
/** The control that draws the rest of a folded card. */
const SHOW_OTHER = /^Show the other/;
/** The row of the finding whose key opens `key`. */
const rowOf = (title: string, key: string) =>
  must(within(card(title)).getByRole("button", { name: key }).closest("tr"), `the row of ${key}`);

describe("CuratorPanel", () => {
  it("shows one card per section with the server's titles", async () => {
    const { container } = await show(FULL);
    // One call, for every section of the namespace on screen.
    expect(vi.mocked(curatorStatus).mock.calls[0][0]).toEqual({ org: "acme", namespace: "team" });
    expect(cards()).toEqual(CARDS);
    // No list is folded or as long as the tab asked for, so none says it is cut.
    expect(screen.queryByText(/^Showing/)).toBeNull();

    const proposals = within(card("Proposals"));
    for (const [label, value] of [
      ["Pending", "3"],
      ["Oldest waiting", "12 days"],
      ["Filed in 7 days", "5"],
      ["Decided in 7 days", "2"],
    ])
      expect(must(proposals.getByText(label).parentElement, label)).toHaveTextContent(value);

    // Each finding says why in the words the server sent, a code this build does not
    // know included, with its key and its count.
    expect(within(rowOf("Needs a second look", "refund-window")).getByText("Reported harmful")).toBeInTheDocument();
    expect(within(rowOf("Needs a second look", "refund-window")).getByText("4")).toBeInTheDocument();
    expect(within(rowOf("Needs a second look", "sla-hours")).getByText("Escalated by two reviewers")).toBeVisible();
    const stale = rowOf("Out of date", "upload-backoff");
    expect(within(stale).getByText("Linked code changed")).toBeInTheDocument();
    expect(within(stale).getByText("src/uploads/retry.py::retry_upload")).toBeInTheDocument();
    expect(within(rowOf("Worth pinning", "deploy-checklist")).getByText(PIN_TITLE)).toBeInTheDocument();
    expect(within(rowOf("Worth pinning", "deploy-checklist")).getByText("5")).toBeInTheDocument();
    expect(
      within(rowOf("Pins to remove", "spring-sale-banner")).getByText("Pinned, with no use labelled in 30 days"),
    ).toBeInTheDocument();

    // The guide and the pinned facts, each against its budget.
    const budget = within(card("Startup budget"));
    expect(budget.getByRole("meter", { name: "Guide" })).toHaveAttribute("aria-valuetext", "120 of 200 tokens");
    expect(budget.getByRole("meter", { name: "Pinned facts" })).toHaveAttribute(
      "aria-valuetext",
      "3 facts, 620 of 500 tokens",
    );
    expect(budget.getByText("Over budget")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  // The `proposals` section of a server that counts decisions: 2 and 3 in a week, 8 and 30 in
  // the 30 days, one of them a person's decision against the model's opinion.
  const DECIDED = {
    ...FULL.proposals,
    pending: 3,
    oldest_days: 12,
    filed_7d: 5,
    decided_7d: 5,
    accepted_7d: 2,
    rejected_7d: 3,
    accepted_30d: 8,
    rejected_30d: 30,
    overridden_30d: 1,
    overridden_since: "2026-01-05T09:00:00.000Z",
    overridden_unavailable: "",
  };
  const COUNTS = "Last 7 days: 2 accepted, 3 rejected. Last 30 days: 8 accepted, 30 rejected.";
  /** The card's line at 14 Feb 2026, 40 days after the stored opinions begin. */
  async function decidedLine(over: Partial<CuratorProposals> = {}) {
    vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-02-14T09:00:00Z") });
    try {
      await showNext({ proposals: { ...DECIDED, ...over } });
      return must(within(card("Proposals")).getByText(/^Last 7 days/), "the decided line").textContent;
    } finally {
      vi.useRealTimers();
    }
  }

  // Fails when the line is missing under the four figures, when a 7-day count is shown for
  // 30 days or accepted for rejected, when the decisions against the model's opinion are
  // left out, shown for a namespace with no stored opinion, or shown as 0 when they were
  // not counted.
  it("shows what was accepted and rejected over 7 and 30 days", async () => {
    expect(await decidedLine()).toBe(`${COUNTS} People decided against the model's opinion 1 time.`);
    expect(within(card("Proposals")).getByText("Decided in 7 days").parentElement).toHaveTextContent("5");
    expect(await axeViolations(document.body)).toEqual([]);
    expect(await decidedLine({ overridden_30d: 4 })).toBe(
      `${COUNTS} People decided against the model's opinion 4 times.`,
    );
    expect(await decidedLine({ overridden_30d: 0 })).toBe(
      `${COUNTS} People decided against the model's opinion 0 times.`,
    );
    expect(await decidedLine({ overridden_30d: 0, overridden_since: null })).toBe(COUNTS);
    expect(await decidedLine({ overridden_30d: 0, overridden_since: null, overridden_unavailable: "too_large" })).toBe(
      `${COUNTS} Decisions against the model's opinion are not counted: there are too many to read.`,
    );
    expect(await decidedLine({ overridden_30d: 0, overridden_since: null, overridden_unavailable: "later" })).toBe(
      `${COUNTS} Decisions against the model's opinion are not available.`,
    );
  });

  // Fails when a count that covers less than the 30 days reads as the whole period's, or
  // when a time 30 days back or earlier is shown as a limit.
  it("says since when decisions against the opinion are counted", async () => {
    expect(await decidedLine({ overridden_since: "2026-02-02T09:00:00.000Z" })).toBe(
      `${COUNTS} People decided against the model's opinion 1 time since Feb 2, as far back as the stored opinions reach.`,
    );
    // Exactly 30 days back: the count covers the whole period.
    expect(await decidedLine({ overridden_since: "2026-01-15T09:00:00.000Z" })).toBe(
      `${COUNTS} People decided against the model's opinion 1 time.`,
    );
  });

  // Fails when a server one build behind, whose answer holds `decided_7d` alone, gets a line
  // of zeros.
  it("shows no decision line for a server that sends none", async () => {
    await show(FULL);
    expect(within(card("Proposals")).getByText("Decided in 7 days")).toBeInTheDocument();
    expect(within(card("Proposals")).queryByText(/Last 7 days/)).toBeNull();
    expect(within(card("Proposals")).queryByText(/model's opinion/)).toBeNull();
  });

  const OVER_CAP = "More proposals are pending than the Proposals tab lists at once.";
  const queue = (over: Partial<CuratorProposals>): CuratorStatus => ({
    ...FULL,
    proposals: { pending: 3, oldest_days: 12, filed_7d: 5, decided_7d: 2, unavailable: "", ...over },
  });

  // Fails when a queue longer than one listing of the Proposals tab reads as all of it.
  it("says when more proposals wait than the Proposals tab lists", async () => {
    await show(queue({ over_scan_cap: true }));
    expect(within(card("Proposals")).getByText(OVER_CAP)).toBeInTheDocument();
  });

  // Fails when the proposals whose stored opinion is no longer served are not counted, or
  // when one of them "need" a new opinion.
  it("counts the proposals that need a new opinion", async () => {
    await show(queue({ opinion_withheld: 3 }));
    expect(within(card("Proposals")).getByText("3 need a new opinion.")).toBeInTheDocument();
    await showNext(queue({ opinion_withheld: 1 }));
    expect(within(card("Proposals")).getByText("1 needs a new opinion.")).toBeInTheDocument();
  });

  // Fails when an absent field reads as a fact about the queue, or when a section that was
  // not computed says more than its reason.
  it("draws neither line for a server that sends neither, and neither beside an unavailable section", async () => {
    const neither = () => {
      expect(within(card("Proposals")).queryByText(OVER_CAP)).toBeNull();
      expect(within(card("Proposals")).queryByText(/new opinion/)).toBeNull();
    };
    await show(FULL);
    neither();
    await showNext(queue({ over_scan_cap: false, opinion_withheld: 0 }));
    neither();
    await showNext(queue({ unavailable: "too_large", over_scan_cap: true, opinion_withheld: 3 }));
    expect(within(card("Proposals")).getByText("Too many rows to list here")).toBeInTheDocument();
    neither();
  });

  it("asks for no findings below admin and shows the shared role line", async () => {
    seed("writer");
    const { container } = render(<CuratorPanel />);
    expect(await screen.findByText("Needs admin on team. An admin of it can grant that.")).toBeVisible();
    // No pass has run: the line is the whole tab, with no card, no error and no sentence of
    // the tab's own.
    await waitFor(() => expect(listRunsPage).toHaveBeenCalledTimes(1));
    expect(container).toHaveTextContent(/^Needs admin on team\. An admin of it can grant that\.$/);
    expect(cards()).toEqual([]);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(curatorStatus).not.toHaveBeenCalled();
  });

  it("says why a section is unavailable", async () => {
    await show({
      ...FULL,
      flagged: { items: [], unavailable: "too_large" },
      stale: { items: [], unavailable: "" },
      primer: { ...must(FULL.primer, "the primer"), pinned: 0, pinned_tokens: 0, unavailable: "too_large" },
      unpin: { items: [], unavailable: "no_usage_labels" },
    });
    const flagged = within(card("Needs a second look"));
    expect(flagged.getByText("Too many rows to list here")).toBeInTheDocument();
    expect(flagged.queryByRole("table")).toBeNull();
    expect(flagged.queryByText("Nothing to do")).toBeNull();
    const unpin = within(card("Pins to remove"));
    expect(unpin.getByText("No usage labels in this namespace yet")).toBeInTheDocument();
    expect(unpin.queryByText("Nothing to do")).toBeNull();
    // The guide is measured; the pinned facts say why they are not.
    const budget = within(card("Startup budget"));
    expect(budget.getAllByRole("meter")).toHaveLength(1);
    // The card lists no row, so its words name what was not measured.
    expect(budget.getByText("Too many pinned facts to measure")).toBeInTheDocument();
    expect(budget.queryByText("Too many rows to list here")).toBeNull();
    // A section that was computed and lists nothing says so.
    expect(within(card("Out of date")).getByText("Nothing to do")).toBeInTheDocument();
    expect(cards()).toEqual(CARDS);
  });

  it("lists a fact whose cited document is gone", async () => {
    // Fails when the card drops either title or the document, a row does not open its
    // fact, or the rule that lists such a fact is missing.
    const stale = {
      items: [
        finding("refund-window", "source_changed", "Source document changed", { ref: "document:kb://refunds.md" }),
        finding("returns-label", "source_gone", "Source document gone", { ref: "document:kb://returns.md" }),
      ],
      unavailable: "",
      citing_unavailable: "",
    };
    vi.mocked(getMemoryById).mockResolvedValue(held("id-returns-label", "returns-label"));
    await show({ ...FULL, stale });
    const changed = rowOf("Out of date", "refund-window");
    expect(within(changed).getByText("Source document changed")).toBeInTheDocument();
    expect(within(changed).getByText("document:kb://refunds.md")).toBeInTheDocument();
    const gone = rowOf("Out of date", "returns-label");
    expect(within(gone).getByText("Source document gone")).toBeInTheDocument();
    expect(within(gone).getByText("document:kb://returns.md")).toBeInTheDocument();
    const out = within(card("Out of date"));
    expect(
      out.getByText(
        "A fact that cites a document is listed when the document's title or text changes or the document is deleted. Saving the fact's text takes it off the list.",
      ),
    ).toBeInTheDocument();
    expect(out.queryByText(/are not shown/)).toBeNull();
    // The rule belongs to this card alone.
    expect(within(card("Needs a second look")).queryByText(/cites a document/)).toBeNull();
    // The row opens its fact, as every finding does.
    await userEvent.click(out.getByRole("button", { name: "returns-label" }));
    await waitFor(() => expect(useStore.getState().inspectedMemoryKey).toBe("returns-label"));
    expect(vi.mocked(getMemoryById).mock.calls[0]?.slice(0, 2)).toEqual(["acme", "id-returns-label"]);
  });

  it("says when the citing facts were not read", async () => {
    // Fails when a list that leaves out the facts citing a document reads as the whole
    // list, or drops the facts it does hold.
    const kept = must(FULL.stale, "the stale section").items;
    const said: Record<string, string> = {
      too_large:
        "More facts cite a document than this list reads, so facts whose cited document changed or was deleted are not shown.",
      unavailable:
        "The cited documents could not be read, so facts whose cited document changed or was deleted are not shown.",
      // A code a later server sends still says those facts are missing.
      paused: "Facts whose cited document changed or was deleted are not shown.",
    };
    for (const [code, words] of Object.entries(said)) {
      const view = await show({ ...FULL, stale: { items: kept, unavailable: "", citing_unavailable: code } });
      const out = within(card("Out of date"));
      expect(out.getByText(words)).toBeInTheDocument();
      expect(out.getByText(/Saving the fact's text takes it off the list/)).toBeInTheDocument();
      expect(within(rowOf("Out of date", "upload-backoff")).getByText("Linked code changed")).toBeInTheDocument();
      view.unmount();
      vi.mocked(curatorStatus).mockClear();
    }
    // With no other stale fact the card says so, and still what it leaves out.
    await show({ ...FULL, stale: { items: [], unavailable: "", citing_unavailable: "too_large" } });
    const empty = within(card("Out of date"));
    expect(empty.getByText("Nothing to do")).toBeInTheDocument();
    expect(empty.getByText(said.too_large as string)).toBeInTheDocument();
  });

  it("shows days, readers and sessions", async () => {
    const { container } = await show({
      pin: {
        items: [
          candidate("deploy-checklist", { count: 5, readers: 4, sessions: 9 }),
          candidate("oncall-rota", { count: 1, readers: 4, sessions: 0 }),
          candidate("vpn-setup", { count: 0, readers: 1, sessions: 1 }),
        ],
        unavailable: "",
        partial: null,
      },
    });
    // The sentence under the title; the Count column keeps the days.
    const both = within(rowOf("Worth pinning", "deploy-checklist"));
    expect(both.getByText(PIN_TITLE)).toBeInTheDocument();
    expect(both.getByText("Served on 5 of 7 days to 4 readers in 9 sessions")).toBeInTheDocument();
    expect(both.getByText("5")).toBeInTheDocument();
    // No read named a session: none is printed as 0.
    expect(
      within(rowOf("Worth pinning", "oncall-rota")).getByText("Served on 1 of 7 days to 4 readers"),
    ).toBeInTheDocument();
    expect(
      within(rowOf("Worth pinning", "vpn-setup")).getByText("Served on 0 of 7 days to 1 reader in 1 session"),
    ).toBeInTheDocument();
    // A whole section says nothing above its table.
    expect(within(card("Worth pinning")).queryByText(BREADTH_UNREAD.title)).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("shows days alone when readers were not read", async () => {
    await show({
      ...FULL,
      pin: {
        items: [
          candidate("not-counted", { count: 5, readers: null, sessions: null }),
          // A server one release behind sends neither field.
          candidate("from-an-older-server", { count: 4 }),
        ],
        unavailable: "",
      },
    });
    const pins = within(card("Worth pinning"));
    expect(within(rowOf("Worth pinning", "not-counted")).getByText("Served on 5 of 7 days")).toBeInTheDocument();
    expect(
      within(rowOf("Worth pinning", "from-an-older-server")).getByText("Served on 4 of 7 days"),
    ).toBeInTheDocument();
    expect(pins.queryByText(/days to \d/)).toBeNull();
    // A finding of another code carries no such line.
    expect(within(card("Pins to remove")).queryByText(/Served on \d/)).toBeNull();
  });

  it("prints the section line when breadth was not read", async () => {
    await show({
      pin: {
        items: [candidate("deploy-checklist", { count: 3, readers: null, sessions: null })],
        unavailable: "",
        partial: BREADTH_UNREAD,
      },
      unpin: { items: [], unavailable: "", partial: null },
    });
    const pins = within(card("Worth pinning"));
    // Above the table, in the server's words: the list is not every candidate.
    const line = pins.getByText(BREADTH_UNREAD.title);
    expect(line.compareDocumentPosition(pins.getByRole("table")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(within(rowOf("Worth pinning", "deploy-checklist")).getByText("Served on 3 of 7 days")).toBeVisible();
    expect(within(card("Pins to remove")).queryByText(BREADTH_UNREAD.title)).toBeNull();
  });

  it("skips a section the server did not send", async () => {
    // A server on an earlier build answers three sections; a null is a section not computed.
    await show({
      proposals: FULL.proposals,
      flagged: FULL.flagged,
      stale: { items: [], unavailable: "" },
      pin: null,
    });
    expect(cards()).toEqual(["Proposals", "Needs a second look", "Out of date"]);
    expect(screen.queryByRole("meter")).toBeNull();
    expect(screen.getAllByText("Nothing to do")).toHaveLength(1);
  });

  it("links a finding to its row and prints no op or role name", async () => {
    // The answer names the write of each finding and the role it needs; the tab shows neither.
    const apply = { op: "memory.update_by_id", required_role: "admin", args: { memory_id: "id-refund-window" } };
    // Two people hold a fact under `tone`, and failed runs relied on the key: a finding each.
    const tone = (who: string) =>
      finding("tone", "graded_fails", "Relied on by runs graded fail", { memory_id: `id-tone-${who}`, count: 2 });
    const flagged = {
      items: [...(FULL.flagged?.items ?? []), tone("alice"), tone("bob")].map((f) => ({ ...f, apply })),
      unavailable: "",
    };
    const holders: Record<string, MemoryById> = {
      "id-refund-window": held("id-refund-window", "refund-window"),
      "id-tone-alice": held("id-tone-alice", "tone", { user_id: "alice" }),
      "id-tone-bob": held("id-tone-bob", "tone", { user_id: "bob", session_id: "s-9" }),
    };
    vi.mocked(getMemoryById).mockImplementation(async (_org, id) => must(holders[id], `the row of ${id}`));
    const { container } = await show({ ...FULL, flagged });
    const look = within(card("Needs a second look"));
    const opened = () => {
      const { inspectedMemoryKey: key, inspectedAgent: agent, inspectedOwner: owner } = useStore.getState();
      return { key, agent, owner };
    };

    await userEvent.click(look.getByRole("button", { name: "refund-window" }));
    // The drawer opens the fact the finding lists, read under the identity that holds it.
    await waitFor(() =>
      expect(opened()).toEqual({ key: "refund-window", agent: "support", owner: { user_id: "-", session_id: "-" } }),
    );
    // The holder is read by the finding's id, without a high-sensitivity value.
    const [org, id, opts] = vi.mocked(getMemoryById).mock.calls[0];
    expect([org, id, opts?.omit_high_value]).toEqual(["acme", "id-refund-window", true]);

    // Each finding of a key two identities hold opens its own holder's fact.
    const [alice, bob] = look.getAllByRole("button", { name: "tone" });
    act(() => useStore.getState().inspect(null));
    await userEvent.click(alice);
    await waitFor(() =>
      expect(opened()).toEqual({ key: "tone", agent: "support", owner: { user_id: "alice", session_id: "-" } }),
    );
    act(() => useStore.getState().inspect(null));
    await userEvent.click(bob);
    await waitFor(() =>
      expect(opened()).toEqual({ key: "tone", agent: "support", owner: { user_id: "bob", session_id: "s-9" } }),
    );

    expect(container.textContent).not.toMatch(/memory\.|curator\.|_by_id/);
    expect(container.textContent).not.toMatch(/\b(admin|writer|viewer)\b/i);
  });

  // Fails when a flagged finding has no way to its served revisions, when that way opens
  // another holder's fact than the key does, or when a card of another kind offers it.
  it("links a flagged fact to its served revisions", async () => {
    vi.mocked(getMemoryById).mockResolvedValue(held("id-refund-window", "refund-window", { user_id: "alice" }));
    await show(FULL);
    const row = within(rowOf("Needs a second look", "refund-window"));
    await userEvent.click(row.getByRole("button", { name: "Served revisions of refund-window" }));
    await waitFor(() => expect(useStore.getState().inspectedMemoryKey).toBe("refund-window"));
    const { inspectedAgent, inspectedOwner, inspectedSection } = useStore.getState();
    expect([inspectedAgent, inspectedOwner]).toEqual(["support", { user_id: "alice", session_id: "-" }]);
    expect(inspectedSection).toBe("served");
    expect(vi.mocked(getMemoryById).mock.calls[0]?.slice(0, 2)).toEqual(["acme", "id-refund-window"]);

    // The key opens the same fact with no section asked for.
    act(() => useStore.getState().inspect(null));
    await userEvent.click(row.getByRole("button", { name: "refund-window" }));
    await waitFor(() => expect(useStore.getState().inspectedMemoryKey).toBe("refund-window"));
    expect(useStore.getState().inspectedSection).toBeUndefined();
    for (const title of ["Out of date", "Worth pinning", "Pins to remove"]) {
      expect(within(card(title)).queryByRole("button", { name: /^Served revisions/ })).toBeNull();
    }
  });

  it("says on the row that a finding's fact did not open, and why a read of it failed", async () => {
    await show(FULL);
    const look = "Needs a second look";
    const press = (key: string) => userEvent.click(within(card(look)).getByRole("button", { name: key }));
    const said = async (key: string) => (await within(rowOf(look, key)).findByRole("status")).textContent;
    // The read by id answers no row for a deleted fact, and for a live one whose id a
    // restored copy the person also reads holds: the line names neither as the cause.
    const unopened =
      "This fact can't be opened from here. It may have been deleted; if not, open it by its key in Memories.";

    vi.mocked(getMemoryById).mockResolvedValueOnce({ ...held("", ""), found: false });
    await press("refund-window");
    expect(await said("refund-window")).toBe(unopened);

    // A row the id names in another namespace is not the fact the tab listed.
    vi.mocked(getMemoryById).mockResolvedValueOnce(held("id-sla-hours", "sla-hours", { namespace: "restored" }));
    await press("sla-hours");
    expect(await said("sla-hours")).toBe(unopened);
    // One line at a time: the row pressed last says why it did not open.
    expect(within(rowOf(look, "refund-window")).queryByRole("status")).toBeNull();

    // A failed read says why in the dashboard's words for an error: the wait a limit
    // names, and the request id.
    vi.mocked(getMemoryById).mockRejectedValueOnce(
      new ApiError({
        status: 429,
        code: "RATE_LIMITED",
        message: "namespace 'team' exceeded its rate limit",
        detail: { category: "capacity", retryable: true, retry_after_s: 4 },
        requestId: "r7",
      }),
    );
    await press("refund-window");
    expect(await said("refund-window")).toBe(
      "Couldn't open this fact: Over a limit for now — namespace 'team' exceeded its rate limit. Try again in 4 s. Request id r7.",
    );
    expect(within(rowOf(look, "sla-hours")).queryByRole("status")).toBeNull();

    // A failure only a change to the setup clears is not told to try again.
    vi.mocked(getMemoryById).mockRejectedValueOnce(
      new ApiError({
        status: 503,
        code: "SCHEMA_PENDING",
        message: "migration 0412 is not applied",
        detail: { category: "configuration", retryable: false },
      }),
    );
    await press("sla-hours");
    expect(await said("sla-hours")).toBe(
      "Couldn't open this fact: Loom's database is not upgraded for this yet — migration 0412 is not applied. Trying again won't help until that's changed.",
    );
    // Nothing opened, and no key was read in place of an id.
    expect(useStore.getState().inspectedMemoryKey).toBeNull();
    expect(getMemoryById).toHaveBeenCalledTimes(4);
  });

  // Fails when the tab asks for fewer findings than the report lists, when a card draws
  // every row at once, or when a folded card does not say how many it holds back.
  it("asks each section for 50 findings and draws the first 10", async () => {
    await show({
      ...FULL,
      flagged: { items: many(37), unavailable: "" },
      stale: { items: many(10), unavailable: "" },
    });
    // The most the report lists a section; the answer carries no total.
    expect(vi.mocked(curatorStatus).mock.calls[0][1]).toMatchObject({ limit: 50 });
    const flagged = within(card("Needs a second look"));
    expect(keysOf("Needs a second look")).toHaveLength(10);
    expect(flagged.getByText("Showing 10 of 37.")).toBeInTheDocument();
    expect(flagged.getByRole("button", { name: "Show the other 27" })).toBeInTheDocument();
    // A card with 10 or fewer has neither the sentence nor the control.
    expect(keysOf("Out of date")).toHaveLength(10);
    for (const title of ["Out of date", "Worth pinning", "Pins to remove"]) {
      expect(within(card(title)).queryByText(/^Showing/)).toBeNull();
      expect(within(card(title)).queryByRole("button", { name: SHOW_OTHER })).toBeNull();
    }
  });

  // Fails when a press leaves rows undrawn, when the focus falls to the page with the
  // control gone, or when the added rows are outside the panel's arrow-key list.
  it("Show the other draws the rest and moves the focus to the first row it added", async () => {
    await show({ ...FULL, flagged: { items: many(37), unavailable: "" } });
    const flagged = within(card("Needs a second look"));
    await userEvent.click(flagged.getByRole("button", { name: "Show the other 27" }));
    expect(keysOf("Needs a second look")).toHaveLength(37);
    expect(flagged.getByRole("button", { name: "fact-10" })).toHaveFocus();
    expect(flagged.queryByText(/^Showing/)).toBeNull();
    expect(flagged.queryByRole("button", { name: SHOW_OTHER })).toBeNull();
    await userEvent.keyboard("{ArrowDown}");
    expect(flagged.getByRole("button", { name: "fact-11" })).toHaveFocus();
  });

  // Fails when a list cut at the tab's limit reads as every finding of the section.
  it("a list as long as the tab asked for says it holds the first of them", async () => {
    await show({ ...FULL, flagged: { items: many(50), unavailable: "" } });
    const flagged = within(card("Needs a second look"));
    expect(flagged.getByText("Showing 10 of at least 50.")).toBeInTheDocument();
    await userEvent.click(flagged.getByRole("button", { name: "Show the other 40" }));
    expect(keysOf("Needs a second look")).toHaveLength(50);
    expect(flagged.getByText("Showing the first 50. Settle these to list the rest.")).toBeInTheDocument();
    expect(flagged.queryByRole("button", { name: SHOW_OTHER })).toBeNull();
  });

  // Fails when the fold's sentence or control breaks an accessibility rule.
  it("a folded card is axe-clean", async () => {
    const { container } = await show({ ...FULL, flagged: { items: many(37), unavailable: "" } });
    expect(within(card("Needs a second look")).getByRole("button", { name: "Show the other 27" })).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("moves through the findings with the arrow keys, and leaves them to the page when none is listed", async () => {
    await show(FULL);
    // A cancelled key: the list took it, and the first finding has the focus.
    expect(fireEvent.keyDown(document.body, { key: "ArrowDown" })).toBe(false);
    expect(within(card("Needs a second look")).getByRole("button", { name: "refund-window" })).toHaveFocus();
    cleanup();

    // Every list empty, unavailable or absent: the keys scroll the page.
    const none = { items: [], unavailable: "" };
    await show({ ...FULL, flagged: { items: [], unavailable: "too_large" }, stale: none, pin: none, unpin: null });
    expect(fireEvent.keyDown(document.body, { key: "ArrowDown" })).toBe(true);
    expect(fireEvent.keyDown(document.body, { key: "ArrowUp" })).toBe(true);
  });

  it("lists a reported memory with its open reports", async () => {
    // Fails when a reported fact is not drawn as a finding, when its count is not said, or
    // when its row no longer opens the fact.
    vi.mocked(getMemoryById).mockResolvedValue(held("id-refund-window", "refund-window"));
    const { container } = await show(
      reported({ items: [problem("refund-window", 3, "r-9")], reports: { ...NO_REPORTS, incorrect: 2, outdated: 1 } }),
    );
    const row = within(rowOf("Needs a second look", "refund-window"));
    expect(row.getByText(REPORTED)).toBeInTheDocument();
    expect(row.getByRole("link", { name: "3 open reports on refund-window" })).toHaveTextContent(/^3$/);
    await userEvent.click(row.getByRole("button", { name: "refund-window" }));
    await waitFor(() => expect(useStore.getState().inspectedMemoryKey).toBe("refund-window"));
    expect(await axeViolations(container)).toEqual([]);
  });

  it("links one open report to the report, several to the filtered tab", async () => {
    // Fails when one report does not open by its id, when several do not open the tab
    // filtered to the key, or when a plain click reloads the page in place of moving.
    await show(
      reported({
        items: [problem("refund-window", 1, "r-1"), problem("sla-hours", 3, "r-7"), problem("no-id", 1, "")],
        reports: { ...NO_REPORTS, incorrect: 5 },
      }),
    );
    const link = (key: string, name: string) => within(rowOf("Needs a second look", key)).getByRole("link", { name });
    const one = link("refund-window", "1 open report on refund-window");
    expect(one).toHaveAttribute("href", reportsHref("&report=r-1"));
    expect(link("sla-hours", "3 open reports on sla-hours")).toHaveAttribute("href", reportsHref("&key=sla-hours"));
    // One report whose id the answer does not carry opens the tab at the key.
    expect(link("no-id", "1 open report on no-id")).toHaveAttribute("href", reportsHref("&key=no-id"));
    // A finding of another code keeps its plain count.
    await showNext(FULL);
    expect(within(rowOf("Needs a second look", "refund-window")).queryByRole("link")).toBeNull();
    await showNext(reported({ items: [problem("refund-window", 1, "r-1")], reports: { ...NO_REPORTS, incorrect: 1 } }));
    const count = within(rowOf("Needs a second look", "refund-window")).getByRole("link");
    const tab = () => new URLSearchParams(window.location.search).get("tab");
    // A click with a modifier is the browser's, which opens the address in a new tab: the
    // page stays where it is.
    expect(fireEvent.click(count, { ctrlKey: true })).toBe(true);
    expect(tab()).toBe("curator");
    // A plain click moves to the report without a page load.
    expect(fireEvent.click(count)).toBe(false);
    expect(useStore.getState().view).toBe("admin:review_queue");
    expect(tab()).toBe("reports");
    expect(new URLSearchParams(window.location.search).get("report")).toBe("r-1");
  });

  it("links a flagged fact to its prepared correction", async () => {
    // Fails when a reported fact with a plan that awaits review does not say so, when the
    // address lacks `tab=corrections` and `correction=<id>`, when a plain click reloads the
    // page in place of moving, or when a fact with no correction grows the line.
    const prepared = correction({ result: "awaiting_review", plan_state: "awaiting_review" });
    const { container } = await show({
      ...reported({ items: [corrected("refund-window", prepared), corrected("sla-hours", null)] }),
      mode: "assist",
    });
    const row = within(rowOf("Needs a second look", "refund-window"));
    expect(row.getByText(/^Correction prepared/)).toBeInTheDocument();
    const link = row.getByRole("link", { name: OPEN_CORRECTION });
    expect(link).toHaveTextContent(/^Open the correction$/);
    expect(link).toHaveAttribute("href", correctionHref("cor-41"));
    const none = within(rowOf("Needs a second look", "sla-hours"));
    expect(none.queryByText(/correction/i)).toBeNull();
    expect(none.getAllByRole("link")).toHaveLength(1);
    expect(await axeViolations(container)).toEqual([]);
    // A click with a modifier is the browser's; a plain one moves without a page load.
    const query = () => new URLSearchParams(window.location.search);
    expect(fireEvent.click(link, { ctrlKey: true })).toBe(true);
    expect(query().get("tab")).toBe("curator");
    expect(fireEvent.click(link)).toBe(false);
    expect(useStore.getState().view).toBe("admin:review_queue");
    expect([query().get("tab"), query().get("correction")]).toEqual(["corrections", "cor-41"]);
  });

  it("says what would change an unavailable result", async () => {
    // Fails when a fact no shared document covers does not say what to add, or links to
    // a correction that holds no plan to review.
    const unavailable = correction({ result: "evidence_unavailable" });
    await show({ ...reported({ items: [corrected("refund-window", unavailable)] }), mode: "assist" });
    const row = within(rowOf("Needs a second look", "refund-window"));
    expect(row.getByText("No shared document covers this; add one and the next pass tries again.")).toBeInTheDocument();
    expect(row.queryByRole("link", { name: OPEN_CORRECTION })).toBeNull();
  });

  it("drops the next-pass clause outside assist", async () => {
    // Fails when a namespace where no pass prepares a correction is promised one: in
    // `findings` or `off` mode, or from a server that sends no mode.
    const stale = correction({ result: "awaiting_review", plan_state: "stale" });
    const items = [
      corrected("refund-window", stale),
      corrected("sla-hours", correction({ result: "evidence_unavailable" })),
    ];
    for (const mode of ["findings", "off", undefined]) {
      await showNext({ ...reported({ items }), mode });
      const changed = within(rowOf("Needs a second look", "refund-window"));
      expect(changed.getByText("The source changed.")).toBeInTheDocument();
      expect(changed.getByRole("link", { name: OPEN_CORRECTION })).toHaveAttribute("href", correctionHref("cor-41"));
      const uncovered = within(rowOf("Needs a second look", "sla-hours"));
      expect(uncovered.getByText("No shared document covers this; add one.")).toBeInTheDocument();
      expect(screen.queryByText(/next pass/)).toBeNull();
    }
    await showNext({ ...reported({ items }), mode: "assist" });
    expect(
      within(rowOf("Needs a second look", "refund-window")).getByText(
        "The source changed; the next pass prepares it again.",
      ),
    ).toBeInTheDocument();
  });

  it("says each other state in its own words", async () => {
    // Fails when a state of a correction is said in another state's words, when a plan's
    // state does not win over how the correction ended, or when a row other than the one
    // no document covers lacks the link.
    const plan = { result: "awaiting_review" };
    const cases: [Partial<CuratorCorrectionLink>, string][] = [
      [{ ...plan, plan_state: "partly_applied" }, "Correction prepared"],
      [{ ...plan, plan_state: "rejected" }, "A prepared correction was rejected."],
      [{ ...plan, plan_state: "applied" }, "A correction was accepted; the report is still open."],
      [{ state: "open" }, "A correction is being prepared."],
      [{ result: "no_correction_needed" }, "The curator found nothing to correct."],
      [{ result: "no_correction_needed", by_curator: false }, "A correction pass found nothing to correct."],
      [{ result: "budget_exhausted" }, "The correction stopped at its spending limit."],
      [{ state: "cancelled" }, "The last try did not finish."],
      [{ result: "a_later_result" }, "The last try did not finish."],
      // A plan state this build has no words for falls to the correction's own state.
      [{ state: "open", plan_state: "a_later_state" }, "A correction is being prepared."],
    ];
    for (const [over, words] of cases) {
      await showNext({ ...reported({ items: [corrected("refund-window", correction(over))] }), mode: "assist" });
      const row = within(rowOf("Needs a second look", "refund-window"));
      expect(row.getByText(words), JSON.stringify(over)).toBeInTheDocument();
      expect(row.getByRole("link", { name: OPEN_CORRECTION })).toHaveAttribute("href", correctionHref("cor-41"));
    }
  });

  it("says when the corrections could not be read", async () => {
    // Fails when a section whose corrections were not read draws no line that says so,
    // or when a section whose corrections were read, or a server that sends no such
    // field, draws it.
    const line = "The prepared corrections could not be read, so the rows show none.";
    const items = [corrected("refund-window", null)];
    await show(reported({ items, corrections_unavailable: true }));
    expect(within(card("Needs a second look")).getByText(line)).toBeInTheDocument();
    expect(within(rowOf("Needs a second look", "refund-window")).getAllByRole("link")).toHaveLength(1);
    for (const flagged of [
      { items, corrections_unavailable: false },
      { items: [problem("refund-window", 1, "r-1")] },
    ]) {
      await showNext(reported(flagged));
      expect(screen.queryByText(line)).toBeNull();
    }
  });

  it("lists a reported document with no apply control", async () => {
    // Fails when a reported document is not listed, when its address does not open it, when
    // its count does not link to its reports, or when the row grows a control that changes it.
    const { container } = await show(
      reported({
        reports: {
          ...NO_REPORTS,
          outdated: 4,
          documents: [
            { source_uri: "handbook/returns.md", count: 1, ref: "r-4" },
            { source_uri: "handbook/sla.md", count: 3, ref: "r-8" },
          ],
        },
      }),
    );
    const look = within(card("Needs a second look"));
    // No fact is listed: the documents are the card's one table.
    const table = within(look.getByRole("table", { name: "Reported documents" }));
    expect(look.getAllByRole("table")).toHaveLength(1);
    expect(table.getAllByRole("columnheader").map((h) => h.textContent)).toEqual(["Document", "Count"]);
    expect(table.getByRole("link", { name: "1 open report on handbook/returns.md" })).toHaveAttribute(
      "href",
      reportsHref("&report=r-4"),
    );
    expect(table.getByRole("link", { name: "3 open reports on handbook/sla.md" })).toHaveAttribute(
      "href",
      reportsHref(`&key=${encodeURIComponent("handbook/sla.md")}`),
    );
    // The address and the count are the row's only controls.
    expect(table.getAllByRole("button").map((b) => b.textContent)).toEqual(["handbook/returns.md", "handbook/sla.md"]);
    expect(table.getAllByRole("link")).toHaveLength(2);
    // A reported document is a row the arrow keys reach.
    expect(fireEvent.keyDown(document.body, { key: "ArrowDown" })).toBe(false);
    expect(table.getByRole("button", { name: "handbook/returns.md" })).toHaveFocus();
    expect(await axeViolations(container)).toEqual([]);
    // Its address opens the document in Knowledge.
    await userEvent.click(table.getByRole("button", { name: "handbook/sla.md" }));
    expect(useStore.getState().view).toBe("knowledge");
    expect(new URLSearchParams(window.location.search).get("doc")).toBe("handbook/sla.md");
    act(() => useStore.setState({ pendingDocSourceUri: null }));
  });

  it("says the reported documents are the first when the table is as long as the tab asked for", async () => {
    // Fails when a table cut at the tab's limit reads as every reported document.
    const documents = (n: number) =>
      Array.from({ length: n }, (_, i) => ({ source_uri: `handbook/page-${i}.md`, count: 1, ref: `r-${i}` }));
    const said = () => within(card("Needs a second look")).queryByText("The first 50 documents are listed.");
    await show(reported({ reports: { ...NO_REPORTS, outdated: 60, documents: documents(50) } }));
    expect(said()).toBeInTheDocument();
    // The sentence of a cut list of facts is not drawn for the documents.
    expect(within(card("Needs a second look")).queryByText(/^Showing/)).toBeNull();
    await showNext(reported({ reports: { ...NO_REPORTS, outdated: 49, documents: documents(49) } }));
    expect(said()).toBeNull();
  });

  it("links the open report counts to the Reports tab", async () => {
    // Fails when a kind's count is dropped, when the oldest report's age is not said, or
    // when the line no longer leads to the Reports tab.
    await show(
      reported({
        items: [problem("refund-window", 2, "r-2")],
        reports: { ...NO_REPORTS, missing: 4, incorrect: 2, outdated: 1, oldest_at: at(-72) },
      }),
    );
    const look = within(card("Needs a second look"));
    const line = must(look.getByText(/^Open reports:/).closest("p"), "the report line");
    expect(line).toHaveTextContent("Open reports: 2 incorrect, 1 outdated, 4 missing knowledge.");
    expect(line).toHaveTextContent(/The oldest was filed .+\. Open the Reports tab$/);
    expect(within(line).getByRole("link", { name: "Open the Reports tab" })).toHaveAttribute("href", reportsHref());
    expect(line).not.toHaveTextContent("not listed");

    // With no oldest time the line says none.
    await showNext(reported({ reports: { ...NO_REPORTS, missing: 1 } }));
    const bare = must(
      within(card("Needs a second look"))
        .getByText(/^Open reports:/)
        .closest("p"),
      "the report line",
    );
    expect(bare).toHaveTextContent(
      /^Open reports: 0 incorrect, 0 outdated, 1 missing knowledge\. Open the Reports tab$/,
    );

    // Removal requests are counted too: a namespace whose only open reports are removal
    // requests says so, and its oldest one's age.
    await showNext(reported({ reports: { ...NO_REPORTS, remove: 2, oldest_at: at(-24) } }));
    const removals = must(
      within(card("Needs a second look"))
        .getByText(/^Open reports:/)
        .closest("p"),
      "the report line",
    );
    expect(removals).toHaveTextContent(
      /^Open reports: 0 incorrect, 0 outdated, 0 missing knowledge, 2 removal requests\. The oldest was filed /,
    );
  });

  it("says how many reported items are not listed", async () => {
    // Fails when a reported item the card does not list goes unsaid, or one is said as many.
    const line = () =>
      within(card("Needs a second look"))
        .getByText(/^Open reports:/)
        .closest("p");
    await show(reported({ reports: { ...NO_REPORTS, incorrect: 6, not_listed: 3 } }));
    expect(line()).toHaveTextContent(/Open the Reports tab 3 reported items are not listed here\.$/);
    await showNext(reported({ reports: { ...NO_REPORTS, incorrect: 2, not_listed: 1 } }));
    expect(line()).toHaveTextContent(/Open the Reports tab 1 reported item is not listed here\.$/);
  });

  it("keeps the counts when there are too many reported items to list", async () => {
    // Fails when the counts are dropped with the list, or a number of unlisted items is
    // said for a list that was not built.
    await show(
      reported({
        items: [finding("refund-window", "harm_reported", "Reported harmful", { count: 4 })],
        reports: { ...NO_REPORTS, incorrect: 900, outdated: 400, unavailable: "too_large", not_listed: 0 },
      }),
    );
    const look = within(card("Needs a second look"));
    const line = must(look.getByText(/^Too many reported items to list here\./).closest("p"), "the report line");
    expect(line).toHaveTextContent(
      /^Too many reported items to list here\. Open reports: 900 incorrect, 400 outdated, 0 missing knowledge\. Open the Reports tab$/,
    );
    expect(line).not.toHaveTextContent("not listed");
    // The section's other findings are still listed.
    expect(within(rowOf("Needs a second look", "refund-window")).getByText("Reported harmful")).toBeInTheDocument();

    // The section over its own cap says so and still says the reports.
    await showNext(
      reported({ items: [], unavailable: "too_large", reports: { ...NO_REPORTS, incorrect: 2, oldest_at: at(-3) } }),
    );
    const over = within(card("Needs a second look"));
    expect(over.getByText("Too many rows to list here")).toBeInTheDocument();
    expect(over.getByText(/^Open reports:/).closest("p")).toHaveTextContent("Open reports: 2 incorrect");
  });

  it("draws no report line for a server that sends none", async () => {
    // Fails when an answer without the reports draws a line, a table or a zero for them.
    for (const flagged of [
      { items: [], unavailable: "" },
      { items: [], unavailable: "", reports: null },
    ]) {
      await showNext({ ...FULL, flagged });
      const look = within(card("Needs a second look"));
      expect(look.getByText("Nothing to do")).toBeInTheDocument();
      expect(look.queryByText(/report/i)).toBeNull();
      expect(look.queryByRole("table")).toBeNull();
      expect(look.queryByRole("link")).toBeNull();
    }
    // Its findings are drawn as before.
    await showNext(FULL);
    const look = within(card("Needs a second look"));
    expect(look.getAllByRole("table")).toHaveLength(1);
    expect(look.queryByText(/report/i, { ignore: "td, td *" })).toBeNull();
  });

  it("says nothing to do only when no report is open", async () => {
    // Fails when an open report, an unlisted item or a reported document reads as nothing
    // to do, or when no open report draws a line.
    const said = () => within(card("Needs a second look")).queryByText("Nothing to do");
    await show(reported({ reports: NO_REPORTS }));
    expect(said()).toBeInTheDocument();
    expect(within(card("Needs a second look")).queryByText(/report/i)).toBeNull();
    for (const reports of [
      { ...NO_REPORTS, missing: 1 },
      { ...NO_REPORTS, incorrect: 1 },
      { ...NO_REPORTS, outdated: 1 },
      { ...NO_REPORTS, not_listed: 1 },
      { ...NO_REPORTS, outdated: 1, documents: [{ source_uri: "handbook/sla.md", count: 1, ref: "r-1" }] },
      { ...NO_REPORTS, unavailable: "unreadable" },
      { ...NO_REPORTS, unavailable: "too_large" },
    ]) {
      await showNext(reported({ reports }));
      expect(said()).toBeNull();
    }
  });

  it("shows no count when the reports could not be read", async () => {
    // Fails when reports that were not read show a number, which would read as none open.
    for (const [code, words] of [
      ["unreadable", "The open reports could not be read."],
      ["a_code_of_a_later_build", "The open reports are not available."],
    ]) {
      await showNext(
        reported({ items: [finding("refund-window", "harm_reported", "Reported harmful")], reports: unread(code) }),
      );
      const look = within(card("Needs a second look"));
      const line = must(look.getByText(new RegExp(`^${words.replace(".", "\\.")}`)).closest("p"), "the report line");
      expect(line).toHaveTextContent(new RegExp(`^${words.replace(".", "\\.")} Open the Reports tab$`));
      expect(line).not.toHaveTextContent(/\d/);
      expect(within(line).getByRole("link", { name: "Open the Reports tab" })).toHaveAttribute("href", reportsHref());
      // The findings that were read are listed.
      expect(within(rowOf("Needs a second look", "refund-window")).getByText("Reported harmful")).toBeInTheDocument();
    }
  });

  it("says the findings are not available when the server lacks the op", async () => {
    vi.mocked(curatorStatus).mockRejectedValueOnce(new ApiError({ status: 404 }));
    seed("admin");
    const { container } = render(<CuratorPanel />);
    expect(await screen.findByText("The curator's findings are not available on this deployment yet.")).toBeVisible();
    expect(container).toHaveTextContent(/^The curator's findings are not available on this deployment yet\.$/);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
    expect(curatorStatus).toHaveBeenCalledTimes(1);
  });

  it("shows the error state with Retry for any other failure, and reads again", async () => {
    vi.mocked(curatorStatus).mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    vi.mocked(curatorStatus).mockResolvedValueOnce(FULL);
    seed("admin");
    render(<CuratorPanel />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't load the curator's findings");
    expect(screen.queryByText(/not available on this deployment/)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(cards()).toEqual(CARDS));
    expect(curatorStatus).toHaveBeenCalledTimes(2);
  });
});

/** The newest pass as the report serves it: started an hour and a half ago. */
const lastPass = (over: Partial<CuratorLastPass> = {}): CuratorLastPass => ({
  run_id: "cur-1800000000",
  started_at: at(-1.5),
  status: "completed",
  outcome: "ok",
  duration_ms: 1500,
  mode: "findings",
  counts: { flagged: 2 },
  ...over,
});

const passCard = () => within(card("Scheduled pass"));

describe("CuratorPanel's scheduled pass", () => {
  // Fails when the state is not said above the cards, the last pass is missing, or the link
  // opens anything but the curator's runs.
  it("shows the state line and links to the pass history", async () => {
    await show({ ...FULL, mode: "findings", state: "ok", next_due_at: at(22.5), last_pass: lastPass() });
    expect(cards()).toEqual(["Scheduled pass", ...CARDS]);
    expect(passCard().getByText("On")).toBeInTheDocument();
    expect(passCard().getByText(/^The next pass is due in 22h \(.+ UTC\)\.$/)).toBeInTheDocument();
    expect(passCard().getByText(/^Last pass/)).toHaveTextContent(/^Last pass 1h ago: counted every section$/);
    // One link, to the passes on the Runs page; no link to a single pass.
    expect(passCard().getAllByRole("button")).toHaveLength(1);
    await userEvent.click(passCard().getByRole("button", { name: "Pass history" }));
    expect(useStore.getState().view).toBe("runs");
    expect(new URLSearchParams(window.location.search).get("agent")).toBe("loom-curator");
    expect(window.location.pathname).toBe("/runs");
  });

  // Fails when a state is said in another's words: an off namespace told a pass is due, a
  // stopped worker shown as on, a failed pass shown as counted. `due` is the hours from now
  // to the time the server names: none where no pass will run, the time of the call for a
  // namespace with no pass.
  it.each([
    {
      state: "off",
      badge: "Off",
      says: /^No scheduled pass reads this namespace\. .* computed each time the tab opens, in either mode\.$/,
      due: null,
      pass: null,
    },
    {
      state: "deployment_off",
      badge: "Not running",
      says: /^An operator has not turned the curator on for this deployment, so no scheduled pass runs\./,
      due: null,
      pass: null,
    },
    { state: "waiting", badge: "On", says: /^The first pass is due now\.$/, due: 0, pass: null },
    {
      state: "overdue",
      badge: "Overdue",
      says: /^A pass was due 2h ago \(.+ UTC\)\. The worker is behind or stopped\.$/,
      due: -2.5,
      pass: /^Last pass 1h ago: still running$/,
    },
    {
      state: "failed",
      badge: "Failed",
      says: /^The last pass failed\. The next is due in 22h \(.+ UTC\)\.$/,
      due: 22.5,
      pass: /^Last pass 1h ago: failed: it never finished$/,
    },
  ])("says the $state state in its own words", async ({ state, badge, says, due, pass }) => {
    await show({
      ...FULL,
      mode: state === "off" ? "off" : "findings",
      state,
      next_due_at: due === null ? null : at(due),
      last_pass:
        state === "overdue"
          ? lastPass({ status: "active", outcome: "" })
          : state === "failed"
            ? lastPass({ status: "failed", outcome: "abandoned" })
            : null,
    });
    expect(passCard().getByText(badge)).toBeInTheDocument();
    expect(passCard().getByText(says)).toBeInTheDocument();
    if (pass) expect(passCard().getByText(/^Last pass/)).toHaveTextContent(pass);
    else expect(passCard().queryByText(/^Last pass/)).toBeNull();
    // The findings are computed whatever the state: every card is under the line.
    expect(cards()).toEqual(["Scheduled pass", ...CARDS]);
    expect(passCard().getByRole("button", { name: "Pass history" })).toBeVisible();
  });

  // Fails when a due time already reached is said as a time ago: until a pass is two ticks
  // late the state is not `overdue`, and the worker's next tick takes it.
  it.each([
    { state: "ok", pass: lastPass(), says: /^The next pass is due now\.$/ },
    {
      state: "failed",
      pass: lastPass({ status: "failed", outcome: "error" }),
      says: /^The last pass failed\. The next is due now\.$/,
    },
  ])("says a due time the $state state has reached as now", async ({ state, pass, says }) => {
    await show({ ...FULL, mode: "findings", state, next_due_at: at(-0.05), last_pass: pass });
    expect(passCard().getByText(says)).toBeInTheDocument();
    expect(passCard().queryByText(/ago \(/)).toBeNull();
  });

  // Fails when the questions of a pass are not listed, are reordered, hidden for a count of
  // 0 or reworded by the dashboard, or when a code with no title is dropped.
  it("lists what the last pass decided about the questions, in the server's words and order", async () => {
    const pass = (over: Partial<CuratorLastPass>): CuratorStatus => ({
      ...FULL,
      mode: "assist",
      state: "ok",
      next_due_at: at(22.5),
      last_pass: lastPass({ mode: "assist", ...over }),
    });
    await show(
      pass({
        questions: [
          { code: "draftable", title: "A shared document could answer it", count: 0 },
          { code: "no_evidence", title: "No shared document answers it", count: 4 },
          { code: "a_later_code", title: "", count: 2 },
        ],
      }),
    );
    const list = passCard().getByRole("list", { name: "Questions" });
    expect(
      within(list)
        .getAllByRole("listitem")
        .map((item) => item.textContent),
    ).toEqual(["A shared document could answer it: 0", "No shared document answers it: 4", "a_later_code: 2"]);
    // A pass that counted no question, and one from a server that sends none, draw no list.
    await showNext(pass({ questions: [] }));
    expect(passCard().queryByText("Questions")).toBeNull();
    expect(passCard().queryByRole("list", { name: "Questions" })).toBeNull();
    await showNext(pass({}));
    expect(passCard().queryByText("Questions")).toBeNull();
  });

  // Fails when a finished pass does not say its duration, or a running pass, whose row
  // holds 0, says one.
  it("says how long the last pass took, and nothing while it runs", async () => {
    await show({ ...FULL, mode: "findings", state: "ok", next_due_at: at(22.5), last_pass: lastPass() });
    expect(passCard().getByText("Took 2s")).toBeInTheDocument();
    await showNext({
      ...FULL,
      mode: "findings",
      state: "ok",
      next_due_at: at(22.5),
      last_pass: lastPass({ status: "active", outcome: "", duration_ms: 0 }),
    });
    expect(passCard().getByText(/^Last pass/)).toHaveTextContent("still running");
    expect(passCard().queryByText(/^Took/)).toBeNull();
  });

  it("prints the last pass's correction counts", async () => {
    // Fails when the counts of the correction step are not printed with the server's
    // words in the order served, or when a pass that took up no reported fact, or a
    // server that sends no counts, draws the line.
    const corrections = [
      { code: "prepared", title: "A correction was prepared", count: 2 },
      { code: "evidence_unavailable", title: "No shared document covers the fact", count: 1 },
      // A code a later server sends without words is printed as it is.
      { code: "held", title: "", count: 4 },
    ];
    const assist = { ...FULL, mode: "assist", state: "ok", next_due_at: at(22.5) };
    await show({ ...assist, last_pass: lastPass({ mode: "assist", corrections }) });
    expect(passCard().getByText(/^Corrections:/)).toHaveTextContent(
      /^Corrections: A correction was prepared \(2\), No shared document covers the fact \(1\), held \(4\)\.$/,
    );
    for (const pass of [lastPass({ mode: "assist", corrections: [] }), lastPass({ mode: "assist" })]) {
      await showNext({ ...assist, last_pass: pass });
      expect(passCard().queryByText(/^Corrections:/)).toBeNull();
    }
  });

  // Fails when a state or an outcome a later server names breaks the tab or is shown as one
  // this build knows.
  it("shows a state and an outcome it has no words for without guessing", async () => {
    await show({ ...FULL, mode: "assist", state: "paused", last_pass: lastPass({ outcome: "budget_spent" }) });
    expect(passCard().queryByText("On")).toBeNull();
    expect(passCard().getByText(/^Last pass/)).toHaveTextContent(/^Last pass 1h ago: budget_spent$/);
    expect(passCard().getByRole("button", { name: "Pass history" })).toBeVisible();
    expect(cards()).toEqual(["Scheduled pass", ...CARDS]);
  });

  // Fails when a server on a build without the state gets a state line, a link or a card
  // for it.
  it("omits the state line for a server that does not send it", async () => {
    await show(FULL);
    expect(cards()).toEqual(CARDS);
    expect(screen.queryByRole("region", { name: "Scheduled pass" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Pass history" })).toBeNull();
    cleanup();
    // The same for a state sent as null.
    await show({ ...FULL, state: null, last_pass: lastPass() });
    expect(cards()).toEqual(CARDS);
    expect(screen.queryByText(/^Last pass/)).toBeNull();
  });

  const need = (code: string, needed_for: string, changed_by: string, met: boolean): CuratorSetup => ({
    code,
    title: `Title of ${code}`,
    needed_for,
    met,
    changed_by,
  });
  const SETUP = [
    need("deployment_on", "pass", "operator", false),
    need("mode", "pass", "namespace_admin", true),
    need("model_on", "opinions", "org_admin", false),
    need("guide", "opinions", "namespace_admin", false),
    need("gaps_on", "drafts", "operator", false),
    // A purpose and a role a later server names are shown by their codes.
    need("reports_on", "reports", "reviewer", false),
  ];
  /** Clears the panel and the read it made, for the next one in the same test. */
  const again = () => {
    cleanup();
    vi.mocked(curatorStatus).mockClear();
  };
  const unmet = () =>
    passCard()
      .queryAllByRole("listitem")
      .map((item) => item.textContent);

  // Fails when a met entry is listed, when an unmet one is listed without what it is
  // needed for or who can change it, or when a mode that asks no model lists what only
  // the opinions or a draftable question need.
  it("lists unmet setup entries with what each is needed for and who can change it", async () => {
    await show({ ...FULL, mode: "assist", state: "deployment_off", next_due_at: null, setup: SETUP });
    expect(passCard().getByText("Not met yet:")).toBeInTheDocument();
    expect(unmet()).toEqual([
      "Title of deployment_on. Needed for a pass. An operator of this deployment can change this.",
      "Title of model_on. Needed for model opinions. An org admin can change this.",
      "Title of guide. Needed for model opinions. A namespace admin can change this.",
      "Title of gaps_on. Needed for a draftable question. An operator of this deployment can change this.",
      "Title of reports_on. Needed for reports. reviewer can change this.",
    ]);
    expect(passCard().queryByText(/Title of mode\./)).toBeNull();
    again();
    // A mode that asks no model needs what a pass needs, and nothing more.
    await show({ ...FULL, mode: "findings", state: "deployment_off", next_due_at: null, setup: SETUP });
    expect(unmet()).toEqual([
      "Title of deployment_on. Needed for a pass. An operator of this deployment can change this.",
    ]);
    again();
    // Off asks for no pass, and a list with every entry met is not drawn.
    await show({ ...FULL, mode: "off", state: "off", next_due_at: null, setup: SETUP });
    expect(unmet()).toEqual([]);
    again();
    const met = SETUP.map((entry) => ({ ...entry, met: true }));
    await show({ ...FULL, mode: "assist", state: "ok", next_due_at: at(22.5), setup: met });
    expect(unmet()).toEqual([]);
    expect(passCard().queryByText("Not met yet:")).toBeNull();
  });

  // Fails when `needed_for: "repeated_questions"` is shown as the code: an admin would read
  // that gap recording is needed for "repeated_questions", not what it keeps them from.
  it("says a repeated-question prerequisite in words", async () => {
    const setup = [
      need("gaps_on", "repeated_questions", "operator", false),
      need("capture_on", "repeated_questions", "namespace_admin", false),
      need("shared_documents", "drafts", "namespace_admin", false),
    ];
    await show({ ...FULL, mode: "assist", state: "ok", next_due_at: at(22.5), setup });
    expect(unmet()).toEqual([
      "Title of gaps_on. Needed for a draft from a repeated question. An operator of this deployment can change this.",
      "Title of capture_on. Needed for a draft from a repeated question. A namespace admin can change this.",
      "Title of shared_documents. Needed for a draftable question. A namespace admin can change this.",
    ]);
    expect(passCard().queryByText(/repeated_questions/)).toBeNull();
  });

  // Fails when an assist pass does not say how its model work ended, its calls or its
  // cost, when the spend is not set against the curator's share, or when a pass that calls
  // no model gets the line.
  it("shows the model work of an assist pass and its spend against the curator's share", async () => {
    const assist = lastPass({ mode: "assist", model: "over_cap", llm_calls: 3, spend_usd: 0.12 });
    const budget = { cap_usd: 0.4, spent_24h_usd: 0.5, curator_cap_usd: 0.1, curator_spent_24h_usd: 0.12 };
    await show({ ...FULL, mode: "assist", state: "ok", next_due_at: at(22.5), last_pass: assist, budget });
    expect(passCard().getByText(/^Model work of the last pass/)).toHaveTextContent(
      "Model work of the last pass: the curator's share of the daily cost cap was spent; 3 calls, $0.1200. " +
        "The curator spent $0.1200 of its $0.1000 share of the daily cost cap over the current hour and the 24 before it.",
    );
    again();
    // A code this build has no words for is shown as it is; no cap and an unread budget say so.
    const later = lastPass({ mode: "assist", model: "queued", llm_calls: 1, spend_usd: 0 });
    const uncapped = { ...budget, cap_usd: 0, curator_cap_usd: 0 };
    await show({ ...FULL, mode: "assist", state: "ok", next_due_at: at(22.5), last_pass: later, budget: uncapped });
    expect(passCard().getByText(/^Model work of the last pass/)).toHaveTextContent(
      "Model work of the last pass: queued; 1 call, $0.0000. " +
        "The curator spent $0.1200 over the current hour and the 24 before it. This namespace has no daily cost cap.",
    );
    again();
    const unread = { ...budget, unavailable: "unreadable" };
    await show({ ...FULL, mode: "assist", state: "ok", next_due_at: at(22.5), last_pass: assist, budget: unread });
    expect(passCard().getByText(/^Model work of the last pass/)).toHaveTextContent(
      /3 calls, \$0\.1200\. The curator's spend could not be read\.$/,
    );
    again();
    // A pass in a mode that calls no model has no model work.
    const findings = lastPass({ model: "not_called", llm_calls: 0, spend_usd: 0 });
    await show({ ...FULL, mode: "findings", state: "ok", next_due_at: at(22.5), last_pass: findings, budget });
    expect(passCard().queryByText(/^Model work/)).toBeNull();
  });

  // Fails when a role below admin is shown a finding or a card, is not shown the newest
  // pass the run list serves it, or is shown a caller's run filed under the curator's name.
  it("shows a viewer the newest pass from the run list and no findings", async () => {
    // A projected row: the fields the tab asks the run list for.
    const run = (run_id: string, outcome: string): RunRow => {
      const row: Partial<RunRow> = {
        run_id,
        agent: "loom-curator",
        status: "completed",
        started_at: at(-1.5),
        metadata: { outcome },
      };
      return row as RunRow;
    };
    vi.mocked(listRunsPage).mockResolvedValue({ runs: [run("cur-1800000000", "time_bound")], total: 1, paged: true });
    seed("viewer");
    const { container } = render(<CuratorPanel />);
    expect(await screen.findByText(/^Last pass/)).toHaveTextContent(
      /^Last pass 1h ago: reached its time limit and counted part of the sections$/,
    );
    expect(screen.getByText("Needs admin on team. An admin of it can grant that.")).toBeVisible();
    // The pass line and the role line are the whole tab.
    expect(container).toHaveTextContent(
      /^Last pass 1h ago: .*sections\s*Needs admin on team\. An admin of it can grant that\.$/,
    );
    expect(cards()).toEqual([]);
    expect(screen.queryByRole("button")).toBeNull();
    expect(curatorStatus).not.toHaveBeenCalled();
    // One read of the run list: the curator's newest run.
    expect(listRunsPage).toHaveBeenCalledTimes(1);
    const [scope, asked] = vi.mocked(listRunsPage).mock.calls[0];
    expect(scope).toEqual({ org: "acme", namespace: "team" });
    expect(asked).toMatchObject({ agent: "loom-curator", limit: 1 });
    cleanup();

    // A run a caller filed under the curator's name is no pass: the role line alone.
    vi.mocked(listRunsPage).mockResolvedValue({ runs: [run("r-named", "ok")], total: 1, paged: true });
    seed("writer");
    const named = render(<CuratorPanel />);
    await waitFor(() => expect(listRunsPage).toHaveBeenCalledTimes(2));
    expect(named.container).toHaveTextContent(/^Needs admin on team\. An admin of it can grant that\.$/);
    cleanup();

    // So does a run list that cannot be read.
    vi.mocked(listRunsPage).mockRejectedValue(new ApiError({ status: 500, message: "boom" }));
    seed("viewer");
    const failed = render(<CuratorPanel />);
    await waitFor(() => expect(listRunsPage).toHaveBeenCalledTimes(3));
    expect(failed.container).toHaveTextContent(/^Needs admin on team\. An admin of it can grant that\.$/);
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("CuratorPanel's Stewardship card", () => {
  const stewardship = (over: Partial<CuratorStewardship> = {}): CuratorStewardship => ({
    by_state: { overdue: 3, due: 1 },
    nobody_to_act: 2,
    reminder_inbox: "ops",
    inbox_ok: true,
    last_reminder: null,
    unavailable: "",
    ...over,
  });
  const stewardCard = () => within(card("Stewardship"));
  const NOT_POSTED = "Reminders are not posted: the inbox ops does not belong to the namespace.";

  // Fails when a state is drawn as its raw word or left out, or a number is not the server's.
  it("the Stewardship card labels every state the server can send", async () => {
    const text = await generatedOpsText();
    if (text === null) return; // a frontend-only checkout has no SDK tree
    const line = /export interface StewardshipItem \{[^}]*?\n {2}state\?: ([^;]+);/.exec(text);
    const states = [...(line?.[1] ?? "").matchAll(/"([a-z_]+)"/g)].map((m) => m[1]);
    expect(states.length).toBeGreaterThan(0);
    const { container } = await show({
      ...FULL,
      stewardship: stewardship({ by_state: Object.fromEntries(states.map((s, i) => [s, i + 1])), nobody_to_act: 40 }),
    });
    // After the Proposals card, in the order the server sent the states.
    expect(cards()).toEqual(["Proposals", "Stewardship", ...CARDS.slice(1)]);
    const shown = stewardCard();
    states.forEach((state, i) => {
      expect(shown.queryByText(state)).toBeNull();
      const figure = must(shown.getByText(STATE_LABEL[state]).closest("[class]")?.parentElement, state);
      expect(figure).toHaveTextContent(new RegExp(`${STATE_LABEL[state]}\\s*${i + 1}$`));
    });
    expect(shown.getByText("Nobody to act")).toBeInTheDocument();
    expect(shown.getByText("40")).toBeInTheDocument();
    expect(shown.getByText("Reminders: inbox ops")).toBeInTheDocument();
    expect(shown.queryByText(/Last reminder/)).toBeNull();
    expect(await axeViolations(container)).toEqual([]);

    // The card's link opens the tab that lists the items.
    await userEvent.click(shown.getByRole("button", { name: "Open Stewardship" }));
    expect(useStore.getState().view).toBe("admin:review_queue");
    expect(new URLSearchParams(window.location.search).get("tab")).toBe("stewardship");
  });

  // Fails when a state with no item, or a namespace with nothing waiting, draws a figure.
  it("a state with no item draws no figure, and no count says nothing needs attention", async () => {
    await show({ stewardship: stewardship({ by_state: { overdue: 0, current: 4 }, nobody_to_act: 0 }) });
    expect(stewardCard().getByText("Up to date")).toBeInTheDocument();
    expect(stewardCard().queryByText("Overdue")).toBeNull();
    expect(stewardCard().queryByText("Nobody to act")).toBeNull();
    cleanup();
    await show({ stewardship: stewardship({ by_state: {}, nobody_to_act: 0, reminder_inbox: "", inbox_ok: false }) });
    expect(stewardCard().getByText("Nothing under stewardship needs attention.")).toBeInTheDocument();
    // No inbox is named: the reminder is off, which is not an inbox that fails.
    expect(stewardCard().getByText("Reminders: off")).toBeInTheDocument();
    expect(stewardCard().queryByText(/not posted/)).toBeNull();
  });

  // Fails when counts that were not computed read as zero, or the inbox is dropped with them.
  it("an unavailable section says so and still names the inbox", async () => {
    await show({ stewardship: stewardship({ by_state: {}, nobody_to_act: 0, unavailable: "too_large" }) });
    const shown = stewardCard();
    expect(
      shown.getByText(
        "Counts are not available: the namespace holds more items under stewardship than one read counts.",
      ),
    ).toBeInTheDocument();
    expect(shown.queryByText("Nothing under stewardship needs attention.")).toBeNull();
    expect(shown.getByText("Reminders: inbox ops")).toBeInTheDocument();
    cleanup();
    // A reason this build has no words for still says the counts are missing.
    await show({ stewardship: stewardship({ by_state: {}, unavailable: "another_reason" }) });
    expect(stewardCard().getByText("Counts are not available.")).toBeInTheDocument();
    expect(stewardCard().getByText("Reminders: inbox ops")).toBeInTheDocument();
  });

  // Fails when a section whose read failed, which fills no field, reads as reminders off.
  it("an unreadable section says nothing of the inbox", async () => {
    await show({ stewardship: { unavailable: "unreadable" } });
    const shown = stewardCard();
    expect(shown.getByText("The stewardship counts and the reminder could not be read just now.")).toBeInTheDocument();
    expect(shown.queryByText(/Reminders/)).toBeNull();
    expect(shown.queryByText("Nothing under stewardship needs attention.")).toBeNull();
  });

  // Fails when an inbox the namespace no longer owns reads as one that gets reminders, or
  // its last reminder links to a task the Tasks page cannot open.
  it("inbox_ok false says reminders are not posted", async () => {
    await show({
      stewardship: stewardship({
        inbox_ok: false,
        last_reminder: { task_id: "task-6", week: "2027-W02", status: "blocked", created_at: "2027-01-11 08:00:00" },
      }),
    });
    expect(stewardCard().getByText(NOT_POSTED)).toBeInTheDocument();
    expect(stewardCard().queryByText("Reminders: inbox ops")).toBeNull();
    expect(stewardCard().getByText(/Last reminder: week 2027-W02/)).toBeInTheDocument();
    expect(stewardCard().queryByRole("button", { name: "Open the task" })).toBeNull();
  });

  // Fails when the newest reminder is not named, its status is a raw code, or its link
  // opens another inbox or task.
  it("the last reminder links to its task", async () => {
    const created_at = new Date(Date.now() - 2 * 3_600_000).toISOString().replace(/\.\d+Z$/, "");
    await show({
      stewardship: stewardship({
        last_reminder: { task_id: "task-7", week: "2027-W03", status: "wont_do", created_at },
      }),
    });
    const last = must(
      stewardCard()
        .getByText(/Last reminder/)
        .closest("p"),
      "the last reminder's line",
    );
    expect(last).toHaveTextContent(/^Last reminder: week 2027-W03, won't do, 2h ago\.\s*Open the task$/);
    await userEvent.click(within(last).getByRole("button", { name: "Open the task" }));
    expect(useStore.getState().view).toBe("tasks");
    const query = new URLSearchParams(window.location.search);
    expect(query.get("inbox")).toBe("ops");
    expect(query.get("task")).toBe("task-7");
    cleanup();
    // A status this build has no words for is shown as the server sent it.
    await show({
      stewardship: stewardship({
        last_reminder: { task_id: "task-8", week: "2027-W04", status: "archived", created_at },
      }),
    });
    expect(stewardCard().getByText(/week 2027-W04, archived,/)).toBeInTheDocument();
  });

  // Fails when the tab draws a card from nothing, or names a section a server on an
  // earlier build refuses.
  it("a server without the section shows no card", async () => {
    await show(FULL);
    expect(cards()).toEqual(CARDS);
    expect(screen.queryByRole("region", { name: "Stewardship" })).toBeNull();
    expect(vi.mocked(curatorStatus).mock.calls[0][1]).not.toHaveProperty("sections");
    cleanup();
    await show({ ...FULL, stewardship: null });
    expect(screen.queryByRole("region", { name: "Stewardship" })).toBeNull();
  });
});

describe("CuratorPanel's Drafted answers card", () => {
  const draft = (n: number): CuratorDraft => ({
    candidate_id: `candidate-${n}`,
    memory_key: `curator/gap/00${n}`,
    content_sha256: "a".repeat(64),
    question: "what is the refund window",
    question_state: "current",
    evidence: { verdict: "found", passage: "The refund window is thirty days.", quote_spans: [[4, 17]] },
  });
  const draftsCard = () => within(card("Drafted answers"));

  // Fails when the open drafts are not counted against the cap, when a draft has no link to
  // its review, when the link opens another tab or names no candidate, or when the card
  // shows a passage or a question.
  it("shows drafted answers against the cap", async () => {
    const { container } = await show({
      ...FULL,
      drafts: { open: 2, cap: 20, items: [draft(1), draft(2)], unavailable: "" },
    });
    expect(cards()).toEqual(["Proposals", "Drafted answers", ...CARDS.slice(1)]);
    const shown = draftsCard();
    expect(shown.getByText(/^2 of 20 waiting for review\./)).toBeInTheDocument();
    expect(shown.getAllByRole("button").map((b) => b.textContent)).toEqual(["curator/gap/001", "curator/gap/002"]);
    expect(card("Drafted answers")).not.toHaveTextContent("thirty days");
    expect(card("Drafted answers")).not.toHaveTextContent("what is the refund window");
    expect(await axeViolations(container)).toEqual([]);

    await userEvent.click(shown.getByRole("button", { name: "Review the draft curator/gap/002" }));
    expect(useStore.getState().view).toBe("admin:review_queue");
    const query = new URLSearchParams(window.location.search);
    expect(query.get("tab")).toBe("learnings");
    expect(query.get("candidate")).toBe("candidate-2");
  });

  // Fails when a namespace with no draft shows a count or a list, when a section that could
  // not be read says no draft waits, or when a server without the section draws the card.
  it("says when no draft waits, when the section was not read, and nothing without it", async () => {
    await show({ drafts: { open: 0, cap: 20, items: [], unavailable: "" } });
    expect(draftsCard().getByText("No drafts waiting")).toBeInTheDocument();
    expect(draftsCard().queryByRole("button")).toBeNull();
    cleanup();
    vi.mocked(curatorStatus).mockClear();
    await show({ drafts: { open: 0, cap: 20, items: [], unavailable: "unreadable" } });
    expect(draftsCard().getByText("The drafted answers could not be read just now.")).toBeInTheDocument();
    expect(draftsCard().queryByText("No drafts waiting")).toBeNull();
    cleanup();
    vi.mocked(curatorStatus).mockClear();
    await show(FULL);
    expect(screen.queryByRole("region", { name: "Drafted answers" })).toBeNull();
  });

  // Fails when the line is missing, names a count under another word, is drawn for drafts
  // that could not be read and none decided, or is lost when the open drafts were not read.
  it("shows drafts accepted, rejected and rewritten over 30 days", async () => {
    const decided = { accepted_30d: 1, rejected_30d: 1, rewritten_30d: 1 };
    const line = "Last 30 days: 1 accepted, 1 rejected, 1 rewritten.";
    const { container } = await show({
      drafts: { open: 1, cap: 20, items: [draft(1)], unavailable: "", ...decided },
    });
    expect(draftsCard().getByText(line)).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
    cleanup();
    vi.mocked(curatorStatus).mockClear();
    // No draft waits: what became of the decided ones is still shown.
    await show({ drafts: { open: 0, cap: 20, items: [], unavailable: "", ...decided, rejected_30d: 4 } });
    expect(draftsCard().getByText("No drafts waiting")).toBeInTheDocument();
    expect(draftsCard().getByText("Last 30 days: 1 accepted, 4 rejected, 1 rewritten.")).toBeInTheDocument();
    cleanup();
    vi.mocked(curatorStatus).mockClear();
    // The counts are served beside open drafts that could not be read.
    await show({ drafts: { open: 0, cap: 20, items: [], unavailable: "unreadable", ...decided } });
    expect(draftsCard().getByText("The drafted answers could not be read just now.")).toBeInTheDocument();
    expect(draftsCard().getByText(line)).toBeInTheDocument();
    cleanup();
    vi.mocked(curatorStatus).mockClear();
    // A section whose reads failed sends zeros: they are not shown as nothing decided.
    const zeros = { accepted_30d: 0, rejected_30d: 0, rewritten_30d: 0 };
    await show({ drafts: { open: 0, cap: 20, items: [], unavailable: "unreadable", ...zeros } });
    expect(draftsCard().queryByText(/Last 30 days/)).toBeNull();
  });

  // Fails when a server one build behind gets a line of zeros with its drafts.
  it("shows no draft decision line for a server that sends none", async () => {
    await show({ drafts: { open: 1, cap: 20, items: [draft(1)], unavailable: "" } });
    expect(draftsCard().getByText(/^1 of 20 waiting for review\./)).toBeInTheDocument();
    expect(draftsCard().queryByText(/Last 30 days/)).toBeNull();
  });

  // The words the server sends for a namespace with a mirrored source.
  const NOTE = "Searches that read the mirrored source are not counted. Only memory.search is.";
  const NO_DRAFTS = { open: 0, cap: 20, items: [], unavailable: "" };
  const older = (count: number) => ({ code: "older_misses", title: "Asked before the mirror rule", count });
  const mirrored = (over: Partial<CuratorStatus> = {}): CuratorStatus => ({
    mode: "assist",
    mirrored_source: true,
    mirrored_source_note: NOTE,
    drafts: NO_DRAFTS,
    ...over,
  });

  // Fails when an admin of a namespace with a mirrored source is not told which searches
  // count, when the card words the note itself, or when the note is drawn outside assist
  // mode, without a mirrored source or for a server that sends none.
  it("names the searches that count in a mirrored namespace", async () => {
    const { container } = await show(mirrored());
    expect(draftsCard().getByText(NOTE)).toBeInTheDocument();
    expect(draftsCard().getByText("No drafts waiting")).toBeInTheDocument();
    expect(card("Drafted answers")).not.toHaveTextContent("Waiting for");
    expect(await axeViolations(container)).toEqual([]);
    for (const other of [
      mirrored({ mode: "findings" }),
      mirrored({ mirrored_source: false, mirrored_source_note: "" }),
      mirrored({ mirrored_source_note: "" }),
      { drafts: NO_DRAFTS },
    ]) {
      cleanup();
      vi.mocked(curatorStatus).mockClear();
      await show(other);
      expect(draftsCard().getByText("No drafts waiting")).toBeInTheDocument();
      expect(card("Drafted answers")).not.toHaveTextContent("mirrored");
    }
  });

  // Fails when the questions that wait for older searches are not counted from the newest
  // pass, when one question reads as several, or when the line is drawn at 0.
  it("counts the questions waiting for older searches", async () => {
    const waiting = (count: number) =>
      mirrored({
        last_pass: lastPass({ mode: "assist", questions: [{ code: "draftable", title: "", count: 5 }, older(count)] }),
      });
    await show(waiting(3));
    expect(draftsCard().getByText(NOTE)).toBeInTheDocument();
    expect(draftsCard().getByText("Waiting for 3 questions recorded before this rule to expire.")).toBeInTheDocument();
    cleanup();
    vi.mocked(curatorStatus).mockClear();
    await show(waiting(1));
    expect(draftsCard().getByText("Waiting for 1 question recorded before this rule to expire.")).toBeInTheDocument();
    cleanup();
    vi.mocked(curatorStatus).mockClear();
    await show(waiting(0));
    expect(draftsCard().getByText(NOTE)).toBeInTheDocument();
    expect(card("Drafted answers")).not.toHaveTextContent("Waiting for");
    // The count is the mirrored namespace's: without the note no line is drawn.
    cleanup();
    vi.mocked(curatorStatus).mockClear();
    await show({ ...waiting(3), mirrored_source: false, mirrored_source_note: "" });
    expect(card("Drafted answers")).not.toHaveTextContent("Waiting for");
  });
});

describe("CuratorPanel starts a skill draft", () => {
  const START = "Start a skill draft";
  const BUDGET = "Startup budget";
  const UNPIN = "Pins to remove";
  const start = (title: string) => within(card(title)).getByRole("button", { name: START });
  const editor = () => screen.findByRole("dialog", { name: "New skill" });
  const idle = (title: string) => waitFor(() => expect(start(title)).not.toHaveAttribute("aria-busy"));

  /** A pinned row as the list read answers it: its writer, no id, and no value asked for. */
  const pin = (key: string, over: Partial<MemoryListEntry> = {}): MemoryListEntry => ({
    memory_key: key,
    memory_type: "semantic",
    confidence: 1,
    version: 1,
    created_at: "2026-01-02T03:04:05Z",
    expires_at: null,
    pinned: true,
    tags: [],
    agent: "support",
    user_id: "-",
    session_id: "-",
    sensitivity: "",
    ...over,
  });
  /** The row a read of `key` under the writer `id` answers: that writer's, with the id the
   *  draft must copy. */
  const whole = (id: Identity, key: string, over: Partial<MemoryDetail> = {}): MemoryDetail => ({
    found: true,
    memory_id: `id-${key}`,
    agent: id.agent,
    user_id: id.user_id,
    session_id: id.session_id,
    value: `Text of ${key}.`,
    memory_type: "semantic",
    confidence: 1,
    version: 1,
    pinned: true,
    created_at: null,
    ...over,
  });
  /** The writer and the key of each row a start read whole, in the order read. */
  const readWhole = () =>
    vi.mocked(getMemory).mock.calls.map(([id, key]) => [id.agent, id.user_id, id.session_id, key]);
  const listed = (entries: MemoryListEntry[], total = entries.length): MemoryListResponse => ({
    entries,
    truncated: false,
    total,
    today: 0,
  });
  /** The server's draft of the memories asked for: one section and one entry a memory. */
  const built = (refs: SkillMemoryRef[]): SkillDraftResponse => ({
    ok: false,
    refusals: [],
    findings: [],
    name: "",
    description: "",
    content_sha256: "",
    bytes: 0,
    file_count: 1,
    operations: [],
    draft: `---\nname:\ndescription:\n---\n\n${refs.map((r) => `## ${r.key}\n\nText of ${r.key}.`).join("\n\n")}\n`,
    evidence: refs.map((r) => ({ kind: "memory", namespace: r.namespace, id: `id-${r.key}` })),
  });
  const asked = () => vi.mocked(draftSkillFromMemories).mock.calls[0][1].map((r) => r.key);
  const unpin = (items: CuratorFinding[]): CuratorStatus => ({ ...FULL, unpin: { items, unavailable: "" } });
  const UNUSED = "Pinned, with no use labelled in 30 days";

  beforeEach(() => {
    vi.mocked(draftSkillFromMemories).mockImplementation(async (_id, refs) => built(refs));
    vi.mocked(getMemory).mockImplementation(async (id, key) => whole(id, key));
    vi.mocked(getMemoryById).mockImplementation(async (_org, id) => held(id, id.replace(/^id-/, "")));
  });

  // Fails if the list read is not the pinned one, leaves out the pins of a user or a session
  // or asks for a value, if a kept row is not read under its writer, if the draft is not
  // asked for the kept rows in the order listed, or if the evidence list is empty.
  it("starts a draft from the pinned rules", async () => {
    vi.mocked(listMemories).mockResolvedValue(
      listed([pin("no-force-push", { session_id: "s-9" }), pin("review-first", { agent: "reviewer" })]),
    );
    await show(FULL);
    await userEvent.click(start(BUDGET));
    const dialog = await editor();
    const [identity, limit, opts] = vi.mocked(listMemories).mock.calls[0];
    expect(identity).toMatchObject({ org: "acme", namespace: "team", user_id: "*", session_id: "*" });
    expect(limit).toBe(200);
    expect(opts).toMatchObject({ pinnedOnly: true, include_profile: true });
    expect(opts?.fields).toEqual(["memory_key", "version", "agent", "user_id", "session_id", "sensitivity"]);
    expect(readWhole()).toEqual([
      ["support", "-", "s-9", "no-force-push"],
      ["reviewer", "-", "-", "review-first"],
    ]);
    for (const [id] of vi.mocked(getMemory).mock.calls) expect(id).toMatchObject({ org: "acme", namespace: "team" });
    expect(vi.mocked(draftSkillFromMemories).mock.calls[0].slice(0, 2)).toEqual([
      expect.objectContaining({ org: "acme", namespace: "team" }),
      [
        { namespace: "team", key: "no-force-push" },
        { namespace: "team", key: "review-first" },
      ],
    ]);
    expect(
      within(dialog)
        .getAllByRole("checkbox")
        .map((b) => b.getAttribute("aria-label")),
    ).toEqual(["Memory team no-force-push id-no-force-push", "Memory team review-first id-review-first"]);
    expect((within(dialog).getByLabelText("SKILL.md") as HTMLTextAreaElement).value).toContain("## review-first");
    expect(vi.mocked(getMemoryById)).not.toHaveBeenCalled();
  });

  // Fails if the text of another writer's newer row of a pinned key is opened as the draft
  // of the pinned row: the server reads a key's newest row, whoever wrote it.
  it("opens no editor when the draft would copy another row of a pinned key", async () => {
    vi.mocked(listMemories).mockResolvedValue(listed([pin("no-force-push"), pin("commit-style")]));
    vi.mocked(draftSkillFromMemories).mockImplementation(async (_id, refs) => ({
      ...built(refs),
      evidence: refs.map((r) => ({
        kind: "memory",
        namespace: r.namespace,
        id: r.key === "commit-style" ? "id-of-a-later-writer" : `id-${r.key}`,
      })),
    }));
    await show(FULL);
    await userEvent.click(start(BUDGET));
    expect(await within(card(BUDGET)).findByRole("alert")).toHaveTextContent(
      /^commit-style is held by more than one writer and the draft would copy another row, so no draft was started\.$/,
    );
    await idle(BUDGET);
    expect(screen.queryByRole("dialog", { name: "New skill" })).toBeNull();
  });

  // Fails if a second pin of a key is named to the server, read whole, or left out without
  // the editor saying so.
  it("uses a key two writers pinned once and says the other row was left out", async () => {
    vi.mocked(listMemories).mockResolvedValue(listed([pin("deploy"), pin("deploy", { agent: "reviewer" })]));
    await show(FULL);
    await userEvent.click(start(BUDGET));
    const dialog = await editor();
    expect(asked()).toEqual(["deploy"]);
    expect(readWhole()).toEqual([["support", "-", "-", "deploy"]]);
    expect(
      within(dialog).getByText("Started from 1 memory of team. It is named as the draft's evidence."),
    ).toBeInTheDocument();
    expect(within(dialog).getByText("1 memory was left out: 1 is under a key already used.")).toBeInTheDocument();
  });

  // Fails if, of two pins of a key, the start keeps the row listed first where another was
  // written last: the server copies the last written, and the start would stop on its id.
  it("keeps, of two pins of a key, the row the server copies", async () => {
    vi.mocked(listMemories).mockResolvedValue(
      listed([pin("deploy"), pin("deploy", { agent: "reviewer", version: 2 })]),
    );
    vi.mocked(getMemory).mockImplementation(async (id, key) => whole(id, key, { memory_id: `id-${key}-${id.agent}` }));
    vi.mocked(draftSkillFromMemories).mockImplementation(async (_id, refs) => ({
      ...built(refs),
      evidence: refs.map((r) => ({ kind: "memory", namespace: r.namespace, id: `id-${r.key}-reviewer` })),
    }));
    await show(FULL);
    await userEvent.click(start(BUDGET));
    const dialog = await editor();
    expect(asked()).toEqual(["deploy"]);
    expect(readWhole()).toEqual([["reviewer", "-", "-", "deploy"]]);
    expect(within(dialog).getByRole("checkbox", { name: "Memory team deploy id-deploy-reviewer" })).toBeInTheDocument();
    expect(within(dialog).getByText("1 memory was left out: 1 is under a key already used.")).toBeInTheDocument();
  });

  // Fails if 51 memories are asked for or read whole, if a row left out is, or if the editor
  // does not say how many were left out and why.
  it("takes the first 50 pins and says how many it left out", async () => {
    const rows = Array.from({ length: 60 }, (_, i) => pin(`rule-${i}`, i === 3 || i === 7 ? { user_id: "u1" } : {}));
    vi.mocked(listMemories).mockResolvedValue(listed(rows, 64));
    await show(FULL);
    await userEvent.click(start(BUDGET));
    const dialog = await editor();
    expect(asked()).toHaveLength(50);
    expect(asked()).not.toContain("rule-3");
    expect(asked()).not.toContain("rule-7");
    expect(asked().at(-1)).toBe("rule-51");
    expect(vi.mocked(getMemory).mock.calls.map((c) => c[1])).toEqual(asked());
    expect(
      within(dialog).getByText(
        "14 memories were left out: 2 are filed under a user, 12 are past the 50 a draft may cite.",
      ),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText("Started from 50 memories of team. They are named as the draft's evidence."),
    ).toBeInTheDocument();
  });

  // Fails if a row labelled high is read whole or named to the server, whose answer would
  // carry its value, if the list read asks for values, or if a read by id asks for one.
  it("reads no value of a memory labelled high", async () => {
    vi.mocked(listMemories).mockResolvedValue(listed([pin("api-key-rule", { sensitivity: "high" }), pin("open-rule")]));
    await show(unpin([finding("api-key-rule", "unused_pin", UNUSED), finding("open-rule", "unused_pin", UNUSED)]));
    await userEvent.click(start(BUDGET));
    await editor();
    expect(asked()).toEqual(["open-rule"]);
    expect(vi.mocked(getMemory).mock.calls.map((c) => c[1])).toEqual(["open-rule"]);
    expect(vi.mocked(listMemories).mock.calls[0][2]?.fields).not.toContain("value");
    cleanup();

    vi.mocked(draftSkillFromMemories).mockClear();
    vi.mocked(getMemoryById).mockImplementation(async (_org, id) =>
      held(id, id.replace(/^id-/, ""), id === "id-api-key-rule" ? { sensitivity: "high" } : {}),
    );
    await showNext(unpin([finding("api-key-rule", "unused_pin", UNUSED), finding("open-rule", "unused_pin", UNUSED)]));
    await userEvent.click(start(UNPIN));
    const dialog = await editor();
    expect(asked()).toEqual(["open-rule"]);
    for (const call of vi.mocked(getMemoryById).mock.calls) expect(call[2]).toMatchObject({ omit_high_value: true });
    expect(within(dialog).getByText("1 memory was left out: 1 is labelled high.")).toBeInTheDocument();
  });

  // Fails if a fact listed under two reasons is read or used twice, if the facts are not
  // read one after another in the order listed, or if another card has the control.
  it("starts a draft from the rows of a finding", async () => {
    await show(
      unpin([
        finding("spring-sale-banner", "unused_pin", UNUSED),
        finding("old-runbook", "unused_pin", UNUSED),
        finding("spring-sale-banner", "over_budget", "Oldest pin past the startup budget"),
      ]),
    );
    expect(screen.getAllByRole("button", { name: START })).toHaveLength(2);
    for (const title of ["Needs a second look", "Out of date", "Worth pinning"])
      expect(within(card(title)).queryByRole("button", { name: START })).toBeNull();
    await userEvent.click(start(UNPIN));
    const dialog = await editor();
    expect(vi.mocked(getMemoryById).mock.calls.map((c) => c[1])).toEqual(["id-spring-sale-banner", "id-old-runbook"]);
    expect(asked()).toEqual(["spring-sale-banner", "old-runbook"]);
    expect(within(dialog).getAllByRole("checkbox")).toHaveLength(2);
    expect(vi.mocked(listMemories)).not.toHaveBeenCalled();
  });

  // Fails if the card draws every pin at once, or if the draft starts from the drawn rows
  // alone: the fold is how the list is drawn, not which facts the report lists.
  it("a folded Pins to remove card starts the draft from every fact listed", async () => {
    const pins = Array.from({ length: 12 }, (_, i) => finding(`pin-${i}`, "unused_pin", UNUSED));
    await show(unpin(pins));
    expect(within(card(UNPIN)).getAllByRole("button", { name: /^pin-\d+$/ })).toHaveLength(10);
    expect(within(card(UNPIN)).getByText("Showing 10 of 12.")).toBeInTheDocument();
    await userEvent.click(start(UNPIN));
    await editor();
    expect(getMemoryById).toHaveBeenCalledTimes(12);
    expect(asked()).toEqual(pins.map((f) => f.memory_key));
  });

  // Fails if a draft is started without a listed fact, or if the line does not name it.
  it("a fact that is gone stops the start and names its key", async () => {
    await show(
      unpin([finding("spring-sale-banner", "unused_pin", UNUSED), finding("old-runbook", "unused_pin", UNUSED)]),
    );
    vi.mocked(getMemoryById).mockImplementation(async (_org, id) =>
      id === "id-old-runbook" ? { ...held("", ""), found: false } : held(id, id.replace(/^id-/, "")),
    );
    await userEvent.click(start(UNPIN));
    expect(await within(card(UNPIN)).findByRole("alert")).toHaveTextContent(
      /^old-runbook could not be read, so no draft was started\.$/,
    );
    expect(vi.mocked(draftSkillFromMemories)).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog", { name: "New skill" })).toBeNull();
    await idle(UNPIN);

    // A row the id names in another namespace is not the fact the card listed.
    vi.mocked(getMemoryById).mockImplementation(async (_org, id) =>
      held(id, id.replace(/^id-/, ""), { namespace: "restored" }),
    );
    await userEvent.click(start(UNPIN));
    expect(await within(card(UNPIN)).findByRole("alert")).toHaveTextContent(
      /^spring-sale-banner could not be read, so no draft was started\.$/,
    );
    expect(vi.mocked(draftSkillFromMemories)).not.toHaveBeenCalled();
  });

  // Fails if a control that cannot be used is hidden, says no reason, or sends a read.
  it("keeps the start visible with its reason with nothing pinned, nothing listed and no skills", async () => {
    await show({
      ...FULL,
      primer: { ...must(FULL.primer, "the primer"), pinned: 0 },
      unpin: { items: [], unavailable: "" },
    });
    expect(start(BUDGET)).toHaveAccessibleDescription("No pinned fact to start from.");
    expect(start(UNPIN)).toHaveAccessibleDescription("No listed fact to start from.");
    for (const title of [BUDGET, UNPIN]) {
      expect(start(title)).toHaveAttribute("aria-disabled", "true");
      await userEvent.click(start(title));
    }
    expect(vi.mocked(listMemories)).not.toHaveBeenCalled();
    expect(vi.mocked(getMemoryById)).not.toHaveBeenCalled();

    // A code index holds no skill, whatever it has pinned.
    await showNext(FULL);
    act(() => useStore.setState({ myNamespaces: [{ ...member("admin"), kind: "code" }] }));
    for (const title of [BUDGET, UNPIN])
      expect(start(title)).toHaveAccessibleDescription(
        "This namespace holds no skills: a skill lives in a memory namespace.",
      );
    // An unavailable section lists nothing to start from.
    await showNext({ ...FULL, unpin: { items: [], unavailable: "too_large" } });
    expect(start(UNPIN)).toHaveAccessibleDescription("No listed fact to start from.");
  });

  // Fails if the start puts a key or a value in the URL or in the history entry.
  it("the seed is not in the address", async () => {
    vi.mocked(listMemories).mockResolvedValue(listed([pin("no-force-push")]));
    await show(FULL);
    const before = { href: window.location.href, state: window.history.state, entries: window.history.length };
    await userEvent.click(start(BUDGET));
    await editor();
    expect(window.location.href).toBe(before.href);
    expect(window.history.length).toBe(before.entries);
    expect(window.history.state).toEqual(before.state);
    expect(window.location.href).not.toContain("no-force-push");
  });

  // Fails if an editor opens on a failed read, if the control stays busy, or if the line
  // does not say what could not be read.
  it("a pinned read that fails opens no editor and shows the error", async () => {
    await show(unpin(["a", "b", "c", "d"].map((k) => finding(k, "unused_pin", UNUSED))));
    vi.mocked(listMemories).mockRejectedValueOnce(new ApiError({ status: 503, message: "busy", requestId: "req-1" }));
    await userEvent.click(start(BUDGET));
    const alert = await within(card(BUDGET)).findByRole("alert");
    expect(alert).toHaveTextContent(/^The pinned facts could not be read, so no draft was started\. /);
    expect(alert).toHaveTextContent("req-1");
    await idle(BUDGET);
    expect(screen.queryByRole("dialog", { name: "New skill" })).toBeNull();
    expect(vi.mocked(draftSkillFromMemories)).not.toHaveBeenCalled();

    // The third read of a pinned row fails: the fourth is not read.
    vi.mocked(listMemories).mockResolvedValue(listed(["a", "b", "c", "d"].map((k) => pin(k))));
    vi.mocked(getMemory).mockImplementation(async (id, key) => {
      if (key === "c") throw new ApiError({ status: 503, message: "busy", requestId: "req-3" });
      return whole(id, key);
    });
    await userEvent.click(start(BUDGET));
    await waitFor(() =>
      expect(within(card(BUDGET)).getByRole("alert")).toHaveTextContent(
        /^c could not be read, so no draft was started\. /,
      ),
    );
    expect(within(card(BUDGET)).getByRole("alert")).toHaveTextContent("req-3");
    expect(vi.mocked(getMemory).mock.calls.map((c) => c[1])).toEqual(["a", "b", "c"]);
    await idle(BUDGET);

    // A pinned row deleted since the list: the read answers no row, no id to name as
    // evidence, or the row another agent holds under the key.
    for (const gone of [{ found: false, memory_id: undefined }, { memory_id: undefined }, { agent: "reviewer" }]) {
      vi.mocked(getMemory).mockImplementation(async (id, key) => whole(id, key, key === "b" ? gone : {}));
      await userEvent.click(start(BUDGET));
      await waitFor(() =>
        expect(within(card(BUDGET)).getByRole("alert")).toHaveTextContent(
          /^b could not be read, so no draft was started\.$/,
        ),
      );
      await idle(BUDGET);
    }
    expect(screen.queryByRole("dialog", { name: "New skill" })).toBeNull();
    expect(vi.mocked(draftSkillFromMemories)).not.toHaveBeenCalled();
    vi.mocked(getMemory).mockImplementation(async (id, key) => whole(id, key));

    // The third read of a finding's facts fails: the fourth is not read.
    vi.mocked(getMemoryById).mockImplementation(async (_org, id) => {
      if (id === "id-c") throw new ApiError({ status: 503, message: "busy", requestId: "req-2" });
      return held(id, id.replace(/^id-/, ""));
    });
    await userEvent.click(start(UNPIN));
    const stopped = await within(card(UNPIN)).findByRole("alert");
    expect(stopped).toHaveTextContent(/^c could not be read, so no draft was started\. /);
    expect(stopped).toHaveTextContent("req-2");
    expect(vi.mocked(getMemoryById).mock.calls.map((c) => c[1])).toEqual(["id-a", "id-b", "id-c"]);
    await idle(UNPIN);
    expect(screen.queryByRole("dialog", { name: "New skill" })).toBeNull();
    expect(vi.mocked(draftSkillFromMemories)).not.toHaveBeenCalled();

    // A press after a failure reads again, and the line of the failure leaves.
    vi.mocked(listMemories).mockResolvedValue(listed([pin("no-force-push")]));
    await userEvent.click(start(BUDGET));
    await editor();
    expect(screen.queryByText(/The pinned facts could not be read/)).toBeNull();
  });

  // Fails if a start with every pin left out reads a row whole, asks the server for a draft
  // or opens an editor.
  it("says nothing is left when every pin was left out", async () => {
    vi.mocked(listMemories).mockResolvedValue(listed([pin("mine", { user_id: "u1" })]));
    await show(FULL);
    await userEvent.click(start(BUDGET));
    expect(await within(card(BUDGET)).findByRole("status")).toHaveTextContent(
      "1 memory was left out: 1 is filed under a user. Nothing is left to start from.",
    );
    expect(vi.mocked(getMemory)).not.toHaveBeenCalled();
    expect(vi.mocked(draftSkillFromMemories)).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog", { name: "New skill" })).toBeNull();
  });
});
