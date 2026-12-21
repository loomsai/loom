import { cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Org, OrgClaimed, QuotaList, QuotaStanding } from "../../api/orgs";
import { useStore } from "../../lib/state";

const api = vi.hoisted(() => ({
  listOrgs: vi.fn(),
  getOrg: vi.fn(),
  createOrg: vi.fn(),
  updateOrg: vi.fn(),
  deleteOrg: vi.fn(),
  listQuotas: vi.fn(),
  setQuota: vi.fn(),
}));
vi.mock("../../api/orgs", async (orig) => ({ ...(await orig<typeof import("../../api/orgs")>()), ...api }));
// The confirm dialog renders in the app shell, not here: every confirmation says yes.
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn().mockResolvedValue(true) }));
vi.mock("../../components/Toast", async (orig) => ({
  ...(await orig<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
  toastErrorLine: vi.fn(),
}));

vi.mock("../../lib/navigation", async (orig) => ({
  ...(await orig<typeof import("../../lib/navigation")>()),
  replacePage: vi.fn(),
}));

import { confirmAction } from "../../components/ConfirmDialog";
import { replacePage } from "../../lib/navigation";
import { toast, toastErrorLine } from "../../components/Toast";
import { ApiError } from "../../lib/errors";
import { axeViolations } from "../../test/axe";
import { Orgs } from "./Orgs";

const org = (over: Partial<Org>): Org => ({
  name: "acme",
  state: "active",
  display_name: "Acme",
  legacy_name: false,
  origin: "admin",
  cell: "",
  version: 3,
  created_at: "2026-01-02T03:04:05Z",
  updated_at: "2026-01-02T03:04:05Z",
  owner_claim_version: 1,
  owner_claim_expires_at: null,
  claimed_at: "2026-01-03T03:04:05Z",
  ...over,
});

// A claim nobody redeemed keeps its expiry once that passes.
const PAST = "2026-01-05T03:04:05Z";
const ROWS = [
  org({}),
  org({ name: "beta", state: "suspended", origin: "self_service", claimed_at: null, owner_claim_expires_at: PAST }),
  org({ name: "gamma", state: "deleting", origin: "config", owner_claim_version: 0, claimed_at: null }),
  org({ name: "delta", state: "deleted", display_name: "", origin: "backfill" }),
];
const CLAIM = "claim-secret-0123456789";
const claimed = (row: Org): OrgClaimed => ({
  ...row,
  owner_claim: CLAIM,
  claim_url: "https://loom.example.com/org/claim",
});

// Click UI's Select items carry no option role; they are addressed by value.
const pick = async (select: string, value: string) => {
  await userEvent.click(screen.getByRole("button", { name: select }));
  await userEvent.click(document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`)!);
};

const menuOf = async (name: string) => {
  await userEvent.click(await screen.findByRole("button", { name: `Actions for ${name}` }));
  return (await screen.findAllByRole("menuitem")).map((i) => i.textContent);
};

// A server that does not serve the limits read (an older build) shows no limits.
const NOT_SERVED = new ApiError({ status: 404, code: "NOT_FOUND", message: "Not Found" });

beforeEach(() => {
  api.listOrgs.mockResolvedValue({ orgs: ROWS, next_cursor: "" });
  api.listQuotas.mockRejectedValue(NOT_SERVED);
  useStore.setState({
    whoami: { authenticated: true, org: "root", roles: ["platform_admin"] } as never,
    identity: null,
  });
  localStorage.clear();
  sessionStorage.clear();
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("Orgs", () => {
  it.each([
    ["an org admin", { authenticated: true, roles: ["org_admin"] }],
    ["anyone on a server with auth off", { authenticated: false }],
  ])("is closed to %s, and reads nothing", (_, whoami) => {
    useStore.setState({ whoami: whoami as never });
    render(<Orgs />);
    expect(screen.getByText("Platform admins only")).toBeInTheDocument();
    expect(api.listOrgs).not.toHaveBeenCalled();
  });

  it("lists every state, leaves out the cell column with no router, and passes axe", async () => {
    const { container } = render(<Orgs />);
    const table = await screen.findByRole("table", { name: "Orgs" });
    for (const state of ["active", "suspended", "deleting", "deleted"]) {
      expect(within(table).getByText(state)).toBeInTheDocument();
    }
    expect(within(table).queryByRole("columnheader", { name: "Cell" })).toBeNull();
    expect(within(table).getByRole("columnheader", { name: "Owner claim" })).toBeInTheDocument();
    expect(api.listOrgs).toHaveBeenCalledWith({}, "", expect.anything());
    expect(await axeViolations(container)).toEqual([]);
  });

  it("says whether the owner claim is open, expired, redeemed or never issued", async () => {
    const future = new Date(Date.now() + 3 * 86_400_000).toISOString();
    api.listOrgs.mockResolvedValue({
      orgs: [
        org({ name: "open", claimed_at: null, owner_claim_expires_at: future }),
        org({ name: "lapsed", claimed_at: null, owner_claim_expires_at: PAST }),
        org({ name: "taken" }),
        org({ name: "unissued", origin: "config", owner_claim_version: 0, claimed_at: null }),
        org({ name: "gone", state: "deleted", claimed_at: null }),
      ],
      next_cursor: "",
    });
    render(<Orgs />);
    await screen.findByRole("table", { name: "Orgs" });
    // The cell's text after the column name Click UI repeats in it for narrow screens.
    const claimOf = (name: string) => {
      const cells = within(screen.getByText(name).closest("tr")!).getAllByRole("cell");
      return cells[cells.length - 2]?.textContent?.replace(/^Owner claim/, "") ?? "";
    };
    expect(claimOf("open")).toMatch(/^Open until /);
    expect(claimOf("lapsed")).toMatch(/^Expired /);
    expect(claimOf("taken")).toMatch(/^Claimed /);
    expect(claimOf("unissued")).toBe("None issued");
    expect(claimOf("gone")).toBe("Not redeemed");
  });

  it("says when this server has no org directory, and offers nothing to do", async () => {
    api.listOrgs.mockRejectedValue(
      new ApiError({
        status: 503,
        code: "ORG_REGISTRY_UNAVAILABLE",
        message: "cell 'eu-2' is not the first cell, which serves the org ops",
      }),
    );
    render(<Orgs />);
    expect(await screen.findByText("No org directory here")).toBeInTheDocument();
    expect(screen.getByText(/open this page on the first cell/)).toBeInTheDocument();
    for (const name of ["Retry", "Refresh", "Create org"]) {
      expect(screen.queryByRole("button", { name })).toBeNull();
    }
  });

  it("shows the cell column once a row has a cell", async () => {
    api.listOrgs.mockResolvedValue({ orgs: [org({ cell: "eu-1" }), org({ name: "beta" })], next_cursor: "" });
    render(<Orgs />);
    const table = await screen.findByRole("table", { name: "Orgs" });
    expect(within(table).getByRole("columnheader", { name: "Cell" })).toBeInTheDocument();
    expect(within(table).getByText("eu-1")).toBeInTheDocument();
  });

  it("says how an org gets here when the directory is empty", async () => {
    api.listOrgs.mockResolvedValue({ orgs: [], next_cursor: "" });
    render(<Orgs />);
    expect(await screen.findByText("No orgs yet")).toBeInTheDocument();
    expect(screen.getByText(/signs up for one/)).toBeInTheDocument();
  });

  // With no router an org serves as its tokens' claim: one holding data may have no row.
  it("lists the orgs in use with no directory row and registers one", async () => {
    api.listOrgs.mockResolvedValueOnce({ orgs: [], next_cursor: "", unregistered: ["acme", "oth"] });
    render(<Orgs />);
    expect(await screen.findByText("2 orgs hold data with no directory row")).toBeInTheDocument();
    expect(screen.getByText(/whoever redeems it becomes its org admin/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Register oth" }));
    const dialog = await screen.findByRole("dialog", { name: "Create org" });
    const name = within(dialog).getByLabelText(/^Name/);
    expect(name).toHaveValue("oth");
    expect(within(dialog).getByText(/oth already holds data/)).toBeInTheDocument();
    // A name nobody uses is created with no warning; one in use, typed, warns too.
    fireEvent.change(name, { target: { value: "new-org" } });
    expect(within(dialog).queryByText(/already holds data/)).toBeNull();
    fireEvent.change(name, { target: { value: "acme" } });
    expect(within(dialog).getByText(/acme already holds data/)).toBeInTheDocument();
  });

  it("keeps the orgs in use past Load more", async () => {
    api.listOrgs.mockResolvedValueOnce({ orgs: [ROWS[0]], next_cursor: "acme", unregistered: ["oth"] });
    render(<Orgs />);
    api.listOrgs.mockResolvedValueOnce({ orgs: [ROWS[1]], next_cursor: "" });
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await screen.findByText("beta");
    expect(screen.getByRole("button", { name: "Register oth" })).toBeInTheDocument();
  });

  it("says no org matches the filters, and Clear filters drops both", async () => {
    render(<Orgs />);
    await screen.findByRole("table", { name: "Orgs" });
    api.listOrgs.mockResolvedValue({ orgs: [], next_cursor: "" });
    await pick("Filter orgs by state", "deleting");
    await pick("Filter orgs by origin", "admin");
    expect(await screen.findByText(/No orgs match/)).toBeInTheDocument();
    expect(screen.queryByText("No orgs yet")).toBeNull();
    api.listOrgs.mockResolvedValue({ orgs: ROWS, next_cursor: "" });
    await userEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    await waitFor(() => expect(api.listOrgs).toHaveBeenLastCalledWith({}, "", expect.anything()));
    expect(await screen.findByRole("table", { name: "Orgs" })).toBeInTheDocument();
  });

  it("gives the focus to the first added row's menu after the last page", async () => {
    api.listOrgs.mockResolvedValueOnce({ orgs: [ROWS[0]], next_cursor: "acme" });
    render(<Orgs />);
    api.listOrgs.mockResolvedValueOnce({ orgs: [ROWS[2], org({ name: "zeta" })], next_cursor: "" });
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await screen.findByText("zeta");
    await waitFor(() => expect(screen.queryByRole("button", { name: "Load more" })).toBeNull());
    // gamma is deleting, so it has no menu: the next row added takes the focus.
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "Actions for zeta" })));
  });

  it("filters by state and origin, and pages with the cursor", async () => {
    api.listOrgs.mockResolvedValueOnce({ orgs: ROWS.slice(0, 2), next_cursor: "beta" });
    render(<Orgs />);
    api.listOrgs.mockResolvedValueOnce({ orgs: ROWS.slice(2), next_cursor: "" });
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await screen.findByText("gamma");
    expect(api.listOrgs).toHaveBeenLastCalledWith({}, "beta");
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();

    await pick("Filter orgs by state", "suspended");
    await waitFor(() => expect(api.listOrgs).toHaveBeenLastCalledWith({ state: "suspended" }, "", expect.anything()));
    await pick("Filter orgs by origin", "self_service");
    await waitFor(() =>
      expect(api.listOrgs).toHaveBeenLastCalledWith(
        { state: "suspended", origin: "self_service" },
        "",
        expect.anything(),
      ),
    );
  });

  it("suspends and reactivates at the row's version", async () => {
    api.updateOrg.mockImplementation(async (row: Org, change: { state: string }) => ({
      ...claimed(row),
      ...change,
      version: row.version + 1,
      owner_claim: "",
    }));
    render(<Orgs />);
    expect(await menuOf("acme")).toEqual(["Open in dashboard", "Edit display name", "Issue owner claim", "Suspend"]);
    await userEvent.click(screen.getByRole("menuitem", { name: "Suspend" }));
    await waitFor(() => expect(api.updateOrg).toHaveBeenCalledWith(ROWS[0], { state: "suspended" }));
    expect(vi.mocked(confirmAction).mock.calls[0]?.[0].message).toMatch(/Nothing is deleted/);
    expect(await menuOf("beta")).toEqual(["Edit display name", "Issue owner claim", "Reactivate", "Delete"]);
    await userEvent.click(screen.getByRole("menuitem", { name: "Reactivate" }));
    await waitFor(() => expect(api.updateOrg).toHaveBeenLastCalledWith(ROWS[1], { state: "active" }));
  });

  it("opens an active org in the dashboard for this tab, and the token's own org again", async () => {
    useStore.setState({ identity: { org: "acme", namespace: "", agent: "loom-ui" } });
    render(<Orgs />);
    // Not the org the dashboard shows, and not an org that does not serve.
    expect(await menuOf("acme")).not.toContain("Open in dashboard");
    await userEvent.keyboard("{Escape}");
    expect(await menuOf("beta")).not.toContain("Open in dashboard");
    await userEvent.keyboard("{Escape}");
    cleanup();
    useStore.setState({ identity: { org: "root", namespace: "", agent: "loom-ui" } });
    render(<Orgs />);
    await menuOf("acme");
    await userEvent.click(screen.getByRole("menuitem", { name: "Open in dashboard" }));
    expect(sessionStorage.getItem("loom_opened_org_v1")).toBe("acme");
    expect(replacePage).toHaveBeenCalledWith("/admin/users");
    // From another org, the token's own org (`root`) is opened by forgetting the pick.
    cleanup();
    api.listOrgs.mockResolvedValue({ orgs: [...ROWS, org({ name: "root" })], next_cursor: "" });
    useStore.setState({ identity: { org: "acme", namespace: "", agent: "loom-ui" } });
    render(<Orgs />);
    await menuOf("root");
    await userEvent.click(screen.getByRole("menuitem", { name: "Open in dashboard" }));
    expect(sessionStorage.getItem("loom_opened_org_v1")).toBeNull();
  });

  it("does not offer the suspension of the org the token acts in", async () => {
    useStore.setState({ whoami: { authenticated: true, org: "acme", roles: ["platform_admin"] } as never });
    render(<Orgs />);
    await menuOf("acme");
    await userEvent.click(screen.getByRole("menuitem", { name: "Suspend" }));
    expect(screen.getByText(/Your token acts in this org/)).toBeInTheDocument();
    expect(api.updateOrg).not.toHaveBeenCalled();
  });

  it("reads a row again when it changed since it was read", async () => {
    const stale = new ApiError({
      status: 409,
      code: "PRECONDITION_FAILED",
      message: "org 'acme' is at version 4, not 3: read it again",
      detail: { reason: "version" },
    });
    api.updateOrg.mockRejectedValue(stale);
    api.getOrg.mockResolvedValue(org({ version: 4, display_name: "Acme Corp" }));
    render(<Orgs />);
    await menuOf("acme");
    await userEvent.click(screen.getByRole("menuitem", { name: "Suspend" }));
    await waitFor(() => expect(api.getOrg).toHaveBeenCalledWith("acme"));
    expect(await screen.findByText("Acme Corp")).toBeInTheDocument();
    expect(toastErrorLine).toHaveBeenCalledWith(expect.stringContaining("acme changed since it was read"), stale);
  });

  it("deletes only a suspended org, once its name is typed", async () => {
    api.deleteOrg.mockResolvedValue(org({ name: "beta", state: "deleting" }));
    render(<Orgs />);
    expect(await menuOf("acme")).not.toContain("Delete");
    await userEvent.keyboard("{Escape}");
    for (const name of ["gamma", "delta"]) {
      expect(screen.queryByRole("button", { name: `Actions for ${name}` })).toBeNull();
    }
    await menuOf("beta");
    await userEvent.click(screen.getByRole("menuitem", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog", { name: "Delete beta" });
    expect(within(dialog).getByText(/cannot be undone/)).toBeInTheDocument();
    const remove = within(dialog).getByRole("button", { name: "Delete org" });
    fireEvent.change(within(dialog).getByLabelText("Type beta to confirm"), { target: { value: "bet" } });
    expect(remove).toBeDisabled();
    fireEvent.change(within(dialog).getByLabelText("Type beta to confirm"), { target: { value: "beta" } });
    fireEvent.click(remove);
    await waitFor(() => expect(api.deleteOrg).toHaveBeenCalledWith("beta", false, ""));
    await waitFor(() => expect(screen.getAllByText("deleting")).toHaveLength(2));
  });

  it("reads an org it deleted again until it is deleted", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      api.deleteOrg.mockResolvedValue(org({ name: "beta", state: "deleting" }));
      api.getOrg.mockResolvedValue(org({ name: "beta", state: "deleted" }));
      render(<Orgs />);
      await menuOf("beta");
      await userEvent.click(screen.getByRole("menuitem", { name: "Delete" }));
      const dialog = await screen.findByRole("dialog", { name: "Delete beta" });
      fireEvent.change(within(dialog).getByLabelText("Type beta to confirm"), { target: { value: "beta" } });
      fireEvent.click(within(dialog).getByRole("button", { name: "Delete org" }));
      await waitFor(() => expect(screen.getAllByText("deleting")).toHaveLength(2));
      expect(api.getOrg).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(15_000);
      await waitFor(() => expect(screen.getAllByText("deleted")).toHaveLength(2));
      expect(api.getOrg).toHaveBeenCalledWith("beta");
      // Deleted: not read again.
      await vi.advanceTimersByTimeAsync(30_000);
      expect(api.getOrg).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("explains the grace, and deletes now with a reason", async () => {
    const grace = new ApiError({
      status: 409,
      code: "ORG_DELETE_GRACE",
      message: "org 'beta' was suspended less than its grace ago",
      detail: { deletable_at: "2026-02-01T00:00:00+00:00" },
    });
    api.deleteOrg.mockRejectedValueOnce(grace).mockResolvedValueOnce(org({ name: "beta", state: "deleting" }));
    render(<Orgs />);
    await menuOf("beta");
    await userEvent.click(screen.getByRole("menuitem", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog", { name: "Delete beta" });
    fireEvent.change(within(dialog).getByLabelText("Type beta to confirm"), { target: { value: "beta" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete org" }));
    expect(await within(dialog).findByText(/Delete it after Feb 1, 2026/)).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("checkbox", { name: /Delete now/ }));
    expect(within(dialog).getByRole("button", { name: "Delete org" })).toBeDisabled();
    fireEvent.change(within(dialog).getByLabelText(/Reason/), { target: { value: "requested by the owner" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete org" }));
    await waitFor(() => expect(api.deleteOrg).toHaveBeenLastCalledWith("beta", true, "requested by the owner"));
  });

  it("checks the name rule before it creates, then shows the owner claim once and stores it nowhere", async () => {
    api.createOrg.mockImplementation(async (name: string) => claimed(org({ name, version: 1, claimed_at: null })));
    render(<Orgs />);
    await userEvent.click(await screen.findByRole("button", { name: "Create org" }));
    const dialog = await screen.findByRole("dialog", { name: "Create org" });
    const name = within(dialog).getByLabelText(/^Name/);
    for (const bad of ["Acme", "-acme", "xn--acme", "a_b"]) {
      fireEvent.change(name, { target: { value: bad } });
      expect(within(dialog).getByRole("button", { name: "Create" })).toBeDisabled();
    }
    expect(api.createOrg).not.toHaveBeenCalled();
    fireEvent.change(name, { target: { value: "new-org" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
    await waitFor(() => expect(api.createOrg).toHaveBeenCalledWith("new-org", ""));

    const shown = await screen.findByRole("dialog", { name: "Owner claim for new-org" });
    expect(within(shown).getByText(CLAIM)).toBeInTheDocument();
    expect(within(shown).getByText(/become its first org admin/)).toBeInTheDocument();
    expect(within(shown).getByText("https://loom.example.com/org/claim")).toBeInTheDocument();
    expect(within(shown).getByRole("button", { name: "Copy the owner claim" })).toBeInTheDocument();
    const stored = [localStorage, sessionStorage].flatMap((s) => Object.keys(s).map((k) => s.getItem(k) ?? ""));
    expect(stored.join("\n")).not.toContain(CLAIM);
    await userEvent.click(within(shown).getByRole("button", { name: "Done" }));
    await waitFor(() => expect(screen.queryByText(CLAIM)).toBeNull());
  });

  it("reissues an owner claim at the row's version and keeps it out of the row", async () => {
    // With no router and no LOOM_PUBLIC_BASE_URL the server answers the claim page's path.
    api.updateOrg.mockImplementation(async (row: Org) => ({
      ...claimed({ ...row, version: row.version + 1, claimed_at: null }),
      claim_url: "/org/claim",
    }));
    render(<Orgs />);
    await menuOf("acme");
    await userEvent.click(screen.getByRole("menuitem", { name: "Issue owner claim" }));
    await waitFor(() => expect(api.updateOrg).toHaveBeenCalledWith(ROWS[0], { reissue_owner_claim: true }));
    const shown = await screen.findByRole("dialog", { name: "Owner claim for acme" });
    expect(within(shown).getByText(CLAIM)).toBeInTheDocument();
    // acme is claimed: the new claim's redeemer is one more org admin.
    expect(within(shown).getByText(/become an org admin/)).toBeInTheDocument();
    expect(within(shown).getByText(`${window.location.origin}/org/claim`)).toBeInTheDocument();
    await userEvent.click(within(shown).getByRole("button", { name: "Done" }));
    await waitFor(() => expect(screen.queryByText(CLAIM)).toBeNull());
    // The next change names the row's new version, which the answer carried.
    api.updateOrg.mockClear();
    await menuOf("acme");
    await userEvent.click(screen.getByRole("menuitem", { name: "Suspend" }));
    await waitFor(() =>
      expect(api.updateOrg).toHaveBeenCalledWith(expect.objectContaining({ version: 4 }), { state: "suspended" }),
    );
    expect(api.updateOrg.mock.calls[0]?.[0]).not.toHaveProperty("owner_claim");
  });

  it("saves a display name at the row's version, and after a stale version at the version read again", async () => {
    const stale = new ApiError({ status: 409, code: "PRECONDITION_FAILED", detail: { reason: "version" } });
    api.updateOrg.mockRejectedValueOnce(stale).mockImplementation(async (row: Org, change: object) => ({
      ...claimed(row),
      ...change,
      owner_claim: "",
    }));
    api.getOrg.mockResolvedValue(org({ version: 5, display_name: "Acme Inc" }));
    render(<Orgs />);
    await menuOf("acme");
    await userEvent.click(screen.getByRole("menuitem", { name: "Edit display name" }));
    const dialog = await screen.findByRole("dialog", { name: "Display name of acme" });
    // Saving the name it holds would write a version and an audit row for nothing.
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.change(within(dialog).getByLabelText("Display name"), { target: { value: "Acme Corp" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(await within(dialog).findByText(/changed since it was read/)).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(api.updateOrg).toHaveBeenLastCalledWith(expect.objectContaining({ version: 5 }), {
        display_name: "Acme Corp",
      }),
    );
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Saved the display name of acme", "ok"));
  });

  it("closes as saved when the row read again after a stale version holds the name typed", async () => {
    const stale = new ApiError({ status: 409, code: "PRECONDITION_FAILED", detail: { reason: "version" } });
    api.updateOrg.mockRejectedValueOnce(stale);
    api.getOrg.mockResolvedValue(org({ version: 5, display_name: "Acme Corp" }));
    render(<Orgs />);
    await menuOf("acme");
    await userEvent.click(screen.getByRole("menuitem", { name: "Edit display name" }));
    const dialog = await screen.findByRole("dialog", { name: "Display name of acme" });
    fireEvent.change(within(dialog).getByLabelText("Display name"), { target: { value: "Acme Corp" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Display name of acme" })).toBeNull());
    expect(toast).toHaveBeenCalledWith("Saved the display name of acme", "ok");
    expect(api.updateOrg).toHaveBeenCalledTimes(1);
  });
});

const standing = (
  unit: QuotaStanding["unit"],
  usage: number | null,
  limit: number,
  over: Partial<QuotaStanding> = {},
) =>
  ({
    unit,
    own: null,
    default: limit,
    limit,
    usage,
    usage_unread: false,
    ratio: usage === null || limit === 0 ? null : usage / limit,
    enforced: true,
    ...over,
  }) satisfies QuotaStanding;

const quotas = (orgs: Record<string, QuotaStanding[]>, authority: QuotaList["authority"] = "postgres"): QuotaList => ({
  orgs: Object.entries(orgs).map(([o, units]) => ({ org: o, units })),
  authority,
  near_ratio: 0.8,
});

const units = (documents: number, own: number | null = null) => [
  standing("memories", null, 0),
  standing("documents", documents, 1000, { own }),
  standing("code_repos", 2, 20),
];

describe("Orgs limits", () => {
  it("shows each org's limits with their usage, the near and at-limit states in words", async () => {
    api.listQuotas.mockResolvedValue(quotas({ acme: units(820), beta: units(1000), gamma: units(790) }));
    const { container } = render(<Orgs />);
    const table = await screen.findByRole("table", { name: "Orgs" });
    expect(await within(table).findByRole("columnheader", { name: "Limits" })).toBeInTheDocument();
    expect(api.listQuotas).toHaveBeenCalledWith(["acme", "beta", "gamma", "delta"], expect.anything());
    const row = (name: string) => within(within(table).getByText(name).closest("tr")!);
    expect(row("acme").getByText("820 / 1,000 (82%) near limit")).toBeInTheDocument();
    expect(row("beta").getByText("1,000 / 1,000 (100%) at limit")).toBeInTheDocument();
    expect(row("gamma").getByText("790 / 1,000 (79%)")).toBeInTheDocument();
    expect(row("gamma").queryByText(/near limit|at limit/)).toBeNull();
    expect(row("acme").getByText("no limit")).toBeInTheDocument();
    expect(row("acme").getByText("2 / 20 (10%)")).toBeInTheDocument();
    // delta was not answered: its limits cell, like its empty display name, is a dash.
    expect(row("delta").getAllByText("—")).toHaveLength(2);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("says when an org is not counted yet, and when its count could not be read", async () => {
    api.listQuotas.mockResolvedValue(
      quotas({
        acme: [standing("documents", null, 1000)],
        beta: [standing("documents", null, 1000, { usage_unread: true })],
      }),
    );
    render(<Orgs />);
    const table = await screen.findByRole("table", { name: "Orgs" });
    const row = (name: string) => within(within(table).getByText(name).closest("tr")!);
    expect(await row("acme").findByText("usage not counted yet, limit 1,000")).toBeInTheDocument();
    expect(row("beta").getByText("usage unavailable, limit 1,000")).toBeInTheDocument();
  });

  it("keeps the orgs Load more read when the first page's limits answer last", async () => {
    api.listOrgs.mockResolvedValueOnce({ orgs: [ROWS[0]], next_cursor: "acme" });
    let firstPage: (answer: QuotaList) => void = () => {};
    api.listQuotas.mockImplementationOnce(() => new Promise<QuotaList>((resolve) => (firstPage = resolve)));
    render(<Orgs />);
    api.listOrgs.mockResolvedValueOnce({ orgs: [ROWS[1]], next_cursor: "" });
    api.listQuotas.mockResolvedValueOnce(quotas({ beta: units(10) }));
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    expect(await screen.findByText("10 / 1,000 (1%)")).toBeInTheDocument();
    firstPage(quotas({ acme: units(820) }));
    expect(await screen.findByText("820 / 1,000 (82%) near limit")).toBeInTheDocument();
    expect(screen.getByText("10 / 1,000 (1%)")).toBeInTheDocument();
  });

  it("sets an org's own limit from its menu and redraws the row", async () => {
    api.listQuotas.mockResolvedValue(quotas({ acme: units(820) }));
    api.setQuota.mockResolvedValue({ ok: true });
    render(<Orgs />);
    await screen.findByText("820 / 1,000 (82%) near limit");
    expect(await menuOf("acme")).toEqual([
      "Open in dashboard",
      "Edit display name",
      "Issue owner claim",
      "Set limit…",
      "Suspend",
    ]);
    await userEvent.click(screen.getByRole("menuitem", { name: "Set limit…" }));
    const dialog = await screen.findByRole("dialog", { name: "Limit of acme" });
    await pick("Unit", "documents");
    const field = within(dialog).getByLabelText("Limit");
    fireEvent.change(field, { target: { value: "0" } });
    expect(within(dialog).getByText("Enter a whole number from 1 up.")).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    // No own limit to clear yet.
    expect(within(dialog).queryByRole("button", { name: "Clear" })).toBeNull();
    fireEvent.change(field, { target: { value: "2000" } });
    api.listQuotas.mockResolvedValue(quotas({ acme: units(820, 2000) }));
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.setQuota).toHaveBeenCalledWith("acme", "documents", 2000));
    await waitFor(() => expect(api.listQuotas).toHaveBeenLastCalledWith(["acme"], undefined));
    expect(screen.queryByRole("dialog", { name: "Limit of acme" })).toBeNull();
    expect(toast).toHaveBeenCalledWith("Set the documents limit of acme", "ok");
  });

  it("clears an org's own limit so the default applies again", async () => {
    const own = [standing("documents", 820, 2000, { own: 2000, default: 1000 }), standing("code_repos", 2, 20)];
    api.listQuotas.mockResolvedValue(quotas({ acme: own }));
    api.setQuota.mockResolvedValue({ ok: true });
    render(<Orgs />);
    await screen.findByText("820 / 2,000 (41%)");
    await menuOf("acme");
    await userEvent.click(screen.getByRole("menuitem", { name: "Set limit…" }));
    const dialog = await screen.findByRole("dialog", { name: "Limit of acme" });
    expect(within(dialog).getByLabelText("Limit")).toHaveValue(2000);
    await userEvent.click(within(dialog).getByRole("button", { name: "Clear" }));
    await waitFor(() => expect(api.setQuota).toHaveBeenCalledWith("acme", "documents", null));
  });

  it("offers only the repository limit on a ClickHouse-only deployment and says why", async () => {
    const chOnly = [
      standing("memories", null, 0, { enforced: false }),
      standing("documents", null, 0, { enforced: false }),
      standing("code_repos", 2, 20),
    ];
    api.listQuotas.mockResolvedValue(quotas({ acme: chOnly }, "clickhouse"));
    render(<Orgs />);
    expect(
      await screen.findByText(
        "Org memory and document limits need the Postgres memory authority; none holds on this deployment.",
      ),
    ).toBeInTheDocument();
    const table = screen.getByRole("table", { name: "Orgs" });
    expect(within(table).queryByText("Memories")).toBeNull();
    expect(within(table).getByText("2 / 20 (10%)")).toBeInTheDocument();
    await menuOf("acme");
    await userEvent.click(screen.getByRole("menuitem", { name: "Set limit…" }));
    await screen.findByRole("dialog", { name: "Limit of acme" });
    await userEvent.click(screen.getByRole("button", { name: "Unit" }));
    const offered = [...document.querySelectorAll<HTMLElement>("[cui-select-item]")].map((i) => i.dataset.value);
    expect(offered).toEqual(["code_repos"]);
  });

  it.each([
    ["refuses the read", new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "no" })],
    ["does not serve it", NOT_SERVED],
  ])("draws no limits and no control when the server %s", async (_, refusal) => {
    api.listQuotas.mockRejectedValue(refusal);
    render(<Orgs />);
    const table = await screen.findByRole("table", { name: "Orgs" });
    await waitFor(() => expect(api.listQuotas).toHaveBeenCalled());
    expect(within(table).queryByRole("columnheader", { name: "Limits" })).toBeNull();
    expect(await menuOf("acme")).not.toContain("Set limit…");
  });
});
