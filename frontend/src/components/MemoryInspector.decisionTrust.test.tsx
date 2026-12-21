import { cleanup, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DecisionConfirmation, MemoryDetail, MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { MemoryInspector } from "./MemoryInspector";

// A decision in the drawer: where it came from beside its type, who said its outcome under
// the value, and the banner of a decision whose source document was removed. A server a
// release behind sends none of these fields, and the drawer shows none of them.

const BANNER = /Source gone: the document this decision was mined from was removed/;
const DECISION: MemoryDetail = {
  found: true,
  memory_id: "01234567-89ab-4ccc-8ddd-eeeeeeeeeeee",
  value: "Ship the beta on Friday.",
  memory_type: "decision",
  confidence: 0.9,
  version: 3,
  pinned: false,
  created_at: "2026-11-03T15:00:00Z",
  updated_at: "2026-11-03T15:00:00Z",
  tags: [],
  status: "active",
  agent: "loom-decisions",
  origin: "meeting",
  check_flags: [],
  quote: {
    text: "We ship the beta on Friday.",
    turn_id: 4,
    speaker: "Ben",
    offset_start_ms: 754_000,
    offset_end_ms: 760_000,
    said_at: "2026-11-03T14:12:00Z",
    permalink: "",
    recording_file: 1,
    recording_files: 1,
    offset_text: "12:34 into the recording",
    link: "https://zoom.us/rec/share/abc",
    link_kind: "recording",
    time_precision: "turn",
    section_window: "",
  },
  source_gone: false,
};

const REVIEW = {
  review_id: "r1",
  action: "confirm",
  via: "decision.review",
  actor: "human:ana@acme.com",
  at: "2026-11-03T15:10:00Z",
  participant: true,
  fields: [],
  before: null,
  after: null,
  reason: "",
  note: "",
  withdraws: "",
};

vi.mock("./Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
  ToastViewport: () => null,
}));

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getMemory: vi.fn(async () => DECISION),
    getMemoryById: vi.fn(async () => ({ found: true, reviews: [REVIEW] })),
    memoryHistory: vi.fn(async () => ({ rows: [] })),
    memoryRelated: vi.fn(async () => ({ results: [] })),
    memoryLineage: vi.fn(async () => ({ steps: [] })),
    getProvenance: vi.fn(async () => ({ found: false })),
    listMemories: vi.fn(async () => ({ entries: [], total: 0 })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
  };
});
import { getMemory, getMemoryById } from "../api";

const member: MyNamespaceEntry = {
  namespace: "team",
  role: "writer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};
const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "dev",
  roles: ["USER"],
  namespaces: ["team"],
};
const identity = { org: "dev", namespace: "team", agent: "loom-ui" };
const UNCONFIRMED: DecisionConfirmation = {
  state: "unconfirmed",
  by: [],
  process_checked: false,
  stale_review: false,
  needs_evidence: false,
  marked_wrong: null,
};

function open() {
  render(<MemoryInspector identity={identity} memoryKey="beta-date" onClose={() => {}} onChanged={() => {}} />);
  return screen.findByText("Ship the beta on Friday.");
}

describe("MemoryInspector decision trust", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    vi.mocked(getMemory).mockResolvedValue(DECISION);
    useStore.setState({
      authed: true,
      whoami: person,
      myNamespaces: [member],
      identity,
      inspectedMemoryKey: "beta-date",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
    window.history.replaceState(null, "", "/");
  });

  it("shows where a decision came from and who said it", async () => {
    await open();
    expect(screen.getByText("From a meeting transcript")).toBeInTheDocument();
    expect(screen.getByText("Said by Ben · 12:34 into the recording · Nov 3, 2026, 14:12 UTC")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Open recording" })).toHaveAccessibleDescription("then go to 12:34");
    expect(screen.queryByText(BANNER)).toBeNull();
  });

  it("marks the quote's flagged words and lists its check flags under it", async () => {
    vi.mocked(getMemory).mockResolvedValue({
      ...DECISION,
      check_flags: [
        {
          category: "name",
          text: "Friday",
          field: "quote",
          quote_index: 0,
          char_start: 20,
          char_end: 26,
          offset_ms: 754_000,
          said_at: "2026-11-03T14:12:00Z",
          suggestion: "",
          reviewed: false,
          recording_file: 1,
          offset_text: "12:34 into the recording",
        },
      ],
    });
    await open();
    expect(screen.getByText("We ship the beta on", { exact: false })).toBeInTheDocument();
    const chip = screen.getByRole("button", { name: "Friday · name · 12:34 into the recording" });
    const wrapper = chip.getAttribute("aria-describedby") ?? "";
    expect(wrapper).toMatch(new RegExp(`^flag-${DECISION.memory_id}`));
    expect(document.getElementById(wrapper)?.textContent).toBe("Friday (check flag: name)");
  });

  it("shows the banner of a decision whose source is gone", async () => {
    vi.mocked(getMemory).mockResolvedValue({ ...DECISION, source_gone: true });
    await open();
    expect(screen.getByText(BANNER)).toBeInTheDocument();
  });

  it("labels the decision's confirmation and reads its review history when opened", async () => {
    vi.mocked(getMemory).mockResolvedValue({
      ...DECISION,
      confirmation: {
        state: "confirmed",
        by: [{ actor: "human:ana@acme.com", at: "2026-11-03T15:10:00Z", participant: true }],
        process_checked: false,
        stale_review: false,
        needs_evidence: false,
        marked_wrong: null,
      },
    });
    await open();
    expect(screen.getByText("Confirmed by ana@acme.com (participant)")).toBeInTheDocument();
    expect(getMemoryById).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Review history" }));
    expect(getMemoryById).toHaveBeenCalledWith("dev", DECISION.memory_id, {
      include_reviews: true,
      omit_high_value: true,
    });
    expect(await screen.findByText(/ana@acme.com \(participant\) ·/)).toBeInTheDocument();
  });

  // Fails if the drawer's link opens the page's queue for a decision of another namespace,
  // where its key matches nothing.
  it("links an unconfirmed decision to the Review queue of the drawer's namespace", async () => {
    vi.mocked(getMemory).mockResolvedValue({ ...DECISION, confirmation: UNCONFIRMED });
    const ops = { ...identity, namespace: "ops" };
    render(<MemoryInspector identity={ops} memoryKey="beta-date" onClose={() => {}} onChanged={() => {}} />);
    const link = await screen.findByRole("link", { name: "Unconfirmed: review it in the Review queue" });
    const href = new URL(link.getAttribute("href") ?? "", "http://x");
    expect(href.pathname).toBe("/admin/review_queue");
    expect(Object.fromEntries(href.searchParams)).toEqual({ namespace: "ops", tab: "meetings_chat", key: "beta-date" });
    await userEvent.click(link);
    expect(useStore.getState().identity).toEqual(ops);
    expect(useStore.getState().view).toBe("admin:review_queue");
    expect(window.location.pathname + window.location.search).toBe(
      "/admin/review_queue?namespace=ops&tab=meetings_chat&key=beta-date",
    );
  });

  // The queue lists a decision only with its meeting still there: a link would open an
  // empty list.
  it("labels a source-gone unconfirmed decision with no link to the Review queue", async () => {
    vi.mocked(getMemory).mockResolvedValue({ ...DECISION, source_gone: true, confirmation: UNCONFIRMED });
    await open();
    expect(screen.getByText("Unconfirmed · from a meeting")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Unconfirmed: review it in the Review queue" })).toBeNull();
  });

  it("shows none of them from a server a release behind", async () => {
    const { origin: _o, check_flags: _c, quote: _q, source_gone: _s, ...behind } = DECISION;
    vi.mocked(getMemory).mockResolvedValue(behind);
    await open();
    expect(screen.queryByText("From a meeting transcript")).toBeNull();
    expect(screen.queryByText(/Said by/)).toBeNull();
    expect(screen.queryByText(BANNER)).toBeNull();
  });
});
