import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { invalidateShared } from "../lib/sharedReads";
import { NamespacePicker } from "./NamespacePicker";

// A row's badge follows the served `in_sessions` alone: "Not in your sessions" for `false`,
// and nothing for `true`, for `null` and for a row that carries no such field.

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
  // Not judged: a request that is not approved yet, and a collection.
  row("asked", { status: "pending", is_new: true, in_sessions: null }),
  row("col-research", { kind: "collection", is_new: true, in_sessions: null }),
  // From a server that serves no `in_sessions`: new there, and nothing is stated here.
  row("legacy", { is_new: true }),
];

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  isAuthDisabled: () => false,
  listMine: vi.fn(async () => rows),
  markNamespaceSeen: vi.fn(async () => undefined),
  setSavedNamespace: vi.fn(async () => undefined),
}));

const whoami: WhoAmI = {
  authenticated: true,
  subject: "v@x",
  org: "dev",
  roles: ["VIEWER"],
  namespaces: ["team"],
};
const BADGE = "Not in your sessions";

describe("NamespacePickerList's sessions badge", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    invalidateShared();
    useStore.setState({
      authed: true,
      whoami,
      myNamespaces: rows,
      identity: { org: "dev", namespace: "team", agent: "loom-ui" },
    });
    render(<NamespacePicker />);
    fireEvent.click(screen.getByRole("button", { name: /team/ }));
  });
  afterEach(() => cleanup());

  const rowButton = (name: string) =>
    waitFor(() => {
      const el = document.querySelector<HTMLElement>(`[data-nav="ns:${name}"]`);
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });

  it("the badge says Not in your sessions", async () => {
    expect(within(await rowButton("billing")).getByText(BADGE)).toBeInTheDocument();
    // One row reads `false`: one badge, and none on the row that is in the caller's sessions.
    expect(screen.getAllByText(BADGE)).toHaveLength(1);
    expect(within(await rowButton("team")).queryByText(BADGE)).toBeNull();
    expect(screen.queryByText("New")).toBeNull();
  });

  it("a collection gets no label", async () => {
    // A row with a null state says nothing; a collection is not listed here at all.
    const asked = await rowButton("asked");
    expect(within(asked).queryByText(BADGE)).toBeNull();
    expect(within(asked).queryByText("New")).toBeNull();
    expect(document.querySelector('[data-nav="ns:col-research"]')).toBeNull();
    expect(screen.getAllByText(BADGE)).toHaveLength(1);
  });

  it("a row from a server with no such field gets no badge", async () => {
    const legacy = await rowButton("legacy");
    expect(within(legacy).queryByText(BADGE)).toBeNull();
    expect(within(legacy).queryByText("New")).toBeNull();
  });
});
