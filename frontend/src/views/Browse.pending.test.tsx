import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useStore } from "../lib/state";
import { Browse } from "./Browse";

// A join that waits is recorded on the waiting list the App bootstrap settles on the next
// visit (the "approved by …" toast). The key is persisted in users' browsers, so the
// literal here is the format as shipped.

const browseNamespaces = vi.fn();
const joinNamespace = vi.fn();
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    browseNamespaces: (...args: unknown[]) => browseNamespaces(...args),
    joinNamespace: (...args: unknown[]) => joinNamespace(...args),
  };
});
vi.mock("../lib/sharedReads", () => ({ sharedMine: () => Promise.resolve([]), invalidateShared: () => {} }));

async function requestWriter() {
  render(<Browse />);
  fireEvent.click(await screen.findByRole("button", { name: "Join" }));
  fireEvent.click(await screen.findByRole("radio", { name: "Writer" }));
  fireEvent.click(screen.getByRole("button", { name: "Request writer" }));
  await waitFor(() => expect(joinNamespace).toHaveBeenCalledTimes(1));
}

describe("Browse: the waiting list", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    browseNamespaces.mockResolvedValue([
      { namespace: "shared", description: "", kind: "memory", requires_approval: false, member_count: 1 },
    ]);
    // The server's pending reply names the role asked in both fields.
    joinNamespace.mockImplementation((_org: string, _ns: string, opts: { role?: string }) =>
      Promise.resolve({ status: "pending", role: opts.role, requested_role: opts.role, pending_admins: ["bob"] }),
    );
    useStore.setState({ authed: true, identity: { org: "acme", namespace: "team", agent: "loom-ui" }, view: "browse" });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, identity: null });
  });

  it("keys the list on the org and the whoami subject", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "acme" } });
    await requestWriter();
    await waitFor(() =>
      expect(localStorage.getItem("loom_pending_v2_acme/alice")).toBe(JSON.stringify(["shared::writer"])),
    );
  });

  it("records a request made by name on the Request access card", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "alice", org: "acme" } });
    render(<Browse />);
    await screen.findByRole("button", { name: "Join" });
    fireEvent.change(screen.getByLabelText("Search namespaces"), { target: { value: "secret-ops" } });
    fireEvent.click(await screen.findByRole("button", { name: "Request access" }));
    await waitFor(() =>
      expect(localStorage.getItem("loom_pending_v2_acme/alice")).toBe(JSON.stringify(["secret-ops::viewer"])),
    );
  });

  it("keys the list on the org alone when whoami has no subject", async () => {
    useStore.setState({ whoami: { authenticated: true, org: "acme" } });
    await requestWriter();
    await waitFor(() => expect(localStorage.getItem("loom_pending_v2_acme/")).toBe(JSON.stringify(["shared::writer"])));
  });
});
