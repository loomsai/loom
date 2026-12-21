import { afterEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry } from "../api";
import type { CodeRepoSummary } from "../api/code";
import { cleanup, renderHook, waitFor } from "../test/rtl";
import { sharedCodeRepos } from "./sharedReads";
import { useStore } from "./state";
import { callerActor, repoLabel, trunkRepository, useTrunkRepository, useTrunkWriterReason } from "./trunkRepository";

const LIMITS = "its own role, and any grant it acts within there, limit it.";

vi.mock("./sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./sharedReads")>()),
  sharedCodeRepos: vi.fn(),
}));

const entry = (namespace: string, kind: MyNamespaceEntry["kind"]) =>
  ({ namespace, role: "viewer", visibility: "private", kind }) as MyNamespaceEntry;
const MINE = [entry("code-shop", "code"), entry("code-shop-b1", "code"), entry("team", "memory")];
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

const TOOLS = {
  org: "acme",
  namespace: "code-tools",
  repo: "github.com/acme/tools",
  branch: "main",
  primary_namespace: "code-tools",
} as CodeRepoSummary;
const WITH_TOOLS = [...MINE, entry("code-tools", "code")];

describe("useTrunkRepository", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Fails if a memory namespace, or a view that does not want it, pays for a code.repos read.
  it("reads code.repos only for a code namespace", async () => {
    vi.mocked(sharedCodeRepos).mockResolvedValue(ROWS);
    const memory = renderHook(() => useTrunkRepository("acme", "team", MINE, true));
    expect(memory.result.current).toEqual({ loading: false, repository: "" });
    const unwanted = renderHook(() => useTrunkRepository("acme", "code-shop", MINE, false));
    expect(unwanted.result.current).toEqual({ loading: false, repository: "" });
    expect(sharedCodeRepos).not.toHaveBeenCalled();

    const trunk = renderHook(() => useTrunkRepository("acme", "code-shop", MINE, true));
    await waitFor(() => expect(trunk.result.current).toEqual({ loading: false, repository: "acme/shop" }));
    const branch = renderHook(() => useTrunkRepository("acme", "code-shop-b1", MINE, true));
    await waitFor(() => expect(branch.result.current).toEqual({ loading: false, repository: "" }));
    expect(sharedCodeRepos).toHaveBeenCalledWith("acme");
  });

  // Fails if a page picks the trunk page or the empty page before code.repos answers.
  it("loading until the read answers", async () => {
    let answer: (rows: CodeRepoSummary[]) => void = () => {};
    vi.mocked(sharedCodeRepos).mockReturnValue(new Promise((resolve) => (answer = resolve)));
    const { result } = renderHook(() => useTrunkRepository("acme", "code-shop", MINE, true));
    expect(result.current).toEqual({ loading: true, repository: "" });
    answer(ROWS);
    await waitFor(() => expect(result.current).toEqual({ loading: false, repository: "acme/shop" }));
  });

  // Fails if a failed read leaves the page loading, or names a trunk it could not confirm.
  it("a failed read is not a trunk", async () => {
    vi.mocked(sharedCodeRepos).mockRejectedValue(new Error("down"));
    const { result } = renderHook(() => useTrunkRepository("acme", "code-shop", MINE, true));
    await waitFor(() => expect(result.current).toEqual({ loading: false, repository: "" }));
  });

  // Fails if a page that stays mounted across a namespace switch keeps its first answer: a
  // trunk indexed since reads as an index until the person leaves the page.
  it("asks the shared read again at another code namespace", async () => {
    vi.mocked(sharedCodeRepos)
      .mockResolvedValueOnce(ROWS)
      .mockResolvedValueOnce([...ROWS, TOOLS]);
    const { result, rerender } = renderHook(({ ns }) => useTrunkRepository("acme", ns, WITH_TOOLS, true), {
      initialProps: { ns: "code-shop" },
    });
    await waitFor(() => expect(result.current).toEqual({ loading: false, repository: "acme/shop" }));
    rerender({ ns: "code-tools" });
    await waitFor(() => expect(result.current).toEqual({ loading: false, repository: "acme/tools" }));
    expect(sharedCodeRepos).toHaveBeenCalledTimes(2);
  });

  // Fails if one failed read keeps every code namespace "not a trunk" until the page is left.
  it("after a failed read, another code namespace asks again", async () => {
    vi.mocked(sharedCodeRepos).mockRejectedValueOnce(new Error("down")).mockResolvedValueOnce(ROWS);
    const { result, rerender } = renderHook(({ ns }) => useTrunkRepository("acme", ns, MINE, true), {
      initialProps: { ns: "code-shop-b1" },
    });
    await waitFor(() => expect(result.current).toEqual({ loading: false, repository: "" }));
    rerender({ ns: "code-shop" });
    await waitFor(() => expect(result.current).toEqual({ loading: false, repository: "acme/shop" }));
  });
});

describe("trunkRepository", () => {
  const repoRow = (repo: string, namespace: string, primary: string) =>
    ({ org: "acme", namespace, repo, branch: "main", primary_namespace: primary }) as CodeRepoSummary;

  it("trunkRepository names owner/name for GitHub and Forgejo rows", () => {
    const github = [repoRow("acme/shop", "code-shop", "code-shop"), repoRow("acme/shop", "code-shop-b1", "code-shop")];
    const forgejo = [repoRow("git.example.com/acme/shop", "code-shop", "code-shop")];
    expect(trunkRepository("code-shop", github)).toBe("acme/shop");
    expect(trunkRepository("code-shop", forgejo)).toBe("acme/shop");
    // A branch namespace, a namespace no row names, and an unread list are no trunk.
    expect(trunkRepository("code-shop-b1", github)).toBe("");
    expect(trunkRepository("team", github)).toBe("");
    expect(trunkRepository("code-shop", undefined)).toBe("");
    // An unreadable row serves "" as its trunk: no namespace matches it.
    expect(trunkRepository("", [repoRow("", "", "")])).toBe("");
  });

  // Fails if a caller who reads a branch, but holds only a pending or token-scoped row on the
  // trunk, is shown the trunk's page, whose reads the server refuses.
  it("a trunk the caller cannot read is no trunk, though a readable branch row names it", () => {
    const rows = [repoRow("acme/shop", "code-shop", ""), repoRow("acme/shop", "code-shop-b1", "code-shop")];
    expect(trunkRepository("code-shop", rows)).toBe("");
  });

  it("repoLabel", () => {
    expect(repoLabel("acme/shop")).toBe("acme/shop");
    expect(repoLabel("git.example.com/acme/shop")).toBe("acme/shop");
  });
});

describe("callerActor", () => {
  it("callerActor spells person and service account as the server does", () => {
    expect(callerActor({ authenticated: true, subject: "maya", org: "acme", roles: ["VIEWER"] })).toBe("human:maya");
    expect(
      callerActor({ authenticated: true, subject: "sa:bot", org: "acme", roles: ["VIEWER"], is_service_account: true }),
    ).toBe("process:sa:bot");
    expect(callerActor({ authenticated: false, subject: "", org: "acme", roles: [] })).toBeNull();
    expect(callerActor(null)).toBeNull();
  });
});

describe("useTrunkWriterReason", () => {
  afterEach(() => useStore.setState({ whoami: null, identity: null, myNamespaces: null }));

  it("names a trunk's maintainer, and tells a scoped token the role it acts as there", () => {
    const trunk = { ...entry("code-shop", "code"), status: "active" as const };
    const signIn = (whoami: Record<string, unknown>, row: MyNamespaceEntry) =>
      useStore.setState({
        whoami: { authenticated: true, subject: "u@example.com", org: "acme", ...whoami },
        identity: { org: "acme", namespace: "code-shop", agent: "loom-ui" },
        myNamespaces: [row],
      });
    signIn({ roles: ["USER"] }, trunk);
    const flat = renderHook(() => useTrunkWriterReason("code-shop", "acme/shop")).result.current;
    expect(flat("code-shop")).toBe("Needs maintainer on acme/shop. A maintainer of it can grant that.");
    signIn({ roles: [], ns_roles: { "code-shop": "viewer" } }, { ...trunk, role: "admin", token_role: "viewer" });
    const scoped = renderHook(() => useTrunkWriterReason("code-shop", "acme/shop")).result.current;
    expect(scoped("code-shop")).toBe(`Needs maintainer on acme/shop. This token acts as reader there: ${LIMITS}`);
  });
});
