// Explore's Draft a document: the directory's and the module's buttons with their
// file counts, a waiting draft's Review on load, a reader's disabled buttons and the command,
// the busy status announced once, each outcome in place of its own button, the refusals,
// an older server and a failed targets read with Retry.
import { act, cleanup, fireEvent, render, screen } from "../../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CodeDraftDoc, CodeDraftTargets, DraftDocRow, DraftTarget } from "../../api/codeDrafts";
import { ApiError } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { confirmAction } from "../ConfirmDialog";
import { toast } from "../Toast";
import { DraftFromCode } from "./DraftFromCode";

const api = vi.hoisted(() => ({ codeDraftTargets: vi.fn(), codeDraftDoc: vi.fn() }));
vi.mock("../../api/codeDrafts", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/codeDrafts")>()),
  ...api,
}));
vi.mock("../ConfirmDialog", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../ConfirmDialog")>()),
  confirmAction: vi.fn(async () => true),
}));
vi.mock("../Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../Toast")>()),
  toast: vi.fn(),
}));

const TRUNK = "code-shop";
const FILE = "src/pkg/storage/s3.py";
const DIR_BUTTON = "Draft a document for src/pkg/storage (2 files)";
const MODULE_BUTTON = "…or for all of src/pkg (6 files)";
const NEEDS = "Needs maintainer on acme/shop. A maintainer of it can grant that.";
const DRAFTING = "Drafting src/pkg/storage… (up to a minute when a model writes the purpose)";

function target(over: Partial<DraftTarget> = {}): DraftTarget {
  return {
    path: "src/pkg/storage",
    kind: "directory",
    files: 2,
    source_uri: "code-doc:src/pkg/storage",
    state: "none",
    draft_id: "",
    review_url: "",
    command: "loom docs from-code src/pkg/storage --repo acme/shop",
    ...over,
  };
}

const MODULE = target({
  path: "src/pkg",
  kind: "module",
  files: 6,
  source_uri: "code-doc:src/pkg",
  command: "loom docs from-code src/pkg --repo acme/shop",
});

function targets(over: Partial<CodeDraftTargets> = {}): CodeDraftTargets {
  return { repo: "acme/shop", namespace: TRUNK, may_draft: true, targets: [target(), MODULE], degraded: [], ...over };
}

function drafted(row: Partial<DraftDocRow>, over: Partial<CodeDraftDoc> = {}): CodeDraftDoc {
  return {
    namespace: TRUNK,
    repo: "acme/shop",
    documents: [
      {
        source_uri: "code-doc:src/pkg/storage",
        path: "src/pkg/storage",
        outcome: "draft",
        skip_reason: "",
        rejected: null,
        draft_id: "d-1",
        review_url: "/library?doc=code-doc%3Asrc%2Fpkg%2Fstorage&draft=d-1",
        command: "",
        note: "",
        ...row,
      },
    ],
    stopped: "",
    degraded: [],
    ...over,
  };
}

const navigate = vi.fn();
const realNavigate = useStore.getState().navigate;

async function shown() {
  const view = render(<DraftFromCode org="acme" repo={TRUNK} path={FILE} />);
  await act(async () => {});
  return view;
}

async function press(name: string) {
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name }));
  });
}

beforeEach(() => {
  useStore.setState({ navigate });
  api.codeDraftTargets.mockResolvedValue(targets());
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.useRealTimers();
  useStore.setState({ navigate: realNavigate });
});

describe("DraftFromCode", () => {
  it("maintainer sees both targets with counts", async () => {
    const { container } = await shown();
    expect(api.codeDraftTargets).toHaveBeenCalledWith("acme", TRUNK, FILE, expect.any(AbortSignal));
    expect(screen.getByRole("button", { name: DIR_BUTTON })).not.toHaveAttribute("aria-disabled");
    expect(screen.getByRole("button", { name: MODULE_BUTTON })).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("loading shows one line", async () => {
    vi.useFakeTimers();
    let answer: (v: CodeDraftTargets) => void = () => {};
    api.codeDraftTargets.mockReturnValue(new Promise((r) => (answer = r)));
    render(<DraftFromCode org="acme" repo={TRUNK} path={FILE} />);
    await act(async () => {
      vi.advanceTimersByTime(400);
    });
    expect(screen.getAllByText("Checking whether a document can be drafted here…")).toHaveLength(1);
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    await act(async () => answer(targets()));
    expect(screen.getByRole("button", { name: DIR_BUTTON })).toBeInTheDocument();
  });

  it("waiting draft shows Review on load", async () => {
    api.codeDraftTargets.mockResolvedValue(
      targets({ targets: [target({ state: "waiting", draft_id: "d-9" }), MODULE] }),
    );
    await shown();
    expect(screen.getByText("A draft of the document for src/pkg/storage waits for review.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: DIR_BUTTON })).not.toBeInTheDocument();
    await press("Review");
    expect(navigate).toHaveBeenCalledWith("knowledge", {
      query: { doc: "code-doc:src/pkg/storage", draft: "d-9" },
      namespace: TRUNK,
    });
  });

  it("reader sees disabled buttons and the command", async () => {
    api.codeDraftTargets.mockResolvedValue(
      targets({ may_draft: false, targets: [target({ state: "unknown" }), { ...MODULE, state: "unknown" }] }),
    );
    const { container } = await shown();
    for (const name of [DIR_BUTTON, MODULE_BUTTON]) {
      const button = screen.getByRole("button", { name });
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).toHaveAccessibleDescription(NEEDS);
    }
    const line = screen.getByText(/^Needs maintainer on acme\/shop\. .* Or draft it into a namespace you write:/);
    expect(line.textContent).toBe(
      `${NEEDS} Or draft it into a namespace you write: loom docs from-code src/pkg/storage --repo acme/shop --namespace <yours>`,
    );
    fireEvent.click(screen.getByRole("button", { name: DIR_BUTTON }));
    expect(api.codeDraftDoc).not.toHaveBeenCalled();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("busy announces once", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let answer: (v: CodeDraftDoc) => void = () => {};
    api.codeDraftDoc.mockReturnValue(new Promise((r) => (answer = r)));
    await shown();
    await press(DIR_BUTTON);
    const status = screen.getByRole("status");
    expect(status).toHaveTextContent(DRAFTING);
    expect(screen.getByRole("button", { name: DIR_BUTTON })).toHaveAttribute("aria-busy", "true");
    expect(screen.getByRole("button", { name: MODULE_BUTTON })).toHaveAttribute("aria-disabled", "true");
    await press(MODULE_BUTTON);
    await act(async () => {
      vi.advanceTimersByTime(60_000);
    });
    expect(screen.getAllByRole("status")).toHaveLength(1);
    expect(status).toHaveTextContent(DRAFTING);
    expect(api.codeDraftDoc).toHaveBeenCalledTimes(1);
    await act(async () => answer(drafted({ outcome: "unchanged", draft_id: "" })));
    expect(status).toHaveTextContent("");
  });

  it("draft navigates to the review", async () => {
    api.codeDraftDoc.mockResolvedValue(drafted({}));
    await shown();
    await press(DIR_BUTTON);
    expect(api.codeDraftDoc).toHaveBeenCalledWith(
      "acme",
      { repo: "acme/shop", path: "src/pkg/storage" },
      expect.any(AbortSignal),
    );
    expect(navigate).toHaveBeenCalledWith("knowledge", {
      query: { doc: "code-doc:src/pkg/storage", draft: "d-1" },
      namespace: TRUNK,
    });
  });

  it("degraded parts are said", async () => {
    api.codeDraftDoc.mockResolvedValueOnce(drafted({}, { degraded: ["purpose_model_skipped"] }));
    await shown();
    await press(DIR_BUTTON);
    expect(toast).toHaveBeenCalledWith(
      "purpose: no model wrote it this time (the namespace's daily cost cap is reached, or the model call failed); the next run asks again.",
      "info",
    );
    expect(vi.mocked(toast).mock.invocationCallOrder[0]).toBeLessThan(navigate.mock.invocationCallOrder[0]);
    api.codeDraftDoc.mockResolvedValueOnce(
      drafted({ outcome: "unchanged", draft_id: "", path: "src/pkg" }, { degraded: ["tests_unread"] }),
    );
    await press(MODULE_BUTTON);
    expect(screen.getByText("The document for src/pkg is up to date with the index.")).toBeInTheDocument();
    expect(screen.getByText("Tests: the code index did not answer; redraft to fill it.")).toBeInTheDocument();
  });

  it("skipped shows who when why and Draft it anyway", async () => {
    api.codeDraftDoc.mockResolvedValueOnce(
      drafted({
        outcome: "skipped",
        skip_reason: "rejected",
        draft_id: "",
        rejected: { by: "alice (person)", at: "2026-12-03T10:00:00.000Z", note: "The purpose is wrong" },
      }),
    );
    await shown();
    await press(DIR_BUTTON);
    const text = screen.getByText(
      "alice (person) rejected the draft for src/pkg/storage on Dec 3, 2026: The purpose is wrong",
    );
    expect(text.parentElement).toHaveFocus();
    api.codeDraftDoc.mockResolvedValueOnce(drafted({}));
    await press("Draft it anyway");
    expect(api.codeDraftDoc).toHaveBeenLastCalledWith(
      "acme",
      { repo: "acme/shop", path: "src/pkg/storage", again: true },
      expect.any(AbortSignal),
    );
  });

  it("edited asks before redrafting", async () => {
    api.codeDraftDoc.mockResolvedValue(drafted({ outcome: "edited_since_draft", draft_id: "" }));
    await shown();
    await press(DIR_BUTTON);
    expect(
      screen.getByText("People edited the document for src/pkg/storage after Loom drafted it."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Open document" })).toBeInTheDocument();
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await press("Redraft anyway");
    expect(api.codeDraftDoc).toHaveBeenCalledTimes(1);
    vi.mocked(confirmAction).mockResolvedValueOnce(true);
    await press("Redraft anyway");
    expect(confirmAction).toHaveBeenLastCalledWith({
      title: "Redraft over the edits?",
      message:
        "The redraft waits for review; publishing it replaces the edits people made since the last draft, and its change note says so.",
      confirmLabel: "Redraft anyway",
      danger: true,
    });
    expect(api.codeDraftDoc).toHaveBeenCalledTimes(2);
    expect(api.codeDraftDoc).toHaveBeenLastCalledWith(
      "acme",
      { repo: "acme/shop", path: "src/pkg/storage", replace_edits: true },
      expect.any(AbortSignal),
    );
  });

  it("a draft from an outcome keeps the focus on its button", async () => {
    api.codeDraftDoc.mockResolvedValueOnce(drafted({ outcome: "edited_since_draft", draft_id: "" }));
    await shown();
    await press(DIR_BUTTON);
    let answer: (v: CodeDraftDoc) => void = () => {};
    api.codeDraftDoc.mockReturnValueOnce(new Promise((r) => (answer = r)));
    screen.getByRole("button", { name: "Redraft anyway" }).focus();
    await press("Redraft anyway");
    const redraft = screen.getByRole("button", { name: "Redraft anyway" });
    expect(redraft).toHaveFocus();
    expect(redraft).toHaveAttribute("aria-busy", "true");
    expect(screen.getByRole("status")).toHaveTextContent(DRAFTING);
    await act(async () => answer(drafted({ outcome: "unchanged", draft_id: "" })));
    expect(
      screen.getByText("The document for src/pkg/storage is up to date with the index.").parentElement,
    ).toHaveFocus();
  });

  it("an outcome's button waits for another target's call", async () => {
    api.codeDraftDoc.mockResolvedValueOnce(
      drafted({ outcome: "skipped", skip_reason: "rejected", draft_id: "", rejected: null }),
    );
    await shown();
    await press(DIR_BUTTON);
    let answer: (v: CodeDraftDoc) => void = () => {};
    api.codeDraftDoc.mockReturnValueOnce(new Promise((r) => (answer = r)));
    await press(MODULE_BUTTON);
    expect(screen.getByRole("button", { name: "Draft it anyway" })).toHaveAttribute("aria-disabled", "true");
    await act(async () => answer(drafted({ outcome: "edited_since_draft", draft_id: "", path: "src/pkg" })));
    expect(screen.getByRole("button", { name: "Draft it anyway" })).not.toHaveAttribute("aria-disabled");
    api.codeDraftDoc.mockReturnValueOnce(new Promise(() => {}));
    await press("Draft it anyway");
    expect(screen.getByRole("button", { name: "Redraft anyway" })).toHaveAttribute("aria-disabled", "true");
    await press("Redraft anyway");
    expect(confirmAction).not.toHaveBeenCalled();
    expect(api.codeDraftDoc).toHaveBeenCalledTimes(3);
  });

  it("draft limit links to Document drafts", async () => {
    const sentence = "20 drafts by you wait for review in code-shop, the most one author may have.";
    api.codeDraftDoc.mockRejectedValue(new ApiError({ status: 409, code: "DRAFT_LIMIT", message: sentence }));
    await shown();
    await press(DIR_BUTTON);
    expect(screen.getByText(new RegExp(sentence))).toBeInTheDocument();
    const link = screen.getByRole("link", { name: "Document drafts" });
    expect(link.getAttribute("href")).toContain("tab=document_drafts");
  });

  it("refusal shows the server's sentence", async () => {
    const sentence = "You can't add documents to acme/shop: that needs maintainer.";
    api.codeDraftDoc.mockRejectedValue(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: sentence }));
    await shown();
    await press(DIR_BUTTON);
    expect(screen.getByText(new RegExp(sentence))).toBeInTheDocument();
  });

  it("an older server's draft call says so", async () => {
    api.codeDraftDoc.mockRejectedValue(new ApiError({ status: 404 }));
    await shown();
    await press(DIR_BUTTON);
    expect(screen.getByText("This server does not draft documents from code yet.")).toBeInTheDocument();
  });

  it.each([
    ["absent op hides the row", new ApiError({ status: 404 })],
    ["unknown repository hides the row", new ApiError({ status: 404, code: "RESOURCE_NOT_FOUND" })],
  ])("%s", async (_name, err) => {
    api.codeDraftTargets.mockRejectedValue(err);
    const { container } = await shown();
    expect(container).toBeEmptyDOMElement();
  });

  it("a draft call that times out says it may still finish", async () => {
    api.codeDraftDoc.mockRejectedValue(new DOMException("", "TimeoutError"));
    await shown();
    await press(DIR_BUTTON);
    expect(
      screen.getByText(
        "Drafting src/pkg/storage is taking longer than expected; it may still finish. Reload this file to see whether a draft waits.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Cancelled/)).not.toBeInTheDocument();
  });

  it("an outcome replaces only its target's button", async () => {
    api.codeDraftDoc.mockResolvedValueOnce(
      drafted({
        outcome: "skipped",
        skip_reason: "rejected",
        draft_id: "",
        rejected: { by: "alice (person)", at: "2026-12-03T10:00:00.000Z", note: "" },
      }),
    );
    await shown();
    await press(DIR_BUTTON);
    expect(
      screen.getByText("alice (person) rejected the draft for src/pkg/storage on Dec 3, 2026."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: DIR_BUTTON })).not.toBeInTheDocument();
    const module = screen.getByRole("button", { name: MODULE_BUTTON });
    expect(module).not.toHaveAttribute("aria-disabled");
    api.codeDraftDoc.mockResolvedValueOnce(drafted({ outcome: "unchanged", draft_id: "", path: "src/pkg" }));
    await press(MODULE_BUTTON);
    expect(api.codeDraftDoc).toHaveBeenLastCalledWith(
      "acme",
      { repo: "acme/shop", path: "src/pkg" },
      expect.any(AbortSignal),
    );
    expect(
      screen.getByText("alice (person) rejected the draft for src/pkg/storage on Dec 3, 2026."),
    ).toBeInTheDocument();
  });

  it("a failed targets read words the error once and Retry moves the focus", async () => {
    const err = new ApiError({
      status: 503,
      code: "OVERLOADED",
      message: "couldn't check your role on acme/shop; retry",
    });
    api.codeDraftTargets.mockRejectedValueOnce(err);
    await shown();
    const line = screen.getByRole("alert");
    expect(line).toHaveTextContent(
      `Couldn't check whether a document can be drafted here: ${errorLine(err, { read: true })}`,
    );
    expect(line.textContent).not.toMatch(/Couldn't load|may have been saved/);
    const retry = screen.getByRole("button", { name: "Retry" });
    retry.focus();
    api.codeDraftTargets.mockRejectedValueOnce(err);
    await press("Retry");
    expect(screen.getByRole("button", { name: "Retry" })).toHaveFocus();
    await press("Retry");
    expect(screen.getByRole("button", { name: DIR_BUTTON })).toHaveFocus();
  });
});
