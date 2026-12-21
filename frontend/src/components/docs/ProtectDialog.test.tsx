/** Protect: one call per document of a selection, repository documents skipped by count, or
 *  every document of a collection through its prefix "", naming what it leaves out. */
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "../../test/rtl";
import { axeViolations } from "../../test/axe";
import { entry } from "../../test/libraryCollections";
import { ApiError } from "../../lib/errors";
import { ROLLOUT_LINE } from "../../lib/errorWords";
import * as rulesApi from "../../api/documentRules";
import type { DocumentRulesOut, KnowledgeEntry } from "../../api";
import { ProtectDialog } from "./ProtectDialog";

vi.mock("../../api/documentRules", async (original) => ({
  ...(await original<typeof import("../../api/documentRules")>()),
  setCollectionDocumentRules: vi.fn(),
  setDocumentProtection: vi.fn(),
  storedDocumentRules: vi.fn(),
}));
vi.mock("../Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const NO_RULES: DocumentRulesOut = {
  namespace: "col-plans",
  document_repo: "",
  document_auto_anchors: true,
  protected_prefixes: [],
  document_review: "off",
};

const doc = (source_uri: string, over: Partial<KnowledgeEntry> = {}): KnowledgeEntry =>
  ({ namespace: "team", source_uri, title: source_uri, tags: [], ...over }) as KnowledgeEntry;

beforeEach(() => {
  vi.mocked(rulesApi.setDocumentProtection).mockResolvedValue({
    protected: true,
    protected_by: "human:dana",
    protected_at: null,
  });
  vi.mocked(rulesApi.setCollectionDocumentRules).mockImplementation(async (_org, namespace) => ({
    namespace,
    rules: { ...NO_RULES, namespace },
    children_without: [],
  }));
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

it("protects each unprotected document, skipping repository documents and those protected already", async () => {
  const rows = [
    doc("a.md"),
    doc("b.md", { namespace: "" }),
    doc("c.md", { protected: true, protected_by: "human:lee" }),
    doc("repo-doc:r/x.md", { tags: ["source-kind:repo_file"] }),
  ];
  const done = vi.fn();
  const close = vi.fn();
  render(
    <ProtectDialog
      org="o"
      target={{ kind: "documents", rows, fallbackNamespace: "home" }}
      onDone={done}
      onClose={close}
    />,
  );
  const dialog = screen.getByRole("dialog", { name: "Protect 2 documents?" });
  expect(dialog).toHaveTextContent("1 repository document is skipped");
  expect(dialog).toHaveTextContent("1 of them are protected already.");
  expect(await axeViolations(dialog)).toEqual([]);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Protect" })));
  expect(vi.mocked(rulesApi.setDocumentProtection).mock.calls).toEqual([
    [{ org: "o", namespace: "team" }, "a.md", true],
    [{ org: "o", namespace: "home" }, "b.md", true],
  ]);
  expect(done).toHaveBeenCalledWith([
    { namespace: "team", source_uri: "a.md" },
    { namespace: "home", source_uri: "b.md" },
  ]);
  expect(close).toHaveBeenCalledTimes(1);
});

it("lists each refused document and stays open", async () => {
  vi.mocked(rulesApi.setDocumentProtection).mockRejectedValueOnce(
    new ApiError({ status: 403, code: "FORBIDDEN", message: "Only a person can protect a document" }),
  );
  const close = vi.fn();
  render(
    <ProtectDialog
      org="o"
      target={{ kind: "documents", rows: [doc("a.md"), doc("b.md")], fallbackNamespace: "team" }}
      onClose={close}
    />,
  );
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Protect" })));
  expect(screen.getByRole("alert")).toHaveTextContent("a.md: Only a person can protect a document.");
  expect(close).not.toHaveBeenCalled();
});

// Fails if a refusal that waits for every server to run the release shows the server's words
// here, where every other page shows the upgrade's line.
it("words a refusal that waits for every server to run the release as the upgrade's line", async () => {
  vi.mocked(rulesApi.storedDocumentRules).mockResolvedValue(NO_RULES);
  vi.mocked(rulesApi.setCollectionDocumentRules).mockRejectedValue(
    new ApiError({
      status: 503,
      code: "OVERLOADED",
      message: "Not every replica runs this version yet. Finish the rollout, then retry.",
      detail: { reason: "rollout_incomplete", retry_after_s: 30, retryable: true, category: "capacity" },
    }),
  );
  render(
    <ProtectDialog
      org="o"
      target={{ kind: "collection", collection: entry("col-plans"), children: [] }}
      onClose={vi.fn()}
    />,
  );
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Protect" })));
  expect(screen.getByRole("alert")).toHaveTextContent(ROLLOUT_LINE);
  expect(screen.getByRole("alert")).not.toHaveTextContent("Finish the rollout");
});

it("protects every document of a collection through its prefix and names the collections inside it", async () => {
  const prefix = (p: string) => ({ prefix: p, set_by: "human:dana", set_at: null });
  const collection = entry("col-plans", {
    description: "Plans",
    document_rules: { ...NO_RULES, protected_prefixes: [prefix("rfc/")] },
  });
  // Someone added adr/ since the list was read: the prefixes are read again before the change.
  vi.mocked(rulesApi.storedDocumentRules).mockResolvedValue({
    ...NO_RULES,
    protected_prefixes: [prefix("rfc/"), prefix("adr/")],
  });
  const close = vi.fn();
  render(
    <ProtectDialog
      org="o"
      target={{ kind: "collection", collection, children: [entry("col-q3", { parent: "col-plans" })] }}
      onClose={close}
    />,
  );
  const dialog = screen.getByRole("dialog");
  expect(dialog).toHaveTextContent("now and later");
  expect(dialog).toHaveTextContent("Not covered: the collections inside it (col-q3)");
  expect(await axeViolations(dialog)).toEqual([]);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Protect" })));
  expect(rulesApi.storedDocumentRules).toHaveBeenCalledWith("o", "col-plans");
  expect(rulesApi.setCollectionDocumentRules).toHaveBeenCalledWith("o", "col-plans", {
    protected_prefixes: ["rfc/", "adr/", ""],
  });
  expect(close).toHaveBeenCalledTimes(1);
});
