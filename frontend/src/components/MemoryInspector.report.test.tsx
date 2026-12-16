// "Report a problem…" in the memory drawer's More menu: beside the two other ways to say a
// memory is wrong, opening the report dialog on the row and the revision on screen.
import { cleanup, render, screen, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getMemory, type MemoryDetail, type MyNamespaceEntry, type WhoAmI } from "../api";
import { submitReport } from "../api/reports";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { invalidateShared } from "../lib/sharedReads";
import { MemoryInspector } from "./MemoryInspector";
// Loaded with the file: the control imports the dialog on its first press, and a test's
// time bound is not for that first load.
import "../flows/ReportProblemDialog";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getMemory: vi.fn(),
  conflictKeys: vi.fn(async (): Promise<string[]> => []),
  listMine: vi.fn(async () => []),
}));
vi.mock("../api/reports", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/reports")>()),
  submitReport: vi.fn(),
}));

const SHA = "d".repeat(64);
// Above 2^53: as a number it would be sent as ...456800.
const VERSION = "1796308329123456789";
const memory = (over: Partial<MemoryDetail> = {}) =>
  ({
    found: true,
    memory_key: "deploy_window",
    value: "Deploys run on Monday.",
    memory_type: "semantic",
    pinned: false,
    tags: [],
    agent: "ops",
    created_at: "2026-03-01T10:00:00Z",
    updated_at: "2026-03-01T10:00:00Z",
    version: Number(VERSION),
    version_text: VERSION,
    content_sha256: SHA,
    ...over,
  }) as MemoryDetail;

const who = (role: string): WhoAmI => ({
  authenticated: true,
  subject: "ada@example.com",
  org: "dev",
  roles: [role],
  namespaces: ["ns"],
});
const member = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "ns",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});
const identity = { org: "dev", namespace: "ns", agent: "loom-ui" };

async function openMenu() {
  render(<MemoryInspector identity={identity} memoryKey="deploy_window" onClose={() => {}} onChanged={() => {}} />);
  await screen.findByText("Deploys run on Monday.");
  await userEvent.click(screen.getByRole("button", { name: "More actions" }));
  return screen.findByRole("menu", { name: "More actions" });
}

describe("Report a problem in the memory drawer", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    invalidateShared();
    sessionStorage.clear();
    vi.mocked(getMemory).mockResolvedValue(memory());
    vi.mocked(submitReport).mockResolvedValue({ report_id: "rep-1", state: "open", version: 1 });
    useStore.setState({ authed: true, whoami: who("WRITER"), myNamespaces: [member("writer")], identity });
  });
  afterEach(() => cleanup());

  // Fails when the item is missing, sits elsewhere in the menu, or files another row or
  // revision than the one on screen.
  it("offers Report a problem beside the other reports", async () => {
    vi.mocked(getMemory).mockResolvedValue(memory({ user_id: "u-7" }));
    const menu = await openMenu();
    const names = within(menu)
      .getAllByRole("menuitem")
      .map((i) => i.textContent);
    expect(names.slice(names.indexOf("This misled"))).toEqual(["This misled", "Report a problem…", "Mark as wrong…"]);
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Report a problem…" }));
    const dialog = await screen.findByRole("dialog", { name: "Report a problem · deploy_window" });
    await userEvent.click(within(dialog).getByRole("radio", { name: "Incorrect" }));
    // One paste: a keystroke at a time draws the drawer and the dialog once a character.
    const user = userEvent.setup();
    await user.click(within(dialog).getByLabelText("What is wrong (required)"));
    await user.paste("Deploys run on Tuesday.");
    await userEvent.click(within(dialog).getByRole("button", { name: "File report" }));
    expect(await within(dialog).findByText("Problem report filed")).toBeVisible();
    expect(submitReport).toHaveBeenCalledTimes(1);
    expect(submitReport).toHaveBeenCalledWith(
      { org: "dev", namespace: "ns" },
      {
        kind: "incorrect",
        target_kind: "memory",
        target_key: "deploy_window",
        agent: "ops",
        user_id: "u-7",
        session_id: "-",
        target_version: VERSION,
        target_sha256: SHA,
        problem: "Deploys run on Tuesday.",
      },
      { idempotencyKey: expect.stringMatching(/^[0-9a-f]{32}$/) },
    );
    // The drawer's one read: the dialog files what is on screen.
    expect(getMemory).toHaveBeenCalledTimes(1);
  });

  // Fails when a viewer is offered a form the server would refuse.
  it("is unavailable to a viewer, with the role a report needs", async () => {
    useStore.setState({ whoami: who("VIEWER"), myNamespaces: [member("viewer")] });
    const item = within(await openMenu()).getByRole("menuitem", { name: "Report a problem…" });
    expect(item).toHaveAttribute("aria-disabled", "true");
    expect(item).toHaveAccessibleDescription("Needs writer on ns. An admin of it can grant that.");
    await userEvent.click(item);
    expect(screen.queryByRole("dialog", { name: /^Report a problem/ })).toBeNull();
    expect(submitReport).not.toHaveBeenCalled();
  });
});
