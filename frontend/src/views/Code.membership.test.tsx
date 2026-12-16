import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, onTestFinished, vi } from "vitest";
import { invalidateShared, sharedMine } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { pendingKey } from "../lib/waitingRequests";
import { codeRepoFixture, stubCodeFetch } from "../test/codeRepos";
import { CodeView } from "./Code";

vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));

// A bulk join, leave or withdraw changes the caller's memberships, which other components read
// through the shared list_mine read for 30 s: the apply drops it.

const BRANCHES = ["main", "dev"].map((branch) => ({
  ...codeRepoFixture,
  branch,
  namespace: `code-app-${branch}`,
  my_status: "none" as const,
  my_role: undefined,
}));

const listMineCalls = () =>
  vi.mocked(fetch).mock.calls.filter(([input]) => String(input).includes("/v1/namespace.list_mine")).length;

beforeEach(() => {
  invalidateShared();
  useStore.setState({ authed: true, identity: { org: "dev", namespace: "default", agent: "loom-ui" }, view: "code" });
  stubCodeFetch(() => BRANCHES, { "/v1/namespace.join": { joined: true, role: "viewer", status: "active" } });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("Join all drops the shared list_mine read", async () => {
  await sharedMine("dev");
  const user = userEvent.setup();
  render(<CodeView />);
  await user.click(await screen.findByRole("button", { name: "More actions for acme/app" }));
  await user.click(within(await screen.findByRole("menu")).getByRole("menuitem", { name: "Join all 2 branches" }));
  await waitFor(async () => {
    await sharedMine("dev");
    expect(listMineCalls()).toBe(2);
  });
});

it("Request access to all records each request that waits", async () => {
  localStorage.clear();
  useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "dev" } });
  const restricted = BRANCHES.map((b) => ({ ...b, join_policy: "approval" as const }));
  stubCodeFetch(() => restricted, {
    "/v1/namespace.join": { joined: false, role: "viewer", status: "pending", requested_role: "viewer" },
  });
  const user = userEvent.setup();
  render(<CodeView />);
  await user.click(await screen.findByRole("button", { name: "More actions for acme/app" }));
  const menu = within(await screen.findByRole("menu"));
  await user.click(menu.getByRole("menuitem", { name: "Request access to all 2 branches" }));
  // The next visit says how each was decided.
  await waitFor(() =>
    expect(JSON.parse(localStorage.getItem(pendingKey("alice", "dev")) || "null")).toEqual([
      "code-app-main::viewer",
      "code-app-dev::viewer",
    ]),
  );
  useStore.setState({ whoami: null });
});

it("Choose branches keeps a branch read through an inheriting account's creator ticked; Apply leaves only the branch held", async () => {
  // code.repos names the creator's role (`my_role`) where the account holds no grant of its own.
  const rows = [
    { ...BRANCHES[0], my_status: "member" as const, my_role: "viewer" as const },
    { ...BRANCHES[1], my_role: "admin" as const },
  ];
  stubCodeFetch(() => rows, { "/v1/namespace.leave": { left: true } });
  const leaves = () =>
    vi
      .mocked(fetch)
      .mock.calls.filter(([input]) => String(input).includes("/v1/namespace.leave"))
      .map(([, init]) => JSON.parse(String(init?.body)).namespace);
  const user = userEvent.setup();
  render(<CodeView />);
  await user.click(await screen.findByRole("button", { name: "More actions for acme/app" }));
  await user.click(within(await screen.findByRole("menu")).getByRole("menuitem", { name: "Choose branches…" }));
  const dialog = within(await screen.findByRole("dialog"));
  expect(dialog.getByText("1 of 1 selected")).toBeInTheDocument();
  await user.click(dialog.getByRole("button", { name: "None" }));
  const kept = dialog.getByRole("checkbox", { name: "dev: reading" });
  expect(kept).toBeDisabled();
  expect(kept).toBeChecked();
  expect(dialog.getByText("0 of 1 selected")).toBeInTheDocument();
  await user.click(dialog.getByRole("button", { name: "Apply 1 change" }));
  await waitFor(() => expect(leaves()).toEqual(["code-app-main"]));
});

it("Choose branches keeps a delegated token's own grant its gate does not read with until it is unticked, even on a closed branch", async () => {
  // code.repos: the token's own row (`my_status`), and no role its gate admits (`my_role`).
  const rows = [
    {
      ...BRANCHES[0],
      my_status: "member" as const,
      my_role: "" as const,
      join_policy: "closed" as const,
      readable: false,
    },
    BRANCHES[1],
  ];
  stubCodeFetch(() => rows, { "/v1/namespace.leave": { left: true } });
  const leaves = () =>
    vi
      .mocked(fetch)
      .mock.calls.filter(([input]) => String(input).includes("/v1/namespace.leave"))
      .map(([, init]) => JSON.parse(String(init?.body)).namespace);
  const user = userEvent.setup();
  render(<CodeView />);
  await user.click(await screen.findByRole("button", { name: "More actions for acme/app" }));
  await user.click(within(await screen.findByRole("menu")).getByRole("menuitem", { name: "Choose branches…" }));
  const dialog = within(await screen.findByRole("dialog"));
  expect(dialog.getByText("No changes")).toBeInTheDocument();
  const held = dialog.getByRole("checkbox", { name: "main: joined, not readable" });
  expect(held).toBeChecked();
  await user.click(held);
  expect(dialog.getByRole("checkbox", { name: "main: will leave" })).not.toBeChecked();
  await user.click(dialog.getByRole("button", { name: "Apply 1 change" }));
  await waitFor(() => expect(leaves()).toEqual(["code-app-main"]));
});

it("Choose branches offers a delegated token no branch it would join off a restricted repository", async () => {
  onTestFinished(() => useStore.setState({ whoami: null }));
  useStore.setState({ whoami: { authenticated: true, subject: "sa:t", org: "dev", delegated: true } });
  // main read through the creator's grant; dev read by neither, whose join is the creator's.
  const [main, dev] = BRANCHES.map((b) => ({ ...b, classification: "standard" as const }));
  stubCodeFetch(() => [
    { ...main, my_role: "viewer" as const },
    { ...dev, readable: false },
  ]);
  const user = userEvent.setup();
  render(<CodeView />);
  await user.click(await screen.findByRole("button", { name: "More actions for acme/app" }));
  const menu = within(await screen.findByRole("menu"));
  expect(menu.queryByRole("menuitem", { name: /^Join|^Request/ })).toBeNull();
  await user.click(menu.getByRole("menuitem", { name: "Choose branches…" }));
  const dialog = within(await screen.findByRole("dialog"));
  expect(dialog.getByRole("checkbox", { name: "main: reading" })).toBeChecked();
  expect(dialog.getByRole("checkbox", { name: "dev: closed" })).toBeDisabled();
});

it("Leave all leaves the branches held and not one read through an inheriting account's creator", async () => {
  const rows = [
    { ...BRANCHES[0], my_status: "member" as const, my_role: "viewer" as const },
    { ...BRANCHES[1], my_status: "member" as const, my_role: "viewer" as const },
    { ...BRANCHES[1], branch: "next", namespace: "code-app-next", my_role: "admin" as const },
  ];
  stubCodeFetch(() => rows, { "/v1/namespace.leave": { left: true } });
  const leaves = () =>
    vi
      .mocked(fetch)
      .mock.calls.filter(([input]) => String(input).includes("/v1/namespace.leave"))
      .map(([, init]) => JSON.parse(String(init?.body)).namespace);
  const user = userEvent.setup();
  render(<CodeView />);
  await user.click(await screen.findByRole("button", { name: "More actions for acme/app" }));
  await user.click(within(await screen.findByRole("menu")).getByRole("menuitem", { name: "Leave all 2 branches" }));
  await waitFor(() => expect(leaves().sort()).toEqual(["code-app-dev", "code-app-main"]));
});

it("a request beside a role read through an inheriting account's creator is not listed as waiting: the branch is read already", async () => {
  const rows = [{ ...BRANCHES[0], my_status: "pending" as const, my_role: "viewer" as const }, BRANCHES[1]];
  stubCodeFetch(() => rows);
  render(<CodeView />);
  await screen.findByRole("button", { name: "More actions for acme/app" });
  expect(screen.queryByText("Waiting for a maintainer.")).toBeNull();
});
