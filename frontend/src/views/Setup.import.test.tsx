import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ImportCuratedResult, MyNamespaceEntry, TokenEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { Setup } from "./Setup";

// The Settings import form writes one memory per section. A section a required
// regression suite refuses is not written while the sections around it are, so the
// result line has to say how many were refused and which keys they are.

const RESULT: ImportCuratedResult = {
  rows: [
    {
      memory_key: "review_cadence",
      section_heading: "Review cadence",
      bytes_written: 41,
      verdict: "written",
      rejection_reason: "",
      pinned_blocker_id: null,
    },
    {
      memory_key: "net_revenue",
      section_heading: "Net revenue",
      bytes_written: 0,
      verdict: "rejected_checks_required",
      rejection_reason: "'net_revenue' is held by required regression suite 'finance' (revision 1, missing)",
      pinned_blocker_id: null,
    },
    {
      memory_key: "refund_window",
      section_heading: "Refund window",
      bytes_written: 0,
      verdict: "rejected_checks_required",
      rejection_reason: "'refund_window' is held by required regression suite 'finance' (revision 1, missing)",
      pinned_blocker_id: null,
    },
  ],
  written: 1,
  merged: 0,
  rejected: 2,
  skipped: 0,
};

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listTokens: vi.fn(async (): Promise<TokenEntry[]> => []),
    listMine: vi.fn(async (): Promise<MyNamespaceEntry[]> => []),
    countMemories: vi.fn(async () => 12),
    listCodeRepos: vi.fn(async () => []),
    listBlacklist: vi.fn(async () => ({ rows: [] })),
    importCuratedDoc: vi.fn(async (): Promise<ImportCuratedResult> => RESULT),
  };
});
vi.mock("../api/webhooks", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/webhooks")>()),
  listWebhooks: vi.fn(async () => ({ webhooks: [] })),
}));
import { importCuratedDoc } from "../api";

const WAIT = { timeout: 5000 };
const admin: WhoAmI = { authenticated: true, subject: "a@x", org: "dev", roles: ["ADMIN"] };

describe("Setup's import form", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    window.history.replaceState(null, "", "/settings");
    resetNamespaceRoleCache();
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("{}", { status: 200 })),
    );
    vi.spyOn(console, "error").mockImplementation(() => {});
    useStore.setState({
      authed: true,
      whoami: admin,
      myNamespaces: [],
      identity: { org: "dev", namespace: "finance", agent: "loom-ui" },
      view: "setup",
      memoriesVersion: 0,
      paletteRequest: null,
      paletteOpens: 0,
    });
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("the import result counts the sections a required suite refused", async () => {
    render(<Setup />);
    await screen.findByRole("tab", { name: "Tokens" }, WAIT);
    await userEvent.click(screen.getByRole("tab", { name: "Memory" }));
    await userEvent.click(await screen.findByRole("button", { name: "Import a document" }, WAIT));
    const dialog = await screen.findByRole("dialog", { name: "Import a document" }, WAIT);
    await userEvent.type(within(dialog).getByLabelText("Markdown to import"), "## Net revenue");
    await userEvent.click(within(dialog).getByRole("button", { name: "Import" }));
    await waitFor(() => expect(importCuratedDoc).toHaveBeenCalledTimes(1), WAIT);

    expect(
      await within(dialog).findByText(
        "Result · 3 sections · 2 refused by a required regression suite: net_revenue, refund_window",
        undefined,
        WAIT,
      ),
    ).toBeInTheDocument();
    // Each refused section keeps its own row, with what to record.
    expect(within(dialog).getAllByText("rejected_checks_required")).toHaveLength(2);
    expect(
      within(dialog).getByText(/'net_revenue' is held by required regression suite 'finance'/),
    ).toBeInTheDocument();
  });

  it("an import no suite refused keeps the plain result line", async () => {
    vi.mocked(importCuratedDoc).mockResolvedValueOnce({ ...RESULT, rows: RESULT.rows.slice(0, 1), rejected: 0 });
    render(<Setup />);
    await screen.findByRole("tab", { name: "Tokens" }, WAIT);
    await userEvent.click(screen.getByRole("tab", { name: "Memory" }));
    await userEvent.click(await screen.findByRole("button", { name: "Import a document" }, WAIT));
    const dialog = await screen.findByRole("dialog", { name: "Import a document" }, WAIT);
    await userEvent.type(within(dialog).getByLabelText("Markdown to import"), "## Review cadence");
    await userEvent.click(within(dialog).getByRole("button", { name: "Import" }));
    expect(await within(dialog).findByText("Result · 1 section", undefined, WAIT)).toBeInTheDocument();
  });
});
