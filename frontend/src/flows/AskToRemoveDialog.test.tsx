/**
 * Ask to remove…: a reader of a meeting, a thread or a decision from one asks the
 * namespace's admins to remove it, or their words in it. The dialog's copy, the body it
 * sends, the toast that links to Reports you filed, and the one line for an item the
 * caller cannot read.
 */
import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { requestRemoval } from "../api/reports";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { AskToRemoveButton } from "./AskToRemoveButton";
import { AskToRemoveDialog } from "./AskToRemoveDialog";

vi.mock("../api/reports", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/reports")>()),
  requestRemoval: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listMine: vi.fn(async () => []),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const PLACE = { org: "acme", namespace: "team" };
const person: WhoAmI = {
  authenticated: true,
  subject: "ana@acme.com",
  org: "acme",
  roles: ["USER"],
  namespaces: ["team"],
};
const member = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

beforeEach(() => {
  resetNamespaceRoleCache();
  vi.mocked(requestRemoval).mockReset();
  vi.mocked(toast).mockReset();
  vi.mocked(requestRemoval).mockResolvedValue({ report_id: "rep-1", state: "open" });
  window.history.replaceState(null, "", "/knowledge");
  act(() => {
    useStore.setState({
      identity: { ...PLACE, agent: "loom-ui" },
      whoami: person,
      myNamespaces: [member("viewer")],
    });
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null });
});

describe("Ask to remove…", () => {
  // Fails when the copy changes, the body names another field, or a note nobody typed is sent.
  it("asks for the person's words by default and sends what was chosen", async () => {
    const onClose = vi.fn();
    const { container } = render(
      <AskToRemoveDialog place={PLACE} target={{ source_uri: "zoom://acme/abc" }} noun="meeting" onClose={onClose} />,
    );
    const dialog = screen.getByRole("dialog", { name: "Ask a namespace admin to remove this" });
    expect(
      within(dialog).getByText("Your request goes to this namespace's admins with your name and email."),
    ).toBeInTheDocument();
    expect(within(dialog).getByRole("radio", { name: "Remove my words from Loom" })).toBeChecked();
    expect(within(dialog).getByRole("radio", { name: "Keep this meeting out of Loom" })).not.toBeChecked();
    expect(await axeViolations(container)).toEqual([]);
    await userEvent.click(within(dialog).getByRole("button", { name: "Send request" }));
    await waitFor(() => expect(requestRemoval).toHaveBeenCalledTimes(1));
    expect(requestRemoval).toHaveBeenCalledWith(PLACE, {
      target: { source_uri: "zoom://acme/abc" },
      remove_what: "my_words",
    });
    expect(onClose).toHaveBeenCalled();
  });

  // Fails when the thread's choice says meeting, or the note and the choice are not sent.
  it("sends the item choice and the note for a thread", async () => {
    render(<AskToRemoveDialog place={PLACE} target={{ memory_id: "m-9" }} noun="thread" onClose={vi.fn()} />);
    await userEvent.click(screen.getByRole("radio", { name: "Keep this thread out of Loom" }));
    await userEvent.type(screen.getByLabelText("Note (optional)"), "The merger part.");
    await userEvent.click(screen.getByRole("button", { name: "Send request" }));
    await waitFor(() =>
      expect(requestRemoval).toHaveBeenCalledWith(PLACE, {
        target: { memory_id: "m-9" },
        remove_what: "item",
        note: "The merger part.",
      }),
    );
  });

  // Fails when the toast leaves on its own clock, or its action opens anything but the
  // Reports tab filtered to the person's own reports.
  it("says where to follow the request, and opens it", async () => {
    render(
      <AskToRemoveDialog place={PLACE} target={{ source_uri: "zoom://acme/abc" }} noun="meeting" onClose={vi.fn()} />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Send request" }));
    await waitFor(() => expect(toast).toHaveBeenCalledTimes(1));
    const [message, kind, opts] = vi.mocked(toast).mock.calls[0];
    expect(message).toBe("Request sent. You'll see what happens under Reports you filed.");
    expect(kind).toBe("ok");
    expect(opts?.stays).toBe(true);
    expect(opts?.action?.label).toBe("Open Reports you filed");
    act(() => opts?.action?.run());
    expect(window.location.pathname).toContain("/admin/review_queue");
    const query = new URLSearchParams(window.location.search);
    expect([query.get("tab"), query.get("filed")]).toEqual(["reports", "me"]);
  });

  // Fails when an item the caller cannot read is told apart from a missing one, or the
  // dialog closes as if the request were sent.
  it("says one line for an item that cannot be read", async () => {
    vi.mocked(requestRemoval).mockRejectedValue(
      new ApiError({ status: 404, code: "RESOURCE_NOT_FOUND", message: "not found", detail: {} }),
    );
    const onClose = vi.fn();
    render(
      <AskToRemoveDialog place={PLACE} target={{ source_uri: "zoom://acme/abc" }} noun="meeting" onClose={onClose} />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Send request" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This item can't be read any more, so nothing was sent.",
    );
    expect(onClose).not.toHaveBeenCalled();
  });

  // Fails when a viewer, who may ask, finds the button unavailable.
  it("is offered to a viewer", async () => {
    render(<AskToRemoveButton place={PLACE} target={{ source_uri: "zoom://acme/abc" }} noun="meeting" />);
    const button = await screen.findByRole("button", { name: "Ask to remove…" });
    await waitFor(() => expect(button).toBeEnabled());
    await userEvent.click(button);
    expect(await screen.findByRole("dialog", { name: "Ask a namespace admin to remove this" })).toBeInTheDocument();
  });
});
