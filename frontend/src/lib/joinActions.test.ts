import { beforeEach, expect, it, vi } from "vitest";
import { joinNamespace, listMine } from "../api";
import { confirmAction } from "../components/ConfirmDialog";
import { joinTarget, LEAVE_HELD, leaveTarget, withdrawTarget } from "./joinActions";
import { invalidateShared, sharedMine } from "./sharedReads";
import { useStore } from "./state";
import { pendingKey } from "./waitingRequests";

// Each change to the caller's memberships drops the shared list_mine read other components
// hold for 30 s.

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listMine: vi.fn(async () => []),
  joinNamespace: vi.fn(async () => ({ status: "active" })),
  cancelNamespaceRequest: vi.fn(async () => ({})),
  leaveNamespace: vi.fn(async () => ({})),
}));
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn() }));

const target = { org: "dev", namespace: "code-app", label: "acme/app @ main" };

beforeEach(() => {
  invalidateShared();
  vi.mocked(listMine).mockClear();
});

it.each([
  ["join", () => joinTarget(target)],
  ["withdraw", () => withdrawTarget(target)],
  ["leave", () => leaveTarget(target)],
])("a %s reads list_mine again", async (_, act) => {
  await sharedMine("dev");
  await act();
  await sharedMine("dev");
  expect(listMine).toHaveBeenCalledTimes(2);
});

it("leaving a grant this token does not read with says only that the grant ends", async () => {
  const said = () => vi.mocked(confirmAction).mock.lastCall?.[0].message;
  await leaveTarget(target, true);
  expect(said()).toBe(LEAVE_HELD);
  await leaveTarget(target);
  expect(said()).toMatch(/^You stop seeing this index/);
});

it("records a request that waits, so the next visit says how it was decided", async () => {
  localStorage.clear();
  useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev" } });
  vi.mocked(joinNamespace).mockResolvedValueOnce({
    joined: false,
    namespace: "code-app",
    role: "admin",
    status: "pending",
    requested_role: "admin",
    pending_admins: ["ann"],
    joined_at: "",
  });
  await joinTarget(target, "admin");
  expect(JSON.parse(localStorage.getItem(pendingKey("alice", "dev")) || "null")).toEqual(["code-app::admin"]);
  useStore.setState({ whoami: null });
});
