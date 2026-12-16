import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { invalidateShared } from "../lib/sharedReads";
import { NamespacePicker } from "./NamespacePicker";

// Picking a namespace in the picker is the caller's visit: it takes the namespace up, so
// a row badged as not in the caller's sessions loses the badge once it is picked.

const row = (namespace: string, more: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
  namespace,
  role: "viewer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  ...more,
});
const rows = [
  row("team", { in_sessions: true }),
  row("billing", { is_new: true, in_sessions: false }),
  // From a server that serves no `in_sessions`.
  row("legacy", { is_new: true }),
  // Read through a token's creator, who did not take it up.
  row("shared", { in_sessions: false, inherited: true }),
];

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  isAuthDisabled: () => false,
  listMine: vi.fn(async () => rows),
  markNamespaceSeen: vi.fn(async () => undefined),
  setSavedNamespace: vi.fn(async () => undefined),
}));
import { markNamespaceSeen } from "../api";

const whoami: WhoAmI = {
  authenticated: true,
  subject: "v@x",
  org: "dev",
  roles: ["VIEWER"],
  namespaces: ["team", "billing", "legacy", "shared"],
};

describe("NamespacePicker: picking a namespace takes it up", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    invalidateShared();
    useStore.setState({
      authed: true,
      whoami,
      myNamespaces: rows,
      identity: { org: "dev", namespace: "team", agent: "loom-ui" },
    });
  });
  afterEach(() => cleanup());

  const open = () => {
    render(<NamespacePicker />);
    fireEvent.click(screen.getByRole("button", { name: /team/ }));
  };
  const rowButton = (name: string) =>
    waitFor(() => {
      const el = document.querySelector<HTMLElement>(`[data-nav="ns:${name}"]`);
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
  const stored = (name: string) => useStore.getState().myNamespaces?.find((r) => r.namespace === name);

  it("badges a namespace not in your sessions, and picking it marks it seen and says it is", async () => {
    open();
    const billing = await rowButton("billing");
    expect(within(billing).getByText("Not in your sessions")).toBeInTheDocument();
    fireEvent.click(billing);
    await waitFor(() => expect(markNamespaceSeen).toHaveBeenCalledWith("dev", "billing"));
    expect([stored("billing")?.is_new, stored("billing")?.in_sessions]).toEqual([false, true]);
  });

  it("marks nothing when the namespace picked is in your sessions", async () => {
    useStore.setState({ identity: { org: "dev", namespace: "billing", agent: "loom-ui" } });
    render(<NamespacePicker />);
    fireEvent.click(screen.getByRole("button", { name: /billing/ }));
    fireEvent.click(await rowButton("team"));
    await waitFor(() => expect(useStore.getState().identity?.namespace).toBe("team"));
    expect(markNamespaceSeen).not.toHaveBeenCalled();
  });

  it("marks a new namespace seen and states nothing where the server serves no such field", async () => {
    open();
    fireEvent.click(await rowButton("legacy"));
    await waitFor(() => expect(markNamespaceSeen).toHaveBeenCalledWith("dev", "legacy"));
    expect(stored("legacy")?.is_new).toBe(false);
    expect(stored("legacy")?.in_sessions).toBeUndefined();
  });

  it("says the namespace is not in your sessions again when the visit was not recorded", async () => {
    vi.mocked(markNamespaceSeen).mockRejectedValueOnce(new Error("503"));
    open();
    fireEvent.click(await rowButton("billing"));
    await waitFor(() => expect(markNamespaceSeen).toHaveBeenCalledWith("dev", "billing"));
    await waitFor(() => expect([stored("billing")?.is_new, stored("billing")?.in_sessions]).toEqual([true, false]));
    expect(useStore.getState().identity?.namespace).toBe("billing");
  });

  it("states nothing again after a failed mark where the server serves no such field", async () => {
    vi.mocked(markNamespaceSeen).mockRejectedValueOnce(new Error("503"));
    open();
    fireEvent.click(await rowButton("legacy"));
    await waitFor(() => expect(markNamespaceSeen).toHaveBeenCalledWith("dev", "legacy"));
    await waitFor(() => expect(stored("legacy")?.is_new).toBe(true));
    expect(stored("legacy")?.in_sessions).toBeUndefined();
  });

  it("marks nothing for a namespace a token inherits: its creator takes it up", async () => {
    open();
    fireEvent.click(await rowButton("shared"));
    await waitFor(() => expect(useStore.getState().identity?.namespace).toBe("shared"));
    expect(markNamespaceSeen).not.toHaveBeenCalled();
    expect(stored("shared")?.in_sessions).toBe(false);
  });
});
