import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, WhoAmI } from "../api";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { axeViolations } from "../test/axe";
import { MemoryInspector } from "./MemoryInspector";

// A memory that names a PR or issue as unfinished after it merged or closed shows the
// event, and Still true, Edit and Delete beside it. Still true is a person's attestation:
// it never revokes, and it is offered only where the server takes it from this page.

const MERGED = { ref: "#4127", kind: "pr", state: "merged", at: "2026-12-09T15:00:00Z", cue: "waiting" } as const;
const MARKED: MemoryDetail = {
  found: true,
  memory_id: "m-1",
  value: "waiting on PR #4127 before the release",
  memory_type: "semantic",
  confidence: 1,
  version: 3,
  pinned: false,
  created_at: "2026-12-01T09:00:00Z",
  status: "active",
  agent: "claude-code",
  user_id: "-",
  session_id: "-",
  actor: "human:bob@example.com",
  content_sha256: "abc",
  events: [{ ...MERGED, marks: true }],
};
const CLEARED: MemoryDetail = {
  ...MARKED,
  verification: "human",
  verified_by: "human:bob@example.com",
  verified_at: "2026-12-10T08:00:00Z",
  events: [{ ...MERGED, marks: false }],
};
const ATTESTED = {
  found: true,
  changed: true,
  verified_by: "human:bob@example.com",
  verified_at: "2026-12-10T08:00:00Z",
  verification: "human" as const,
  content_sha256: "abc",
};

vi.mock("./Toast", () => ({
  toast: vi.fn(),
  toastError: vi.fn(),
  toastWithId: vi.fn(),
  ToastViewport: () => null,
}));
vi.mock("./ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true), ConfirmViewport: () => null }));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getMemory: vi.fn(),
    verifyMemory: vi.fn(),
    deleteMemory: vi.fn(async () => ({ tombstoned: true, version: 4 })),
    isSingleUser: vi.fn(() => false),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
  };
});
import * as api from "../api";
import { confirmAction } from "./ConfirmDialog";
import { toast, toastWithId } from "./Toast";

const grant = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});
const bob: WhoAmI = {
  authenticated: true,
  subject: "bob@example.com",
  org: "dev",
  roles: ["USER"],
  is_service_account: false,
};
// As /v1/whoami answers a call with no token: not authenticated, with the server's claims.
const signInOff: WhoAmI = { authenticated: false, subject: "you", org: "dev", roles: ["PLATFORM_ADMIN"] };
const identity = { org: "dev", namespace: "team", agent: "loom-ui" };
const row = { ...identity, agent: "claude-code", user_id: "-", session_id: "-" };
const W = "Needs writer on team. An admin of it can grant that.";
const NO_PERSON_HERE =
  "Sign-in is off on this deployment, so no one attests here as a person. Ask your coding agent to mark it still true.";
const SIGNS = "This signs the memory as checked by you after the event.";

async function openDrawer(detail: MemoryDetail, whoami: WhoAmI = bob, role: MyNamespaceEntry["role"] = "writer") {
  vi.mocked(api.getMemory).mockResolvedValue(detail);
  useStore.setState({ authed: true, whoami, myNamespaces: [grant(role)], identity });
  render(<MemoryInspector identity={identity} memoryKey="release/blocker" onClose={() => {}} onChanged={() => {}} />);
  await screen.findByText(detail.value as string);
}

/** Opens the drawer on `detail` and answers its Events row. */
async function open(detail: MemoryDetail = MARKED, whoami: WhoAmI = bob, role: MyNamespaceEntry["role"] = "writer") {
  await openDrawer(detail, whoami, role);
  return screen.getByRole("region", { name: "Out of date" });
}

const stillTrue = (events: HTMLElement) => within(events).getByRole("button", { name: "Still true" });

beforeEach(() => {
  vi.clearAllMocks();
  resetNamespaceRoleCache();
  sessionStorage.clear();
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null });
});

describe("MemoryInspector out-of-date events", () => {
  it("shows the event with Still true, Edit and Delete, and no row while nothing marks it", async () => {
    const events = await open();
    expect(within(events).getByText("Out of date: PR #4127 merged 2026-12-09, after this memory was written"));
    for (const name of ["Still true", "Edit", "Delete"])
      expect(within(events).getByRole("button", { name })).not.toHaveAttribute("aria-disabled");
    expect(await axeViolations(events)).toEqual([]);
    cleanup();

    await openDrawer(CLEARED);
    expect(screen.queryByRole("region", { name: "Out of date" })).toBeNull();
  });

  it("names an attestation older than the event, so Verified by and Out of date both read true", async () => {
    const events = await open({
      ...MARKED,
      verification: "human",
      verified_by: "human:ana@example.com",
      verified_at: "2026-12-05T10:00:00Z",
    });
    expect(within(events).getByText("Verified by ana@example.com on 2026-12-05, before this event.")).toBeVisible();
  });

  it("attests a verified memory with revoke false and the shown hash, never revoking, then toasts and reads it again", async () => {
    vi.mocked(api.verifyMemory).mockResolvedValue(ATTESTED);
    const events = await open({
      ...MARKED,
      verification: "human",
      verified_by: "human:bob@example.com",
      verified_at: "2026-12-05T10:00:00Z",
    });
    vi.mocked(api.getMemory).mockResolvedValue(CLEARED);
    await userEvent.click(stillTrue(events));
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Mark as still true, signed as you?",
      message: SIGNS,
      confirmLabel: "Still true",
    });
    await waitFor(() =>
      expect(api.verifyMemory).toHaveBeenCalledWith(row, "release/blocker", { revoke: false, ifMatchSha256: "abc" }),
    );
    expect(api.verifyMemory).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Marked still true; the out-of-date label is cleared.", "ok"),
    );
    // The memory is read again, and the mark it no longer carries goes with the row.
    await waitFor(() => expect(screen.queryByRole("region", { name: "Out of date" })).toBeNull());
    expect(api.getMemory).toHaveBeenCalledTimes(2);
  });

  it("sends nothing when the confirm is cancelled", async () => {
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    const events = await open();
    await userEvent.click(stillTrue(events));
    await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(1));
    expect(api.verifyMemory).not.toHaveBeenCalled();
  });

  it("says a teammate's memory will count as verified by another person, and the signer's own will not", async () => {
    let events = await open({ ...MARKED, actor: "human:ana@example.com" });
    await userEvent.click(stillTrue(events));
    expect(vi.mocked(confirmAction).mock.calls[0][0]).toMatchObject({
      title: "Mark as still true, signed as you?",
      message: `${SIGNS} Because ana@example.com wrote it, it will count as verified by another person.`,
    });
    cleanup();

    events = await open({ ...MARKED, actor: "" });
    await userEvent.click(stillTrue(events));
    expect(vi.mocked(confirmAction).mock.calls[1][0].message).toBe(
      `${SIGNS} Because no writer is recorded on it, it will count as verified by another person.`,
    );
    cleanup();

    events = await open();
    await userEvent.click(stillTrue(events));
    expect(vi.mocked(confirmAction).mock.calls[2][0].message).toBe(SIGNS);
  });

  it("is disabled with the reason when sign-in is off and no single user exists, and sends no verify", async () => {
    const events = await open(MARKED, signInOff);
    const button = stillTrue(events);
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription(NO_PERSON_HERE);
    await userEvent.click(button);
    expect(confirmAction).not.toHaveBeenCalled();
    expect(api.verifyMemory).not.toHaveBeenCalled();
  });

  it("is enabled on a single-user page, which attests as the one user", async () => {
    vi.mocked(api.isSingleUser).mockReturnValue(true);
    vi.mocked(api.verifyMemory).mockResolvedValue({ ...ATTESTED, verified_by: "human:you" });
    const events = await open({ ...MARKED, actor: "human:you" }, signInOff);
    await userEvent.click(stillTrue(events));
    expect(vi.mocked(confirmAction).mock.calls[0][0].message).toBe(SIGNS);
    await waitFor(() =>
      expect(api.verifyMemory).toHaveBeenCalledWith(row, "release/blocker", { revoke: false, ifMatchSha256: "abc" }),
    );
  });

  it("is disabled for a service account", async () => {
    const events = await open(MARKED, { ...bob, subject: "sa:ci-bot", is_service_account: true });
    const button = stillTrue(events);
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription(
      "Still true is a person's attestation, and this session is a service account.",
    );
    await userEvent.click(button);
    expect(api.verifyMemory).not.toHaveBeenCalled();
  });

  it("shows a viewer Still true, Edit and Delete unavailable with the role they need", async () => {
    const events = await open(MARKED, bob, "viewer");
    for (const name of ["Still true", "Edit", "Delete"]) {
      const button = within(events).getByRole("button", { name });
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).toHaveAccessibleDescription(W);
      await userEvent.click(button);
    }
    expect(confirmAction).not.toHaveBeenCalled();
    expect(api.verifyMemory).not.toHaveBeenCalled();
    expect(api.deleteMemory).not.toHaveBeenCalled();
  });

  it("reads the memory again when the text changed since the drawer read it", async () => {
    const refused = new ApiError({ status: 409, code: "PRECONDITION_FAILED", detail: { current_sha256: "def" } });
    vi.mocked(api.verifyMemory).mockRejectedValueOnce(refused);
    const events = await open();
    vi.mocked(api.getMemory).mockResolvedValue({ ...MARKED, value: "the release shipped", content_sha256: "def" });
    await userEvent.click(stillTrue(events));
    await waitFor(() =>
      expect(toastWithId).toHaveBeenCalledWith(
        "This memory changed since it was opened. Check the current content, then try again.",
        "info",
        refused,
      ),
    );
    expect(await screen.findByText("the release shipped")).toBeInTheDocument();
    expect(toast).not.toHaveBeenCalledWith("Marked still true; the out-of-date label is cleared.", "ok");
  });
});
