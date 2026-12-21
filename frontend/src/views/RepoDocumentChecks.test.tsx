/**
 * The repository card's Check documents: one knowledge.inspect of the trunk code namespace
 * on click and none on render, the count it found, and Open in Documents on that namespace's
 * Checks.
 */
import { cleanup, fireEvent, render, screen } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  inspectChecks: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));
import { DOCUMENT_CHECK_CODES, inspectChecks, type KnowledgeInspection } from "../api";
import { toast } from "../components/Toast";
import { useStore } from "../lib/state";
import { RepoDocumentChecks } from "./RepoDocumentChecks";

const answer = (counts: Record<string, number>, skippedRules: string[] = []): KnowledgeInspection =>
  ({
    findings: DOCUMENT_CHECK_CODES.filter((c) => !skippedRules.includes(c)).map((code) => ({
      code,
      count: counts[code] ?? 0,
    })),
    coverage: {
      rules_run: DOCUMENT_CHECK_CODES.filter((c) => !skippedRules.includes(c)),
      rules_skipped: skippedRules,
      complete: skippedRules.length === 0,
    },
    skipped: skippedRules.map((c) => `${c}: TimeoutError`),
  }) as unknown as KnowledgeInspection;

beforeEach(() => vi.mocked(inspectChecks).mockReset());
afterEach(cleanup);

describe("RepoDocumentChecks", () => {
  it("Check documents calls once on click and never on render", async () => {
    vi.mocked(inspectChecks).mockResolvedValue(answer({ anchor_broken: 2, document_over_budget: 1 }));
    render(<RepoDocumentChecks org="acme" namespace="code-widgets" />);
    expect(inspectChecks).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Check documents" }));
    expect(await screen.findByText(/^3 check findings in repository documents/)).toBeTruthy();
    expect(inspectChecks).toHaveBeenCalledTimes(1);
    expect(inspectChecks).toHaveBeenCalledWith({ org: "acme", namespace: "code-widgets", sample_limit: 0 });
  });

  it("says the checks that did not run", async () => {
    vi.mocked(inspectChecks).mockResolvedValue(answer({}, ["near_duplicate_sections"]));
    render(<RepoDocumentChecks org="acme" namespace="code-widgets" />);
    fireEvent.click(screen.getByRole("button", { name: "Check documents" }));
    expect(await screen.findByText(/0 check findings in repository documents · 1 check not run/)).toBeTruthy();
    cleanup();
    vi.mocked(inspectChecks).mockResolvedValue(answer({}, ["near_duplicate_sections", "anchor_broken"]));
    render(<RepoDocumentChecks org="acme" namespace="code-widgets" />);
    fireEvent.click(screen.getByRole("button", { name: "Check documents" }));
    expect(await screen.findByText(/0 check findings in repository documents · 2 checks not run/)).toBeTruthy();
  });

  it("opens the Library's Checks on the repository's namespace", async () => {
    vi.mocked(inspectChecks).mockResolvedValue(answer({ anchor_broken: 1 }));
    const navigate = vi.fn();
    const setIdentity = vi.fn();
    useStore.setState({ identity: { org: "acme", namespace: "team", agent: "me" }, navigate, setIdentity });
    render(<RepoDocumentChecks org="acme" namespace="code-widgets" />);
    fireEvent.click(screen.getByRole("button", { name: "Check documents" }));
    expect(await screen.findByText(/^1 check finding in repository documents/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Open in Documents" }));
    expect(setIdentity).toHaveBeenCalledWith({ org: "acme", namespace: "code-widgets", agent: "me" });
    expect(toast).toHaveBeenCalledWith("Switched to code-widgets", "info");
    expect(navigate).toHaveBeenCalledWith("knowledge", { query: { checks: "1" } });
  });
});
