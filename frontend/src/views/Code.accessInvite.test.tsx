/**
 * The Access tab adds a person through grants.invite, and names the subject the server
 * granted, which may be another spelling than the one typed; any other principal goes
 * through grants.create.
 */
import userEvent from "@testing-library/user-event";
import { cleanup, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { toast } from "../components/Toast";
import * as api from "../api";
import * as invites from "../api/invites";
import { useStore } from "../lib/state";
import { AccessTab } from "./Code";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listGrants: vi.fn(async () => ({ rows: [{ subject: "alice", role: "admin", status: "active" }] })),
  getNamespace: async () => ({ namespace: "code-app", join_policy: "approval" }),
  createGrant: vi.fn(async () => ({})),
}));
vi.mock("../api/invites", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/invites")>()),
  invite: vi.fn(),
  listInvites: vi.fn(async () => ({ rows: [], truncated: false })),
  cancelInvite: vi.fn(async () => ({ cancelled: true })),
}));
vi.mock("../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/sharedReads")>()),
  sharedIndexStatus: async () => ({ org_readable: false }),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

beforeEach(() => {
  vi.mocked(invites.invite).mockReset();
  vi.mocked(toast).mockClear();
  useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev", roles: ["ADMIN"] } });
});
afterEach(() => cleanup());

it("names the handle the server granted, not what was typed", async () => {
  vi.mocked(invites.invite).mockResolvedValue({
    outcome: "granted",
    role: "viewer",
    subject: "robin",
    invite_id: "",
    link_path: "",
    url: "",
    expires_at: null,
    emailed: false,
  });
  const user = userEvent.setup();
  render(<AccessTab id={{ org: "dev", namespace: "code-app" }} />);
  const field = await screen.findByRole("textbox", { name: "Login handle or email of the reader to add" });
  await waitFor(() => expect(field).toBeEnabled());
  await user.type(field, "Robin{Enter}");
  await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.stringMatching(/^robin is now a /), "ok"));
  expect(invites.invite).toHaveBeenCalledWith({ org: "dev", namespace: "code-app" }, "Robin", expect.any(String));
});

it("says a person granted by email was emailed", async () => {
  vi.mocked(invites.invite).mockResolvedValue({
    outcome: "granted",
    role: "viewer",
    subject: "robin",
    invite_id: "",
    link_path: "",
    url: "",
    expires_at: null,
    emailed: true,
  });
  const user = userEvent.setup();
  render(<AccessTab id={{ org: "dev", namespace: "code-app" }} />);
  const field = await screen.findByRole("textbox", { name: "Login handle or email of the reader to add" });
  await waitFor(() => expect(field).toBeEnabled());
  await user.type(field, "robin@example.com{Enter}");
  await waitFor(() =>
    expect(toast).toHaveBeenCalledWith(expect.stringMatching(/^robin is now a .*, and was emailed$/), "ok"),
  );
});

it("adds a service account through grants.create, not grants.invite", async () => {
  const user = userEvent.setup();
  render(<AccessTab id={{ org: "dev", namespace: "code-app" }} />);
  const field = await screen.findByRole("textbox", { name: "Login handle or email of the reader to add" });
  await waitFor(() => expect(field).toBeEnabled());
  await user.type(field, "sa:ci-bot{Enter}");
  await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.stringMatching(/^sa:ci-bot is now a /), "ok"));
  expect(api.createGrant).toHaveBeenCalledWith({ org: "dev", namespace: "code-app" }, "sa:ci-bot", expect.any(String));
  expect(invites.invite).not.toHaveBeenCalled();
});

const invited = {
  outcome: "invited" as const,
  role: "viewer" as const,
  subject: "",
  invite_id: "abc",
  link_path: "/spaces#invite=s3cret&org=dev&namespace=code-app",
  url: "",
  expires_at: "2026-12-11T12:00:00Z",
  emailed: false,
};

it("makes one invitation for a submit while one is in flight", async () => {
  let answer: (v: typeof invited) => void = () => {};
  vi.mocked(invites.invite).mockImplementation(() => new Promise((r) => (answer = r)));
  const user = userEvent.setup();
  render(<AccessTab id={{ org: "dev", namespace: "code-app" }} />);
  const field = await screen.findByRole("textbox", { name: "Login handle or email of the reader to add" });
  await waitFor(() => expect(field).toBeEnabled());
  await user.type(field, "pat@example.com{Enter}");
  await user.type(field, "{Enter}");
  answer(invited);
  await screen.findByText(/verified pat@example\.com/);
  expect(invites.invite).toHaveBeenCalledTimes(1);
});

it("takes the link down once its invitation is cancelled from the list", async () => {
  vi.mocked(invites.invite).mockResolvedValue(invited);
  vi.mocked(invites.listInvites).mockResolvedValue({
    rows: [
      {
        invite_id: "abc",
        email: "pat@example.com",
        role: "viewer" as const,
        created_by: "ann",
        created_at: "2026-12-04T12:00:00Z",
        expires_at: "2026-12-11T12:00:00Z",
        stopped: false,
      },
    ],
    truncated: false,
  });
  const user = userEvent.setup();
  render(<AccessTab id={{ org: "dev", namespace: "code-app" }} />);
  const field = await screen.findByRole("textbox", { name: "Login handle or email of the reader to add" });
  await waitFor(() => expect(field).toBeEnabled());
  await user.type(field, "pat@example.com{Enter}");
  await screen.findByText(/No account in this org has verified pat@example\.com/);
  // The open list names the role as the repository does.
  expect(await screen.findByText(/^reader, by ann, until /)).toBeInTheDocument();
  await user.click(await screen.findByRole("button", { name: "Cancel the invitation to pat@example.com" }));
  await waitFor(() => expect(screen.queryByText(/No account in this org has verified/)).toBeNull());
});

it("keeps an earlier link on screen through another invitation and a grant", async () => {
  vi.mocked(invites.invite)
    .mockResolvedValueOnce(invited)
    .mockResolvedValueOnce({ ...invited, invite_id: "def" })
    .mockResolvedValueOnce({ ...invited, outcome: "granted", subject: "robin", invite_id: "", expires_at: null });
  const user = userEvent.setup();
  render(<AccessTab id={{ org: "dev", namespace: "code-app" }} />);
  const field = await screen.findByRole("textbox", { name: "Login handle or email of the reader to add" });
  await waitFor(() => expect(field).toBeEnabled());
  // The region is there, empty, before the first link, so the first is announced too.
  const region = screen.getByRole("status", { name: "Invitation links" });
  expect(region).toBeEmptyDOMElement();
  await user.type(field, "pat@example.com{Enter}");
  await screen.findByText(/verified pat@example\.com/);
  await user.type(field, "sam@example.com{Enter}");
  await screen.findByText(/verified sam@example\.com/);
  await user.type(field, "Robin{Enter}");
  await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.stringMatching(/^robin is now a /), "ok"));
  expect(region).toHaveTextContent(/verified pat@example\.com/);
  expect(region).toHaveTextContent(/verified sam@example\.com/);
});
