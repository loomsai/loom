import { describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry } from "../api";
import { useStore } from "./state";
import { tokenChangedElsewhere } from "./tokenElsewhere";

// Another tab signs the same person in again: their new whoami decides the page's roles,
// though the membership read after it fails.
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  storedToken: () => "same-person",
  ownsToken: () => true,
}));
vi.mock("./session", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./session")>()),
  whoamiWhenReady: async () => ({ authenticated: true, subject: "ada", org: "dev", roles: ["ADMIN"] }),
  sessionEndedNote: () => {},
}));
vi.mock("./sharedReads", () => ({
  invalidateShared: () => {},
  sharedMine: async () => {
    throw new Error("list_mine is down");
  },
}));

const row = (namespace: string, role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace,
  role,
  status: "active",
  kind: "memory",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

describe("tokenChangedElsewhere", () => {
  it("drops what the platform admin role reached or was refused once the same person's whoami lacks it", async () => {
    const own = row("team", "admin");
    useStore.setState({
      whoami: { authenticated: true, subject: "ada", org: "dev", roles: ["PLATFORM_ADMIN"] },
      myNamespaces: [own],
      reachedNamespaces: [],
      reachRefused: "nowhere",
    });
    useStore.getState().addReachedNamespace(row("group-b-shared", "jwt"));
    expect(useStore.getState().myNamespaces).toHaveLength(2);
    await tokenChangedElsewhere("same-person", null);
    expect(useStore.getState()).toMatchObject({ reachedNamespaces: [], myNamespaces: [own], reachRefused: null });
    expect(useStore.getState().whoami?.roles).toEqual(["ADMIN"]);
  });
});
