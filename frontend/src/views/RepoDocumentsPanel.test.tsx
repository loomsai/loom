import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  getKnowledge,
  type KnowledgeDocument,
  type KnowledgeEntry,
  listKnowledge,
  type MyNamespaceEntry,
} from "../api";
import { repositoryChecks } from "../api/livingDocs";
import { check, decisionMark, decisionPart, hiddenPart, mark } from "../components/docs/fixtures";
import { needsMaintainer } from "../lib/callReason";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { cleanup, render, screen, within } from "../test/rtl";
import { RepoDocumentsPanel } from "./RepoDocumentsPanel";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listKnowledge: vi.fn(),
  getKnowledge: vi.fn(),
}));
vi.mock("../api/livingDocs", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/livingDocs")>()),
  repositoryChecks: vi.fn(),
}));
// The stale list and the document panels read on their own: their own tests cover them.
vi.mock("./RepoStaleByCommit", () => ({
  RepoStaleByCommit: ({ repoId }: { repoId: string }) => <p>{`Stale sections of ${repoId}`}</p>,
}));
vi.mock("../components/docs/DocumentPanels", () => ({ DocumentPanels: () => null }));
vi.mock("../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(async () => []),
}));

const NS = "code-acme-api";
const FILE: KnowledgeEntry = {
  source_uri: "repo://acme/api/docs/setup.md",
  title: "docs/setup.md",
  ingested_at: "2026-12-01T10:00:00Z",
  marks: [mark({ line: 3 })],
  tracks_code_in: ["r-1"],
  anchor_warnings: 2,
} as KnowledgeEntry;

const DOC = {
  found: true,
  source_uri: FILE.source_uri,
  title: FILE.title,
  content: ["# Setup", "Intro.", "## Config", "Edit it."].join("\n"),
  revision: 2,
  text_owner: {
    kind: "repository",
    repo_name: "acme/api",
    repo_path: "docs/setup.md",
    link: "https://git.example.com/acme/api/blob/main/docs/setup.md",
  },
  stale_sections: [mark({ line: 3 })],
} as unknown as KnowledgeDocument;

describe("RepoDocumentsPanel", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    useStore.setState({ identity: { org: "acme", namespace: NS, agent: "loom-ui" }, whoami: null, myNamespaces: null });
    vi.mocked(listKnowledge).mockResolvedValue({ rows: [FILE], next_cursor: null, checked: [check()] });
    vi.mocked(repositoryChecks).mockResolvedValue([
      {
        repo: "r-1",
        checked: check({ code_namespace: NS }),
        trend: [{ day: "2026-12-01", open: 1, raised: 1, cleared: 0 }],
      },
    ]);
    vi.mocked(getKnowledge).mockResolvedValue(DOC);
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("lists the files with their trust line and warnings under the repository's check, with no axe violation", async () => {
    const { container } = render(<RepoDocumentsPanel org="acme" namespace={NS} repository="acme/shop" />);
    const files = await screen.findByRole("list", { name: "Documents" });
    expect(within(files).getByRole("button", { name: "docs/setup.md" })).toBeInTheDocument();
    expect(files).toHaveTextContent("Possibly stale (1)");
    expect(files).toHaveTextContent("Anchor warnings: 2");
    // The warning count and the living fields ride without being named: a replica a release
    // behind refuses a field it does not know.
    expect(listKnowledge).toHaveBeenCalledWith(
      { org: "acme", namespace: NS },
      expect.objectContaining({ tags: ["source-kind:repo_file"], fields: ["source_uri", "title", "ingested_at"] }),
    );
    expect(await screen.findByText("acme/api: checked at 0123456789ab.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "As a table" })).toBeInTheDocument();
    expect(screen.getByText("Stale sections of r-1")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("lists the files while the namespace report is still being read", async () => {
    vi.mocked(repositoryChecks).mockReturnValue(new Promise(() => {}));
    render(<RepoDocumentsPanel org="acme" namespace={NS} repository="acme/shop" />);
    const files = await screen.findByRole("list", { name: "Documents" });
    expect(within(files).getByRole("button", { name: "docs/setup.md" })).toBeInTheDocument();
    expect(screen.queryByText(/Stale sections of/)).toBeNull();
  });

  it("opens a file with its callouts above their sections and Fix in its repository", async () => {
    render(<RepoDocumentsPanel org="acme" namespace={NS} repository="acme/shop" />);
    await userEvent.click(await screen.findByRole("button", { name: "docs/setup.md" }));
    const dialog = await screen.findByRole("dialog", { name: "docs/setup.md" });
    const callout = await within(dialog).findByRole("region", { name: "Setup > Config" });
    expect(within(callout).getByRole("link", { name: /Fix in acme\/api: docs\/setup\.md/ })).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: /Setup > Config/ }));
    expect(callout).toHaveFocus();
  });

  it("a reader's Still accurate in the file dialog names the maintainer", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "maya", org: "acme", roles: ["VIEWER"], namespaces: [NS] },
      myNamespaces: [{ namespace: NS, role: "viewer", visibility: "private" } as MyNamespaceEntry],
    });
    render(<RepoDocumentsPanel org="acme" namespace={NS} repository="acme/shop" />);
    await userEvent.click(await screen.findByRole("button", { name: "docs/setup.md" }));
    const dialog = await screen.findByRole("dialog", { name: "docs/setup.md" });
    const callout = await within(dialog).findByRole("region", { name: "Setup > Config" });
    const still = within(callout).getByRole("button", { name: "Still accurate" });
    expect(still).toHaveAttribute("aria-disabled", "true");
    expect(still).toHaveAccessibleDescription(needsMaintainer("acme/shop"));
    expect(within(dialog).queryByText(/Needs writer/)).toBeNull();
  });

  it("shows decision warnings count", async () => {
    vi.mocked(listKnowledge).mockResolvedValue({
      rows: [{ ...FILE, decision_warnings: 2 }],
      next_cursor: null,
      checked: [check()],
    });
    render(<RepoDocumentsPanel org="acme" namespace={NS} repository="acme/shop" />);
    const files = await screen.findByRole("list", { name: "Documents" });
    expect(files).toHaveTextContent("Decision warnings: 2");
  });

  it("a reader's Still accurate on a decision callout names the maintainer", async () => {
    useStore.setState({
      whoami: { authenticated: true, subject: "maya", org: "acme", roles: ["VIEWER"], namespaces: [NS] },
      myNamespaces: [{ namespace: NS, role: "viewer", visibility: "private" } as MyNamespaceEntry],
    });
    vi.mocked(getKnowledge).mockResolvedValue({ ...DOC, stale_sections: [decisionMark([decisionPart()])] });
    render(<RepoDocumentsPanel org="acme" namespace={NS} repository="acme/shop" />);
    await userEvent.click(await screen.findByRole("button", { name: "docs/setup.md" }));
    const dialog = await screen.findByRole("dialog", { name: "docs/setup.md" });
    const callout = await within(dialog).findByRole("region", { name: "Whole document" });
    const still = within(callout).getByRole("button", { name: "Still accurate" });
    await vi.waitFor(() => expect(still).toHaveAttribute("aria-disabled", "true"));
    expect(still).toHaveAccessibleDescription(needsMaintainer("acme/shop"));
  });

  it("a Retry after a failed decision read reads the document alone", async () => {
    vi.mocked(getKnowledge).mockResolvedValue({ ...DOC, stale_sections: [decisionMark([hiddenPart(1, true)])] });
    render(<RepoDocumentsPanel org="acme" namespace={NS} repository="acme/shop" />);
    await userEvent.click(await screen.findByRole("button", { name: "docs/setup.md" }));
    const dialog = await screen.findByRole("dialog", { name: "docs/setup.md" });
    const callout = await within(dialog).findByRole("region", { name: "Whole document" });
    await vi.waitFor(() => expect(repositoryChecks).toHaveBeenCalledTimes(1));
    await userEvent.click(within(callout).getByRole("button", { name: "Retry" }));
    await vi.waitFor(() => expect(getKnowledge).toHaveBeenCalledTimes(2));
    expect(listKnowledge).toHaveBeenCalledTimes(1);
    expect(repositoryChecks).toHaveBeenCalledTimes(1);
  });

  it("keeps the checks of every page loaded, so a later file's repository reads as checked or not", async () => {
    const later = { ...FILE, source_uri: "repo://acme/api/docs/run.md", title: "docs/run.md", tracks_code_in: ["r-2"] };
    vi.mocked(listKnowledge)
      .mockResolvedValueOnce({ rows: [{ ...FILE, marks: [] }], next_cursor: "c-2", checked: [check()] })
      .mockResolvedValueOnce({
        rows: [{ ...later, marks: [] }],
        next_cursor: null,
        checked: [check({ repo: "r-2", state: "not_checked", reason_text: "no git mirror on this server" })],
      });
    render(<RepoDocumentsPanel org="acme" namespace={NS} repository="acme/shop" />);
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    const files = await screen.findByRole("list", { name: "Documents" });
    expect(await within(files).findByText("Not checked: no git mirror on this server")).toBeInTheDocument();
  });

  it("says no file is a document yet, and shows no check from a server that serves none", async () => {
    vi.mocked(listKnowledge).mockResolvedValue({ rows: [], next_cursor: null });
    vi.mocked(repositoryChecks).mockResolvedValue([]);
    render(<RepoDocumentsPanel org="acme" namespace={NS} repository="acme/shop" />);
    expect(await screen.findByText("No Markdown file of this repository is a document yet.")).toBeInTheDocument();
    expect(screen.queryByText(/Stale sections of/)).toBeNull();
  });
});
