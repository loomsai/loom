/**
 * The Health tab's coverage table and index-error list read beside the status row. A read
 * that fails ends its loading state with a stated error; it never leaves a loader up. The
 * coverage table names each language's tier, and the languages searched only as text follow
 * it, with the command that re-reads one not re-read yet.
 */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../lib/errors";
import type { CodeCoverage, CodeRepoSummary, CodeTextLanguage, MyNamespaceEntry } from "../api";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { invalidateShared } from "../lib/sharedReads";
import { axeViolations } from "../test/axe";
import { HealthTab } from "./Code";

const ST = {
  org: "dev",
  namespace: "code-app",
  repo: "acme/app",
  branch: "main",
  provider: "github",
  profile: "generic",
  git_head: "abc123def456",
  clone_head: "abc123def456",
  fast_tier_lag: 0,
  counts: {},
  path_prefixes: [],
  compiler_tiers: [],
  pr_cursor: "",
  state: {},
  workers: {},
};

const codeCoverage = vi.fn();
const codeIndexErrors = vi.fn();
const codeRecentCommits = vi.fn(async () => ({ rows: [] }));
const listMine = vi.fn(async (..._a: unknown[]): Promise<MyNamespaceEntry[]> => []);
const codeRefresh = vi.fn(async (..._a: unknown[]) => ({ already_running: false }));
const listCostRollup = vi.fn(async (..._a: unknown[]) => ({ rows: [] as { ops: number; cost_usd: number }[] }));
const sharedIndexStatus = vi.fn(async (): Promise<typeof ST> => ST);
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    codeCoverage: (...a: unknown[]) => codeCoverage(...a),
    codeIndexErrors: (...a: unknown[]) => codeIndexErrors(...a),
    codeRecentCommits: (...a: unknown[]) => codeRecentCommits(...(a as [])),
    listCostRollup: (...a: unknown[]) => listCostRollup(...a),
    listMine: (...a: unknown[]) => listMine(...a),
    codeRefresh: (...a: unknown[]) => codeRefresh(...a),
  };
});
vi.mock("../lib/sharedReads", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/sharedReads")>();
  return { ...actual, sharedIndexStatus: () => sharedIndexStatus() };
});

afterEach(() => cleanup());

const REPO = { repo: "acme/app", branch: "main", namespace: "code-app" } as CodeRepoSummary;

describe("HealthTab: failed reads", () => {
  it("states that coverage, the index errors and the recent commits could not be read", async () => {
    codeCoverage.mockRejectedValue(new Error("boom"));
    codeIndexErrors.mockRejectedValue(new Error("boom"));
    codeRecentCommits.mockRejectedValueOnce(new Error("boom"));
    render(<HealthTab id={{ org: "dev", namespace: "code-app" }} repo={REPO} />);
    // Each line says why, not only that it failed.
    expect(await screen.findByText("Couldn't load coverage: boom")).toBeInTheDocument();
    expect(screen.getByText("Couldn't load coverage: boom")).toHaveAttribute("role", "alert");
    expect(screen.getByText("Couldn't load the index errors: boom")).toBeInTheDocument();
    expect(screen.getByText("Couldn't load the recent commits: boom")).toBeInTheDocument();
    expect(screen.queryByText("No commits recorded yet.")).toBeNull();
  });
});

describe("HealthTab: coverage tiers", () => {
  const lang = (name: string, tier: string | undefined, symbols_scip = 0) => ({
    lang: name,
    ...(tier === undefined ? {} : { tier }),
    files: 3,
    files_errored: 0,
    files_first_at: "",
    files_last_at: "",
    chunks: 9,
    chunks_embedded: 9,
    chunks_described: 0,
    chunks_last_at: "",
    symbols_treesitter: 0,
    symbols_treesitter_last_at: "",
    symbols_scip,
    symbols_scip_last_at: "",
  });
  const coverage = (over: Partial<CodeCoverage> = {}): CodeCoverage => ({
    org: "dev",
    namespace: "code-app",
    as_of_commit: "abc123def456",
    languages: [
      lang("python", "compiler", 40),
      lang("typescript", "fast"),
      lang("text", "text_search_only"),
      lang("", ""),
    ],
    tiers: [],
    gaps: null,
    pr_history_from: "",
    pr_history_to: "",
    pr_history_last_fetch_at: "",
    pr_history_enabled: true,
    context_packs_last_at: "",
    summaries_last_at: "",
    ...over,
  });
  const text = (name: string, extensions: string[], files: number, next_step = ""): CodeTextLanguage => ({
    name,
    extensions,
    files,
    tier: "text_search_only",
    next_step,
  });
  const REREAD = "loom code backfill --org dev --namespace code-app --languages csharp --embed";

  async function open(cov: CodeCoverage) {
    codeCoverage.mockResolvedValue(cov);
    codeIndexErrors.mockResolvedValue({ rows: [], total: 0 });
    const view = render(<HealthTab id={{ org: "dev", namespace: "code-app" }} repo={REPO} />);
    const table = (await screen.findByRole("columnheader", { name: "Tier" })).closest("table");
    if (!table) throw new Error("no coverage table");
    // The row's Tier cell, which Click UI prefixes with the column's name for a narrow screen.
    const tierOf = (row: string) =>
      within(within(within(table).getByText(row).closest("tr") as HTMLElement).getAllByRole("cell")[1]);
    return { ...view, table, tierOf };
  }

  it("names each language's tier in the words the server uses, and says what each tier answers", async () => {
    const { table, tierOf } = await open(coverage());
    expect(
      within(table)
        .getAllByRole("columnheader")
        .map((h) => h.textContent)
        .slice(0, 3),
    ).toEqual(["Language", "Tier", "Files"]);
    expect(tierOf("python").getByText("compiler")).toBeInTheDocument();
    expect(tierOf("typescript").getByText("fast")).toBeInTheDocument();
    expect(tierOf("text").getByText("text search only")).toBeInTheDocument();
    expect(tierOf("(outside indexed paths)").getByText("—")).toBeInTheDocument();
    expect(
      screen.getByText(
        /Text search only: search and grep find the files, and no parser reads the language; any syntax symbols on a config row come from its Dockerfiles, Makefiles and CI files\./,
      ),
    ).toBeInTheDocument();
  });

  it("lists the languages searched only as text, in the server's order, with no re-read step", async () => {
    const { container } = await open(
      coverage({ text_languages: [text("Elixir", [".ex", ".exs"], 5), text("Dart", [".dart"], 1)] }),
    );
    const line = await screen.findByText("Elixir · .ex .exs · 5 files, Dart · .dart · 1 file");
    expect(line).toHaveTextContent(/^Searched only as text, with no symbols or callers: Elixir/);
    expect(screen.queryByRole("button", { name: /^Copy command/ })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("gives the command that re-reads a language not re-read yet, and copies it", async () => {
    const writeText = vi.fn(async () => undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    const { container } = await open(
      coverage({
        text_languages: [text("C# (not re-read yet)", [".cs"], 12, REREAD), text("Dart", [".dart"], 1)],
      }),
    );
    expect(await screen.findByText("C# (not re-read yet) · .cs · 12 files")).toHaveTextContent(
      "searched only as text until an operator re-reads them with",
    );
    expect(screen.getByText(REREAD)).toBeInTheDocument();
    // The language a re-read fixes is not listed again among those with no parser.
    expect(screen.getByText("Dart · .dart · 1 file")).not.toHaveTextContent("C#");
    fireEvent.click(screen.getByRole("button", { name: "Copy command for C# (not re-read yet)" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(REREAD));
    expect(await axeViolations(container)).toEqual([]);
  });

  it("names a language a compiler tier reads apart from those searched only as text", async () => {
    const { container } = await open(
      coverage({
        text_languages: [{ ...text("Scala", [".scala"], 3), tier: "compiler" }, text("Dart", [".dart"], 1)],
      }),
    );
    expect(await screen.findByText("Scala · .scala · 3 files")).toHaveTextContent(
      /^No parser; symbols and callers from a compiler tier: Scala/,
    );
    expect(screen.getByText("Dart · .dart · 1 file")).toHaveTextContent(/^Searched only as text/);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("reads a server a release behind, which sends no tier and no text-only languages", async () => {
    const { tierOf } = await open(coverage({ languages: [lang("python", undefined, 40)] }));
    expect(tierOf("python").getByText("—")).toBeInTheDocument();
    expect(screen.queryByText(/^Searched only as text/)).toBeNull();
  });
});

describe("HealthTab: spend", () => {
  it("counts every operation the rollup recorded, priced or not", async () => {
    listCostRollup.mockResolvedValueOnce({
      rows: [
        { ops: 1200, cost_usd: 0.5 },
        { ops: 34, cost_usd: 0 },
      ],
    });
    // Only the spend matters here; the other reads fail, which the tab states and moves past.
    codeCoverage.mockRejectedValue(new Error("boom"));
    codeIndexErrors.mockRejectedValue(new Error("boom"));
    render(<HealthTab id={{ org: "dev", namespace: "code-app" }} repo={REPO} />);
    expect(await screen.findByText("1,234 operations recorded in the last 7 days")).toBeInTheDocument();
  });
});

describe("HealthTab: compiler-tier cards", () => {
  it("dates the JVM tier by when the fast tier reached its commit, another tier by its advance", async () => {
    const tier = { commit: "abc123def456", lag: 0, updated_at: "2026-09-18 20:54:08", note: "", workers: [] };
    sharedIndexStatus.mockResolvedValueOnce({
      ...ST,
      compiler_tiers: [
        { ...tier, producer: "clang", tool: "scip-clang", label: "C++", watermark_key: "scip_commit", primary: true },
        {
          ...tier,
          producer: "jvm",
          tool: "scip-java",
          label: "Java / Scala",
          watermark_key: "scip_commit_jvm",
          primary: false,
        },
      ],
    } as unknown as typeof ST);
    // Only the cards matter here; the other reads fail, which the tab states and moves past.
    codeCoverage.mockRejectedValue(new Error("boom"));
    codeIndexErrors.mockRejectedValue(new Error("boom"));
    render(<HealthTab id={{ org: "dev", namespace: "code-app" }} repo={REPO} />);
    const card = async (title: string) =>
      within((await screen.findByText(title)).closest(".rounded-xl") as HTMLElement);
    expect((await card("Compiler tier · Java / Scala (scip-java) · also indexed")).getByText(/· as of /)).toBeVisible();
    expect((await card("Compiler tier · C++ (scip-clang)")).getByText(/· advanced /)).toBeVisible();
  });
});

describe("HealthTab: a failed poll", () => {
  it("keeps the last status on screen and says it could not refresh", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      codeCoverage.mockResolvedValue(null);
      codeIndexErrors.mockResolvedValue({ rows: [], total: 0 });
      codeRecentCommits.mockResolvedValue({ rows: [] });
      render(<HealthTab id={{ org: "dev", namespace: "code-app" }} repo={REPO} />);
      expect(await screen.findByText(/generic profile/)).toBeInTheDocument();
      sharedIndexStatus.mockRejectedValueOnce(new Error("boom"));
      codeIndexErrors.mockRejectedValueOnce(new Error("boom"));
      codeRecentCommits.mockRejectedValueOnce(new Error("boom"));
      await act(async () => {
        vi.advanceTimersByTime(60_000);
      });
      await waitFor(() => expect(screen.getByText(/couldn't refresh the index status/)).toBeInTheDocument());
      expect(screen.getByText(/generic profile/)).toBeInTheDocument();
      expect(screen.queryByText("Couldn't load index status")).toBeNull();
      // The sections read before keep their reads too.
      expect(screen.queryByText(/Couldn't load the index errors/)).toBeNull();
      expect(screen.queryByText(/Couldn't load the recent commits/)).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps the first failure's line while a section keeps failing, so its alert is not said again", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const down = (id: string) =>
        new ApiError({ status: 503, message: "the index store did not answer", requestId: id });
      codeCoverage.mockRejectedValueOnce(down("req-1")).mockRejectedValueOnce(down("req-2"));
      codeIndexErrors.mockResolvedValue({ rows: [], total: 0 });
      codeRecentCommits.mockResolvedValue({ rows: [] });
      render(<HealthTab id={{ org: "dev", namespace: "code-app" }} repo={REPO} />);
      const line = await screen.findByText(/^Couldn't load coverage: .*req-1/);
      const reads = codeCoverage.mock.calls.length;
      await act(async () => {
        vi.advanceTimersByTime(60_000);
      });
      await waitFor(() => expect(codeCoverage.mock.calls.length).toBeGreaterThan(reads));
      expect(line).toHaveTextContent(/req-1/);
      expect(screen.queryByText(/req-2/)).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("HealthTab: Refresh now by role", () => {
  const grant = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
    namespace: "code-app",
    role,
    status: "active",
    visibility: "private",
    description: "",
    joined_at: null,
    is_new: false,
  });
  function seed(role: MyNamespaceEntry["role"]) {
    resetNamespaceRoleCache();
    codeRefresh.mockClear();
    codeCoverage.mockResolvedValue(null);
    codeIndexErrors.mockResolvedValue({ rows: [], total: 0 });
    useStore.setState({
      whoami: { authenticated: true, subject: "p@example.com", org: "dev", roles: ["USER"], namespaces: ["code-app"] },
      myNamespaces: [grant(role)],
    });
  }
  afterEach(() => useStore.setState({ whoami: null, myNamespaces: null }));

  it("shows a reader Refresh now unavailable, named by the repository, and sends nothing", async () => {
    seed("viewer");
    render(<HealthTab id={{ org: "dev", namespace: "code-app" }} repo={REPO} />);
    const refresh = await screen.findByRole("button", { name: "Refresh now" });
    expect(refresh).toHaveAttribute("aria-disabled", "true");
    expect(refresh).toHaveAccessibleDescription(
      "Needs maintainer on acme/app @ main. A maintainer of it can grant that.",
    );
    refresh.click();
    expect(codeRefresh).not.toHaveBeenCalled();
  });

  it("keeps Refresh now unavailable for an admin claim's `*` token on a restricted repository", async () => {
    seed("admin");
    useStore.setState({
      whoami: { authenticated: true, subject: "a@example.com", org: "dev", roles: ["ADMIN"], namespaces: ["*"] },
      myNamespaces: [],
    });
    const restricted = { ...REPO, classification: "restricted" } as CodeRepoSummary;
    render(<HealthTab id={{ org: "dev", namespace: "code-app" }} repo={restricted} />);
    const refresh = await screen.findByRole("button", { name: "Refresh now" });
    expect(refresh).toHaveAttribute("aria-disabled", "true");
    expect(refresh).toHaveAccessibleDescription(
      "To change its index, your token must name code-app, and you need a direct maintainer grant on acme/app @ main.",
    );
    refresh.click();
    expect(codeRefresh).not.toHaveBeenCalled();
  });

  it("reads the grant rows for an admin claim on a restricted repository, loading until they answer", async () => {
    seed("admin");
    invalidateShared();
    let answer: (rows: MyNamespaceEntry[]) => void = () => undefined;
    listMine.mockReturnValueOnce(new Promise((r) => (answer = r)));
    useStore.setState({
      whoami: { authenticated: true, subject: "a@example.com", org: "dev", roles: ["ADMIN"], namespaces: ["code-app"] },
      myNamespaces: null,
    });
    const restricted = { ...REPO, classification: "restricted" } as CodeRepoSummary;
    render(<HealthTab id={{ org: "dev", namespace: "code-app" }} repo={restricted} />);
    const refresh = await screen.findByRole("button", { name: "Refresh now" });
    expect(refresh).toHaveAccessibleDescription("Your role on acme/app @ main is still loading.");
    await act(async () => answer([grant("admin")]));
    await waitFor(() => expect(refresh).not.toHaveAttribute("aria-disabled"));
    refresh.click();
    await waitFor(() => expect(codeRefresh).toHaveBeenCalled());
  });

  it("says a pending request to join waits for a maintainer", async () => {
    seed("viewer");
    useStore.setState({ myNamespaces: [{ ...grant("viewer"), status: "pending" }] });
    render(<HealthTab id={{ org: "dev", namespace: "code-app" }} repo={REPO} />);
    const refresh = await screen.findByRole("button", { name: "Refresh now" });
    expect(refresh).toHaveAccessibleDescription("Your request to join acme/app @ main is waiting for a maintainer.");
  });

  it("refreshes for a maintainer", async () => {
    seed("admin");
    render(<HealthTab id={{ org: "dev", namespace: "code-app" }} repo={REPO} />);
    const refresh = await screen.findByRole("button", { name: "Refresh now" });
    expect(refresh).not.toHaveAttribute("aria-disabled");
    refresh.click();
    await waitFor(() => expect(codeRefresh).toHaveBeenCalled());
  });
});
