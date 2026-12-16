import { act, cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cancelNamespaceRequest, listMine, type MyNamespaceEntry } from "../api";
import { invalidateShared, sharedMine } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { confirmAction } from "./ConfirmDialog";
import { PendingRequestBanner } from "./PendingRequestBanner";

// The banner reads list_mine at boot, through the shared read; the notice's code loads only
// for a request that waits.

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listMine: vi.fn(),
  cancelNamespaceRequest: vi.fn(),
}));
vi.mock("./ConfirmDialog", () => ({ confirmAction: vi.fn() }));

const pending = { namespace: "alerts", role: "viewer", pending_role: "writer", status: "active" } as MyNamespaceEntry;
const withdraw = () => screen.queryByRole("button", { name: "Withdraw request" });

/** Until the list read has landed and been drawn, and any notice import that drawing started
 *  has landed too: an empty banner is then a decision, not a pending load. */
async function settle(): Promise<void> {
  await act(async () => {
    await vi.mocked(listMine).mock.results.at(-1)?.value;
  });
  await act(() => vi.dynamicImportSettled());
}

beforeEach(() => {
  invalidateShared();
  vi.mocked(listMine).mockReset();
  useStore.setState({ identity: { org: "dev", namespace: "alerts", agent: "loom-ui" } });
});
afterEach(() => cleanup());

describe("PendingRequestBanner", () => {
  it("shows the request waiting on the namespace in use, until dismissed", async () => {
    vi.mocked(listMine).mockResolvedValue([pending]);
    const user = userEvent.setup();
    render(<PendingRequestBanner />);
    await settle();
    expect(withdraw()).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(withdraw()).toBeNull();
  });

  it("keeps a dismiss for its namespace only", async () => {
    vi.mocked(listMine).mockResolvedValue([pending, { ...pending, namespace: "ops" }]);
    const user = userEvent.setup();
    render(<PendingRequestBanner />);
    await settle();
    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    act(() => useStore.setState({ identity: { org: "dev", namespace: "ops", agent: "loom-ui" } }));
    expect(await screen.findByText(/request on/)).toHaveTextContent("request on ops");
  });

  it("withdraws the request, clears the notice and drops the shared list_mine read", async () => {
    vi.mocked(listMine).mockResolvedValue([pending]);
    vi.mocked(confirmAction).mockResolvedValue(true);
    vi.mocked(cancelNamespaceRequest).mockResolvedValue({} as never);
    const user = userEvent.setup();
    render(<PendingRequestBanner />);
    await settle();
    await user.click(screen.getByRole("button", { name: "Withdraw request" }));
    await waitFor(() => expect(withdraw()).toBeNull());
    expect(cancelNamespaceRequest).toHaveBeenCalledWith("dev", "alerts");
    // The next reader within the shared read's 30 s asks the server again.
    await sharedMine("dev");
    expect(listMine).toHaveBeenCalledTimes(2);
  });

  it("shows nothing without a request on the namespace in use", async () => {
    vi.mocked(listMine).mockResolvedValue([{ ...pending, namespace: "other" }]);
    const { container } = render(<PendingRequestBanner />);
    await settle();
    expect(listMine).toHaveBeenCalledWith("dev");
    expect(container).toBeEmptyDOMElement();
  });

  it.each([
    [
      "a member's request says they keep their role",
      pending,
      "You keep your viewer access meanwhile.",
      "Keeps your current access; the request just leaves the admin queue.",
    ],
    [
      "a request with no grant beside it says there is no access yet",
      { ...pending, role: "writer", pending_role: undefined, status: "pending" } as MyNamespaceEntry,
      "The request itself gives no access until an admin approves it.",
      "The admins stop seeing it. You can ask again any time.",
    ],
    [
      "a request beside the token's claim says withdrawing does not give the token's access back",
      { ...pending, role: "writer", pending_role: undefined, status: "pending" } as MyNamespaceEntry,
      "The request itself gives no access until an admin approves it.",
      "The admins stop seeing it. Your token's access here does not come back: the withdrawn request still caps it. You can ask again any time.",
      ["alerts"],
    ],
    // No grant caps platform authority, nor a `*` claim that does not name the namespace, and
    // what either gives there the notice cannot see: it says nothing of their access.
    [
      "a platform admin member's request says they keep their current access, which may exceed the role",
      pending,
      "You keep your current access meanwhile.",
      "Keeps your current access; the request just leaves the admin queue.",
      ["alerts"],
      ["platform_admin"],
    ],
    [
      "a member's request beside a `*` claim says they keep their current access",
      pending,
      "You keep your current access meanwhile.",
      "Keeps your current access; the request just leaves the admin queue.",
      ["*"],
    ],
    [
      "a platform admin's request beside the token's claim says nothing of their access",
      { ...pending, role: "writer", pending_role: undefined, status: "pending" } as MyNamespaceEntry,
      "",
      "The admins stop seeing it. You can ask again any time.",
      ["alerts"],
      ["platform_admin"],
    ],
    [
      "a request beside a `*` claim that does not name the namespace says nothing of their access",
      { ...pending, role: "writer", pending_role: undefined, status: "pending" } as MyNamespaceEntry,
      "",
      "The admins stop seeing it. You can ask again any time.",
      ["*"],
    ],
    [
      "a request beside a `*` claim that names the namespace says there is no access yet: the grant caps that claim",
      { ...pending, role: "writer", pending_role: undefined, status: "pending" } as MyNamespaceEntry,
      "The request itself gives no access until an admin approves it.",
      "The admins stop seeing it. Your token's access here does not come back: the withdrawn request still caps it. You can ask again any time.",
      ["*", "alerts"],
    ],
    // A service account reads through its creator's live grant, a delegated token always and an
    // account that inherits its creator's grants where its own row grants nothing live, which
    // no token shows.
    [
      "a service account's request beside its claim says nothing of its access",
      { ...pending, role: "writer", pending_role: undefined, status: "pending" } as MyNamespaceEntry,
      "",
      "The admins stop seeing it. You can ask again any time.",
      ["alerts"],
      [],
      "sa:bot",
    ],
    [
      "a service account member's request says it keeps its current access",
      pending,
      "You keep your current access meanwhile.",
      "Keeps your current access; the request just leaves the admin queue.",
      ["alerts"],
      [],
      "sa:bot",
    ],
    // The server reads a creator only for an `sa:` subject, so a person's token is capped
    // whatever its `sa` claim says (`loom mint-token` sets it unless told otherwise).
    [
      "a person's request under a token marked a service account's says there is no access yet, and that withdrawing gives none back",
      { ...pending, role: "writer", pending_role: undefined, status: "pending" } as MyNamespaceEntry,
      "The request itself gives no access until an admin approves it.",
      "The admins stop seeing it. Your token's access here does not come back: the withdrawn request still caps it. You can ask again any time.",
      ["alerts"],
      [],
      "alice",
      true,
    ],
  ])(
    "%s",
    async (_, entry, said, onWithdraw, named: string[] = [], roles: string[] = [], subject = "alice", sa = subject.startsWith(
      "sa:",
    )) => {
      useStore.setState({
        whoami: {
          authenticated: true,
          subject,
          org: "dev",
          roles,
          namespaces: named,
          is_service_account: sa,
        },
      });
      vi.mocked(listMine).mockResolvedValue([entry]);
      vi.mocked(confirmAction).mockResolvedValue(false);
      const user = userEvent.setup();
      render(<PendingRequestBanner />);
      await settle();
      const line = await screen.findByText(/request on/);
      expect(line.textContent?.replace(/\s+/g, " ").trim()).toBe(
        `Your writer request on alerts is awaiting approval. ${said}`.trim(),
      );
      await user.click(screen.getByRole("button", { name: "Withdraw request" }));
      expect(vi.mocked(confirmAction).mock.lastCall?.[0].message).toBe(onWithdraw);
    },
  );

  it.each([
    ["", []],
    [", nor of the token's claim it names", ["alerts"]],
  ])(
    "names a repository's request with no grant beside it in its words, and says nothing of access%s",
    async (_, named) => {
      // An org-readable repository admits its org's principals, a token's claim included,
      // which this row cannot tell.
      useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev", namespaces: named } });
      // `namespace.list_mine` names the approvers only of a member's request, never of this one.
      vi.mocked(listMine).mockResolvedValue([{ ...pending, kind: "code", status: "pending", pending_role: undefined }]);
      vi.mocked(confirmAction).mockResolvedValue(false);
      const user = userEvent.setup();
      render(<PendingRequestBanner />);
      await settle();
      const line = await screen.findByText(/request on/);
      expect(line.textContent?.replace(/\s+/g, " ").trim()).toBe("Your reader request on alerts is awaiting approval.");
      expect(screen.queryByText(/who can approve/)).toBeNull();
      await user.click(screen.getByRole("button", { name: "Withdraw request" }));
      expect(vi.mocked(confirmAction).mock.lastCall?.[0].message).toBe(
        "The maintainers stop seeing it. You can ask again any time.",
      );
    },
  );

  it("names a repository's roles reader and maintainer, and its maintainers", async () => {
    vi.mocked(listMine).mockResolvedValue([
      { ...pending, kind: "code", pending_role: "admin", pending_admins: ["ann"] },
    ]);
    render(<PendingRequestBanner />);
    await settle();
    expect(await screen.findByText(/request on/)).toHaveTextContent(
      "Your maintainer request on alerts is awaiting approval. You keep your reader access meanwhile.",
    );
    expect(screen.getByText(/who can approve/)).toHaveTextContent("Maintainers who can approve: ann");
  });
});
