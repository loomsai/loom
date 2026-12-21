import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cancelInvite, isPersonSpelling, listInvites } from "../api/invites";
import { ApiError } from "../lib/errors";
import { repoRoleWord } from "../lib/namespace";
import { InviteLinks, OpenInvitations } from "./Invitations";
import { toast } from "./Toast";

vi.mock("../api/invites", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/invites")>();
  return { ...actual, listInvites: vi.fn(), cancelInvite: vi.fn(async () => ({ cancelled: true })) };
});
vi.mock("./Toast", () => ({ toast: vi.fn(), toastError: vi.fn() }));
afterEach(() => cleanup());

// A memory namespace names its roles as they are.
const same = (role: string) => role;

const sent = {
  outcome: "invited" as const,
  role: "writer" as const,
  subject: "",
  invite_id: "abc",
  link_path: "/spaces#invite=s3cret&org=dev&namespace=team",
  url: "",
  expires_at: "2026-12-11T12:00:00Z",
  emailed: false,
};

describe("InviteLinks", () => {
  it("hands over the link on this page's address when the server knows none", () => {
    render(<InviteLinks links={[{ email: "pat@example.com", result: sent }]} />);
    expect(screen.getByRole("status")).toHaveTextContent("No account in this org has verified pat@example.com.");
    expect(
      screen.getByText(`${window.location.origin}/spaces#invite=s3cret&org=dev&namespace=team`),
    ).toBeInTheDocument();
  });

  it("says it was emailed, and still shows the server's link", () => {
    render(
      <InviteLinks
        links={[
          { email: "pat@example.com", result: { ...sent, emailed: true, url: "https://loom.example.com/spaces#x" } },
        ]}
      />,
    );
    expect(screen.getByRole("status")).toHaveTextContent("Emailed an invitation to pat@example.com.");
    expect(screen.getByText("https://loom.example.com/spaces#x")).toBeInTheDocument();
  });

  it("says until when the link works, in UTC", () => {
    render(<InviteLinks links={[{ email: "pat@example.com", result: sent }]} />);
    expect(screen.getByText(/^It works once, until Dec 11, 2026, 12:00 UTC:/)).toBeInTheDocument();
  });

  it("keeps Copy link in the link's row, not placed over the dialog", () => {
    render(<InviteLinks links={[{ email: "pat@example.com", result: sent }]} />);
    expect(screen.getByRole("button", { name: /Copy link/ })).not.toHaveClass("absolute");
  });
});

const open = {
  invite_id: "abc",
  email: "pat@example.com",
  role: "writer" as const,
  created_by: "ann",
  created_at: "2026-12-04T12:00:00Z",
  expires_at: "2026-12-11T12:00:00Z",
  stopped: false,
};

describe("OpenInvitations", () => {
  it("marks a link that admits nobody now, and still cancels it", async () => {
    vi.mocked(listInvites).mockResolvedValue({ rows: [{ ...open, stopped: true }], truncated: false });
    render(
      <OpenInvitations
        onClosed={() => {}}
        scope={{ org: "dev", namespace: "team" }}
        version={0}
        onJoined={() => {}}
        roleWord={same}
      />,
    );
    expect(await screen.findByText("stopped: made by ann, and admits nobody now")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Cancel the invitation to pat@example.com" })).toBeEnabled();
  });

  it("names a role as its surface does", async () => {
    vi.mocked(listInvites).mockResolvedValue({ rows: [{ ...open, role: "admin" }], truncated: false });
    render(
      <OpenInvitations
        onClosed={() => {}}
        scope={{ org: "dev", namespace: "code-app" }}
        version={0}
        onJoined={() => {}}
        roleWord={repoRoleWord}
      />,
    );
    // In UTC, with its zone, as the dialog's other times are.
    expect(await screen.findByText("maintainer, by ann, until Dec 11, 2026, 12:00 UTC")).toBeInTheDocument();
  });

  it("lists the open invitations and cancels one", async () => {
    vi.mocked(listInvites).mockResolvedValue({ rows: [open], truncated: false });
    const user = userEvent.setup();
    render(
      <OpenInvitations
        onClosed={() => {}}
        scope={{ org: "dev", namespace: "team" }}
        version={0}
        onJoined={() => {}}
        roleWord={same}
      />,
    );
    await user.click(await screen.findByRole("button", { name: "Cancel the invitation to pat@example.com" }));
    expect(cancelInvite).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "abc");
    await waitFor(() => expect(screen.queryByRole("region", { name: "Open invitations" })).toBeNull());
  });

  it("keeps a cancelled invitation off the list when a read begun before the cancel lands after it", async () => {
    let answer: (v: { rows: (typeof open)[]; truncated: boolean }) => void = () => {};
    vi.mocked(listInvites)
      .mockResolvedValueOnce({ rows: [open], truncated: false })
      .mockImplementationOnce(() => new Promise((r) => (answer = r)));
    const scope = { org: "dev", namespace: "team" };
    const user = userEvent.setup();
    const { rerender } = render(
      <OpenInvitations onClosed={() => {}} scope={scope} version={0} onJoined={() => {}} roleWord={same} />,
    );
    const cancel = await screen.findByRole("button", { name: "Cancel the invitation to pat@example.com" });
    rerender(<OpenInvitations onClosed={() => {}} scope={scope} version={1} onJoined={() => {}} roleWord={same} />);
    await user.click(cancel);
    await waitFor(() => expect(screen.queryByRole("region", { name: "Open invitations" })).toBeNull());
    answer({ rows: [open, { ...open, invite_id: "def", email: "lee@example.com" }], truncated: false });
    expect(await screen.findByText("lee@example.com")).toBeInTheDocument();
    expect(screen.queryByText("pat@example.com")).toBeNull();
  });

  it("says a link used meanwhile was not cancelled, and reads the members again", async () => {
    vi.mocked(listInvites).mockResolvedValue({ rows: [{ ...open, created_by: "user:42" }], truncated: false });
    vi.mocked(cancelInvite).mockResolvedValueOnce({ cancelled: false });
    const onJoined = vi.fn();
    const user = userEvent.setup();
    render(
      <OpenInvitations
        onClosed={() => {}}
        scope={{ org: "dev", namespace: "team" }}
        version={0}
        onJoined={onJoined}
        roleWord={same}
      />,
    );
    expect(await screen.findByText(/by user 42,/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Cancel the invitation to pat@example.com" }));
    await waitFor(() => expect(onJoined).toHaveBeenCalledTimes(1));
    expect(toast).toHaveBeenCalledWith(
      "The invitation to pat@example.com was already used, cancelled or expired",
      "info",
    );
  });

  it("says a failed read failed, not that there are none, and reads again on Retry", async () => {
    vi.mocked(listInvites)
      .mockRejectedValueOnce(new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "grants unreadable" }))
      .mockResolvedValueOnce({ rows: [{ ...open, email: "lee@example.com" }], truncated: false });
    const user = userEvent.setup();
    render(
      <OpenInvitations
        onClosed={() => {}}
        scope={{ org: "dev", namespace: "team" }}
        version={0}
        onJoined={() => {}}
        roleWord={same}
      />,
    );
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't load the invitations: grants unreadable");
    await user.click(screen.getByRole("button", { name: "Retry loading the invitations" }));
    expect(await screen.findByText("lee@example.com")).toBeInTheDocument();
  });

  it("says a failed re-read failed while it still lists the last read", async () => {
    vi.mocked(listInvites)
      .mockResolvedValueOnce({ rows: [open], truncated: false })
      .mockRejectedValueOnce(new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "grants unreadable" }));
    const scope = { org: "dev", namespace: "team" };
    const { rerender } = render(
      <OpenInvitations onClosed={() => {}} scope={scope} version={0} onJoined={() => {}} roleWord={same} />,
    );
    expect(await screen.findByText("pat@example.com")).toBeInTheDocument();
    rerender(<OpenInvitations onClosed={() => {}} scope={scope} version={1} onJoined={() => {}} roleWord={same} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't refresh the invitations: grants unreadable");
    expect(screen.getByText("pat@example.com")).toBeInTheDocument();
  });

  it.each([
    ["some", [open]],
    ["none", []],
  ])("says when the server read only the newest invitations, with %s left to show", async (_, rows) => {
    vi.mocked(listInvites).mockResolvedValue({ rows, truncated: true });
    render(
      <OpenInvitations
        onClosed={() => {}}
        scope={{ org: "dev", namespace: "team" }}
        version={0}
        onJoined={() => {}}
        roleWord={same}
      />,
    );
    expect(await screen.findByText("Only the newest 200 invitations were read.")).toBeInTheDocument();
  });
});

describe("isPersonSpelling", () => {
  it("tells a person from a principal", () => {
    // As the server's has_aliases (the whole spelling) and is_reserved_subject (after the last `/`).
    for (const s of ["robin", "pat@example.com", "Pat", "acme/sa:bot"]) expect(isPersonSpelling(s)).toBe(true);
    for (const s of [
      "sa:bot",
      "group:eng",
      "user:42",
      "agent:x",
      "everyone",
      "Everyone",
      "*",
      "acme/user:1",
      "user:4/x",
    ])
      expect(isPersonSpelling(s)).toBe(false);
  });
});
