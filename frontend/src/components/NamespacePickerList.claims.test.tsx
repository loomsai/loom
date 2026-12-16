import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { WhoAmI } from "../api";
import { listMine } from "../api";
import { useStore } from "../lib/state";
import { invalidateShared } from "../lib/sharedReads";
import { NamespacePicker } from "./NamespacePicker";

// The picker offers what list_mine lists. A claim it leaves out (a soft-deleted namespace a
// sign-in names for its take-back) is not offered; only a failed read lets the claims stand in.

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  isAuthDisabled: () => false,
  listMine: vi.fn(async () => []),
  markNamespaceSeen: vi.fn(async () => undefined),
  setSavedNamespace: vi.fn(async () => undefined),
}));

const whoami: WhoAmI = { authenticated: true, subject: "v@x", org: "dev", roles: ["ORG_ADMIN"], namespaces: ["vault"] };

function openPicker(stored: [] | null): void {
  invalidateShared();
  useStore.setState({
    authed: true,
    whoami,
    myNamespaces: stored,
    identity: { org: "dev", namespace: "vault", agent: "loom-ui" },
  });
  render(<NamespacePicker />);
  fireEvent.click(screen.getByRole("button", { name: /vault/ }));
}

const vaultRow = () => document.querySelector('[data-nav="ns:vault"]');

describe("NamespacePickerList and the token's claims", () => {
  afterEach(() => cleanup());

  it("offers no claim list_mine left out", async () => {
    vi.mocked(listMine).mockResolvedValue([]);
    openPicker([]);
    expect(await screen.findByText("No namespaces available.")).toBeInTheDocument();
    expect(vaultRow()).toBeNull();
  });

  it("keeps an earlier empty answer when the panel's own read fails", async () => {
    vi.mocked(listMine).mockRejectedValue(new Error("down"));
    openPicker([]);
    expect(await screen.findByText("No namespaces available.")).toBeInTheDocument();
    expect(vaultRow()).toBeNull();
  });

  it("offers the claims when no list could be read", async () => {
    vi.mocked(listMine).mockRejectedValue(new Error("down"));
    openPicker(null);
    await waitFor(() => expect(vaultRow()).not.toBeNull());
  });
});
