/** A pattern's sweep deletes what it already matches: a namespace pattern for a writer of
 *  the namespace, an org pattern for an org admin only, as the sweep handler decides. */
import { cleanup, render, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../../api";
import * as guardrails from "../../api/guardrails";
import type { BlacklistRow, MyNamespaceEntry, WhoAmI } from "../../api";
import { useStore } from "../../lib/state";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast, toastError } from "../../components/Toast";
import { Blacklist, ORG_GUARDRAILS_NEED_ORG_ADMIN, PrivacyFilters } from "./Blacklist";

vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));
vi.mock("../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api")>();
  return {
    ...actual,
    listBlacklist: vi.fn(),
    removeBlacklist: vi.fn(async () => ({ removed: true })),
  };
});
vi.mock("../../api/guardrails", () => ({
  sweepBlacklistPattern: vi.fn(async () => ({ matched: 3, tombstoned: 3, truncated: false, error: "" })),
  getOrgModelCalls: vi.fn(() => new Promise(() => {})),
  getExtractionPolicy: vi.fn(() => new Promise(() => {})),
}));

const row = (pattern_id: string, scope: BlacklistRow["scope"]): BlacklistRow =>
  ({
    pattern_id,
    pattern: `secret-${pattern_id}`,
    pattern_type: "substring",
    scope,
    reason: "",
    created_by: "a@x",
    hit_count: 0,
    last_hit_at: null,
    created_at: "2000-01-01 00:00:00",
  }) as BlacklistRow;

function signIn(roles: string[]) {
  const whoami: WhoAmI = { authenticated: true, subject: "a@x", org: "acme", roles, namespaces: ["team"] };
  const grant = { namespace: "team", role: "writer", status: "active" } as MyNamespaceEntry;
  useStore.setState({ whoami, myNamespaces: [grant], identity: { org: "acme", namespace: "team", agent: "loom-ui" } });
}

beforeEach(() => {
  resetNamespaceRoleCache();
  vi.mocked(api.listBlacklist).mockResolvedValue({ rows: [row("p1", "namespace"), row("p2", "org")] });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null });
});

/** Opens a pattern's row menu and picks Delete matches. */
async function sweepOf(pattern: string) {
  await userEvent.click(await screen.findByRole("button", { name: `Actions for ${pattern}` }));
  await userEvent.click(await screen.findByRole("menuitem", { name: "Delete matches" }));
}

describe("PrivacyFilters sweep", () => {
  it("says when a sweep failed, when nothing matched and when more matches remain", async () => {
    signIn(["writer"]);
    vi.mocked(guardrails.sweepBlacklistPattern)
      .mockResolvedValueOnce({ matched: 0, tombstoned: 0, truncated: false, error: "the pattern no longer compiles" })
      .mockResolvedValueOnce({ matched: 0, tombstoned: 0, truncated: false, error: "" })
      .mockResolvedValueOnce({ matched: 5000, tombstoned: 5000, truncated: true, error: "" });
    render(<PrivacyFilters />);
    await sweepOf("secret-p1");
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Sweep failed",
        expect.objectContaining({ message: "the pattern no longer compiles" }),
      ),
    );
    await sweepOf("secret-p1");
    await waitFor(() => expect(toast).toHaveBeenCalledWith("No stored memory in team matches this pattern", "info"));
    await sweepOf("secret-p1");
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Deleted 5000 of 5000 matching memories in team; more remain, sweep again",
        "ok",
      ),
    );
  });

  it("deletes nothing when the confirmation is declined", async () => {
    signIn(["writer"]);
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    render(<PrivacyFilters />);
    await sweepOf("secret-p1");
    await waitFor(() => expect(confirmAction).toHaveBeenCalled());
    expect(guardrails.sweepBlacklistPattern).not.toHaveBeenCalled();
  });

  // Fails if the never-save patterns get a second home on Guardrails: they are on Settings ›
  // Memory, where a writer adds one, and the page keeps the org's rules for an org admin.
  it("points to Settings › Memory for the patterns and keeps the org's rules for an org admin", async () => {
    signIn(["org_admin"]);
    render(<Blacklist />);
    expect(await screen.findByRole("heading", { name: "Model calls" })).toBeInTheDocument();
    const href = new URL(
      screen.getByRole("link", { name: "Settings › Memory" }).getAttribute("href") ?? "",
      "http://x",
    );
    expect(href.pathname).toBe("/settings");
    expect(href.searchParams.get("tab")).toBe("memory");
    expect(api.listBlacklist).not.toHaveBeenCalled();
    cleanup();

    signIn(["writer"]);
    render(<Blacklist />);
    expect(screen.getByText(ORG_GUARDRAILS_NEED_ORG_ADMIN)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Settings › Memory" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Model calls" })).toBeNull();
    expect(api.listBlacklist).not.toHaveBeenCalled();
  });

  it("offers a writer the sweep of a namespace pattern, and an org or global one's unavailable", async () => {
    vi.mocked(api.listBlacklist).mockResolvedValue({
      rows: [row("p1", "namespace"), row("p2", "org"), row("p3", "global")],
    });
    signIn(["writer"]);
    render(<PrivacyFilters />);
    await sweepOf("secret-p1");
    await waitFor(() =>
      expect(guardrails.sweepBlacklistPattern).toHaveBeenCalledWith(
        expect.objectContaining({ namespace: "team" }),
        "p1",
      ),
    );
    for (const p of ["secret-p2", "secret-p3"]) {
      await userEvent.click(screen.getByRole("button", { name: `Actions for ${p}` }));
      const item = await screen.findByRole("menuitem", { name: "Delete matches" });
      expect(item).toHaveAttribute("aria-disabled", "true");
      expect(item).toHaveAccessibleDescription("Deleting the matches of an org or global pattern needs an org admin.");
      await userEvent.keyboard("{Escape}");
      await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    }
    expect(guardrails.sweepBlacklistPattern).toHaveBeenCalledTimes(1);
  });

  it("gives Remove each pattern's own scope's reason: org admin for an org one, platform admin for a global one", async () => {
    vi.mocked(api.listBlacklist).mockResolvedValue({ rows: [row("p2", "org"), row("p3", "global")] });
    signIn(["org_admin"]);
    render(<PrivacyFilters />);
    const org = await screen.findByRole("button", { name: "Remove pattern secret-p2" });
    expect(org).not.toHaveAttribute("aria-disabled");
    const global = screen.getByRole("button", { name: "Remove pattern secret-p3" });
    expect(global).toHaveAttribute("aria-disabled", "true");
    expect(global).toHaveAccessibleDescription("Removing a global pattern needs a platform admin.");
    await userEvent.click(global);
    expect(api.removeBlacklist).not.toHaveBeenCalled();
    cleanup();

    signIn(["writer"]);
    render(<PrivacyFilters />);
    expect(await screen.findByRole("button", { name: "Remove pattern secret-p2" })).toHaveAccessibleDescription(
      "Removing an org pattern needs an org admin.",
    );
  });

  it("offers an org admin the sweep of an org and a global pattern", async () => {
    vi.mocked(api.listBlacklist).mockResolvedValue({ rows: [row("p2", "org"), row("p3", "global")] });
    signIn(["org_admin"]);
    render(<PrivacyFilters />);
    expect(await screen.findByRole("button", { name: "Actions for secret-p3" })).toBeInTheDocument();
    await sweepOf("secret-p2");
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({ title: expect.stringContaining("across acme") }),
    );
    await waitFor(() => expect(guardrails.sweepBlacklistPattern).toHaveBeenCalledWith(expect.anything(), "p2"));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Deleted 3 of 3 matching memories in acme", "ok"));
  });
});
