import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";
import {
  isAuthDisabled,
  listCodeRepos,
  listKnowledge,
  setCodePrDecisions,
  setCodeRepoDocuments,
  storedToken,
  type CodeRepoDocuments,
  type CodeRepoSummary,
  type WhoAmI,
} from "../api";
import { listKnowledgeSources } from "../api/knowledgeSources";
import { confirmAction } from "../components/ConfirmDialog";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { buildCards } from "../lib/repositoryCard";
import { useStore } from "../lib/state";
import { UNFILLED_NOTE, type TrackerSource, type TrackerSourceNamespace } from "../lib/trackerSources";
import { axeViolations, unlabeledControls } from "../test/axe";
import { stubCodeFetch } from "../test/codeRepos";
import {
  BranchChip,
  branchHealth,
  RepositoryCard,
  RESTRICTED_SENTENCE,
  worstHealth,
  type CodeActions,
  type RecordActionProps,
} from "./RepositoryCard";
import { must } from "../test/must";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    isAuthDisabled: vi.fn(() => false),
    storedToken: vi.fn(() => null),
    listKnowledge: vi.fn(async () => ({ rows: [], next_cursor: null })),
    setCodeRepoDocuments: vi.fn(),
    setCodePrDecisions: vi.fn(),
  };
});
// The Documents panel's read of what was checked of the repository: none here.
vi.mock("../api/livingDocs", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/livingDocs")>()),
  repositoryChecks: vi.fn(async () => []),
}));
vi.mock("../components/ConfirmDialog", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/ConfirmDialog")>()),
  confirmAction: vi.fn(async () => true),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));
vi.mock("../api/knowledgeSources", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/knowledgeSources")>();
  return { ...actual, listKnowledgeSources: vi.fn(async () => ({ sources: SOURCES, enabled: false })) };
});

// One synced shared-credential source (hoisted: the module mock reads it).
const SOURCES = vi.hoisted(() => [
  {
    name: "design-docs",
    kind: "gdrive",
    credential_mode: "shared",
    access: "namespace",
    config: { folder_ids: ["1AbCdEfGhIjKlMnOp"], include: ["docs"] },
    items: [{ type: "folder", id: "1AbCdEfGhIjKlMnOp" }],
    created_by: "maintainer@example.com",
    created_at: "2026-10-01T00:00:00Z",
    sync: {
      requested_at: "",
      last_synced_at: "2026-10-02T00:00:00Z",
      status: "ok",
      documents_seen: 12,
      changed: 3,
      removed: 0,
      unconverted: 1,
      unconverted_reasons: { too_large: 1 },
      skipped: 0,
      error: "",
    },
  },
]);

// A repository is one list row: its name and the health of the worst branch the person
// can see, a muted summary line, and one inline action (a split button). Opened, it shows
// a table of its branches, the tracker line, a folded Settings for maintainers, and the
// docs. The card is pure over the model; every verb is a callback, so the tests read what
// the person reads and check which callback a click reaches.

const hoursAgo = (h: number) => new Date(Date.now() - h * 3600_000).toISOString().slice(0, 19).replace("T", " ");

function branch(over: Partial<CodeRepoSummary> = {}): CodeRepoSummary {
  return {
    org: "dev",
    namespace: "code-clickhouse",
    repo: "ClickHouse/ClickHouse",
    branch: "master",
    git_head: "abc123def456",
    clone_head: "abc123def456",
    fast_tier_lag: 0,
    scip_lag: 0,
    scip_py_lag: 0,
    indexed_at: hoursAgo(2),
    last_refresh_at: "",
    counts: { code_files: 31539, code_symbols: 400000 },
    join_policy: "open",
    my_status: "none",
    my_role: "",
    source: "config",
    ...over,
  };
}
function ns(over: Partial<TrackerSourceNamespace> = {}): TrackerSourceNamespace {
  return {
    namespace: "tracker-clickhouse",
    kind: "tracker",
    visibility: "private",
    repos: ["ClickHouse/ClickHouse"],
    classification: "standard",
    join_policy: "open",
    registered: true,
    member_role: "",
    pending_role: "",
    ...over,
  };
}
const PRIVATE = ns({ namespace: "tracker-example-private", classification: "restricted", join_policy: "approval" });
function source(over: Partial<TrackerSource> = {}): TrackerSource {
  return {
    name: "qa",
    origin: "config",
    host: "abc123xyz9.us-east-2.aws.example.com",
    port: 8443,
    database: "qa_intelligence",
    configured: true,
    contract: {
      ok: true,
      summary: "every table and column present",
      checked_at: "2026-09-16T17:27:00Z",
      optional_present: [],
      features: {},
    },
    breaker: { state: "CLOSED", consecutive_failures: 0 },
    freshness: { issues: 22583, prs: 65334, last_refresh_at: new Date(Date.now() - 3 * 60_000).toISOString() },
    namespaces: [ns(), PRIVATE],
    ...over,
  };
}

function actions() {
  const code: CodeActions = {
    onOpen: vi.fn(),
    onJoin: vi.fn(),
    onRequest: vi.fn(),
    onCancel: vi.fn(),
    onLeave: vi.fn(),
    onJoinAll: vi.fn(),
    onLeaveAll: vi.fn(),
    onManage: vi.fn(),
    onAddBranch: vi.fn(),
    onRefresh: vi.fn(),
    onRemove: vi.fn(),
    onDocumentsChanged: vi.fn(),
  };
  const record: RecordActionProps = {
    onOpen: vi.fn(),
    onJoin: vi.fn(),
    onRequest: vi.fn(),
    onCancel: vi.fn(),
    onLeave: vi.fn(),
  };
  return { code, record };
}

const FEED_RUN = { provider: "github", last_run_at: "2026-09-16T17:27:00+00:00", ok: true, error: "" };

/** Mounts the card opened (the page folds it by default; `open: false` mounts it as the page does). */
function mount(
  repos: CodeRepoSummary[],
  sources: TrackerSource[],
  busy: string | null = null,
  {
    open = true,
    trackerNote,
    delegated = false,
    claim,
  }: { open?: boolean; trackerNote?: string; delegated?: boolean; claim?: string[] } = {},
) {
  const a = actions();
  const [card] = buildCards(repos, sources, delegated, claim);
  const utils = render(
    <RepositoryCard
      card={card}
      busy={busy}
      code={a.code}
      record={a.record}
      defaultOpen={open}
      trackerNote={trackerNote}
    />,
  );
  return { ...utils, ...a, card };
}

/** Opens the inline action's menu (the split button's chevron). */
async function openActionMenu(user: ReturnType<typeof userEvent.setup>, repo = "ClickHouse/ClickHouse") {
  await user.click(screen.getByRole("button", { name: `More actions for ${repo}` }));
  return screen.findByRole("menu");
}

/** Opens a branch row's menu in the branch table. */
async function openBranchMenu(user: ReturnType<typeof userEvent.setup>, branchName: string) {
  const name = `Actions for ClickHouse/ClickHouse @ ${branchName}`;
  await user.click(screen.getByRole("button", { name }));
  return screen.findByRole("menu", { name });
}

describe("branchHealth: one vocabulary for an index's health", () => {
  it.each(["queued", "cloning", "indexing", "embedding"] as const)(
    "shows a readable first index in progress before a completed head exists (%s)",
    (stage) => {
      const building = branch({ readable: true, git_head: "", indexed_at: "", stage });
      expect(branchHealth(building)).toMatchObject({ text: "Indexing", state: "info" });
    },
  );

  it.each(["not_member", "token_scope"] as const)("requires access for a redacted branch (%s)", (reason) => {
    const redacted = branch({
      readable: false,
      unreadable_reason: reason,
      classification: "restricted",
      join_policy: "approval",
      git_head: "",
      clone_head: "",
      indexed_at: "",
      counts: {},
    });
    expect(branchHealth(redacted)).toMatchObject({ text: "Access required", state: "neutral" });
    expect(branchHealth({ ...redacted, stage: "error" }).text).toBe("Access required");
    expect(branchHealth({ ...redacted, stage: "indexing" }).text).toBe("Access required");
    expect(branchHealth({ ...redacted, git_head: "abc123", fast_tier_lag: 42 }).text).toBe("Access required");
    expect(worstHealth([redacted, branch()])?.text).toBe("Up to date");
    expect(worstHealth([branch(), redacted])?.text).toBe("Up to date");
    expect(branchHealth({ ...redacted, readable: true }).text).toBe("Not indexed");
  });

  it("names every state with its badge colour", () => {
    expect(branchHealth(branch())).toMatchObject({ text: "Up to date", state: "success" });
    expect(branchHealth(branch({ fast_tier_lag: 412 }))).toMatchObject({
      text: "Behind 412 commits",
      state: "warning",
    });
    expect(branchHealth(branch({ fast_tier_lag: 1 })).text).toBe("Behind 1 commit");
    expect(branchHealth(branch({ fast_tier_lag: 1, scip_producer: "go" })).detail).toContain(
      "search 1 commit behind, exact cross-file calls 0 commits behind",
    );
    expect(branchHealth(branch({ fast_tier_lag: -1 }))).toMatchObject({ text: "Freshness unknown", state: "neutral" });
    expect(branchHealth(branch({ fast_tier_lag: -1, scip_lag: 7 })).text).toBe("Freshness unknown");
    expect(branchHealth(branch({ scip_producer: "", scip_lag: -1 })).detail).not.toContain("cross-file");
    expect(branchHealth(branch({ scip_lag: 7 })).text).toBe("Calls catching up");
    expect(branchHealth(branch({ indexed_at: hoursAgo(30), clone_head: "ffff00001111" }))).toMatchObject({
      text: "Stale",
      state: "warning",
    });
    // An old index whose remote has not moved is up to date.
    expect(branchHealth(branch({ indexed_at: hoursAgo(30) })).text).toBe("Up to date");
    expect(branchHealth(branch({ fetch_overdue: true })).text).toBe("Mirror fetch overdue");
    expect(branchHealth(branch({ git_head: "", indexed_at: "", stage: "indexing" }))).toMatchObject({
      text: "Indexing",
      state: "info",
    });
    expect(branchHealth(branch({ git_head: "", indexed_at: "" }))).toMatchObject({
      text: "Not indexed",
      state: "neutral",
    });
    expect(branchHealth(branch({ stage: "error", stage_detail: '{"reason":"auth refused"}' }))).toMatchObject({
      text: "Index failed",
      state: "danger",
      detail: expect.stringContaining("auth refused"),
    });
    expect(branchHealth(branch({ searchable: false }))).toMatchObject({ text: "Not searchable", state: "neutral" });
  });

  it("the row shows the worst branch, its detail naming the branch and its heads", () => {
    const worst = must(
      worstHealth([branch(), branch({ namespace: "b", branch: "25.8", fast_tier_lag: 412 })]),
      "worst branch",
    );
    expect(worst.text).toBe("Behind 412 commits");
    expect(worst.detail).toMatch(/^25\.8: 412 commits merged but not yet indexed/);
    expect(worst.detail).toContain("abc123def456");
    expect(worstHealth([])).toBeNull();
  });
});

describe("RepositoryCard: the row", () => {
  it.each([false, true])("shows access instead of indexing health for a redacted row (opened: %s)", (open) => {
    mount(
      [
        branch({
          readable: false,
          unreadable_reason: "not_member",
          classification: "restricted",
          join_policy: "approval",
          git_head: "",
          clone_head: "",
          indexed_at: "",
          counts: {},
        }),
      ],
      [],
      null,
      { open },
    );
    expect(screen.getAllByText("Access required").length).toBeGreaterThan(0);
    expect(screen.getByText("Restricted")).toBeInTheDocument();
    expect(screen.queryByText("Not indexed")).not.toBeInTheDocument();
    expect(screen.queryByText("Up to date")).not.toBeInTheDocument();
  });

  it("folded: name and health on line 1, the muted summary on line 2, the split button; the body only once opened — and passes axe", async () => {
    const user = userEvent.setup();
    const { container } = mount(
      [branch({ my_status: "member", my_role: "admin" }), branch({ namespace: "code-ch-25-8", branch: "25.8" })],
      [source()],
      null,
      { open: false },
    );
    const card = screen.getByRole("region", { name: "ClickHouse/ClickHouse" });
    const toggle = within(card).getByRole("button", { name: "ClickHouse/ClickHouse" });
    expect(within(card).getByRole("heading", { level: 2, name: "ClickHouse/ClickHouse" })).toContainElement(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(within(card).getByText("Up to date")).toBeInTheDocument();
    // A join policy is not a status: an open repository carries no badge for it.
    expect(within(card).queryByText("open", { exact: true })).toBeNull();
    expect(within(card).queryByText("Restricted")).toBeNull();
    expect(within(card).getByText("2 branches · 31,539 files · indexed 2h ago · you read 1 of 2")).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "Open" })).toBeInTheDocument();
    expect(within(card).queryByRole("table")).toBeNull();
    expect(within(card).queryByRole("group", { name: "Tracker" })).toBeNull();
    expect(within(card).queryByText("Settings")).toBeNull();
    expect(unlabeledControls(container)).toEqual([]);
    expect(await axeViolations(container)).toEqual([]);

    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(document.getElementById(must(toggle.getAttribute("aria-controls"), "aria-controls"))).toBeInTheDocument();
    expect(within(card).getByRole("table", { name: "ClickHouse/ClickHouse branches" })).toBeInTheDocument();
    expect(within(card).getByRole("group", { name: "Tracker" })).toBeInTheDocument();
    expect(within(card).getByText("Settings")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);

    await user.click(toggle);
    expect(within(card).queryByRole("table")).toBeNull();
  });

  it("restricted shows a neutral Restricted badge; the health badge is the worst branch's", () => {
    mount(
      [
        branch({ join_policy: "approval", classification: "restricted" }),
        branch({ namespace: "b", branch: "25.8", fast_tier_lag: 412, classification: "restricted" }),
      ],
      [],
      null,
      { open: false },
    );
    expect(screen.getByText("Restricted")).toBeInTheDocument();
    expect(screen.getByText("Behind 412 commits")).toBeInTheDocument();
    expect(screen.queryByText("Up to date")).toBeNull();
  });

  it("no branch name is ever in a button's label", () => {
    mount(
      [branch(), branch({ namespace: "b", branch: "25.8" }), branch({ namespace: "c", branch: "25.7" })],
      [source()],
    );
    const card = screen.getByRole("region", { name: "ClickHouse/ClickHouse" });
    for (const b of within(card).getAllByRole("button")) {
      const name = b.getAttribute("aria-label") ?? b.textContent ?? "";
      if (name.startsWith("Actions for ")) continue; // a row menu is named after its row
      expect(name, b.outerHTML).not.toMatch(/\b(master|25\.8|25\.7)\b/);
    }
  });

  it("not joined: Join joins the trunk directly; its menu offers each branch, Join all, Choose branches and maintainer access", async () => {
    const user = userEvent.setup();
    const { code, card } = mount(
      [
        branch(),
        branch({ namespace: "b", branch: "25.8" }),
        branch({ namespace: "c", branch: "25.7", join_policy: "approval" }),
      ],
      [],
      null,
      { open: false },
    );
    const [master, b258, b257] = must(card.code, "code facet").branches;
    expect(screen.getByText("3 branches · 31,539 files · indexed 2h ago · not joined")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Join" }));
    expect(code.onJoin).toHaveBeenCalledWith(master);

    let menu = await openActionMenu(user);
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((m) => m.textContent),
    ).toEqual([
      "Join master",
      "Join 25.8",
      "Request access to 25.7",
      "Join all 3 branches",
      "Choose branches…",
      "Request maintainer access",
    ]);
    await user.click(within(menu).getByRole("menuitem", { name: "Join 25.8" }));
    expect(code.onJoin).toHaveBeenLastCalledWith(b258);
    menu = await openActionMenu(user);
    await user.click(within(menu).getByRole("menuitem", { name: "Request access to 25.7" }));
    expect(code.onRequest).toHaveBeenCalledWith(b257, "viewer");
    menu = await openActionMenu(user);
    await user.click(within(menu).getByRole("menuitem", { name: "Join all 3 branches" }));
    expect(code.onJoinAll).toHaveBeenCalledWith(must(card.code, "code").joinable);
    menu = await openActionMenu(user);
    await user.click(within(menu).getByRole("menuitem", { name: "Choose branches…" }));
    expect(code.onManage).toHaveBeenCalledWith(card.code);
    menu = await openActionMenu(user);
    await user.click(within(menu).getByRole("menuitem", { name: "Request maintainer access" }));
    expect(code.onRequest).toHaveBeenLastCalledWith(master, "admin");
  });

  it("a delegated token is offered a maintainer request only on a restricted repository and within an admin claim", async () => {
    const user = userEvent.setup();
    onTestFinished(() => useStore.setState({ whoami: null }));
    const asks = async (rows: CodeRepoSummary[], whoami: WhoAmI) => {
      useStore.setState({ whoami });
      mount(rows, []);
      const menu = await openActionMenu(user);
      const found = within(menu).queryByRole("menuitem", { name: "Request maintainer access" }) !== null;
      cleanup();
      return found;
    };
    const delegated: WhoAmI = { authenticated: true, subject: "sa:t", org: "dev", delegated: true };
    // The creator's admin, capped at a writer claim.
    const capped = branch({ my_role: "writer", classification: "standard" });
    expect(await asks([capped], delegated)).toBe(false);
    const restricted = { ...capped, classification: "restricted" as const };
    expect(await asks([restricted], { ...delegated, roles: ["admin"] })).toBe(true);
    expect(await asks([restricted], { ...delegated, roles: ["writer"] })).toBe(false);
    // A held trunk: its own grant is there already, and what refuses it is not its role.
    const held = { ...restricted, my_role: "" as const, my_status: "member" as const, readable: false };
    expect(
      await asks([held, branch({ namespace: "b", branch: "25.8", join_policy: "approval" })], {
        ...delegated,
        roles: ["admin"],
      }),
    ).toBe(false);
    expect(await asks([capped], { ...delegated, delegated: false })).toBe(true);
  });

  it("the split button's menu half is a named, focusable button that opens from the keyboard", async () => {
    const user = userEvent.setup();
    mount([branch()], [], null, { open: false });
    const more = screen.getByRole("button", { name: "More actions for ClickHouse/ClickHouse" });
    more.focus();
    expect(more).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(await screen.findByRole("menu")).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(more).toHaveFocus();
  });

  it("read: Open opens the branch you read; the menu opens any of them and leaves them all", async () => {
    const user = userEvent.setup();
    const { code, card } = mount(
      [
        branch({ my_status: "member", my_role: "viewer" }),
        branch({ namespace: "b", branch: "25.8", my_status: "member", my_role: "viewer" }),
        branch({ namespace: "c", branch: "25.7" }),
      ],
      [],
      null,
      { open: false },
    );
    const [master, b258] = must(card.code, "code facet").branches;
    expect(screen.getByText("3 branches · 31,539 files · indexed 2h ago · you read 2 of 3")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Open" }));
    expect(code.onOpen).toHaveBeenCalledWith(master);
    const menu = await openActionMenu(user);
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((m) => m.textContent),
    ).toEqual([
      "Open master",
      "Open 25.8",
      "Join 25.7",
      "Leave all 2 branches",
      "Choose branches…",
      "Request maintainer access",
    ]);
    await user.click(within(menu).getByRole("menuitem", { name: "Open 25.8" }));
    expect(code.onOpen).toHaveBeenLastCalledWith(b258);
    await openActionMenu(user);
    await user.click(screen.getByRole("menuitem", { name: "Leave all 2 branches" }));
    expect(code.onLeaveAll).toHaveBeenCalledWith(must(card.code, "code").branches);
  });

  it("everything restricted: Request access; the restricted sentence shows once", async () => {
    const user = userEvent.setup();
    const { code, card } = mount([branch({ join_policy: "approval" })], [source({ namespaces: [PRIVATE] })]);
    expect(screen.getByText("Restricted")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Request access" }));
    expect(code.onRequest).toHaveBeenCalledWith(must(card.code, "code").branches[0], "viewer");
    expect(screen.getAllByText(RESTRICTED_SENTENCE)).toHaveLength(1);
  });

  it("a pending request: a Requested badge whose menu withdraws it", async () => {
    const user = userEvent.setup();
    const { code, card } = mount([branch({ my_status: "pending", join_policy: "approval" })], [], null, {
      open: false,
    });
    expect(screen.getByText("Requested")).toBeInTheDocument();
    expect(screen.getByText(/1 branch requested$/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Withdraw/ })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Actions for ClickHouse/ClickHouse" }));
    await user.click(await screen.findByRole("menuitem", { name: "Withdraw request" }));
    expect(code.onCancel).toHaveBeenCalledWith(must(card.code, "code").branches[0]);
  });

  it("a record-only row (a tracker naming no indexed repository) summarises the record and joins it", async () => {
    const user = userEvent.setup();
    const { record, card } = mount(
      [],
      [source({ namespaces: [ns({ namespace: "tracker-widgets", repos: ["Acme/widgets"] })] })],
      null,
      { open: false },
    );
    expect(screen.getByRole("region", { name: "Acme/widgets" })).toBeInTheDocument();
    expect(screen.getByText("22,583 issues · 65,334 PRs · not joined")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Join" }));
    expect(record.onJoin).toHaveBeenCalledWith(must(card.record, "record").namespaces[0], false);
    cleanup();
    const held = ns({ namespace: "tracker-widgets", repos: ["Acme/widgets"], member_role: "viewer", held_role: "" });
    mount([], [source({ namespaces: [held] })], null, { open: false });
    expect(screen.getByText("22,583 issues · 65,334 PRs · joined, not readable")).toBeInTheDocument();
    cleanup();
    const dry = source({
      configured: false,
      breaker: { state: "unconfigured", consecutive_failures: 0 },
      freshness: {},
      namespaces: [ns({ registered: false })],
    });
    mount([branch()], [dry], null, { open: false });
    expect(screen.getByText("1 branch · 31,539 files · indexed 2h ago · not joined")).toBeInTheDocument();
  });

  it("busy disables every verb; the disclosure stays usable", () => {
    mount([branch()], [source()], "code-clickhouse");
    const card = screen.getByRole("region", { name: "ClickHouse/ClickHouse" });
    const toggle = within(card).getByRole("button", { name: "ClickHouse/ClickHouse" });
    for (const b of within(card).getAllByRole("button")) {
      if (b === toggle || b.getAttribute("aria-label")?.startsWith("Actions for ")) continue;
      expect(b.hasAttribute("disabled") || b.getAttribute("aria-disabled") === "true", b.outerHTML).toBe(true);
    }
    expect(toggle).toBeEnabled();
  });
});

describe("RepositoryCard: the branch table", () => {
  it("one row per branch: health, lag, last indexed, files, symbols and your access — and passes axe", async () => {
    const { container } = mount(
      [
        branch({ my_status: "member", my_role: "viewer" }),
        branch({ namespace: "b", branch: "25.8", fast_tier_lag: 412, counts: { code_files: 30000, code_symbols: 1 } }),
        branch({ namespace: "c", branch: "25.7", my_status: "pending", join_policy: "approval" }),
        branch({ namespace: "d", branch: "click-ui", git_head: "", indexed_at: "", counts: undefined }),
      ],
      [],
    );
    const table = screen.getByRole("table", { name: "ClickHouse/ClickHouse branches" });
    const rows = within(table).getAllByRole("row").slice(1);
    // Click UI repeats the column's header inside each cell for its phone layout; read past it.
    const heads = ["Branch", "Health", "Behind", "Last indexed", "Files", "Symbols", "Access", "Actions"];
    const values = rows.map((r) =>
      within(r)
        .getAllByRole("cell")
        // ListTime may add the absolute time for screen readers; the visible value leads.
        .map((c, i) =>
          (c.textContent ?? "")
            .replace(heads[i], "")
            .replace(/ \(.* UTC\)$/, "")
            .trim(),
        ),
    );
    expect(values).toEqual([
      ["master", "Up to date", "—", "2h ago", "31,539", "400,000", "Reading", ""],
      ["25.8", "Behind 412 commits", "412", "2h ago", "30,000", "1", "—", ""],
      ["25.7", "Up to date", "—", "2h ago", "31,539", "400,000", "Requested", ""],
      ["click-ui", "Not indexed", "—", "—", "—", "—", "—", ""],
    ]);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("each row's menu: Open, Refresh and Leave on a branch you read; Join on an open one; Withdraw on a request", async () => {
    const user = userEvent.setup();
    const { code, card } = mount(
      [
        branch({ my_status: "member", my_role: "viewer" }),
        branch({ namespace: "b", branch: "25.8" }),
        branch({ namespace: "c", branch: "25.7", my_status: "pending", join_policy: "approval" }),
      ],
      [],
    );
    const [master, b258, b257] = must(card.code, "code").branches;
    let menu = await openBranchMenu(user, "master");
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((m) => m.textContent),
    ).toEqual(["Open", "Refresh", "Leave"]);
    await user.click(within(menu).getByRole("menuitem", { name: "Refresh" }));
    expect(code.onRefresh).toHaveBeenCalledWith(master);
    menu = await openBranchMenu(user, "master");
    await user.click(within(menu).getByRole("menuitem", { name: "Leave" }));
    expect(code.onLeave).toHaveBeenCalledWith(master);
    menu = await openBranchMenu(user, "25.8");
    await user.click(within(menu).getByRole("menuitem", { name: "Join" }));
    expect(code.onJoin).toHaveBeenCalledWith(b258);
    menu = await openBranchMenu(user, "25.7");
    await user.click(within(menu).getByRole("menuitem", { name: "Withdraw request" }));
    expect(code.onCancel).toHaveBeenCalledWith(b257);
  });

  it("a branch read through an inheriting account's creator: Open, Refresh, Re-index and Remove for a maintainer's role; no Join, no Leave", async () => {
    const user = userEvent.setup();
    const a = actions();
    const onReindex = vi.fn();
    const [card] = buildCards(
      [branch({ my_role: "admin" }), branch({ namespace: "b", branch: "25.8", my_role: "admin" })],
      [],
    );
    render(<RepositoryCard card={card} busy={null} code={{ ...a.code, onReindex }} record={a.record} defaultOpen />);
    const menu = await openBranchMenu(user, "master");
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((m) => m.textContent),
    ).toEqual(["Open", "Refresh", "Re-index after a commit…", "Remove branch"]);
    await user.click(within(menu).getByRole("menuitem", { name: "Re-index after a commit…" }));
    expect(onReindex).toHaveBeenCalledWith(must(card.code, "code").branches[0]);
    const all = await openActionMenu(user);
    const items = within(all)
      .getAllByRole("menuitem")
      .map((m) => m.textContent);
    expect(items).toEqual(["Open master", "Open 25.8", "Choose branches…"]);
  });

  it("a delegated token's own grant its gate ignores: no Open, and Leave ends it", async () => {
    const user = userEvent.setup();
    const { code, card } = mount(
      [branch({ my_status: "member", my_role: "", join_policy: "open", readable: false })],
      [],
    );
    const menu = await openBranchMenu(user, "master");
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((m) => m.textContent),
    ).toEqual(["Leave"]);
    await user.click(within(menu).getByRole("menuitem", { name: "Leave" }));
    expect(code.onLeave).toHaveBeenCalledWith(must(card.code, "code").branches[0]);
  });

  it("a branch read through an inheriting account's creator, with a request of its own: Open and Withdraw, read in the count, no second request", async () => {
    const user = userEvent.setup();
    const { code, card } = mount([branch({ my_status: "pending", my_role: "viewer", join_policy: "approval" })], []);
    const master = must(card.code, "code").branches[0];
    expect(must(card.code, "code")).toMatchObject({ joinedCount: 1, pendingCount: 0 });
    const menu = await openBranchMenu(user, "master");
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((m) => m.textContent),
    ).toEqual(["Open", "Refresh", "Withdraw request"]);
    await user.click(within(menu).getByRole("menuitem", { name: "Withdraw request" }));
    expect(code.onCancel).toHaveBeenCalledWith(master);
    const all = await openActionMenu(user);
    expect(within(all).queryByRole("menuitem", { name: "Request maintainer access" })).toBeNull();
  });

  it("a delegated token is offered no Join or Request off a restricted namespace, and told who joins", async () => {
    const user = userEvent.setup();
    onTestFinished(() => useStore.setState({ whoami: null }));
    useStore.setState({ whoami: { authenticated: true, subject: "sa:t", org: "dev", delegated: true } });
    const standard = { readable: false, classification: "standard" as const };
    mount(
      [branch(standard), branch({ ...standard, namespace: "b", branch: "25.8", join_policy: "approval" })],
      [source({ namespaces: [ns({ repos: ["ClickHouse/ClickHouse"] })] })],
      null,
      { delegated: true },
    );
    expect(screen.queryByRole("button", { name: /^Join|^Request/ })).toBeNull();
    // A branch row's menu would hold Join or Request alone: it has nothing to offer.
    expect(screen.queryByRole("button", { name: "Actions for ClickHouse/ClickHouse @ master" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Actions for ClickHouse/ClickHouse @ 25.8" })).toBeNull();
    await user.hover(screen.getByText("Public: closed"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Not joinable with this token — the account that created it joins",
    );
  });

  const UNREAD = { readable: false, classification: "standard" as const };
  const CREATOR = "not joined — the account that created this token joins";
  it.each<[string, Partial<CodeRepoSummary>[], boolean, string]>([
    ["a delegated token", [UNREAD], true, `1 branch · 31,539 files · indexed 2h ago · ${CREATOR}`],
    ["any other caller", [UNREAD], false, "1 branch · 31,539 files · indexed 2h ago · not joined"],
    [
      "a delegated token on a closed rule",
      [{ ...UNREAD, join_policy: "closed" }],
      true,
      "1 branch · 31,539 files · indexed 2h ago · not joined",
    ],
    [
      "a delegated token a restricted branch does not name",
      [{ readable: false, classification: "restricted", join_policy: "approval", unreadable_reason: "token_scope" }],
      true,
      "1 branch · 31,539 files · indexed 2h ago · not joined",
    ],
    [
      "a delegated token holding a grant its gate ignores",
      [
        { ...UNREAD, my_status: "member" },
        { ...UNREAD, namespace: "b", branch: "25.8" },
      ],
      true,
      "2 branches · 31,539 files · indexed 2h ago · joined, not readable",
    ],
    [
      "a delegated token whose request waits",
      [{ ...UNREAD, my_status: "pending" }],
      true,
      "1 branch · 31,539 files · indexed 2h ago · 1 branch requested",
    ],
  ])("the collapsed summary's standing for %s on a repository it cannot read", (_who, overs, delegated, text) => {
    mount(overs.map(branch), [], null, { open: false, delegated });
    expect(screen.getByText(text)).toBeInTheDocument();
  });

  it("the collapsed summary says not joined beside a tracker scope a delegated token can request", () => {
    // The public scope is the creator's to join; the private one takes the token's own request.
    mount([branch(UNREAD)], [source()], null, { open: false, delegated: true });
    expect(screen.getByText("1 branch · 31,539 files · indexed 2h ago · not joined")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Request access" })).toBeInTheDocument();
    cleanup();
    mount([], [source()], null, { open: false, delegated: true });
    expect(screen.getByText("22,583 issues · 65,334 PRs · not joined")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Request access" })).toBeInTheDocument();
    cleanup();
    // A grant of the token's own on a branch keeps its word beside the tracker's Request.
    mount([branch({ ...UNREAD, my_status: "member" })], [source()], null, { open: false, delegated: true });
    expect(screen.getByText("1 branch · 31,539 files · indexed 2h ago · joined, not readable")).toBeInTheDocument();
  });

  it("the collapsed summary tells a delegated token who joins a tracker scope it cannot read", () => {
    mount([], [source({ namespaces: [ns()] })], null, { open: false, delegated: true });
    expect(screen.getByText(`22,583 issues · 65,334 PRs · ${CREATOR}`)).toBeInTheDocument();
    cleanup();
    mount([], [source({ namespaces: [ns()] })], null, { open: false });
    expect(screen.getByText("22,583 issues · 65,334 PRs · not joined")).toBeInTheDocument();
    cleanup();
    // Outside the token's claim no grant reaches a tracker scope: the creator's join admits nothing.
    mount([], [source({ namespaces: [ns()] })], null, { open: false, delegated: true, claim: ["tracker-other"] });
    expect(screen.getByText("22,583 issues · 65,334 PRs · not joined")).toBeInTheDocument();
    cleanup();
    mount([], [source({ namespaces: [ns()] })], null, { open: false, delegated: true, claim: ["*"] });
    expect(screen.getByText(`22,583 issues · 65,334 PRs · ${CREATOR}`)).toBeInTheDocument();
  });

  it("Join all sends the branches a join reaches, not every branch", async () => {
    const user = userEvent.setup();
    const { code } = mount(
      [
        branch({ my_role: "viewer", my_status: "member" }),
        branch({ namespace: "b", branch: "25.8" }),
        branch({ namespace: "c", branch: "25.7" }),
      ],
      [],
      null,
      { open: false },
    );
    const menu = await openActionMenu(user);
    await user.click(within(menu).getByRole("menuitem", { name: "Join all 2 branches" }));
    expect(code.onJoinAll).toHaveBeenCalledWith([
      expect.objectContaining({ branch: "25.8" }),
      expect.objectContaining({ branch: "25.7" }),
    ]);
  });

  it("a branch chip tells a delegated token the account that created it joins", async () => {
    const user = userEvent.setup();
    onTestFinished(() => useStore.setState({ whoami: null }));
    useStore.setState({ whoami: { authenticated: true, subject: "sa:t", org: "dev", delegated: true } });
    render(
      <BranchChip
        b={branch({ branch: "25.8", readable: false, classification: "standard" })}
        busy={false}
        onOpen={vi.fn()}
        onRequest={vi.fn()}
        onCancel={vi.fn()}
      />,
    );
    await user.hover(screen.getByText("25.8: closed"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Not joinable with this token — the account that created it joins",
    );
  });

  it("a delegated token is told the rule where the rule itself admits no join", async () => {
    const user = userEvent.setup();
    onTestFinished(() => useStore.setState({ whoami: null }));
    useStore.setState({ whoami: { authenticated: true, subject: "sa:t", org: "dev", delegated: true } });
    mount([], [source({ namespaces: [ns({ join_policy: "closed" })] })], null, { delegated: true });
    await user.hover(screen.getByText("Public: closed"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Not joinable — a maintainer adds readers directly");
  });

  it("a restricted branch a delegated token does not name offers no request to its maintainers", () => {
    const unnamed = {
      join_policy: "approval" as const,
      classification: "restricted" as const,
      readable: false,
      unreadable_reason: "token_scope" as const,
    };
    mount([branch(unnamed), branch({ ...unnamed, namespace: "b", branch: "25.8" })], []);
    // Nor a card menu: every branch of Choose branches… would be disabled; nor the sentence
    // that explains a Request.
    expect(screen.queryByRole("button", { name: "Actions for ClickHouse/ClickHouse" })).toBeNull();
    expect(screen.queryByText(RESTRICTED_SENTENCE)).toBeNull();
    expect(screen.queryByRole("button", { name: "Actions for ClickHouse/ClickHouse @ master" })).toBeNull();
    expect(screen.queryByRole("button", { name: /^More actions|^Join|^Request/ })).toBeNull();
  });

  it("Leave all counts every branch held by a grant of the caller's own, read or not", async () => {
    const user = userEvent.setup();
    const { code, card } = mount(
      [
        branch({ my_status: "member", my_role: "viewer" }),
        branch({ namespace: "b", branch: "25.8", my_status: "member", my_role: "", readable: false }),
      ],
      [],
    );
    await openActionMenu(user);
    await user.click(screen.getByRole("menuitem", { name: "Leave all 2 branches" }));
    expect(code.onLeaveAll).toHaveBeenCalledWith(must(card.code, "code").branches);
  });

  it("a card whose branches are all held has no verb, and still offers Leave all", async () => {
    const user = userEvent.setup();
    const held = { my_status: "member" as const, my_role: "" as const, readable: false };
    // Beside a branch to join, the line says what the Join does.
    mount([branch(held), branch({ namespace: "b", branch: "25.8" })], []);
    expect(screen.getByText(/^2 branches · .* · not joined$/)).toBeInTheDocument();
    cleanup();
    const { code, card } = mount([branch(held), branch({ ...held, namespace: "b", branch: "25.8" })], []);
    expect(screen.getByText(/^2 branches · .* · joined, not readable$/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Actions for ClickHouse/ClickHouse" }));
    await user.click(screen.getByRole("menuitem", { name: "Leave all 2 branches" }));
    expect(code.onLeaveAll).toHaveBeenCalledWith(must(card.code, "code").branches);
  });

  it("Leave all counts the branches held, not one read through an inheriting account's creator", async () => {
    const user = userEvent.setup();
    const { code, card } = mount(
      [
        branch({ my_status: "member", my_role: "viewer" }),
        branch({ namespace: "b", branch: "25.8", my_status: "member", my_role: "viewer" }),
        branch({ namespace: "c", branch: "25.7", my_role: "admin" }),
      ],
      [],
    );
    await openActionMenu(user);
    await user.click(screen.getByRole("menuitem", { name: "Leave all 2 branches" }));
    expect(code.onLeaveAll).toHaveBeenCalledWith(must(card.code, "code").branches);
  });

  it("a maintainer removes a branch added from the dashboard, and adds one from the table's foot", async () => {
    const user = userEvent.setup();
    const { code, card } = mount([branch({ my_status: "member", my_role: "admin", source: "registry" })], []);
    const master = must(card.code, "code").branches[0];
    const menu = await openBranchMenu(user, "master");
    await user.click(within(menu).getByRole("menuitem", { name: "Remove branch" }));
    expect(code.onRemove).toHaveBeenCalledWith(master);
    const add = screen.getByRole("button", { name: "Add branch" });
    expect(screen.getAllByRole("button", { name: "Add branch" })).toHaveLength(1);
    await user.click(add);
    expect(code.onAddBranch).toHaveBeenCalledWith(card.code);
  });

  it("a maintainer removes a configured branch too; a reader has no Remove branch", async () => {
    const user = userEvent.setup();
    const { code, card } = mount([branch({ my_status: "member", my_role: "admin", source: "config" })], []);
    let menu = await openBranchMenu(user, "master");
    await user.click(within(menu).getByRole("menuitem", { name: "Remove branch" }));
    expect(code.onRemove).toHaveBeenCalledWith(must(card.code, "code").branches[0]);
    cleanup();
    mount([branch({ my_status: "member", my_role: "viewer", source: "config" })], []);
    menu = await openBranchMenu(user, "master");
    expect(within(menu).queryByRole("menuitem", { name: "Remove branch" })).toBeNull();
  });

  it("offers no Remove branch on a branch this token does not name, which the server refuses", async () => {
    const user = userEvent.setup();
    mount([branch({ my_status: "member", my_role: "admin", unreadable_reason: "token_scope" })], []);
    const menu = await openBranchMenu(user, "master");
    expect(within(menu).queryByRole("menuitem", { name: "Remove branch" })).toBeNull();
  });

  it("a maintainer of any branch removes the whole repository from the card's menu", async () => {
    const user = userEvent.setup();
    const a = actions();
    const onRemoveAll = vi.fn();
    const [card] = buildCards(
      [
        branch({ my_status: "member", my_role: "admin", source: "config" }),
        branch({ namespace: "code-clickhouse-25-8", branch: "25.8", my_status: "member" }),
      ],
      [],
    );
    render(<RepositoryCard card={card} busy={null} code={{ ...a.code, onRemoveAll }} record={a.record} defaultOpen />);
    await openActionMenu(user);
    await user.click(screen.getByRole("menuitem", { name: "Remove repository…" }));
    expect(onRemoveAll).toHaveBeenCalledWith(card.code);
    cleanup();
    const [read] = buildCards([branch({ my_status: "member", my_role: "viewer" })], []);
    render(<RepositoryCard card={read} busy={null} code={{ ...a.code, onRemoveAll }} record={a.record} defaultOpen />);
    const menu = await openActionMenu(user);
    expect(within(menu).queryByRole("menuitem", { name: "Remove repository…" })).toBeNull();
  });

  it("offers no retirement of a configured branch where the page manages no repository", async () => {
    const user = userEvent.setup();
    const a = actions();
    const onRemoveAll = vi.fn();
    const [card] = buildCards([branch({ my_status: "member", my_role: "admin", source: "config" })], []);
    render(
      <RepositoryCard
        card={card}
        busy={null}
        code={{ ...a.code, onRemoveAll, selfService: false }}
        record={a.record}
        defaultOpen
      />,
    );
    const menu = await openBranchMenu(user, "master");
    expect(within(menu).queryByRole("menuitem", { name: "Remove branch" })).toBeNull();
    await user.keyboard("{Escape}");
    const all = await openActionMenu(user);
    expect(within(all).queryByRole("menuitem", { name: "Remove repository…" })).toBeNull();
  });

  it("no Add branch for a reader or where the page cannot add", async () => {
    mount([branch({ my_status: "member", my_role: "viewer" })], []);
    expect(screen.queryByRole("button", { name: "Add branch" })).toBeNull();
    cleanup();
    const a = actions();
    const [card] = buildCards([branch({ my_role: "admin", my_status: "member" })], []);
    render(
      <RepositoryCard
        card={card}
        busy={null}
        code={{ ...a.code, onAddBranch: undefined }}
        record={a.record}
        defaultOpen
      />,
    );
    expect(screen.queryByRole("button", { name: "Add branch" })).toBeNull();
  });
});

describe("RepositoryCard: the tracker line", () => {
  it("names the tracker, its counts and its scopes; a scope chip joins after a confirm, a restricted one requests", async () => {
    const user = userEvent.setup();
    const { record, card } = mount([branch()], [source()]);
    const rec = screen.getByRole("group", { name: "Tracker" });
    expect(within(rec).getByText(/22,583 issues · 65,334 PRs/)).toBeInTheDocument();
    expect(within(rec).getByText(/refreshed 3m ago/)).toBeInTheDocument();
    const [pub, priv] = must(card.record, "record").namespaces;
    await user.click(within(rec).getByRole("button", { name: "Public: not joined, join" }));
    expect(record.onJoin).toHaveBeenCalledWith(pub, true);
    await user.click(within(rec).getByRole("button", { name: "Private (restricted): not joined, request access" }));
    expect(record.onRequest).toHaveBeenCalledWith(priv);
    // Diagnostics stay off a reader's card.
    expect(screen.queryByText(/example\.com/)).toBeNull();
    expect(screen.queryByText("Settings")).toBeNull();
  });

  it("a read scope opens and leaves from the line", async () => {
    const user = userEvent.setup();
    const { record, card } = mount(
      [branch({ my_status: "member", my_role: "viewer" })],
      [source({ namespaces: [ns({ member_role: "viewer" }), PRIVATE] })],
    );
    const tracker = must(card.record, "record").namespaces[0];
    const rec = screen.getByRole("group", { name: "Tracker" });
    await user.click(within(rec).getByRole("button", { name: "Public: reading" }));
    expect(record.onOpen).toHaveBeenCalledWith(tracker);
    await user.click(within(rec).getByRole("button", { name: "Leave · tracker" }));
    expect(record.onLeave).toHaveBeenCalledWith(tracker);
  });

  it("a scope read through an inheriting account's creator opens, offers no join, and has no grant to leave", async () => {
    const user = userEvent.setup();
    const { record, card } = mount([branch()], [source({ namespaces: [ns({ held_role: "admin" }), PRIVATE] })]);
    const facet = must(card.record, "record");
    expect(facet).toMatchObject({ maintained: true });
    expect(facet.joined.map((n) => n.ns.namespace)).toEqual([facet.namespaces[0].ns.namespace]);
    const rec = screen.getByRole("group", { name: "Tracker" });
    await user.click(within(rec).getByRole("button", { name: "Public: reading" }));
    expect(record.onOpen).toHaveBeenCalledWith(facet.namespaces[0]);
    expect(within(rec).queryByRole("button", { name: /^Leave/ })).toBeNull();
  });

  it("a delegated token's own grant its gate ignores is not read, and is left from the line by its scope", async () => {
    const user = userEvent.setup();
    const { record, card } = mount(
      [branch()],
      [source({ namespaces: [ns({ member_role: "viewer", held_role: "" }), PRIVATE] })],
    );
    const scope = must(card.record, "record").namespaces[0];
    const rec = screen.getByRole("group", { name: "Tracker" });
    // No join, which would change nothing: the creator's join is what admits the token.
    expect(within(rec).getByText("Public: joined, not readable")).toBeInTheDocument();
    expect(within(rec).queryByRole("button", { name: /^Public:/ })).toBeNull();
    await user.click(within(rec).getByRole("button", { name: "Leave · Public" }));
    expect(record.onLeave).toHaveBeenCalledWith(scope);
  });

  it("a request of the account's own beside a role read through its creator is withdrawn from the line", async () => {
    const user = userEvent.setup();
    const { record, card } = mount(
      [branch()],
      [source({ namespaces: [ns({ held_role: "viewer", pending_role: "admin" }), PRIVATE] })],
    );
    const scope = must(card.record, "record").namespaces[0];
    const rec = screen.getByRole("group", { name: "Tracker" });
    expect(within(rec).getByRole("button", { name: "Public: reading" })).toBeInTheDocument();
    await user.click(within(rec).getByRole("button", { name: "Withdraw request · tracker" }));
    expect(record.onCancel).toHaveBeenCalledWith(scope);
  });

  it("says Not linked when no tracker covers the repository, and says when trackers are not available here", () => {
    mount([branch()], []);
    expect(within(screen.getByRole("group", { name: "Tracker" })).getByText("Not linked")).toBeInTheDocument();
    cleanup();
    mount([branch()], [], null, { trackerNote: "Trackers are not available on this deployment yet." });
    expect(
      within(screen.getByRole("group", { name: "Tracker" })).getByText(
        "Trackers are not available on this deployment yet.",
      ),
    ).toBeInTheDocument();
  });

  it("an unconfigured record says 'no credential'; a registering scope has nothing to click", () => {
    const dry = source({
      configured: false,
      breaker: { state: "unconfigured", consecutive_failures: 0 },
      freshness: {},
      namespaces: [ns({ registered: false })],
    });
    mount([branch()], [dry]);
    expect(screen.getByText("No credential")).toBeInTheDocument();
    expect(screen.getByText("Public · registering…")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Public/ })).toBeNull();
  });

  it("a tracker nothing fills says so", async () => {
    const { container } = mount(
      [branch()],
      [source({ feed: null, freshness: { issues: 0, prs: 0, last_refresh_at: "" } })],
    );
    const rec = screen.getByRole("group", { name: "Tracker" });
    expect(within(rec).getByText("Nothing fills it yet")).toBeInTheDocument();
    expect(within(rec).getByText(UNFILLED_NOTE)).toBeInTheDocument();
    expect(within(rec).getByText(/0 issues · 0 PRs/)).toBeInTheDocument();
    // The sentence sits between the counts line and the scopes.
    const scopes = within(rec).getByRole("list", { name: "Tracker scopes" });
    expect(scopes.previousElementSibling).toHaveTextContent(UNFILLED_NOTE);
    expect(await axeViolations(container)).toEqual([]);
  });

  it.each([
    ["a reported run", { feed: FEED_RUN, freshness: { issues: 0, prs: 0, last_refresh_at: "" } }],
    ["rows", { feed: null }],
    ["no report from the server", { freshness: { issues: 0, prs: 0, last_refresh_at: "" } }],
  ] as const)("a tracker with %s shows no warning", (_, over) => {
    mount([branch()], [source(over)]);
    const rec = screen.getByRole("group", { name: "Tracker" });
    expect(within(rec).queryByText("Nothing fills it yet")).toBeNull();
    expect(within(rec).queryByText(UNFILLED_NOTE)).toBeNull();
  });
});

describe("RepositoryCard: Settings, for maintainers", () => {
  it("is folded; opened it holds the access and the details — source, host, database, origin, branch namespaces — and passes axe", async () => {
    const user = userEvent.setup();
    const a = actions();
    a.code.onSetAccess = vi.fn();
    const [card] = buildCards([branch({ my_role: "admin", my_status: "member" })], [source()]);
    const { container } = render(
      <RepositoryCard card={card} busy={null} code={a.code} record={a.record} defaultOpen />,
    );
    const settings = screen.getByRole("button", { name: "Settings" });
    expect(settings).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("button", { name: "Access" })).toBeNull();
    await user.click(settings);
    expect(settings).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("button", { name: "Access" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Join policy" })).toBeInTheDocument();
    const src = screen.getByRole("group", { name: "Tracker qa" });
    expect(within(src).getByText("abc123xyz9.us-east-2.aws.example.com:8443")).toBeInTheDocument();
    expect(within(src).getByText("qa_intelligence")).toBeInTheDocument();
    expect(within(src).getByText("set up by the operator")).toBeInTheDocument();
    expect(within(src).getByText("ready — Read live; every table and column Loom needs is there.")).toBeInTheDocument();
    const codeDetails = screen.getByRole("group", { name: "Code details" });
    expect(within(codeDetails).getByText(/code-clickhouse · abc123def456/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /rotate|retire|check now/i })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("a reader never sees Settings or the source's host", () => {
    mount([branch({ my_status: "member", my_role: "viewer" })], [source()]);
    expect(screen.queryByText("Settings")).toBeNull();
    expect(screen.queryByText(/8443/)).toBeNull();
  });

  const switches = {
    namespace: "code-clickhouse",
    offers: true,
    effects: { offers: "loom pr decisions prints a decisions block to paste into PR descriptions." },
    undecided: 2,
    set_at: "2026-09-16T17:00:00.000Z",
  };
  // When the save in `mountSwitches` stored the switch.
  const SAVED_AT = "2026-09-16T17:27:00.000Z";

  it("settings shows decisions group only with pr_decisions", async () => {
    const user = userEvent.setup();
    // The server sends `pr_decisions` only on the rows of a trunk the caller maintains.
    const { code, rerender, record } = mount([branch({ my_status: "member", my_role: "admin" })], []);
    await user.click(screen.getByRole("button", { name: "Settings" }));
    expect(screen.queryByRole("group", { name: "Decisions and pull requests" })).toBeNull();

    const [card] = buildCards([branch({ my_status: "member", my_role: "admin", pr_decisions: switches })], []);
    rerender(<RepositoryCard card={card} busy={null} code={code} record={record} defaultOpen />);
    const group = screen.getByRole("group", { name: "Decisions and pull requests" });
    expect(within(group).getByRole("switch", { name: "Decisions blocks in PR descriptions" })).toBeChecked();
    expect(within(group).getByRole("link", { name: "Review" })).toBeInTheDocument();
  });

  it("pr_decisions alone opens Settings: an admin by its token's claim holds no grant", async () => {
    const user = userEvent.setup();
    mount([branch({ my_role: "", pr_decisions: switches })], []);
    await user.click(screen.getByRole("button", { name: "Settings" }));
    const group = screen.getByRole("group", { name: "Decisions and pull requests" });
    expect(within(group).getByRole("switch", { name: "Decisions blocks in PR descriptions" })).toBeChecked();
    expect(screen.queryByRole("button", { name: "Access" })).toBeNull();
  });

  /** A maintainer's card after a save turned the switch off at `SAVED_AT`, with the row still
   *  saying on, and `reread`, the page's next read of the repositories. */
  async function mountSwitches(user: ReturnType<typeof userEvent.setup>) {
    const rows = (offers: boolean, set_at: string) => [
      branch({ my_status: "member", my_role: "admin", pr_decisions: { ...switches, offers, set_at } }),
    ];
    const out = mount(rows(true, switches.set_at), []);
    const reread = (offers: boolean, set_at: string) => {
      const [card] = buildCards(rows(offers, set_at), []);
      out.rerender(<RepositoryCard card={card} busy={null} code={out.code} record={out.record} defaultOpen />);
    };
    await user.click(screen.getByRole("button", { name: "Settings" }));
    const toggle = () =>
      within(screen.getByRole("group", { name: "Decisions and pull requests" })).getByRole("switch", {
        name: "Decisions blocks in PR descriptions",
      });
    vi.mocked(setCodePrDecisions).mockResolvedValueOnce({
      org: "dev",
      namespace: "code-clickhouse",
      offers: false,
      previous_offers: true,
      effects: switches.effects,
      set_at: SAVED_AT,
    });
    await user.click(toggle());
    await waitFor(() => expect(out.code.onDocumentsChanged).toHaveBeenCalledOnce());
    return { ...out, reread, toggle };
  }

  it("a folded card opens again on the switch a save stored", async () => {
    const user = userEvent.setup();
    // The row keeps saying on: the listing serves the switch from a cached status.
    const { toggle } = await mountSwitches(user);
    const fold = screen.getByRole("button", { name: "ClickHouse/ClickHouse" });
    await user.click(fold);
    expect(screen.queryByRole("switch", { name: "Decisions blocks in PR descriptions" })).toBeNull();
    await user.click(fold);
    await user.click(screen.getByRole("button", { name: "Settings" }));
    expect(toggle()).not.toBeChecked();
  });

  it("a row older than a switch save does not undo it", async () => {
    const user = userEvent.setup();
    const { reread, toggle } = await mountSwitches(user);
    // One process answers with the saved switch; another still serves the status it cached.
    reread(false, SAVED_AT);
    reread(true, switches.set_at);
    expect(toggle()).not.toBeChecked();
  });

  it("a row set after a switch save shows another writer's switch", async () => {
    const user = userEvent.setup();
    const { reread, toggle } = await mountSwitches(user);
    // Another maintainer turned the switch back on after this save.
    reread(true, "2026-09-16T17:30:00.000Z");
    expect(toggle()).toBeChecked();
  });

  it("a failing schema reads as such, and its admin gets a link to the Trackers list", async () => {
    const user = userEvent.setup();
    const bad = source({
      contract: {
        ok: false,
        summary: "missing tables: github_checks",
        checked_at: "2026-09-16T17:27:00Z",
        optional_present: [],
        features: {},
      },
      breaker: { state: "OPEN", consecutive_failures: 5 },
      namespaces: [ns({ member_role: "admin" })],
      origin: "registry",
    });
    const a = actions();
    const [card] = buildCards([branch()], [bad]);
    render(<RepositoryCard card={card} busy={null} code={a.code} record={a.record} adminOpsPresent defaultOpen />);
    await user.click(screen.getByText("Settings"));
    expect(
      screen.getByText("schema failing — Reads are paused until the views match: missing tables: github_checks."),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Check, rotate or retire in Trackers" })).toHaveAttribute(
      "href",
      "#tracker-qa",
    );
  });
});

// The repository's trackers as they are (`bound_trackers`, primary first), each in a line
// that says what agents get from it; Link another (trackers listing the repository
// first), Make primary, Unlink; Add a tracker when self-service is on. A maintainer's
// tracker line carries them.
describe("RepositoryCard — the tracker links", () => {
  const other = source({
    name: "kj",
    origin: "registry",
    namespaces: [ns({ namespace: "tracker-kj", repos: ["Acme/kj"], member_role: "admin" })],
  });
  const desk = source({
    name: "helpdesk",
    origin: "registry",
    namespaces: [ns({ namespace: "tracker-helpdesk", repos: ["ClickHouse/ClickHouse"], member_role: "admin" })],
  });

  function mountAdmin(bound: string | string[], { register = true } = {}) {
    const a = actions();
    a.code.onSetSource = vi.fn();
    a.code.onSetAccess = vi.fn();
    if (register) a.code.onRegisterSource = vi.fn();
    const sources = [source(), other, desk];
    a.code.trackerSources = sources;
    const row = branch({
      my_status: "member",
      my_role: "admin",
      bound_trackers: Array.isArray(bound) ? bound : bound ? [bound] : [],
    });
    const card = must(
      buildCards([row], sources).find((c) => c.repo === "ClickHouse/ClickHouse"),
      "ClickHouse card",
    );
    render(<RepositoryCard card={card} busy={null} code={a.code} record={a.record} defaultOpen />);
    return a;
  }
  const line = () => screen.getByRole("group", { name: "Tracker link" });

  it("lives in the tracker line, not in Settings", () => {
    mountAdmin("tracker-clickhouse");
    expect(screen.getByRole("group", { name: "Tracker" })).toContainElement(line());
    cleanup();
  });

  it("one link: says it with its counts; Link another offers the trackers listing the repository first and appends", async () => {
    const a = mountAdmin("tracker-clickhouse");
    expect(line()).toHaveTextContent(
      "Linked to qa · public — 22,583 issues · 65,334 PRs. Agents in this repository's checkout see them.",
    );
    expect(within(line()).queryByRole("button", { name: /Make .* primary/ })).toBeNull();
    await userEvent.click(within(line()).getByRole("button", { name: "Link another tracker" }));
    const select = screen.getByRole("button", { name: "Tracker" });
    expect(select).toHaveTextContent("qa · private");
    expect(screen.getByText(/stays primary/)).toBeInTheDocument();
    await userEvent.click(select);
    expect(Array.from(document.querySelectorAll("[cui-select-group-name]")).map((g) => g.textContent)).toEqual([
      "Trackers listing ClickHouse/ClickHouse",
      "Other trackers — they answer nothing for ClickHouse/ClickHouse",
    ]);
    await userEvent.click(screen.getByText("kj"));
    expect(
      screen.getByText("kj lists Acme/kj, not ClickHouse/ClickHouse: it would answer nothing here."),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Link" }));
    expect(a.code.onSetSource).toHaveBeenCalledWith(expect.objectContaining({ repo: "ClickHouse/ClickHouse" }), [
      "tracker-clickhouse",
      "tracker-kj",
    ]);
    expect(await axeViolations(document.body)).toEqual([]);
    cleanup();
  });

  it("marks a tracker the caller holds no admin grant on, and says a new link needs its admin", async () => {
    const a = mountAdmin("tracker-helpdesk");
    expect(line()).not.toHaveTextContent("deployment's map");
    await userEvent.click(within(line()).getByRole("button", { name: "Link another tracker" }));
    expect(screen.getByText("A new link needs an admin of the tracker.")).toBeInTheDocument();
    const select = screen.getByRole("button", { name: "Tracker" });
    expect(select).toHaveTextContent("qa · public — no admin grant");
    const hint = "You hold no admin grant on qa · public; Loom links it only if your token administers it.";
    expect(screen.getByText(hint)).toBeInTheDocument();
    await userEvent.click(select);
    expect(screen.getByText("qa · private — no admin grant")).toBeInTheDocument();
    await userEvent.click(screen.getByText("kj"));
    expect(screen.queryByText(hint)).toBeNull();
    expect(screen.getByText("A new link needs an admin of the tracker.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Link" }));
    expect(a.code.onSetSource).toHaveBeenCalledWith(expect.anything(), ["tracker-helpdesk", "tracker-kj"]);
    expect(await axeViolations(document.body)).toEqual([]);
    cleanup();
  });

  it("says a change stores every link it sends, naming those the caller holds no admin grant on", () => {
    mountAdmin(["tracker-clickhouse", "tracker-helpdesk", "tracker-example-private"]);
    expect(line()).toHaveTextContent(
      "If these links come from the deployment's map, any change here stores them, which needs an admin of each; " +
        "you hold no admin grant on qa · public, qa · private.",
    );
    cleanup();
  });

  it("several links: the primary is marked and said; Make primary reorders, Unlink removes", async () => {
    const a = mountAdmin(["tracker-clickhouse", "tracker-helpdesk"]);
    const items = within(screen.getByRole("list", { name: "Linked trackers" })).getAllByRole("listitem");
    expect(items).toHaveLength(2);
    expect(within(items[0]).getByText("Primary", { exact: true })).toBeInTheDocument();
    expect(within(items[1]).queryByText("Primary", { exact: true })).toBeNull();
    expect(line()).toHaveTextContent("Agents search all 2; a lookup by number (#123, a PR's facts) reads qa · public");
    await userEvent.click(screen.getByRole("button", { name: "Make helpdesk primary" }));
    expect(a.code.onSetSource).toHaveBeenLastCalledWith(expect.anything(), ["tracker-helpdesk", "tracker-clickhouse"]);
    await userEvent.click(screen.getByRole("button", { name: "Unlink qa · public" }));
    expect(a.code.onSetSource).toHaveBeenLastCalledWith(expect.anything(), ["tracker-helpdesk"]);
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
    cleanup();
  });

  it("warns inline when a link answers nothing, and says when there is none", () => {
    mountAdmin("tracker-kj");
    expect(line()).toHaveTextContent(
      "Linked to kj, but it lists Acme/kj, not ClickHouse/ClickHouse — agents get nothing from it here.",
    );
    cleanup();
    mountAdmin("");
    expect(line()).toHaveTextContent("Not linked. Agents in this repository's checkout see no issues or PRs.");
    expect(within(line()).getByRole("button", { name: "Link a tracker" })).toBeInTheDocument();
    cleanup();
    mountAdmin("tracker-gone");
    expect(line()).toHaveTextContent(
      "Linked to tracker-gone, which is not in the tracker list — retired, or private to you.",
    );
    cleanup();
  });

  it("offers Add a tracker only when self-service is on", async () => {
    const a = mountAdmin("tracker-clickhouse");
    await userEvent.click(screen.getByRole("button", { name: /Add a tracker/ }));
    expect(a.code.onRegisterSource).toHaveBeenCalled();
    cleanup();
    mountAdmin("tracker-clickhouse", { register: false });
    expect(screen.queryByRole("button", { name: /Add a tracker/ })).toBeNull();
    cleanup();
  });
});

// The Docs facet reads the docs namespace the rows name, and offers Add to a writer
// of that namespace only.
describe("RepositoryCard — docs", () => {
  it("shows the Docs facet for the trunk's docs namespace; Add only for a writer there", async () => {
    const rows = [
      branch({ my_status: "member", my_role: "viewer", docs_namespace: "code-clickhouse" }),
      branch({
        namespace: "code-ch-25-8",
        branch: "25.8",
        my_status: "member",
        my_role: "admin",
        docs_namespace: "code-clickhouse",
      }),
    ];
    mount(rows, []);
    expect(screen.getByRole("group", { name: "Docs" })).toBeInTheDocument();
    expect(
      await screen.findByText(/No documents yet\. Anyone who can write to the repository adds them\./),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add a document" })).toBeNull();
    cleanup();
    mount([branch({ my_status: "member", my_role: "admin", docs_namespace: "code-clickhouse" })], []);
    expect(await screen.findByRole("button", { name: "Add a document" })).toBeInTheDocument();
    cleanup();
    mount([branch({ my_status: "member", my_role: "viewer" })], []); // no docs namespace: no Docs facet
    expect(screen.queryByRole("group", { name: "Docs" })).toBeNull();
    cleanup();
  });
});

// Under the attached documents: the repository's Markdown files as documents. A maintainer
// of the trunk sets the option; everyone who reads the card sees its state.
describe("RepositoryCard — Markdown files as documents", () => {
  const OFF: CodeRepoDocuments = {
    enabled: false,
    paths: ["**/*.md"],
    link_template: "",
    namespace: "code-clickhouse",
    count: 0,
    head: "",
    left_out: 0,
  };
  const ON: CodeRepoDocuments = {
    ...OFF,
    enabled: true,
    paths: ["docs/**/*.md"],
    link_template: "https://example.com/blob/{commit}/{path}",
    count: 1234,
    head: "0123456789abcdef0123456789abcdef01234567",
    left_out: 2,
  };
  const TEMPLATE = "https://github.com/acme/widgets/blob/{commit}/{path}";
  const EFFECTS = "Turning it on puts clickhouse's Markdown in loom_search for everyone who reads it.";
  // What the server sends on every row besides the option, also while the documents are on.
  const SERVED = { repo_id: "r-1", can_enable: true, enable_effects: EFFECTS };

  afterEach(() => {
    vi.mocked(setCodeRepoDocuments).mockReset();
    vi.mocked(confirmAction).mockReset().mockResolvedValue(true);
    vi.mocked(toast).mockClear();
  });

  function mountWith(documents: CodeRepoDocuments | undefined, my_role: "viewer" | "admin" = "admin") {
    const rows = (entry: CodeRepoDocuments | undefined) => [
      branch({ my_status: "member", my_role, docs_namespace: "code-clickhouse", documents: entry }),
    ];
    const out = mount(rows(documents), []);
    // The page read the repositories again: the mounted card is given the row that read brought.
    const reread = (entry: CodeRepoDocuments) => {
      const [card] = buildCards(rows(entry), []);
      out.rerender(<RepositoryCard card={card} busy={null} code={out.code} record={out.record} defaultOpen />);
    };
    return { ...out, reread, section: () => screen.getByRole("region", { name: "Markdown files as documents" }) };
  }
  const stored = (over: Partial<CodeRepoDocuments>) => ({ org: "dev", ...ON, ...over });

  it("the section is drawn from the row the page's own read brings", async () => {
    onTestFinished(() => {
      vi.unstubAllGlobals();
    });
    stubCodeFetch(() => [
      branch({ my_status: "member", my_role: "admin", docs_namespace: "code-clickhouse", documents: ON }),
    ]);
    const rows = await listCodeRepos("dev");
    // The answer is projected to the page's field list: a key the list does not name is
    // gone, and `documents` is there because the server sends it on every row.
    expect(rows[0]).not.toHaveProperty("scip_py_lag");
    expect(rows[0].documents).toEqual(ON);

    mount(rows, []);
    const section = screen.getByRole("region", { name: "Markdown files as documents" });
    expect(within(section).getByRole("switch", { name: "Markdown files as documents" })).toBeChecked();
    expect(within(section).getByText(/1,234 files are documents, at commit 0123456789ab/)).toBeInTheDocument();
  });

  it("saving sends enabled, paths and the link template", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodeRepoDocuments).mockResolvedValue(
      stored({ paths: ["docs/**/*.md", "README.md"], link_template: TEMPLATE }),
    );
    const { section, code } = mountWith(OFF);
    const toggle = within(section()).getByRole("switch", { name: "Markdown files as documents" });
    // Off: the switch, and neither a count nor the fields.
    expect(toggle).not.toBeChecked();
    expect(within(section()).queryByText(/are documents|is a document|left out/)).toBeNull();
    expect(within(section()).queryByLabelText("Paths")).toBeNull();
    const save = within(section()).getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();

    await user.click(toggle);
    const paths = within(section()).getByLabelText("Paths");
    expect(paths).toHaveValue("**/*.md");
    // The three placeholders are named under the link field.
    const link = within(section()).getByLabelText("Link template");
    const help = must(document.getElementById(must(link.getAttribute("aria-describedby"), "the link's help")), "help");
    for (const name of ["{branch}", "{path}", "{commit}"]) expect(help).toHaveTextContent(name);
    await user.clear(paths);
    await user.click(paths);
    await user.paste("docs/**/*.md\n\n  README.md  \n");
    await user.click(link);
    await user.paste(`  ${TEMPLATE} `);
    await user.click(save);

    expect(setCodeRepoDocuments).toHaveBeenCalledExactlyOnceWith("dev", "code-clickhouse", {
      enabled: true,
      paths: ["docs/**/*.md", "README.md"],
      link_template: TEMPLATE,
    });
    // The form holds the option as stored, the page reads the repositories again, and the
    // attached-documents list says where the files went.
    expect(await within(section()).findByLabelText("Paths")).toHaveValue("docs/**/*.md\nREADME.md");
    expect(within(section()).getByRole("button", { name: "Save" })).toBeDisabled();
    expect(code.onDocumentsChanged).toHaveBeenCalledOnce();
    expect(toast).toHaveBeenCalledExactlyOnceWith(
      expect.stringContaining("brings its Markdown files over as documents"),
      "ok",
    );
    expect(within(section()).getByText("The next ingest pass brings the files over.")).toBeInTheDocument();
    expect(await screen.findByRole("region", { name: "Documents" })).toBeInTheDocument();
  });

  // A server that serves the anchor options takes them with the save; one that ignores a
  // field it was sent says so rather than reading as saved: the fields it stored are saved
  // and the card is told, and the ignored one stays as edited.
  it("saves the anchor options a server serves and says which one it ignored", async () => {
    const user = userEvent.setup();
    const anchored = { ...ON, auto_anchors: true, auto_anchor_exclude: [], body_marks: "demote" as const };
    // It turned Automatic anchors off and kept the excluded paths it held.
    vi.mocked(setCodeRepoDocuments).mockResolvedValue({
      ...stored({ auto_anchors: false, auto_anchor_exclude: [], body_marks: "demote" }),
      ignored_args: ["auto_anchor_exclude"],
    });
    const { section, code } = mountWith(anchored);
    const auto = within(section()).getByRole("switch", { name: "Automatic anchors" });
    expect(auto).toBeChecked();
    await user.click(auto);
    await user.click(within(section()).getByLabelText("Excluded paths"));
    await user.paste(" docs/archive/** \n");
    await user.click(within(section()).getByRole("button", { name: "Save" }));
    expect(setCodeRepoDocuments).toHaveBeenCalledExactlyOnceWith("dev", "code-clickhouse", {
      enabled: true,
      paths: ON.paths,
      link_template: ON.link_template,
      auto_anchors: false,
      auto_anchor_exclude: ["docs/archive/**"],
      body_marks: "demote",
    });
    expect(await within(section()).findByRole("status")).toHaveTextContent(
      "Not applied by this server: Excluded paths. Try again after the upgrade.",
    );
    expect(toast).not.toHaveBeenCalled();
    expect(code.onDocumentsChanged).toHaveBeenCalledOnce();
    expect(within(section()).getByRole("switch", { name: "Automatic anchors" })).not.toBeChecked();
    expect(within(section()).getByLabelText("Excluded paths")).toHaveValue(" docs/archive/** \n");
    expect(within(section()).getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("sends no anchor option to a server that serves none", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodeRepoDocuments).mockResolvedValue(stored({ link_template: TEMPLATE }));
    const { section } = mountWith(ON);
    expect(within(section()).queryByRole("switch", { name: "Automatic anchors" })).toBeNull();
    await user.click(within(section()).getByLabelText("Link template"));
    await user.clear(within(section()).getByLabelText("Link template"));
    await user.paste(TEMPLATE);
    await user.click(within(section()).getByRole("button", { name: "Save" }));
    expect(setCodeRepoDocuments).toHaveBeenCalledExactlyOnceWith("dev", "code-clickhouse", {
      enabled: true,
      paths: ON.paths,
      link_template: TEMPLATE,
    });
  });

  // With the documents off, the server's words on what turning them on does stand above the
  // button for a maintainer, and anyone else is told who can.
  it("turns repository documents on after saying what that does", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodeRepoDocuments).mockResolvedValue(stored({}));
    const { section } = mountWith({ ...OFF, ...SERVED });
    expect(within(section()).getByText(EFFECTS)).toBeInTheDocument();
    await user.click(within(section()).getByRole("button", { name: "Turn on repository documents" }));
    expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ message: EFFECTS }));
    expect(setCodeRepoDocuments).toHaveBeenCalledExactlyOnceWith("dev", "code-clickhouse", {
      enabled: true,
      paths: OFF.paths,
      link_template: OFF.link_template,
    });
    cleanup();
    const viewer = mountWith({ ...OFF, ...SERVED, can_enable: false }, "viewer");
    expect(within(viewer.section()).queryByRole("button", { name: "Turn on repository documents" })).toBeNull();
    expect(
      within(viewer.section()).getByText(/^Ask an admin of .+ to turn on repository documents\.$/),
    ).toBeInTheDocument();
  });

  // `code.repo.set_documents` refuses a repository whose entry names no host, owner and name.
  it("offers no turn-on for a repository whose files would have no address", () => {
    const { section } = mountWith({ ...OFF, ...SERVED, repo_id: "" });
    expect(within(section()).queryByText(EFFECTS)).toBeNull();
    expect(within(section()).queryByRole("button", { name: "Turn on repository documents" })).toBeNull();
  });

  it("shows neither what turning the documents on does nor Turn on while they are on", () => {
    const { section } = mountWith({ ...ON, ...SERVED });
    expect(within(section()).getByRole("switch", { name: "Markdown files as documents" })).toBeChecked();
    expect(within(section()).queryByText(EFFECTS)).toBeNull();
    expect(within(section()).queryByRole("button", { name: "Turn on repository documents" })).toBeNull();
  });

  it("more than twenty paths are refused before a call", async () => {
    const user = userEvent.setup();
    const { section } = mountWith(ON);
    const paths = within(section()).getByLabelText("Paths");
    await user.clear(paths);
    await user.click(paths);
    await user.paste(Array.from({ length: 21 }, (_, i) => `docs/${i}/*.md`).join("\n"));
    expect(within(section()).getByText("At most 20 paths; this is 21.")).toBeInTheDocument();
    expect(paths).toHaveAttribute("aria-invalid", "true");
    expect(within(section()).getByRole("button", { name: "Save" })).toBeDisabled();
    expect(setCodeRepoDocuments).not.toHaveBeenCalled();
  });

  it("turning it off saves with the hidden fields left as stored", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodeRepoDocuments).mockResolvedValue(stored({ enabled: false }));
    const { section } = mountWith(ON);
    const paths = within(section()).getByLabelText("Paths");
    await user.clear(paths);
    await user.click(paths);
    await user.paste(Array.from({ length: 21 }, (_, i) => `docs/${i}/*.md`).join("\n"));
    await user.click(within(section()).getByRole("switch", { name: "Markdown files as documents" }));
    // Off hides the fields: what they held neither blocks the save nor is sent.
    expect(within(section()).queryByLabelText("Paths")).toBeNull();
    const save = within(section()).getByRole("button", { name: "Save" });
    expect(save).toBeEnabled();
    await user.click(save);
    expect(setCodeRepoDocuments).toHaveBeenCalledExactlyOnceWith("dev", "code-clickhouse", {
      enabled: false,
      paths: ["docs/**/*.md"],
      link_template: "https://example.com/blob/{commit}/{path}",
    });
  });

  it("a folded card opens again on the option a save stored", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodeRepoDocuments).mockResolvedValue(stored({}));
    // The row keeps saying off: the listing serves the option from a cached status.
    const { section } = mountWith(OFF);
    await user.click(within(section()).getByRole("switch", { name: "Markdown files as documents" }));
    await user.click(within(section()).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(within(section()).getByRole("button", { name: "Save" })).toBeDisabled());
    const fold = screen.getByRole("button", { name: "ClickHouse/ClickHouse" });
    await user.click(fold);
    expect(screen.queryByRole("region", { name: "Markdown files as documents" })).toBeNull();
    await user.click(fold);
    expect(within(section()).getByRole("switch", { name: "Markdown files as documents" })).toBeChecked();
    expect(within(section()).getByLabelText("Paths")).toHaveValue("docs/**/*.md");
    expect(await screen.findByRole("region", { name: "Documents" })).toBeInTheDocument();
  });

  it("an untouched section follows the row when the repositories are read again", async () => {
    // A reader: the option was turned on elsewhere, and the listing's cached status caught up.
    const reader = mountWith(OFF, "viewer");
    expect(screen.getByRole("switch", { name: "Markdown files as documents" })).not.toBeChecked();
    reader.reread(ON);
    expect(screen.getByRole("switch", { name: "Markdown files as documents" })).toBeChecked();
    expect(screen.getByText(/1,234 files are documents/)).toBeInTheDocument();
    cleanup();
    // A maintainer: the form holds the row's paths and template, so a save sends those.
    const user = userEvent.setup();
    vi.mocked(setCodeRepoDocuments).mockResolvedValue(stored({ enabled: false }));
    const { section, reread } = mountWith(OFF);
    reread(ON);
    const toggle = within(section()).getByRole("switch", { name: "Markdown files as documents" });
    expect(toggle).toBeChecked();
    expect(within(section()).getByLabelText("Paths")).toHaveValue("docs/**/*.md");
    expect(within(section()).getByRole("button", { name: "Save" })).toBeDisabled();
    await user.click(toggle);
    await user.click(within(section()).getByRole("button", { name: "Save" }));
    expect(setCodeRepoDocuments).toHaveBeenCalledExactlyOnceWith("dev", "code-clickhouse", {
      enabled: false,
      paths: ["docs/**/*.md"],
      link_template: "https://example.com/blob/{commit}/{path}",
    });
  });

  it("a form somebody is editing keeps what was typed when the repositories are read again", async () => {
    const user = userEvent.setup();
    const { section, reread } = mountWith(ON);
    const link = within(section()).getByLabelText("Link template");
    await user.clear(link);
    await user.click(link);
    await user.paste(TEMPLATE);
    reread({ ...ON, paths: ["README.md"] });
    expect(within(section()).getByLabelText("Link template")).toHaveValue(TEMPLATE);
    expect(within(section()).getByLabelText("Paths")).toHaveValue("docs/**/*.md");
    expect(within(section()).getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("the card shows the row again once it says what a save stored", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodeRepoDocuments).mockResolvedValue(stored({}));
    const { section, reread, code } = mountWith(OFF);
    await user.click(within(section()).getByRole("switch", { name: "Markdown files as documents" }));
    await user.click(within(section()).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(code.onDocumentsChanged).toHaveBeenCalledOnce());
    // The row says what was saved; then the option is turned off elsewhere.
    reread(ON);
    reread({ ...ON, enabled: false });
    const fold = screen.getByRole("button", { name: "ClickHouse/ClickHouse" });
    await user.click(fold);
    await user.click(fold);
    expect(within(section()).getByRole("switch", { name: "Markdown files as documents" })).not.toBeChecked();
    expect(screen.queryByRole("region", { name: "Documents" })).toBeNull();
  });

  it("a row older than a save does not undo it", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodeRepoDocuments).mockResolvedValue(stored({}));
    const { section, reread, code } = mountWith(OFF);
    await user.click(within(section()).getByRole("switch", { name: "Markdown files as documents" }));
    await user.click(within(section()).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(code.onDocumentsChanged).toHaveBeenCalledOnce());
    // One process answers with the saved option; another still serves the status it cached before.
    reread(ON);
    reread(OFF);
    expect(within(section()).getByRole("switch", { name: "Markdown files as documents" })).toBeChecked();
    expect(within(section()).getByLabelText("Paths")).toHaveValue("docs/**/*.md");

    // A second save: a row from before either save does not undo it.
    vi.mocked(setCodeRepoDocuments).mockResolvedValue(stored({ link_template: TEMPLATE }));
    reread(ON);
    await user.clear(within(section()).getByLabelText("Link template"));
    await user.click(within(section()).getByLabelText("Link template"));
    await user.paste(TEMPLATE);
    await user.click(within(section()).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(code.onDocumentsChanged).toHaveBeenCalledTimes(2));
    reread(OFF);
    expect(within(section()).getByRole("switch", { name: "Markdown files as documents" })).toBeChecked();
    expect(within(section()).getByLabelText("Link template")).toHaveValue(TEMPLATE);
    reread(ON);
    expect(within(section()).getByLabelText("Link template")).toHaveValue(TEMPLATE);

    // A third save over an old row: the option the card showed over that row was replaced too.
    vi.mocked(setCodeRepoDocuments).mockResolvedValue(stored({ paths: ["README.md"], link_template: TEMPLATE }));
    await user.clear(within(section()).getByLabelText("Paths"));
    await user.click(within(section()).getByLabelText("Paths"));
    await user.paste("README.md");
    await user.click(within(section()).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(code.onDocumentsChanged).toHaveBeenCalledTimes(3));
    reread({ ...ON, link_template: TEMPLATE });
    expect(within(section()).getByLabelText("Paths")).toHaveValue("README.md");
  });

  it("turning it off asks for confirmation", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodeRepoDocuments).mockResolvedValue(stored({ enabled: false }));
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    const { section } = mountWith(ON);
    const toggle = within(section()).getByRole("switch", { name: "Markdown files as documents" });
    expect(toggle).toBeChecked();
    await user.click(toggle);
    await user.click(within(section()).getByRole("button", { name: "Save" }));
    expect(confirmAction).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({
        message: "The documents made from this repository's files are removed from search.",
        danger: true,
      }),
    );
    // Declined: nothing is sent and the switch stays as the person left it.
    expect(setCodeRepoDocuments).not.toHaveBeenCalled();
    expect(toggle).not.toBeChecked();

    await user.click(within(section()).getByRole("button", { name: "Save" }));
    expect(setCodeRepoDocuments).toHaveBeenCalledExactlyOnceWith("dev", "code-clickhouse", {
      enabled: false,
      paths: ["docs/**/*.md"],
      link_template: "https://example.com/blob/{commit}/{path}",
    });
    // Off again: no count, and the list drops its note.
    await waitFor(() => expect(within(section()).queryByText(/are documents/)).toBeNull());
    expect(screen.queryByRole("region", { name: "Documents" })).toBeNull();
    // Turning it on asks nothing.
    vi.mocked(setCodeRepoDocuments).mockResolvedValue(stored({}));
    await user.click(toggle);
    await user.click(within(section()).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(setCodeRepoDocuments).toHaveBeenCalledTimes(2));
    expect(confirmAction).toHaveBeenCalledTimes(2);
  });

  it("the count, the head and the left-out count are shown when on", async () => {
    const { section, container } = mountWith(ON);
    expect(within(section()).getByText(/1,234 files are documents, at commit 0123456789ab/)).toBeInTheDocument();
    expect(within(section()).getByText(/2 left out/)).toBeInTheDocument();
    expect(await screen.findByRole("region", { name: "Documents" })).toBeInTheDocument();
    // The attached-documents list asks for the documents that are not files, and the
    // Documents panel for the files.
    expect(listKnowledge).toHaveBeenCalledWith(
      { org: "dev", namespace: "code-clickhouse" },
      expect.objectContaining({ tagsNone: ["source-kind:repo_file"] }),
    );
    await waitFor(() =>
      expect(listKnowledge).toHaveBeenCalledWith(
        { org: "dev", namespace: "code-clickhouse" },
        expect.objectContaining({ tags: ["source-kind:repo_file"] }),
      ),
    );
    expect(await axeViolations(container)).toEqual([]);
    expect(unlabeledControls(container)).toEqual([]);
    cleanup();
    // One file, none left out; then on before any pass brought the files over.
    mountWith({ ...ON, count: 1, left_out: 0 });
    expect(screen.getByText(/1 file is a document, at commit 0123456789ab/)).toBeInTheDocument();
    expect(screen.queryByText(/left out/)).toBeNull();
    cleanup();
    mountWith({ ...ON, count: 0, head: "" });
    expect(screen.getByText("The next ingest pass brings the files over.")).toBeInTheDocument();
    expect(screen.queryByText(/at commit/)).toBeNull();
  });

  it("a caller without the role sees the section read-only", async () => {
    const { section, container } = mountWith(ON, "viewer");
    const toggle = within(section()).getByRole("switch", { name: "Markdown files as documents" });
    expect(toggle).toBeChecked();
    expect(toggle).toBeDisabled();
    expect(toggle).toHaveAccessibleDescription(/Needs maintainer on ClickHouse\/ClickHouse/);
    expect(within(section()).getByText("docs/**/*.md")).toBeInTheDocument();
    expect(within(section()).getByText("https://example.com/blob/{commit}/{path}")).toBeInTheDocument();
    expect(within(section()).getByText(/1,234 files are documents/)).toBeInTheDocument();
    expect(within(section()).queryByRole("textbox")).toBeNull();
    expect(within(section()).queryByRole("button", { name: "Save" })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
    cleanup();
    // Off, for a reader: the switch off and nothing else.
    mountWith(OFF, "viewer");
    expect(screen.getByRole("switch", { name: "Markdown files as documents" })).not.toBeChecked();
    expect(screen.queryByText(/are documents|left out|at commit/)).toBeNull();
  });

  it("a refused save keeps the form and shows the server's message", async () => {
    const user = userEvent.setup();
    const refusal = "link_template is an https URL: a document stores no other link";
    vi.mocked(setCodeRepoDocuments).mockRejectedValue(
      new ApiError({ status: 400, code: "VALIDATION_ERROR", message: refusal }),
    );
    const { section, code } = mountWith(OFF);
    await user.click(within(section()).getByRole("switch", { name: "Markdown files as documents" }));
    await user.click(within(section()).getByLabelText("Link template"));
    await user.paste("http://example.com/{path}");
    await user.click(within(section()).getByRole("button", { name: "Save" }));

    expect(await within(section()).findByRole("alert")).toHaveTextContent(refusal);
    // What the person typed is still there, and Save can be pressed again.
    expect(within(section()).getByRole("switch", { name: "Markdown files as documents" })).toBeChecked();
    expect(within(section()).getByLabelText("Link template")).toHaveValue("http://example.com/{path}");
    expect(within(section()).getByRole("button", { name: "Save" })).toBeEnabled();
    expect(code.onDocumentsChanged).not.toHaveBeenCalled();
    expect(screen.queryByRole("region", { name: "Documents" })).toBeNull();
    // The next save clears the message while it runs.
    vi.mocked(setCodeRepoDocuments).mockResolvedValue(stored({ link_template: "" }));
    await user.clear(within(section()).getByLabelText("Link template"));
    await user.click(within(section()).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(within(section()).queryByRole("alert")).toBeNull());
  });

  it("every control is off while a call runs", async () => {
    const user = userEvent.setup();
    let settle: (out: ReturnType<typeof stored>) => void = () => {};
    vi.mocked(setCodeRepoDocuments).mockReturnValue(
      new Promise((resolve) => {
        settle = resolve;
      }),
    );
    const { section } = mountWith(ON);
    await user.clear(within(section()).getByLabelText("Link template"));
    await user.click(within(section()).getByRole("button", { name: "Save" }));
    expect(section()).toHaveAttribute("aria-busy", "true");
    for (const control of [
      within(section()).getByRole("switch"),
      within(section()).getByLabelText("Paths"),
      within(section()).getByLabelText("Link template"),
      within(section()).getByRole("button", { name: "Save" }),
    ])
      expect(control).toBeDisabled();
    settle(stored({ link_template: "" }));
    await waitFor(() => expect(section()).not.toHaveAttribute("aria-busy"));
    expect(within(section()).getByRole("switch")).toBeEnabled();
    cleanup();
    // Another write of the card is out: the same.
    mount(
      [branch({ my_status: "member", my_role: "admin", docs_namespace: "code-clickhouse", documents: ON })],
      [],
      "x",
    );
    expect(screen.getByRole("switch", { name: "Markdown files as documents" })).toBeDisabled();
    expect(screen.getByLabelText("Paths")).toBeDisabled();
  });

  it("a stored save puts the focus on the switch", async () => {
    const user = userEvent.setup();
    vi.mocked(setCodeRepoDocuments).mockResolvedValue(stored({}));
    const { section, code } = mountWith(OFF);
    const toggle = within(section()).getByRole("switch", { name: "Markdown files as documents" });
    await user.click(toggle);
    await user.click(within(section()).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(code.onDocumentsChanged).toHaveBeenCalledOnce());
    // Save is disabled on the clean form and cannot hold the focus it had.
    expect(within(section()).getByRole("button", { name: "Save" })).toBeDisabled();
    expect(toggle).toHaveFocus();
  });

  it("a focus moved while the save runs stays where it is", async () => {
    const user = userEvent.setup();
    let settle: (out: ReturnType<typeof stored>) => void = () => {};
    vi.mocked(setCodeRepoDocuments).mockReturnValue(
      new Promise((resolve) => {
        settle = resolve;
      }),
    );
    const { section, code } = mountWith(OFF);
    await user.click(within(section()).getByRole("switch", { name: "Markdown files as documents" }));
    await user.click(within(section()).getByRole("button", { name: "Save" }));
    expect(section()).toHaveAttribute("aria-busy", "true");
    // Enabled while only the section saves.
    const more = screen.getByRole("button", { name: "More actions for ClickHouse/ClickHouse" });
    more.focus();
    settle(stored({}));
    await waitFor(() => expect(code.onDocumentsChanged).toHaveBeenCalledOnce());
    await waitFor(() => expect(section()).not.toHaveAttribute("aria-busy"));
    expect(more).toHaveFocus();
  });

  it("a server that does not serve the option shows no section", async () => {
    const user = userEvent.setup();
    // Its repository rows carry no `documents`.
    mountWith(undefined);
    await screen.findByText(/No documents yet/);
    expect(screen.queryByRole("region", { name: "Markdown files as documents" })).toBeNull();
    cleanup();
    // The op answers as absent: the section leaves, with no error.
    vi.mocked(setCodeRepoDocuments).mockRejectedValue(new ApiError({ status: 404, code: "NOT_FOUND" }));
    const { section } = mountWith(OFF);
    await user.click(within(section()).getByRole("switch", { name: "Markdown files as documents" }));
    await user.click(within(section()).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Markdown files as documents" })).toBeNull());
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

// The Sources facet follows Docs on the same namespace: a reader sees each source and its
// last sync, and only that namespace's admin gets the verbs.
describe("RepositoryCard — sources", () => {
  it("lists the sources and their last sync to a reader, with no verb", async () => {
    mount([branch({ my_status: "member", my_role: "viewer", docs_namespace: "code-clickhouse" })], []);
    const group = screen.getByRole("group", { name: "Sources" });
    expect(await within(group).findByText("design-docs")).toBeInTheDocument();
    expect(within(group).getByText("Synced")).toBeInTheDocument();
    expect(within(group).getByText("12 documents listed · 3 written · 1 not converted")).toBeInTheDocument();
    expect(within(group).getByText(/Sync is off on this deployment/)).toBeInTheDocument();
    expect(within(group).queryByRole("button", { name: "Add a source" })).toBeNull();
    expect(within(group).queryByRole("button", { name: "Actions for design-docs" })).toBeNull();
    // A reader opens the source's details from its name.
    expect(within(group).getByRole("button", { name: "design-docs" })).toBeInTheDocument();
    cleanup();
    mount([branch({ my_status: "member", my_role: "viewer" })], []); // no docs namespace: no Sources facet
    expect(screen.queryByRole("group", { name: "Sources" })).toBeNull();
  });

  it("says so when the read is refused or fails, and shows a failed turn's error", async () => {
    const reader = () =>
      mount([branch({ my_status: "member", my_role: "viewer", docs_namespace: "code-clickhouse" })], []);
    const group = () => screen.getByRole("group", { name: "Sources" });
    vi.mocked(listKnowledgeSources).mockRejectedValueOnce(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT" }));
    reader();
    expect(
      await within(group()).findByText(/Join the repository to see where its documents come from/),
    ).toBeInTheDocument();
    cleanup();
    vi.mocked(listKnowledgeSources).mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    reader();
    expect(await within(group()).findByRole("alert")).toHaveTextContent(/Couldn't load document sources/);
    expect(within(group()).getByRole("button", { name: "Retry" })).toBeInTheDocument();
    cleanup();
    const failed = { ...SOURCES[0], sync: { ...SOURCES[0].sync, status: "failed", error: "http_403" } };
    vi.mocked(listKnowledgeSources).mockResolvedValueOnce({ sources: [failed], enabled: true });
    reader();
    expect(await within(group()).findByText("Sync failed")).toBeInTheDocument();
    expect(within(group()).getByText("http_403")).toBeInTheDocument();
    expect(within(group()).queryByText(/Sync is off/)).toBeNull();
  });

  it("says a closed repository namespace with no source takes none", async () => {
    vi.mocked(listKnowledgeSources).mockResolvedValueOnce({ sources: [], enabled: true, accepts_sources: false });
    mount([branch({ my_status: "member", my_role: "admin", docs_namespace: "code-clickhouse" })], []);
    const group = screen.getByRole("group", { name: "Sources" });
    expect(await within(group).findByText(/takes no new document sources\./)).toBeInTheDocument();
    expect(within(group).queryByRole("button", { name: "Add a source" })).toBeNull();
  });

  it("gives the namespace's admin Add a source and each source's verbs", async () => {
    const user = userEvent.setup();
    mount([branch({ my_status: "member", my_role: "admin", docs_namespace: "code-clickhouse" })], []);
    const group = screen.getByRole("group", { name: "Sources" });
    expect(await within(group).findByRole("button", { name: "Add a source" })).toBeInTheDocument();
    await user.click(within(group).getByRole("button", { name: "Actions for design-docs" }));
    const menu = await screen.findByRole("menu");
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((m) => m.textContent),
    ).toEqual([
      "Check",
      "Edit items",
      "Sync now",
      "Push notifications",
      "Rotate credential",
      "Rate…",
      "Privacy and retention…",
      "Retire",
    ]);
  });
});

// Both facets offer their verbs on the rule the server gates the ops on (`canCallOn`):
// readers check the documents, writers add documents and their own connected sources;
// shared-source actions need admin.
describe("RepositoryCard — who gets the Docs and Sources verbs", () => {
  afterEach(() => {
    useStore.setState({ whoami: null });
    vi.mocked(isAuthDisabled).mockReturnValue(false);
    vi.mocked(storedToken).mockReturnValue(null);
  });

  const token = (roles: string[], namespaces = ["*"]): WhoAmI => ({
    authenticated: true,
    subject: "u@example.com",
    org: "dev",
    namespaces,
    roles,
  });

  async function verbs(over: Partial<CodeRepoSummary>, whoami: WhoAmI | null, authOff = false) {
    vi.mocked(isAuthDisabled).mockReturnValue(authOff);
    useStore.setState({ whoami });
    const my_status = over.my_role ? "member" : "none";
    mount([branch({ my_status, docs_namespace: "code-clickhouse", ...over })], []);
    const sources = screen.getByRole("group", { name: "Sources" });
    await within(sources).findByText("design-docs");
    const docs = screen.getByRole("group", { name: "Docs" });
    await within(docs).findByText(/No documents yet/);
    const out = {
      checkDocuments: within(docs).queryByRole("button", { name: "Check documents" }) !== null,
      addDocument: within(docs).queryByRole("button", { name: "Add a document" }) !== null,
      addSource: within(sources).queryByRole("button", { name: "Add a source" }) !== null,
      sourceMenu: within(sources).queryByRole("button", { name: "Actions for design-docs" }) !== null,
    };
    cleanup();
    return out;
  }
  const none = { checkDocuments: false, addDocument: false, addSource: false, sourceMenu: false };
  const reader = { ...none, checkDocuments: true };
  const writer = { checkDocuments: true, addDocument: true, addSource: true, sourceMenu: false };
  const all = { checkDocuments: true, addDocument: true, addSource: true, sourceMenu: true };

  it("auth off and an admin claim get every verb without a grant", async () => {
    expect(await verbs({ my_role: "" }, token(["PLATFORM_ADMIN"], ["local"]), true)).toEqual(all);
    expect(await verbs({ my_role: "" }, token(["ADMIN"]))).toEqual(all);
    expect(await verbs({ my_role: "" }, token(["org_admin"]))).toEqual(all);
    expect(await verbs({ my_role: "" }, token(["ADMIN"], ["code-clickhouse"]))).toEqual(all);
  });

  it("auth off with a token still stored: only the grant counts, as the server checks the token", async () => {
    vi.mocked(storedToken).mockReturnValue("a.b.c");
    const local = token(["PLATFORM_ADMIN"], ["local"]);
    expect(await verbs({ my_role: "" }, local, true)).toEqual(none);
    // A writer's own Add a source is a connected source, which needs a person signed in.
    expect(await verbs({ my_role: "writer" }, local, true)).toEqual({ ...writer, addSource: false });
    expect(await verbs({ my_role: "admin" }, local, true)).toEqual(all);
  });

  it("an admin claim on a token that does not cover the namespace, or is held to a lower grant, gets none", async () => {
    expect(await verbs({ my_role: "" }, token(["ADMIN"], ["team-x"]))).toEqual(none);
    expect(await verbs({ my_role: "viewer" }, token(["ADMIN"], ["code-clickhouse"]))).toEqual(reader);
    expect(await verbs({ my_role: "writer" }, token(["ADMIN"], ["code-clickhouse"]))).toEqual(writer);
  });

  it("a grant gets the verbs its role reaches", async () => {
    const flat = token(["WRITER"], ["team-x"]);
    expect(await verbs({ my_role: "admin" }, flat)).toEqual(all);
    expect(await verbs({ my_role: "writer" }, flat)).toEqual(writer);
    expect(await verbs({ my_role: "viewer" }, flat)).toEqual(reader);
    expect(await verbs({ my_role: "" }, flat)).toEqual(none);
    expect(await verbs({ my_role: "" }, token(["VIEWER"]))).toEqual(reader);
    expect(await verbs({ my_role: "" }, null)).toEqual(none);
  });

  it.each([{ is_service_account: true }, { org: "another-org" }])(
    "does not offer connected-source Add to an ineligible principal (%j)",
    async (over) => {
      const principal = { ...token(["WRITER"]), ...over };
      expect(await verbs({ my_role: "writer" }, principal)).toEqual({
        checkDocuments: true,
        addDocument: true,
        addSource: false,
        sourceMenu: false,
      });
    },
  );

  it("a restricted namespace needs the grant and a token naming it, never a claim alone", async () => {
    const restricted = { classification: "restricted" as const };
    const naming = token(["ADMIN"], ["code-clickhouse"]);
    expect(await verbs({ ...restricted, my_role: "" }, token(["PLATFORM_ADMIN"]))).toEqual(none);
    expect(await verbs({ ...restricted, my_role: "" }, naming)).toEqual(none);
    expect(await verbs({ ...restricted, my_role: "admin" }, token(["ADMIN"]))).toEqual(none);
    expect(await verbs({ ...restricted, my_role: "admin" }, naming)).toEqual(all);
    expect(await verbs({ ...restricted, my_role: "writer" }, naming)).toEqual(writer);
    expect(await verbs({ ...restricted, my_role: "admin" }, token(["WRITER"], ["code-clickhouse"]))).toEqual(writer);
    expect(await verbs({ ...restricted, my_role: "" }, null, true)).toEqual(all);
  });
});

describe("RepositoryCard while a write is out", () => {
  it("disables every branch row's menu item, so a second write waits for the first", async () => {
    const user = userEvent.setup();
    mount(
      [
        branch({ namespace: "a", branch: "master", my_status: "member", my_role: "viewer" }),
        branch({ namespace: "b", branch: "25.8", my_role: "", join_policy: "open" }),
      ],
      [],
      "a",
    );
    let menu = await openBranchMenu(user, "master");
    const member = within(menu).getAllByRole("menuitem");
    expect(member.map((m) => m.textContent)).toEqual(expect.arrayContaining(["Open", "Leave"]));
    for (const item of member) expect(item).toHaveAttribute("aria-disabled", "true");
    await user.keyboard("{Escape}");
    menu = await openBranchMenu(user, "25.8");
    for (const item of within(menu).getAllByRole("menuitem")) expect(item).toHaveAttribute("aria-disabled", "true");
  });

  it("disables the Withdraw request item behind a pending badge", async () => {
    const user = userEvent.setup();
    mount([branch({ namespace: "a", branch: "master", my_status: "pending" })], [], "a", { open: false });
    await user.click(screen.getByRole("button", { name: "Actions for ClickHouse/ClickHouse" }));
    const menu = await screen.findByRole("menu");
    const withdraw = within(menu).getByRole("menuitem", { name: "Withdraw request" });
    expect(withdraw).toHaveAttribute("aria-disabled", "true");
  });
});

describe("RepositoryCard: a failing tier", () => {
  const failing = {
    tier: "clang",
    state: "failing" as const,
    kind: "credential",
    error: "fatal: could not read Username for 'https://github.com'",
    fix: "No credential with access (github.com/o/private): set LOOM_CODE_GITHUB_TOKEN.",
    failing_since: hoursAgo(5),
    last_failed_at: hoursAgo(1),
    failed_passes: 12,
    last_ok_at: "",
    lag_commits: 413,
  };

  it("is the branch's worst health, and the opened card names the tier, since, lag, kind and fix", async () => {
    const ok = { ...failing, tier: "fetch", state: "ok" as const, kind: "", fix: "", failed_passes: 0 };
    const b = branch({ scip_lag: 413, tier_health: [ok, failing] });
    expect(branchHealth(b)).toMatchObject({ text: "C++ compiler tier failing", state: "warning" });
    expect(branchHealth(b).detail).toContain("12 failed passes, 413 commits behind (no credential)");
    const { container } = mount([b], []);
    const list = screen.getByTestId("repo-tier-failures");
    expect(list).toHaveTextContent("master: 12 failed passes, 413 commits behind (no credential), first failed 5h ago");
    expect(list).toHaveTextContent("Fix: No credential with access (github.com/o/private)");
    expect(within(list).queryByText("Mirror fetch")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("requires access before interpreting a failing tier or an active index", () => {
    const redacted = branch({ readable: false, tier_health: [failing], stage: "indexing", fast_tier_lag: 413 });
    expect(branchHealth(redacted)).toMatchObject({ text: "Access required", state: "neutral" });
  });

  it("a branch whose tiers are ok shows no failure list", () => {
    mount([branch({ tier_health: [{ ...failing, state: "ok" }] })], []);
    expect(screen.queryByTestId("repo-tier-failures")).toBeNull();
  });

  it("lists a dependency the tier cannot fetch with its modules and fix, without making the branch failing", () => {
    const note = {
      ...failing,
      tier: "go",
      state: "unavailable" as const,
      kind: "dependency_unavailable",
      error: "svc: go mod download failed: terminal prompts disabled",
      fix: "Go modules the error names require a module this host cannot fetch.",
      failed_passes: 0,
      lag_commits: -1,
    };
    const b = branch({ tier_health: [note] });
    expect(branchHealth(b).state).not.toBe("warning");
    mount([b], []);
    const list = screen.getByTestId("repo-tier-failures");
    expect(list).toHaveTextContent(
      "master: dependency unavailable: svc: go mod download failed: terminal prompts disabled, since 5h ago",
    );
    expect(list).toHaveTextContent("Fix: Go modules the error names require a module this host cannot fetch.");
  });

  const notBuilt = {
    ...failing,
    tier: "jvm",
    state: "unavailable" as const,
    kind: "jvm_not_built",
    error: "./ (gradle: not built by this Loom version)",
    fix: "No build root of this repository built, so its Java and Scala files get no compiler rows.",
    failed_passes: 0,
    lag_commits: -1,
  };

  it("names a JVM tree no build root built with the roots and reasons the note gives", async () => {
    const b = branch({ tier_health: [notBuilt] });
    expect(branchHealth(b).state).not.toBe("warning");
    const { container } = mount([b], []);
    const list = screen.getByTestId("repo-tier-failures");
    expect(within(list).getByText("JVM compiler tier")).toBeInTheDocument();
    expect(list).toHaveTextContent(
      "master: no build root built: ./ (gradle: not built by this Loom version), since 5h ago",
    );
    expect(list).toHaveTextContent("Fix: No build root of this repository built");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("reads a note without text as the kind alone", () => {
    mount([branch({ tier_health: [{ ...notBuilt, error: "" }] })], []);
    expect(screen.getByTestId("repo-tier-failures")).toHaveTextContent("master: no build root built, since 5h ago");
  });

  const buildFailed = {
    ...failing,
    tier: "jvm",
    kind: "jvm_build",
    error: "jvm harness: a build failed — nothing written, the window retries",
    error_line: "app: [ERROR] app/src/main/java/com/acme/App.java:[12,9] cannot find symbol",
    fix: "The repository's build failed: the error names the root and the line of its build log that says why.",
    failed_passes: 3,
    lag_commits: -1,
  };

  it("names a failed JVM build's root and cause after the kind word", async () => {
    const { container } = mount([branch({ tier_health: [buildFailed] })], []);
    const list = screen.getByTestId("repo-tier-failures");
    expect(list).toHaveTextContent(
      "master: 3 failed passes (JVM build failed): app: [ERROR] app/src/main/java/com/acme/App.java:[12,9] cannot find symbol, first failed 5h ago",
    );
    expect(list).toHaveTextContent("Fix: The repository's build failed");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("reads a failure without an error line as the kind alone", () => {
    const { error_line: _, ...older } = buildFailed;
    mount([branch({ tier_health: [older, { ...buildFailed, tier: "go", kind: "module", error_line: "" }] })], []);
    const list = screen.getByTestId("repo-tier-failures");
    expect(list).toHaveTextContent("master: 3 failed passes (JVM build failed), first failed 5h ago");
    expect(list).toHaveTextContent("master: 3 failed passes (module failed to build), first failed 5h ago");
  });

  it("names a partly built JVM tree with the roots the note gives", () => {
    const note = { ...notBuilt, kind: "jvm_partly_built", error: "svc (maven: no Java or Scala in its default build)" };
    mount([branch({ tier_health: [note] })], []);
    expect(screen.getByTestId("repo-tier-failures")).toHaveTextContent(
      "master: some sources not built: svc (maven: no Java or Scala in its default build), since 5h ago",
    );
  });
});
