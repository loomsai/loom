import { act, cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { invalidateShared } from "../lib/sharedReads";
import { NamespacePicker } from "./NamespacePicker";
import { ToastViewport } from "./Toast";

// Withdrawing a pending request that the server refuses raises the standard error
// toast: the humanized reason plus the request id to quote, for any thrown value. One the
// server takes leaves the list, even when the panel's first read failed.

// A member's request for a higher role: the row is active, with the role it waits for.
const pending: MyNamespaceEntry = {
  namespace: "team",
  role: "viewer",
  status: "active",
  pending_role: "writer",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    isAuthDisabled: () => false,
    listMine: vi.fn(async () => [pending]),
    cancelNamespaceRequest: vi.fn(),
  };
});
vi.mock("./ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
import { cancelNamespaceRequest, listMine } from "../api";
import { confirmAction } from "./ConfirmDialog";

const whoami: WhoAmI = {
  authenticated: true,
  subject: "v@example.com",
  org: "dev",
  roles: ["VIEWER"],
  namespaces: ["team"],
};

async function withdraw() {
  render(
    <>
      <NamespacePicker />
      <ToastViewport />
    </>,
  );
  fireEvent.click(screen.getByRole("button", { name: /team/ }));
  fireEvent.click(await screen.findByRole("button", { name: /^pending writer$/ }));
}

describe("NamespacePicker withdraw", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    invalidateShared();
    useStore.setState({
      authed: true,
      whoami,
      myNamespaces: [pending],
      identity: { org: "dev", namespace: "team", agent: "loom-ui" },
    });
  });
  afterEach(() => cleanup());

  it("shows the humanized reason and the request id of an API error", async () => {
    vi.mocked(cancelNamespaceRequest).mockRejectedValueOnce(
      new ApiError({ status: 500, message: "boom", requestId: "rid-42" }),
    );
    await withdraw();
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Cancel failed:");
    expect(alert.textContent).toContain("boom");
    expect(alert.textContent).toContain("request id rid-42");
  });

  it("names a non-Error throw instead of printing undefined", async () => {
    vi.mocked(cancelNamespaceRequest).mockRejectedValueOnce("offline");
    await withdraw();
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Cancel failed: offline");
    expect(alert.textContent).not.toContain("undefined");
  });

  it("drops a withdrawn request from the stored rows a failed read left listed", async () => {
    vi.mocked(listMine).mockRejectedValueOnce(new Error("down")).mockResolvedValueOnce([]);
    vi.mocked(cancelNamespaceRequest).mockResolvedValueOnce({} as never);
    await withdraw();
    await waitFor(() => expect(listMine).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByRole("button", { name: /^pending writer$/ })).toBeNull());
  });

  it("names a repository's role and request in its roles, and says the member keeps their role", async () => {
    const repo: MyNamespaceEntry = { ...pending, namespace: "code-x", kind: "code", pending_role: "admin" };
    vi.mocked(listMine).mockResolvedValueOnce([repo]).mockResolvedValueOnce([]);
    vi.mocked(cancelNamespaceRequest).mockResolvedValueOnce({} as never);
    useStore.setState({
      whoami: { ...whoami, namespaces: ["code-x"] },
      myNamespaces: [repo],
      identity: { org: "dev", namespace: "code-x", agent: "loom-ui" },
    });
    render(
      <>
        <NamespacePicker />
        <ToastViewport />
      </>,
    );
    fireEvent.click(screen.getByRole("button", { name: /code-x/ }));
    const withdraw = await screen.findByRole("button", { name: /^pending maintainer$/ });
    // A reader's own row reads in the repository's words too.
    expect(screen.getByLabelText("You're a reader")).toBeInTheDocument();
    await userEvent.setup().hover(withdraw);
    await waitFor(() =>
      expect(withdraw).toHaveAccessibleDescription(
        "maintainer request awaiting maintainer approval — click to withdraw",
      ),
    );
    fireEvent.click(withdraw);
    await waitFor(() =>
      expect(confirmAction).toHaveBeenCalledWith({
        title: "Withdraw your maintainer request on code-x?",
        message: "Keeps your current access; the request just leaves the maintainer queue.",
        confirmLabel: "Withdraw",
      }),
    );
    expect(await screen.findByText("Withdrew maintainer request")).toBeInTheDocument();
  });

  it("labels a token's claim, a request and a repository's roles in words", async () => {
    const rows: MyNamespaceEntry[] = [
      { ...pending, namespace: "team", role: "jwt", pending_role: null, status: "active" },
      { ...pending, namespace: "ops", role: "jwt", token_role: "writer", pending_role: null, status: "active" },
      { ...pending, namespace: "requested", role: "admin", pending_role: null, status: "pending" },
      { ...pending, namespace: "owned", role: "admin", pending_role: null, status: "active" },
      { ...pending, namespace: "code-x", kind: "code", role: "admin", pending_role: null, status: "active" },
      { ...pending, namespace: "code-ask", kind: "code", role: "admin", pending_role: null, status: "pending" },
    ];
    vi.mocked(listMine).mockResolvedValueOnce(rows);
    useStore.setState({ myNamespaces: rows });
    render(<NamespacePicker />);
    fireEvent.click(screen.getByRole("button", { name: /team/ }));
    expect(await screen.findByLabelText("Your token's access")).toBeInTheDocument();
    // The role the token holds there, where the server names one.
    expect(await screen.findByLabelText("Your token's access: writer")).toBeInTheDocument();
    // A request with no grant beside it gives no access: its row names the request.
    expect(await screen.findByLabelText("Your admin request")).toBeInTheDocument();
    expect(await screen.findByLabelText("You're an admin")).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: /Repositories/ }));
    expect(await screen.findByLabelText("You're a maintainer")).toBeInTheDocument();
    expect(await screen.findByLabelText("Your maintainer request")).toBeInTheDocument();
  });

  it("keeps the withdraw's read over the panel's first read that fails after it", async () => {
    let fail: (e: Error) => void = () => {};
    vi.mocked(listMine)
      .mockReturnValueOnce(
        new Promise((_, reject) => {
          fail = reject;
        }),
      )
      .mockResolvedValueOnce([]);
    vi.mocked(cancelNamespaceRequest).mockResolvedValueOnce({} as never);
    await withdraw();
    await waitFor(() => expect(screen.queryByRole("button", { name: /^pending writer$/ })).toBeNull());
    await act(async () => fail(new Error("down")));
    expect(screen.queryByRole("button", { name: /^pending writer$/ })).toBeNull();
  });
});
