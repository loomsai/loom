// A document under stewardship: its row in the register, its review dialog and its item
// dialog. The memory side is in Stewardship.test.tsx.
import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getMemory, type MyNamespaceEntry, type WhoAmI } from "../../api";
import { getKnowledge, type KnowledgeDocument } from "../../api/knowledge";
import {
  assignStewardship,
  getStewardship,
  listStewardship,
  reportCorrection,
  reviewStewardship,
  type StewardshipItem,
  type StewardshipList,
} from "../../api/stewardship";
import { confirmAction } from "../../components/ConfirmDialog";
import { StewardshipDialog } from "../../flows/StewardshipDialog";
import { ApiError } from "../../lib/errors";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { assignRefusal, coverageLine } from "../../lib/stewardship";
import { StewardshipPanel } from "./Stewardship";

vi.mock("../../api/stewardship", () => ({
  listStewardship: vi.fn(),
  getStewardship: vi.fn(),
  assignStewardship: vi.fn(),
  reportCorrection: vi.fn(),
  reviewStewardship: vi.fn(),
}));
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listGrants: vi.fn(async () => ({ rows: [] })),
  // The reminder line's read (Stewardship.reminder.test.tsx): no row, so it draws nothing.
  getNamespace: vi.fn(async () => null),
  getMemory: vi.fn(),
}));
vi.mock("../../api/knowledge", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/knowledge")>()),
  getKnowledge: vi.fn(),
}));
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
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
const SCOPE = { org: "acme", namespace: "team" };
const URI = "handbook/refunds.md";
const HASH = "c".repeat(64);
const TARGET = { kind: "document", uri: URI };

function seed(role: MyNamespaceEntry["role"]) {
  act(() => {
    useStore.setState({
      identity: { ...SCOPE, agent: "loom-ui" },
      whoami: person,
      myNamespaces: [member(role)],
      inspectedMemoryKey: null,
    });
  });
}

const item = (over: Partial<StewardshipItem> = {}): StewardshipItem => ({
  target_kind: "document",
  target_key: URI,
  agent: "-",
  steward: "ana@example.com",
  responsible: "ana@example.com",
  review_every_days: 90,
  state: "never_reviewed",
  problem: null,
  ...over,
});

/** A memory and a document spelled alike, as one namespace can hold them. */
const LIST: StewardshipList = {
  items: [item(), item({ target_kind: "memory" }), item({ target_key: "handbook/gone.md", state: "missing" })],
  truncated: false,
  counts: { total: 3, by_state: { never_reviewed: 2, missing: 1 }, by_problem: {} },
  fallback_steward: "",
  fallback_problem: null,
};

const served = (over: Partial<KnowledgeDocument> = {}): KnowledgeDocument => ({
  found: true,
  source_uri: URI,
  title: "Refunds",
  content: "A refund is paid within 30 days.",
  content_sha256: HASH,
  ...over,
});

/** The rows of the register that name the address, in order. */
async function rows() {
  render(<StewardshipPanel />);
  const table = await screen.findByRole("table", { name: "Stewardship" });
  return within(table).getAllByRole("row", { name: new RegExp(URI.replace(".", "\\.")) });
}

/** The review dialog of the document, opened from its row's menu. */
async function review() {
  const [document] = await rows();
  await userEvent.click(within(document).getByRole("button", { name: `Actions for ${URI}` }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Review…" }));
  return screen.findByRole("dialog", { name: `Review · ${URI}` });
}

beforeEach(() => {
  resetNamespaceRoleCache();
  for (const mock of [
    listStewardship,
    getStewardship,
    assignStewardship,
    reportCorrection,
    reviewStewardship,
    getMemory,
    getKnowledge,
  ])
    vi.mocked(mock).mockReset();
  vi.mocked(confirmAction).mockClear();
  vi.mocked(listStewardship).mockResolvedValue(LIST);
  vi.mocked(getStewardship).mockResolvedValue({ found: true, item: item(), reviews: [] });
  vi.mocked(assignStewardship).mockResolvedValue({ changed: true });
  vi.mocked(reviewStewardship).mockResolvedValue({ item: item({ state: "current" }) });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, inspectedMemoryKey: null });
});

describe("a document in the register", () => {
  // Fails when a document row is drawn or addressed as a memory: the Item cell shows the
  // address with what it is, and a write from the row names the document, never a memory
  // of the same spelling.
  it("shows its address, says it is a document and ends as one", async () => {
    seed("admin");
    const [document, memory] = await rows();
    expect(within(document).getByRole("button", { name: URI })).toBeVisible();
    expect(within(document).getByText("Document")).toBeVisible();
    expect(within(memory).queryByText("Document")).toBeNull();

    await userEvent.click(within(document).getByRole("button", { name: `Actions for ${URI}` }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "End stewardship" }));
    await waitFor(() =>
      expect(assignStewardship).toHaveBeenCalledWith(SCOPE, TARGET, { steward: "", review_every_days: 0 }),
    );
    expect(vi.mocked(confirmAction).mock.calls[0][0].message).toMatch(/^The document stays as it is\./);

    await userEvent.click(within(memory).getByRole("button", { name: `Actions for ${URI}` }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "End stewardship" }));
    await waitFor(() =>
      expect(assignStewardship).toHaveBeenLastCalledWith(
        SCOPE,
        { kind: "memory", key: URI, agent: "-" },
        { steward: "", review_every_days: 0 },
      ),
    );
    expect(vi.mocked(confirmAction).mock.calls[1][0].message).toMatch(/^The memory stays as it is\./);
  });

  it("shows a document's open marks, and none for a count of 0 or one not read", async () => {
    vi.mocked(listStewardship).mockResolvedValue({
      ...LIST,
      items: [
        item({ open_marks: 2 }),
        item({ target_key: "handbook/fresh.md", open_marks: 0 }),
        item({ target_key: "handbook/unread.md", open_marks: null }),
      ],
    });
    seed("viewer");
    render(<StewardshipPanel />);
    const table = await screen.findByRole("table", { name: "Stewardship" });
    const [marked] = within(table).getAllByRole("row", { name: new RegExp(URI.replace(".", "\\.")) });
    expect(within(marked).getByText("Open marks: 2")).toBeVisible();
    expect(within(table).getAllByText(/^Open marks:/)).toHaveLength(1);
  });

  // Fails when an unavailable document is explained in a memory's words.
  it("an unavailable document says why in a document's words", async () => {
    seed("viewer");
    render(<StewardshipPanel />);
    const table = await screen.findByRole("table", { name: "Stewardship" });
    const gone = within(table).getByRole("row", { name: /handbook\/gone\.md/ });
    await userEvent.hover(within(gone).getByText("Item unavailable"));
    expect(
      await screen.findByText(
        "The document was deleted or moved, was written again by one user, or is stored without a content hash.",
      ),
    ).toBeVisible();
  });
});

describe("the review of a document", () => {
  // Fails when the dialog reads a memory under the address, hides the title the hash
  // covers, promises a verification a document does not have, or sends another hash than
  // the one served with the text on screen.
  it("reads the document, says what the review covers and sends the hash served with it", async () => {
    seed("writer");
    vi.mocked(getKnowledge).mockResolvedValue(served());
    const box = await review();
    const region = await within(box).findByRole("region", { name: "Content under review" });
    expect(region).toHaveTextContent("Refunds");
    expect(region).toHaveTextContent("A refund is paid within 30 days.");
    expect(vi.mocked(getKnowledge).mock.calls[0].slice(0, 2)).toEqual([SCOPE, URI]);
    expect(getMemory).not.toHaveBeenCalled();
    expect(
      within(box).getByText(
        "A review covers the title and the extracted text shown here. An edit to spacing or line breaks alone keeps the review.",
      ),
    ).toBeVisible();
    // A whole extraction has no coverage line, and a document has no verification.
    expect(within(box).queryByText(/The extraction/)).toBeNull();
    expect(box).not.toHaveTextContent(/verif/i);

    const record = within(box).getByRole("button", { name: "Record review" });
    expect(record).toBeDisabled();
    await userEvent.click(within(box).getByRole("radio", { name: "Still right" }));
    await userEvent.click(record);
    await waitFor(() => expect(reviewStewardship).toHaveBeenCalledWith(SCOPE, TARGET, "confirmed", HASH));
    expect(getKnowledge).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  // Fails when a reviewer of a partly extracted file is not told the text is partial.
  it("shows the coverage line when the extraction failed or lost anything", async () => {
    seed("writer");
    vi.mocked(getKnowledge).mockResolvedValue(
      served({
        coverage: { unit: "lines", total: 120, extracted: 96, failed: [{ unit: "97", reason: "x" }], lost: ["tables"] },
      }),
    );
    const box = await review();
    expect(
      await within(box).findByText(
        "The extraction read 96 of 120 lines; not kept: tables. The text shown is what was read.",
      ),
    ).toBeVisible();
    expect(within(box).getByRole("radio", { name: "Still right" })).toBeEnabled();
  });

  it("words what an extraction left out, and nothing for a whole one", () => {
    expect(coverageLine(null)).toBeNull();
    expect(coverageLine({ unit: "lines", total: 120, extracted: 120, failed: [], lost: [] })).toBeNull();
    expect(coverageLine({ unit: "statements", total: 3, extracted: 3, lost: ["sql_structure"] })).toBe(
      "The extraction read 3 of 3 statements; not kept: sql_structure. The text shown is what was read.",
    );
    expect(coverageLine({ unit: "keys", total: 1200, extracted: 1100 })).toBe(
      "The extraction read 1,100 of 1,200 keys. The text shown is what was read.",
    );
    expect(coverageLine({ failed: [{}] })).toBe(
      "The extraction did not read the whole file. The text shown is what was read.",
    );
  });

  // Fails when a review is offered on content whose hash the server did not send: the
  // record would bind nothing the person read.
  it.each([
    ["a server that serves no hash", undefined],
    ["a document stored without one", null],
  ])("an answer from %s offers no review", async (_what, sha) => {
    seed("writer");
    vi.mocked(getKnowledge).mockResolvedValue(served({ content_sha256: sha }));
    const box = await review();
    expect(await within(box).findByRole("region", { name: "Content under review" })).toHaveTextContent(
      "A refund is paid within 30 days.",
    );
    expect(
      within(box).getByText("This content takes no review here: the server sent no content hash with it."),
    ).toBeVisible();
    expect(within(box).queryByRole("radio")).toBeNull();
    expect(within(box).queryByRole("button", { name: "Record review" })).toBeNull();
    expect(reviewStewardship).not.toHaveBeenCalled();
  });

  // Fails when a refused hash leaves the old text on screen or is sent again unseen.
  it("a 409 reads the document again and clears the choice", async () => {
    seed("writer");
    vi.mocked(getKnowledge).mockResolvedValueOnce(served());
    vi.mocked(getKnowledge).mockResolvedValue(
      served({ content: "A refund is paid within 14 days.", content_sha256: "d".repeat(64) }),
    );
    vi.mocked(reviewStewardship).mockRejectedValueOnce(
      new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "the content changed since it was read" }),
    );
    const box = await review();
    await userEvent.click(await within(box).findByRole("radio", { name: "Needs evidence" }));
    await userEvent.click(within(box).getByRole("button", { name: "Record review" }));
    expect(await within(box).findByText(/A refund is paid within 14 days\./)).toBeVisible();
    expect(within(box).getByRole("alert")).toHaveTextContent("This content changed while you were reading.");
    expect(within(box).getByRole("radio", { name: "Needs evidence" })).not.toBeChecked();
    expect(reviewStewardship).toHaveBeenCalledTimes(1);
  });

  const PROBLEM = "Refunds are paid within 14 days.";
  /** The document's review dialog with a correction chosen and its problem written: the
   *  dialog, the choice and the Record review button. */
  const requestCorrection = async () => {
    seed("writer");
    const box = await review();
    const correction = await within(box).findByRole("radio", { name: "Needs a correction" });
    await userEvent.click(correction);
    const record = within(box).getByRole("button", { name: "Record review" });
    // A report says what is wrong: nothing is sent without the words.
    expect(record).toBeDisabled();
    await userEvent.click(within(box).getByRole("textbox", { name: "What needs correcting (required)" }));
    await userEvent.paste(PROBLEM);
    return { box, correction, record };
  };

  // Fails when the report carries another doc_id or revision than the read on screen
  // served, or a hash, which names no copy, or when the review is recorded without the
  // report or before it.
  it("a correction request files a report on the doc_id and revision read", async () => {
    vi.mocked(getKnowledge).mockResolvedValueOnce(served({ doc_id: "d-read", revision: 3 }));
    // What a later read serves: the same text, written again under a new doc_id.
    vi.mocked(getKnowledge).mockResolvedValue(served({ doc_id: "d-now", revision: 4 }));
    const order: string[] = [];
    vi.mocked(reportCorrection).mockImplementation(async () => {
      order.push("report");
      return { report_id: "r-1", state: "open" };
    });
    vi.mocked(reviewStewardship).mockImplementation(async () => {
      order.push("review");
      return { item: item({ state: "correction_requested" }) };
    });
    const { correction, record } = await requestCorrection();
    expect(correction).toHaveAccessibleDescription(
      "Records that this content needs a correction. What you write below is filed as a report on this content for the namespace's admins.",
    );
    await userEvent.click(record);
    await waitFor(() => expect(reviewStewardship).toHaveBeenCalledWith(SCOPE, TARGET, "correction_requested", HASH));
    expect(vi.mocked(reportCorrection).mock.calls).toEqual([
      [SCOPE, TARGET, { kind: "document", docId: "d-read", revision: 3 }, PROBLEM],
    ]);
    expect(order).toEqual(["report", "review"]);
    expect(getKnowledge).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  // Fails when a document written since the read still gets a review, or its refused
  // report leaves the text that was read on screen.
  it("a document written since the read refuses the report and records no review", async () => {
    vi.mocked(getKnowledge).mockResolvedValueOnce(served({ doc_id: "d-read", revision: 3 }));
    vi.mocked(getKnowledge).mockResolvedValue(
      served({
        content: "A refund is paid within 14 days.",
        doc_id: "d-now",
        revision: 4,
        content_sha256: "d".repeat(64),
      }),
    );
    vi.mocked(reportCorrection).mockRejectedValueOnce(
      new ApiError({
        status: 409,
        code: "PRECONDITION_FAILED",
        message: "document 'handbook/refunds.md' is not the version you read; read it again",
      }),
    );
    const { box, record } = await requestCorrection();
    await userEvent.click(record);
    expect(await within(box).findByText(/A refund is paid within 14 days\./)).toBeVisible();
    expect(within(box).getByRole("alert")).toHaveTextContent("This content changed while you were reading.");
    expect(reviewStewardship).not.toHaveBeenCalled();
  });

  // Fails when a document's correction request shows a memory's earlier sentence, or none,
  // before a server that serves no reports.
  it("keeps a document's earlier wording when the server lacks reports", async () => {
    vi.mocked(getKnowledge).mockResolvedValue(served({ doc_id: "d-read", revision: 3 }));
    vi.mocked(reportCorrection).mockRejectedValueOnce(new ApiError({ status: 404, message: "Not Found" }));
    const { correction, record } = await requestCorrection();
    await userEvent.click(record);
    await waitFor(() =>
      expect(correction).toHaveAccessibleDescription(
        "Records that this content needs a correction. A review holds no text: replace the document's content if you know the fix, or tell a writer of this namespace.",
      ),
    );
    expect(reviewStewardship).not.toHaveBeenCalled();
    await userEvent.click(record);
    await waitFor(() => expect(reviewStewardship).toHaveBeenCalledWith(SCOPE, TARGET, "correction_requested", HASH));
    expect(reportCorrection).toHaveBeenCalledTimes(1);
  });

  it("a deleted document says so and offers no review", async () => {
    seed("writer");
    vi.mocked(getKnowledge).mockResolvedValue({ found: false, source_uri: URI });
    const box = await review();
    expect(
      await within(box).findByText(
        "This item is unavailable: the document was deleted or moved. A namespace admin can end its stewardship.",
      ),
    ).toBeVisible();
    expect(within(box).queryByRole("button", { name: "Record review" })).toBeNull();
  });
});

describe("the item dialog of a document", () => {
  // Fails when the dialog addresses a memory, or words a document that one user owns (which
  // the server answers as not found) as a memory that is gone.
  it("assigns the document and words a refusal as a document's", async () => {
    vi.mocked(getStewardship).mockResolvedValue({ found: false });
    vi.mocked(assignStewardship).mockRejectedValueOnce(
      new ApiError({ status: 404, code: "RESOURCE_NOT_FOUND", message: `no live document ${URI} in team` }),
    );
    seed("admin");
    render(
      <StewardshipDialog org="acme" namespace="team" target={{ kind: "document", uri: URI }} onClose={() => {}} />,
    );
    const box = await screen.findByRole("dialog", { name: `Stewardship · ${URI}` });
    expect(box).toHaveTextContent("Who answers for this document, and how often it is reviewed.");
    expect(getStewardship).toHaveBeenCalledWith(SCOPE, TARGET, expect.anything());
    await userEvent.type(await within(box).findByRole("combobox", { name: "Steward" }), "ana@example.com");
    expect(within(box).getByRole("spinbutton", { name: "Review every (days)" })).toHaveValue(90);
    await userEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(assignStewardship).toHaveBeenCalledWith(SCOPE, TARGET, {
        steward: "ana@example.com",
        review_every_days: 90,
      }),
    );
    expect(await within(box).findByRole("alert")).toHaveTextContent(
      "This document takes no steward: it is not live any more, it belongs to one user, or it is a copy from a connected source.",
    );
    const gone = new ApiError({ status: 404, code: "RESOURCE_NOT_FOUND", message: "no live memory k in team" });
    expect(assignRefusal(gone).text).toMatch(/^This memory is not live any more/);
  });
});

describe("a document whose text was stored again since its review", () => {
  const MARK = "Text stored again since the review";
  const WHY =
    "This document's text was stored again after the review and its content hash is the same: the words are the same, and at most spacing, line breaks or Unicode form differ. The review stands.";
  const reviewed = (state: string, flag?: boolean): StewardshipItem =>
    item({
      target_key: `handbook/${state}.md`,
      state,
      last_review: { reviewed_by: "human:ana@example.com", reviewed_at: "2026-01-05T10:00:00Z", result: "confirmed" },
      ...(flag === undefined ? {} : { rewritten_since_review: flag }),
    });
  const list = (items: StewardshipItem[]): StewardshipList => ({
    items,
    truncated: false,
    counts: { total: items.length, by_state: {}, by_problem: {} },
    fallback_steward: "",
    fallback_problem: null,
  });
  const CARRIES: Array<[string, string]> = [
    ["current", "Up to date"],
    ["due", "Due soon"],
    ["overdue", "Overdue"],
    ["correction_requested", "Correction requested"],
    ["needs_evidence", "Needs evidence"],
  ];

  /** What the store holds once the link was followed: the Library is the view, and the
   *  document is the one it opens when its rows land. The store is the real one: a
   *  navigation alone shows the Library's list with no document open. */
  const expectOpensInLibrary = (uri: string) => {
    expect(useStore.getState().view).toBe("knowledge");
    expect(useStore.getState().pendingDocSourceUri).toBe(uri);
    expect(new URLSearchParams(window.location.search).get("doc")).toBe(uri);
  };
  beforeEach(() => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=stewardship");
    act(() => useStore.setState({ view: "admin:review_queue", pendingDocSourceUri: null }));
  });
  afterEach(() => {
    window.history.replaceState(null, "", "/");
    useStore.setState({ pendingDocSourceUri: null });
  });

  // Fails when the mark takes the place of the state's badge, when a state that can carry
  // it draws none, when its help or its link is missing, or when the link opens another
  // address than the document's or leaves the Library with no document to open.
  it("the mark renders beside each state that can carry it and never replaces the state's label", async () => {
    vi.mocked(listStewardship).mockResolvedValue(list(CARRIES.map(([state]) => reviewed(state, true))));
    seed("viewer");
    render(<StewardshipPanel />);
    const table = await screen.findByRole("table", { name: "Stewardship" });
    for (const [state, label] of CARRIES) {
      const row = within(table).getByRole("row", { name: new RegExp(`handbook/${state}\\.md`) });
      // The State cell holds the state's own badge, then the mark. The Last review cell
      // repeats a result's words, so the state's label is looked for in its own cell.
      const cell = within(row).getByText(MARK).closest("td") as HTMLElement;
      expect(within(cell).getByText(label)).toBeVisible();
      expect(within(cell).getByRole("button", { name: "Open the document" })).toBeVisible();
    }
    const current = within(table).getByRole("row", { name: /handbook\/current\.md/ });
    await userEvent.hover(within(current).getByText(MARK));
    expect((await screen.findAllByText(WHY))[0]).toBeVisible();
    await userEvent.click(within(current).getByRole("button", { name: "Open the document" }));
    expectOpensInLibrary("handbook/current.md");
  });

  // Fails when an absent field, or a false one, draws the mark: a server one release
  // behind sends no field, and an item nobody rewrote sends false.
  it("a server that sends no flag draws no mark", async () => {
    vi.mocked(listStewardship).mockResolvedValue(list([reviewed("current"), reviewed("due", false)]));
    seed("viewer");
    render(<StewardshipPanel />);
    const table = await screen.findByRole("table", { name: "Stewardship" });
    expect(within(table).getByText("Up to date")).toBeVisible();
    expect(within(table).getByText("Due soon")).toBeVisible();
    expect(within(table).queryByText(MARK)).toBeNull();
    expect(within(table).queryByRole("button", { name: "Open the document" })).toBeNull();
  });

  // Fails when the tab's list names `fields`: a server one release behind refuses a field
  // name it does not know with 422, and the tab would show an error in front of it.
  it("the list read sends no fields", async () => {
    const real = await vi.importActual<typeof import("../../api/stewardship")>("../../api/stewardship");
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({}));
    vi.stubGlobal("fetch", fetchMock);
    try {
      await real.listStewardship(SCOPE, { mine: false, problemsOnly: false, states: [], limit: 500 });
    } finally {
      vi.unstubAllGlobals();
    }
    const [[url, init]] = fetchMock.mock.calls;
    expect(url).toMatch(/\/v1\/stewardship\.list$/);
    expect(JSON.parse(String(init?.body))).not.toHaveProperty("fields");
  });

  // Fails when the dialog of a rewritten document shows its state alone, drops the help or
  // the link, links to another address, leaves the Library with no document to open, or
  // draws the mark for an item that carries no flag.
  it("the dialog of a document draws the mark and links to the document", async () => {
    vi.mocked(getStewardship).mockResolvedValue({
      found: true,
      item: item({ state: "current", rewritten_since_review: true }),
      reviews: [],
    });
    seed("viewer");
    const onClose = vi.fn();
    const view = render(
      <StewardshipDialog org="acme" namespace="team" target={{ kind: "document", uri: URI }} onClose={onClose} />,
    );
    const box = await screen.findByRole("dialog", { name: `Stewardship · ${URI}` });
    expect(await within(box).findByText("Up to date")).toBeVisible();
    expect(within(box).getByText(MARK)).toBeVisible();
    await userEvent.hover(within(box).getByText(MARK));
    expect((await screen.findAllByText(WHY))[0]).toBeVisible();
    await userEvent.click(within(box).getByRole("button", { name: "Open the document" }));
    expectOpensInLibrary(URI);
    // The dialog closes: it would cover the document.
    expect(onClose).toHaveBeenCalledTimes(1);
    view.unmount();

    vi.mocked(getStewardship).mockResolvedValue({ found: true, item: item({ state: "current" }), reviews: [] });
    render(
      <StewardshipDialog org="acme" namespace="team" target={{ kind: "document", uri: URI }} onClose={() => {}} />,
    );
    const plain = await screen.findByRole("dialog", { name: `Stewardship · ${URI}` });
    expect(await within(plain).findByText("Up to date")).toBeVisible();
    expect(within(plain).queryByText(MARK)).toBeNull();
  });

  // Fails when a host that holds the document (the Library, which may show a collection
  // the address of a navigation would leave) is not the one that opens it.
  it("the dialog of a host that holds the document opens it through the host", async () => {
    vi.mocked(getStewardship).mockResolvedValue({
      found: true,
      item: item({ state: "current", rewritten_since_review: true }),
      reviews: [],
    });
    seed("viewer");
    const order: string[] = [];
    render(
      <StewardshipDialog
        org="acme"
        namespace="team"
        target={{ kind: "document", uri: URI }}
        onClose={() => order.push("close")}
        onOpenDocument={() => order.push("open")}
      />,
    );
    const box = await screen.findByRole("dialog", { name: `Stewardship · ${URI}` });
    await userEvent.click(await within(box).findByRole("button", { name: "Open the document" }));
    expect(order).toEqual(["open", "close"]);
    expect(useStore.getState().view).toBe("admin:review_queue");
    expect(useStore.getState().pendingDocSourceUri).toBeNull();
  });
});

describe("a document with agent drafts waiting", () => {
  // Fails when a writer's row hides the drafts that wait, or a row whose count is absent or
  // zero (a viewer's, or a server one release behind) draws one.
  it("says how many drafts wait on the document's row", async () => {
    vi.mocked(listStewardship).mockResolvedValue({
      items: [
        item({ target_key: "handbook/a.md", state: "current", open_drafts: 2 }),
        item({ target_key: "handbook/b.md", state: "current", open_drafts: 0 }),
        item({ target_key: "handbook/c.md", state: "current" }),
      ],
      truncated: false,
      counts: { total: 3, by_state: {}, by_problem: {} },
      fallback_steward: "",
      fallback_problem: null,
    });
    seed("writer");
    render(<StewardshipPanel />);
    const table = await screen.findByRole("table", { name: "Stewardship" });
    const row = within(table).getByRole("row", { name: /handbook\/a\.md/ });
    expect(within(row).getByText("2 drafts waiting")).toBeVisible();
    expect(within(table).getAllByText(/drafts? waiting/)).toHaveLength(1);
  });
});
