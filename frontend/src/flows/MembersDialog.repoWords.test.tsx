/** On a repository the members dialog names a viewer a reader and an admin a maintainer in
 *  every line: a member's role and its icon, a request, a role change and a withdrawal. */
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor, within } from "../test/rtl";
import { MembersDialog } from "./MembersDialog";
import { useStore } from "../lib/state";
import * as api from "../api";

const confirm = vi.hoisted(() => vi.fn(async (_opts: { title: string; message?: string }) => true));
vi.mock("../components/ConfirmDialog", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/ConfirmDialog")>()),
  confirmAction: confirm,
}));

const toast = vi.hoisted(() => vi.fn());
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast,
}));

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listGrants: vi.fn(),
  createGrant: vi.fn(async () => ({})),
  cancelNamespaceRequest: vi.fn(async () => ({})),
  listMine: vi.fn(async () => []),
  isAuthDisabled: vi.fn(() => false),
}));

const at = "2026-09-17T14:50:28Z";
const row = (subject: string, role: string, extra: object = {}) => ({
  subject,
  role,
  status: "active",
  granted_at: at,
  granted_by: "ann",
  ...extra,
});

const signIn = (subject: string, roles: string[]) =>
  useStore.setState({ whoami: { authenticated: true, subject, org: "dev", roles } });

const dialog = () => <MembersDialog open onOpenChange={() => {}} org="dev" namespace="code-api" kind="code" />;

beforeEach(() => {
  vi.clearAllMocks();
});

describe("MembersDialog on a repository", () => {
  it("words a member's role, its icon, a request and a role change as reader and maintainer", async () => {
    signIn("ann", ["ADMIN"]);
    vi.mocked(api.listGrants).mockResolvedValue({
      // A request for more rewrites dan's row as his own, from the time he asked.
      rows: [
        row("bob", "viewer"),
        row("dan", "viewer", { pending_role: "admin", granted_by: "dan", pending_since: at }),
      ],
    } as never);
    const user = userEvent.setup();
    render(dialog());
    const bob = (await screen.findByText("bob")).closest("li") as HTMLElement;
    expect(within(bob).getByLabelText("Reader")).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toHaveTextContent(/currently reader · requesting maintainer ·/);
    // dan's request card comes first; dan is listed as a member too, a reader meanwhile.
    const [asking, member] = screen.getAllByText("dan").map((e) => e.closest("li") as HTMLElement);
    expect(within(asking).getByLabelText("Maintainer")).toBeInTheDocument();
    expect(within(member).getByLabelText("Reader")).toBeInTheDocument();
    expect(member).toHaveTextContent(/Asked for maintainer/);
    expect(member).not.toHaveTextContent(/Granted/);
    expect(screen.getByRole("dialog")).toHaveTextContent("Readers (2)");
    await user.click(screen.getByLabelText("Role for bob"));
    // Click UI's Select items carry no option role; the item is its label.
    await user.click(await screen.findByText("Maintainer"));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("bob → maintainer", "ok"));
    expect(api.createGrant).toHaveBeenCalledWith({ org: "dev", namespace: "code-api" }, "bob", "admin", {
      replace: true,
    });
  });

  it("names the admin who changed a member's role while their request waits", async () => {
    signIn("ann", ["ADMIN"]);
    vi.mocked(api.listGrants).mockResolvedValue({
      // ann set fay's role after fay asked to maintain: the row is ann's grant, and the request stands.
      rows: [row("fay", "viewer", { pending_role: "admin", granted_by: "ann", pending_since: at })],
    } as never);
    render(dialog());
    const [, member] = (await screen.findAllByText("fay")).map((e) => e.closest("li") as HTMLElement);
    expect(member).toHaveTextContent(/Granted .* by ann · asked for maintainer/);
  });

  it("words a reader's view of a maintainer, and the withdrawal of their own request", async () => {
    signIn("eve", []);
    vi.mocked(api.listGrants).mockResolvedValue({
      rows: [row("carol", "admin"), row("eve", "viewer", { pending_role: "admin", granted_by: "eve" })],
    } as never);
    const user = userEvent.setup();
    render(dialog());
    const carol = (await screen.findByText("carol")).closest("li") as HTMLElement;
    expect(within(carol).getByText("maintainer")).toBeInTheDocument();
    expect(within(carol).getByLabelText("Maintainer")).toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "Withdraw" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Withdrew maintainer request", "ok"));
    expect(confirm.mock.calls[0][0].title).toMatch(/^Withdraw your maintainer request on /);
    expect(confirm.mock.calls[0][0].message).toBe(
      "Keeps your current access; the request just leaves the maintainer queue.",
    );
  });
});
