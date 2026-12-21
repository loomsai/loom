/** A collection's Document rules dialog: it reads the rules as stored when it opens, builds
 *  each prefix change on a read just before it, saves every rule, the anchor rules too,
 *  through `collection.document_rules_set`, names the collections inside it with their
 *  rules, and adds its rules to those the person administers, removing nothing they hold. */
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, within } from "../../test/rtl";
import { axeViolations } from "../../test/axe";
import { entry } from "../../test/libraryCollections";
import { useStore } from "../../lib/state";
import { collectionsBelow } from "../../lib/collections";
import { ApiError } from "../../lib/errors";
import { ROLLOUT_LINE } from "../../lib/errorWords";
import * as rulesApi from "../../api/documentRules";
import { prefixesAfter } from "../../api/documentRules";
import type { DocumentRulesOut } from "../../api";
import { docsText } from "../../lib/docsText";
import { toast } from "../../components/Toast";
import { childPatch, DocumentRulesDialog, rulesSummary } from "./DocumentRulesDialog";

vi.mock("../../api/documentRules", async (original) => ({
  ...(await original<typeof import("../../api/documentRules")>()),
  setCollectionDocumentRules: vi.fn(),
  storedDocumentRules: vi.fn(),
}));
vi.mock("../../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const rules = (over: Partial<DocumentRulesOut> = {}): DocumentRulesOut => ({
  namespace: "col-plans",
  document_repo: "",
  document_auto_anchors: true,
  protected_prefixes: [],
  document_review: "off",
  ...over,
});
const prefixes = (...names: string[]) => names.map((prefix) => ({ prefix, set_by: "human:dana", set_at: null }));

// The rules `storedDocumentRules` reads now, by namespace; a namespace not named holds none.
let held: Record<string, DocumentRulesOut>;

const ROWS = [
  entry("col-plans", { description: "Plans", document_rules: rules() }),
  entry("col-q3", {
    parent: "col-plans",
    document_rules: rules({ namespace: "col-q3", document_review: "agent_drafts" }),
  }),
  entry("col-q4", { parent: "col-plans", role: "viewer" }),
  entry("col-q3-wk", { parent: "col-q3" }),
];

beforeEach(() => {
  held = {};
  useStore.setState({ whoami: { authenticated: true, subject: "dana", org: "o", is_service_account: false } });
  vi.mocked(rulesApi.storedDocumentRules).mockImplementation(async (_org, namespace) => held[namespace] ?? null);
  vi.mocked(rulesApi.setCollectionDocumentRules).mockImplementation(async (_org, namespace, patch) => ({
    namespace,
    rules: rules({
      namespace,
      document_review: patch.document_review ?? "off",
      protected_prefixes: (patch.protected_prefixes ?? []).map((prefix) => ({
        prefix,
        set_by: "human:dana",
        set_at: null,
      })),
    }),
    children_without: ["col-q3-wk"],
  }));
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useStore.setState({ whoami: null });
});

/** Renders the dialog and waits for its read of the rules. */
async function open(collection = ROWS[0]) {
  render(<DocumentRulesDialog org="o" collection={collection} rows={ROWS} onClose={vi.fn()} />);
  await screen.findByLabelText("Add a prefix");
  return screen.getByRole("dialog");
}

it("lists the collections below, nearest first, and sums up their rules", () => {
  expect(collectionsBelow("col-plans", ROWS).map((c) => c.namespace)).toEqual(["col-q3", "col-q4", "col-q3-wk"]);
  expect(rulesSummary(null)).toBe("No document rules");
  expect(
    rulesSummary(
      rules({ document_review: "agent_drafts", protected_prefixes: [{ prefix: "", set_by: "", set_at: null }] }),
    ),
  ).toBe("Agent drafts on · 1 protected prefix");
});

it("says it covers this collection only, saves a prefix there and names the children lacking it", async () => {
  const dialog = await open();
  expect(within(dialog).getByTestId("rules-one-collection")).toHaveTextContent(
    `${docsText("ui.review.one_collection")} ${docsText("ui.review.no_reminder")}`,
  );
  expect(await axeViolations(dialog)).toEqual([]);
  fireEvent.change(within(dialog).getByLabelText("Add a prefix"), { target: { value: "rfc/" } });
  await act(async () => fireEvent.click(within(dialog).getByRole("button", { name: "Add" })));
  expect(rulesApi.setCollectionDocumentRules).toHaveBeenCalledWith("o", "col-plans", { protected_prefixes: ["rfc/"] });
  expect(within(dialog).getByText("rfc/")).toBeInTheDocument();
  const kids = within(dialog).getByRole("region", { name: "Collections inside it" });
  expect(within(kids).getByText(/Agent drafts on/)).toBeInTheDocument();
  expect(
    within(kids)
      .getByText(new RegExp(docsText("ui.review.lacks")))
      .closest("li"),
  ).toHaveTextContent("col-q3-wk");
});

it("saves an anchor rule there and marks no child as lacking what Apply adds", async () => {
  const dialog = await open();
  await act(async () => fireEvent.click(within(dialog).getByRole("switch", { name: "Automatic anchors" })));
  expect(rulesApi.setCollectionDocumentRules).toHaveBeenCalledWith("o", "col-plans", { document_auto_anchors: false });
  // The answer names col-q3-wk, which Apply cannot change: it is not marked.
  const kids = within(dialog).getByRole("region", { name: "Collections inside it" });
  expect(within(kids).queryByText(new RegExp(docsText("ui.review.lacks")))).toBeNull();
});

it("says a refused anchor save in a toast", async () => {
  vi.mocked(rulesApi.setCollectionDocumentRules).mockRejectedValue(
    new ApiError({ status: 503, code: "OVERLOADED", message: "Another change of these rules is running." }),
  );
  const dialog = await open();
  await act(async () => fireEvent.click(within(dialog).getByRole("switch", { name: "Automatic anchors" })));
  expect(toast).toHaveBeenCalledWith("Another change of these rules is running.", "error");
});

// Fails if a refusal that waits for every server to run the release shows the server's words
// beside the control, where every other page shows the upgrade's line.
it("words a refused prefix that waits for every server to run the release as the upgrade's line", async () => {
  vi.mocked(rulesApi.setCollectionDocumentRules).mockRejectedValue(
    new ApiError({
      status: 503,
      code: "OVERLOADED",
      message: "Not every replica runs this version yet. Finish the rollout, then retry.",
      detail: { reason: "rollout_incomplete", retry_after_s: 30, retryable: true, category: "capacity" },
    }),
  );
  const dialog = await open();
  fireEvent.change(within(dialog).getByLabelText("Add a prefix"), { target: { value: "rfc/" } });
  await act(async () => fireEvent.click(within(dialog).getByRole("button", { name: "Add" })));
  expect(within(dialog).getByRole("alert")).toHaveTextContent(ROLLOUT_LINE);
  expect(within(dialog).getByRole("alert")).not.toHaveTextContent("Finish the rollout");
});

it("locks the anchor rules for a token that is not a person's", async () => {
  useStore.setState({ whoami: { authenticated: true, subject: "ci-bot", org: "o", is_service_account: true } });
  const dialog = await open();
  expect(within(dialog).getByRole("switch", { name: "Automatic anchors" })).toBeDisabled();
  expect(within(dialog).getAllByText(docsText("ui.review.not_a_person")).length).toBeGreaterThan(0);
});

it("builds each prefix change on the rules as stored, not on the list's copy", async () => {
  // The list's row could not read the rules; the collection holds adr/.
  held["col-plans"] = rules({ protected_prefixes: prefixes("adr/") });
  const dialog = await open(entry("col-plans", { document_rules: null }));
  expect(within(dialog).getByText("adr/")).toBeInTheDocument();
  // Another admin adds spec/ while the dialog is open.
  held["col-plans"] = rules({ protected_prefixes: prefixes("adr/", "spec/") });
  fireEvent.change(within(dialog).getByLabelText("Add a prefix"), { target: { value: "rfc/" } });
  await act(async () => fireEvent.click(within(dialog).getByRole("button", { name: "Add" })));
  expect(rulesApi.setCollectionDocumentRules).toHaveBeenLastCalledWith("o", "col-plans", {
    protected_prefixes: ["adr/", "spec/", "rfc/"],
  });
  held["col-plans"] = rules({ protected_prefixes: prefixes("adr/", "spec/", "rfc/") });
  await act(async () => fireEvent.click(within(dialog).getByRole("button", { name: "Remove adr/" })));
  expect(rulesApi.setCollectionDocumentRules).toHaveBeenLastCalledWith("o", "col-plans", {
    protected_prefixes: ["spec/", "rfc/"],
  });
});

it("sends nothing when the stored rules hold the change already, and shows them", async () => {
  const dialog = await open();
  held["col-plans"] = rules({ protected_prefixes: prefixes("rfc/") });
  fireEvent.change(within(dialog).getByLabelText("Add a prefix"), { target: { value: "rfc/" } });
  await act(async () => fireEvent.click(within(dialog).getByRole("button", { name: "Add" })));
  expect(rulesApi.setCollectionDocumentRules).not.toHaveBeenCalled();
  expect(within(dialog).getByText("rfc/")).toBeInTheDocument();
  expect(prefixesAfter(held["col-plans"], { remove: "adr/" })).toBeNull();
  expect(prefixesAfter(held["col-plans"], { remove: "rfc/" })).toEqual([]);
});

it("offers no change when the rules cannot be read", async () => {
  vi.mocked(rulesApi.storedDocumentRules).mockRejectedValue(
    new ApiError({ status: 503, code: "OVERLOADED", message: "The rules could not be read." }),
  );
  render(<DocumentRulesDialog org="o" collection={ROWS[0]} rows={ROWS} onClose={vi.fn()} />);
  expect(await screen.findByRole("alert")).toBeInTheDocument();
  expect(screen.queryByLabelText("Add a prefix")).toBeNull();
  expect(screen.queryByRole("button", { name: "Apply to child collections" })).toBeNull();
});

it("adds what a child lacks to what it holds, never taking a rule away", () => {
  const parent = rules({ protected_prefixes: prefixes("rfc/"), document_review: "agent_drafts" });
  expect(childPatch(parent, null)).toEqual({ protected_prefixes: ["rfc/"], document_review: "agent_drafts" });
  expect(childPatch(parent, rules({ protected_prefixes: prefixes("adr/"), document_review: "agent_drafts" }))).toEqual({
    protected_prefixes: ["adr/", "rfc/"],
  });
  expect(childPatch(parent, rules({ protected_prefixes: prefixes("adr/", "rfc/") }))).toEqual({
    document_review: "agent_drafts",
  });
  // A parent with Agent drafts off leaves a child's on; holding everything, it is sent nothing.
  const off = rules({ protected_prefixes: prefixes("rfc/") });
  expect(childPatch(off, rules({ protected_prefixes: prefixes("rfc/"), document_review: "agent_drafts" }))).toBeNull();
});

it("adds the rules to each child the person administers, read just before, and lists every result", async () => {
  // The rules as stored now: col-q3 holds a prefix of its own and Agent drafts.
  held["col-plans"] = rules({ protected_prefixes: prefixes("") });
  held["col-q3"] = rules({
    namespace: "col-q3",
    protected_prefixes: prefixes("adr/"),
    document_review: "agent_drafts",
  });
  vi.mocked(rulesApi.setCollectionDocumentRules).mockImplementation(async (_org, namespace) => {
    if (namespace === "col-q3-wk")
      throw new ApiError({ status: 503, code: "OVERLOADED", message: "Another change of these rules is running." });
    return { namespace, rules: rules({ namespace }), children_without: [] };
  });
  await open();
  expect(screen.getByText(docsText("ui.review.apply_adds"))).toBeInTheDocument();
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Apply to child collections" })));
  expect(vi.mocked(rulesApi.storedDocumentRules).mock.calls.map((c) => c[1])).toEqual([
    "col-plans",
    "col-q3",
    "col-q3-wk",
  ]);
  const calls = vi.mocked(rulesApi.setCollectionDocumentRules).mock.calls;
  expect(calls.map((c) => c[1])).toEqual(["col-q3", "col-q3-wk"]);
  expect(calls[0][2]).toEqual({ protected_prefixes: ["adr/", ""] });
  expect(calls[1][2]).toEqual({ protected_prefixes: [""] });
  const results = screen.getByTestId("rules-applied");
  expect(results).toHaveTextContent("col-q3: applied");
  expect(results).toHaveTextContent("col-q4: skipped, you do not administer it");
  expect(results).toHaveTextContent("col-q3-wk: Another change of these rules is running.");
  // The list marks the child that was read and still lacks the rules apart from the one
  // Apply passed without reading.
  const kids = screen.getByRole("region", { name: "Collections inside it" });
  expect(
    within(kids)
      .getByText(new RegExp(docsText("ui.review.lacks")))
      .closest("li"),
  ).toHaveTextContent("col-q3-wk");
  expect(
    within(kids)
      .getByText(new RegExp(docsText("ui.review.not_administered")))
      .closest("li"),
  ).toHaveTextContent("col-q4");
});

it("marks no child as lacking the rules when their read failed", async () => {
  held["col-plans"] = rules({ protected_prefixes: prefixes("rfc/") });
  await open();
  vi.mocked(rulesApi.storedDocumentRules).mockRejectedValue(
    new ApiError({ status: 503, code: "OVERLOADED", message: "The rules could not be read." }),
  );
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Apply to child collections" })));
  expect(rulesApi.setCollectionDocumentRules).not.toHaveBeenCalled();
  expect(screen.getByTestId("rules-applied")).toHaveTextContent("col-q3: The rules could not be read.");
  const kids = screen.getByRole("region", { name: "Collections inside it" });
  expect(within(kids).queryByText(new RegExp(docsText("ui.review.lacks")))).toBeNull();
});

it("sends nothing to a child that holds the rules already", async () => {
  vi.mocked(rulesApi.storedDocumentRules).mockImplementation(async (_org, namespace) =>
    rules({ namespace, protected_prefixes: prefixes("rfc/") }),
  );
  await open();
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Apply to child collections" })));
  expect(rulesApi.setCollectionDocumentRules).not.toHaveBeenCalled();
  expect(screen.getByTestId("rules-applied")).toHaveTextContent("col-q3: holds these rules already");
});

it("offers Apply only when the collection holds a rule to add", async () => {
  await open();
  expect(screen.getByRole("button", { name: "Apply to child collections" })).toBeDisabled();
});

it("locks every control for a member who does not administer it", async () => {
  await open(entry("col-plans", { role: "writer" }));
  expect(screen.getAllByText(/Needs admin on/).length).toBeGreaterThan(0);
  expect(screen.getByLabelText("Agent drafts (documents)")).toBeDisabled();
  expect(screen.getByLabelText("Add a prefix")).toBeDisabled();
  expect(screen.getByRole("switch", { name: "Automatic anchors" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Apply to child collections" })).toBeDisabled();
});
