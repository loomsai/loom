import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../api";
import * as invites from "../api/invites";
import { toast } from "../components/Toast";
import { useStore } from "../lib/state";
import { MembersDialog } from "./MembersDialog";

// A person is added through grants.invite: an account is granted at once; any other email
// gets a link the dialog shows to copy and lists as open. A service account goes through
// grants.create as typed.

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listGrants: vi.fn(async () => ({ rows: [] })),
  createGrant: vi.fn(async () => ({})),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));
vi.mock("../api/invites", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/invites")>()),
  invite: vi.fn(),
  listInvites: vi.fn(async () => ({ rows: [], truncated: false })),
  cancelInvite: vi.fn(async () => ({ cancelled: true })),
}));

const invited = {
  outcome: "invited" as const,
  role: "writer" as const,
  subject: "",
  invite_id: "abc",
  link_path: "/spaces#invite=s3cret&org=dev&namespace=team",
  url: "https://loom.example.com/spaces#invite=s3cret&org=dev&namespace=team",
  expires_at: "2026-12-11T12:00:00Z",
  emailed: true,
};
const granted = { ...invited, outcome: "granted" as const, invite_id: "", link_path: "", url: "", emailed: false };

beforeEach(() => {
  vi.mocked(api.createGrant).mockClear();
  vi.mocked(toast).mockClear();
  vi.mocked(invites.invite).mockReset();
  vi.mocked(invites.listInvites).mockReset().mockResolvedValue({ rows: [], truncated: false });
  useStore.setState({ whoami: { authenticated: true, subject: "ann", org: "dev", roles: ["ADMIN"] } });
});
afterEach(() => cleanup());

async function add(subject: string) {
  const user = userEvent.setup();
  render(<MembersDialog open onOpenChange={() => {}} org="dev" namespace="team" kind="memory" />);
  await user.click((await screen.findAllByRole("button", { name: /Add member/ }))[0]);
  await user.type(await screen.findByRole("textbox", { name: /member to add/ }), `${subject}{Enter}`);
}

describe("MembersDialog invites a person", () => {
  it("shows an email's invitation link and lists it as open", async () => {
    vi.mocked(invites.invite).mockResolvedValue(invited);
    vi.mocked(invites.listInvites)
      .mockResolvedValueOnce({ rows: [], truncated: false })
      .mockResolvedValue({
        rows: [
          {
            invite_id: "abc",
            email: "pat@example.com",
            role: "writer",
            created_by: "ann",
            created_at: "2026-12-04T12:00:00Z",
            expires_at: "2026-12-11T12:00:00Z",
            stopped: false,
          },
        ],
        truncated: false,
      });
    await add("pat@example.com");
    expect(invites.invite).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "pat@example.com", "writer");
    const notice = await screen.findByText(/Emailed an invitation to pat@example\.com\./);
    const status = notice.closest('[role="status"]') as HTMLElement;
    expect(within(status).getByText(invited.url)).toBeInTheDocument();
    const open = await screen.findByRole("region", { name: "Open invitations" });
    expect(open).toHaveTextContent("pat@example.com");
    expect(api.createGrant).not.toHaveBeenCalled();
  });

  it("takes the link down once its invitation is cancelled from the list", async () => {
    vi.mocked(invites.invite).mockResolvedValue(invited);
    vi.mocked(invites.listInvites).mockResolvedValue({
      rows: [
        {
          invite_id: "abc",
          email: "pat@example.com",
          role: "writer" as const,
          created_by: "ann",
          created_at: "2026-12-04T12:00:00Z",
          expires_at: "2026-12-11T12:00:00Z",
          stopped: false,
        },
      ],
      truncated: false,
    });
    await add("pat@example.com");
    await screen.findByText(/Emailed an invitation to pat@example\.com/);
    await userEvent
      .setup()
      .click(await screen.findByRole("button", { name: "Cancel the invitation to pat@example.com" }));
    await waitFor(() => expect(screen.queryByText(/send them this link/)).toBeNull());
  });

  it("keeps every link made on screen through another invitation and a grant", async () => {
    vi.mocked(invites.invite)
      .mockResolvedValueOnce(invited)
      .mockResolvedValueOnce({ ...invited, invite_id: "def", emailed: false })
      .mockResolvedValueOnce({ ...granted, subject: "robin" });
    const user = userEvent.setup();
    render(<MembersDialog open onOpenChange={() => {}} org="dev" namespace="team" kind="memory" />);
    // The region is there, empty, before the first link, so the first is announced too.
    const region = await screen.findByRole("status", { name: "Invitation links" });
    expect(region).toBeEmptyDOMElement();
    // Not atomic: an added link is read alone, not every link again.
    expect(region).toHaveAttribute("aria-atomic", "false");
    await user.click((await screen.findAllByRole("button", { name: /Add member/ }))[0]);
    const field = await screen.findByRole("textbox", { name: /member to add/ });
    await user.type(field, "pat@example.com{Enter}");
    await screen.findByText(/Emailed an invitation to pat@example\.com/);
    await user.type(field, "sam@example.com{Enter}");
    await screen.findByText(/verified sam@example\.com/);
    await user.type(field, "robin{Enter}");
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Added robin as writer", "ok"));
    // The same region holds every link: it stayed mounted, so each one added is announced.
    expect(within(region).getByText(/Emailed an invitation to pat@example\.com/)).toBeInTheDocument();
    expect(within(region).getByText(/verified sam@example\.com/)).toBeInTheDocument();
    expect(within(region).getByRole("button", { name: "Copy link for pat@example.com" })).toBeInTheDocument();
    expect(within(region).getByRole("button", { name: "Copy link for sam@example.com" })).toBeInTheDocument();
  });

  it("grants an account's handle at once, under the subject the server names", async () => {
    vi.mocked(invites.invite).mockResolvedValue({ ...granted, subject: "robin" });
    await add("Robin");
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Added robin as writer", "ok"));
    expect(invites.invite).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/send them this link/)).toBeNull();
    expect(screen.queryByRole("textbox", { name: /member to add/ })).toBeNull();
  });

  it("says a person granted by email was emailed", async () => {
    vi.mocked(invites.invite).mockResolvedValue({ ...granted, subject: "robin", emailed: true });
    await add("robin@example.com");
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Added robin as writer, and emailed them", "ok"));
  });

  it("makes one invitation for an Enter pressed again while it is in flight", async () => {
    let answer: (v: typeof invited) => void = () => {};
    vi.mocked(invites.invite).mockImplementation(() => new Promise((r) => (answer = r)));
    const user = userEvent.setup();
    render(<MembersDialog open onOpenChange={() => {}} org="dev" namespace="team" kind="memory" />);
    await user.click((await screen.findAllByRole("button", { name: /Add member/ }))[0]);
    const field = await screen.findByRole("textbox", { name: /member to add/ });
    await user.type(field, "pat@example.com{Enter}");
    await user.type(field, "{Enter}");
    answer(invited);
    await screen.findByText(/Emailed an invitation/);
    expect(invites.invite).toHaveBeenCalledTimes(1);
  });

  it("shows a link only on the namespace it was made for, and still after Cancel", async () => {
    vi.mocked(invites.invite).mockResolvedValue(invited);
    const user = userEvent.setup();
    const dialog = (namespace: string) => (
      <MembersDialog open onOpenChange={() => {}} org="dev" namespace={namespace} kind="memory" />
    );
    const { rerender } = render(dialog("team"));
    await user.click((await screen.findAllByRole("button", { name: /Add member/ }))[0]);
    await user.type(await screen.findByRole("textbox", { name: /member to add/ }), "pat@example.com{Enter}");
    const link = /Emailed an invitation to pat@example\.com/;
    await screen.findByText(link);
    rerender(dialog("other"));
    expect(screen.queryByText(link)).toBeNull();
    rerender(dialog("team"));
    expect(screen.getByText(link)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByText(link)).toBeInTheDocument();
  });

  it("lists no other namespace's open invitations while its own are read", async () => {
    const row = {
      invite_id: "abc",
      email: "pat@example.com",
      role: "writer" as const,
      created_by: "ann",
      created_at: "2026-12-04T12:00:00Z",
      expires_at: "2026-12-11T12:00:00Z",
      stopped: false,
    };
    vi.mocked(invites.listInvites).mockImplementation((scope) =>
      scope.namespace === "team" ? Promise.resolve({ rows: [row], truncated: false }) : new Promise(() => {}),
    );
    const dialog = (namespace: string) => (
      <MembersDialog open onOpenChange={() => {}} org="dev" namespace={namespace} kind="memory" />
    );
    const { rerender } = render(dialog("team"));
    expect(await screen.findByRole("region", { name: "Open invitations" })).toHaveTextContent("pat@example.com");
    rerender(dialog("other"));
    expect(screen.queryByText("pat@example.com")).toBeNull();
  });

  it("names a repository's roles as it does: reader and maintainer", async () => {
    vi.mocked(invites.invite).mockResolvedValue({ ...granted, role: "viewer", subject: "robin" });
    vi.mocked(invites.listInvites).mockResolvedValue({
      rows: [
        {
          invite_id: "abc",
          email: "pat@example.com",
          role: "admin",
          created_by: "ann",
          created_at: "2026-12-04T12:00:00Z",
          expires_at: "2026-12-11T12:00:00Z",
          stopped: false,
        },
      ],
      truncated: false,
    });
    const user = userEvent.setup();
    render(<MembersDialog open onOpenChange={() => {}} org="dev" namespace="code-api" kind="code" />);
    expect(await screen.findByText(/^maintainer, by ann, until /)).toBeInTheDocument();
    await user.click((await screen.findAllByRole("button", { name: /Add reader/ }))[0]);
    await user.type(await screen.findByRole("textbox", { name: /reader to add/ }), "robin{Enter}");
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Added robin as reader", "ok"));
    // A service account goes through grants.create, its toast worded the same way.
    await user.click((await screen.findAllByRole("button", { name: /Add reader/ }))[0]);
    await user.type(await screen.findByRole("textbox", { name: /reader to add/ }), "sa:triage{Enter}");
    await waitFor(() =>
      expect(api.createGrant).toHaveBeenCalledWith({ org: "dev", namespace: "code-api" }, "sa:triage", "viewer"),
    );
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Added Triage bot as reader", "ok"));
  });

  it("grants a service account through grants.create, as typed", async () => {
    await add("sa:triage");
    await waitFor(() =>
      expect(api.createGrant).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "sa:triage", "writer"),
    );
    expect(invites.invite).not.toHaveBeenCalled();
  });
});
