/** Memories on a code namespace: the view mounts there and decides itself whether the
 *  namespace is a repository's trunk (`Recent.trunk.test.tsx`); every other memory view, and
 *  Memories on a tracker namespace, keep the page that says what the namespace is, with no
 *  code.repos read. */
import { Suspense } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry } from "./api";
import type { CodeRepoSummary } from "./api/code";
import { sharedCodeRepos } from "./lib/sharedReads";
import { type View, useStore } from "./lib/state";
import { cleanup, render, screen } from "./test/rtl";

vi.mock("./lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(),
}));
// The page itself has its own tests: here only which page mounts.
vi.mock("./views/Recent", () => ({ Recent: () => <h1>Recent memories</h1> }));

import { ViewSwitch } from "./App";

const code = (namespace: string) =>
  ({ namespace, role: "viewer", visibility: "private", kind: "code" }) as MyNamespaceEntry;
const ROWS = [
  { org: "acme", namespace: "code-shop", repo: "github.com/acme/shop", branch: "main", primary_namespace: "code-shop" },
  {
    org: "acme",
    namespace: "code-shop-b1",
    repo: "github.com/acme/shop",
    branch: "b1",
    primary_namespace: "code-shop",
  },
] as CodeRepoSummary[];

function on(namespace: string, view: View, mine = [code("code-shop"), code("code-shop-b1")]) {
  useStore.setState({ view, identity: { org: "acme", namespace, agent: "loom-ui" }, myNamespaces: mine });
  return render(
    <Suspense fallback={null}>
      <ViewSwitch view={view} />
    </Suspense>,
  );
}

describe("Memories on a trunk", () => {
  beforeEach(() => {
    vi.mocked(sharedCodeRepos).mockResolvedValue(ROWS);
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Fails if the shell keeps Memories off a code namespace, where a trunk shows its review.
  it("memories on a code namespace mounts the page, which decides whether it is a trunk", async () => {
    on("code-shop", "memories");
    expect(await screen.findByRole("heading", { name: "Recent memories" })).toBeInTheDocument();
    cleanup();
    on("code-shop-b1", "memories");
    expect(await screen.findByRole("heading", { name: "Recent memories" })).toBeInTheDocument();
    expect(sharedCodeRepos).not.toHaveBeenCalled();
  });

  it("memories on a tracker namespace keeps MemoryScopeMissing", async () => {
    // The tracker registry writes kind "qa" for a tracker namespace.
    on("bugs", "memories", [{ ...code("bugs"), kind: "qa" }]);
    expect(await screen.findByText("bugs is a tracker source")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Recent memories" })).toBeNull();
  });

  it("other views make no code.repos read", async () => {
    on("code-shop", "recall");
    expect(await screen.findByText("code-shop is a repository index")).toBeInTheDocument();
    expect(sharedCodeRepos).not.toHaveBeenCalled();
  });
});
