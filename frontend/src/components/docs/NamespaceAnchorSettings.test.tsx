import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CodeRepoSummary, DocumentRulesOut } from "../../api";
import { sharedCodeRepos } from "../../lib/sharedReads";
import { axeViolations, unlabeledControls } from "../../test/axe";
import { cleanup, render, screen } from "../../test/rtl";
import { NamespaceAnchorSettings } from "./NamespaceAnchorSettings";

vi.mock("../../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(),
}));

const RULES: DocumentRulesOut = {
  namespace: "team",
  document_repo: "r-1",
  document_repo_name: "acme/api",
  document_repo_ref: "github.com/acme/api",
  document_auto_anchors: true,
  protected_prefixes: [],
  document_review: "off",
};

const repo = (over: Partial<CodeRepoSummary>) =>
  ({
    namespace: "code-acme-api",
    repo: "acme/api",
    repo_key: "github.com/acme/api",
    readable: true,
    ...over,
  }) as CodeRepoSummary;

// Click UI's Select items carry no option role; they are addressed by value.
const item = (value: string) => document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`);

describe("NamespaceAnchorSettings", () => {
  beforeEach(() => {
    vi.mocked(sharedCodeRepos).mockResolvedValue([
      repo({ documents: { enabled: true, paths: ["docs/**"], auto_anchor_exclude: ["docs/archive/**"] } as never }),
      repo({ namespace: "code-acme-api-dev" }),
      repo({ namespace: "code-acme-web", repo: "acme/web", repo_key: "github.com/acme/web" }),
    ]);
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("shows the rules and the chosen repository's exclusions, every control named, with no axe violation", async () => {
    const save = vi.fn();
    const { container } = render(
      <NamespaceAnchorSettings org="acme" rules={RULES} locked={false} lockedReason={null} save={save} />,
    );
    expect(screen.getByRole("switch", { name: "Automatic anchors" })).toBeChecked();
    expect(await screen.findByText("docs/archive/**")).toBeInTheDocument();
    expect(unlabeledControls(container)).toEqual([]);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("saves the one field changed", async () => {
    const save = vi.fn(async () => ({}) as never);
    render(<NamespaceAnchorSettings org="acme" rules={RULES} locked={false} lockedReason={null} save={save} />);
    await screen.findByText("docs/archive/**");
    await userEvent.click(screen.getByRole("switch", { name: "Automatic anchors" }));
    expect(save).toHaveBeenLastCalledWith({ document_auto_anchors: false });
    await userEvent.click(screen.getByRole("button", { name: /Documents here describe repository/ }));
    await vi.waitFor(() => expect(item("github.com/acme/web")).not.toBeNull());
    // One entry per repository, not per branch.
    expect(document.querySelectorAll('[cui-select-item][data-value="github.com/acme/api"]')).toHaveLength(1);
    await userEvent.click(item("none") as HTMLElement);
    expect(save).toHaveBeenLastCalledWith({ document_repo: "" });
  });

  it("says a server that ignores the field did not apply it", async () => {
    const save = vi.fn(async () => ({ ignored_args: ["document_auto_anchors"] }) as never);
    render(<NamespaceAnchorSettings org="acme" rules={RULES} locked={false} lockedReason={null} save={save} />);
    await userEvent.click(screen.getByRole("switch", { name: "Automatic anchors" }));
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Not applied by this server: Automatic anchors. Try again after the upgrade.",
    );
  });

  it("locks the fields with why for a caller who cannot manage the namespace, and shows nothing from a server without rules", () => {
    const reason = "Needs admin on team. An admin of it can grant that.";
    render(<NamespaceAnchorSettings org="acme" rules={RULES} locked lockedReason={reason} save={vi.fn()} />);
    expect(screen.getByRole("switch", { name: "Automatic anchors" })).toBeDisabled();
    expect(screen.getByText(reason)).toBeInTheDocument();
    cleanup();
    vi.mocked(sharedCodeRepos).mockClear();
    const { container } = render(
      <NamespaceAnchorSettings org="acme" rules={undefined} locked={false} lockedReason={null} save={vi.fn()} />,
    );
    expect(container).toBeEmptyDOMElement();
    expect(sharedCodeRepos).not.toHaveBeenCalled();
  });
});
