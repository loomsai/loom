import { act, cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { invalidateShared } from "../lib/sharedReads";
import { MemoryInspector } from "./MemoryInspector";
// Loaded with the file, so the drawer's lazy import of each section resolves from the
// module cache and a test's time bound is not spent on that first load.
import "./DefinitionsOfName";
import "../flows/ServedRevisions";

// The drawer reads what is open. Opening a card issues memory.get alone; history,
// related, provenance and lineage are disclosures that read once when opened; the tag
// vocabulary is read when the add-tag input is focused. Which sections a person keeps
// open is remembered for the session.

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getMemory: vi.fn(async () => ({
      found: true,
      memory_key: "k1",
      value: "hello",
      memory_type: "semantic",
      pinned: false,
      tags: [],
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
      version: 1,
    })),
    memoryHistory: vi.fn(async () => ({
      rows: [
        { version: 2, value: "hello", created_at: new Date().toISOString() },
        { version: 1, value: "hallo", created_at: new Date().toISOString() },
      ],
    })),
    memoryRelated: vi.fn(async () => ({
      results: [
        { memory_key: "k2", memory_type: "semantic", content_excerpt: "x", overlap_count: 1, shared_entities: ["a"] },
      ],
    })),
    memoryLineage: vi.fn(async () => ({ steps: [] })),
    getProvenance: vi.fn(async () => ({ found: false })),
    getTaxonomy: vi.fn(async () => ({
      tags: [{ value: "ops", count: 1 }],
      entities: [],
      memory_types: [],
      memory_count: 1,
    })),
    listMemories: vi.fn(async () => ({ entries: [], total: 0 })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
    setMemory: vi.fn(async () => ({ version: 2 })),
    getRevisionRuns: vi.fn(async () => ({
      found: false,
      kind: "memory",
      key: "k1",
      since: "",
      until: "",
      revisions: [],
      revisions_total: 0,
      truncated: false,
      statement: "",
    })),
  };
});
vi.mock("../api/definitions", () => ({
  listDefinitionDisputes: vi.fn(async () => ({
    disputes: [],
    compared: 0,
    skipped: 0,
    capped: false,
    unread_names: [],
  })),
}));
import { listDefinitionDisputes } from "../api/definitions";
import { ApiError } from "../lib/errors";
import {
  getMemory,
  getProvenance,
  getRevisionRuns,
  getTaxonomy,
  listMemories,
  memoryHistory,
  memoryLineage,
  memoryRelated,
} from "../api";

const row = (namespace: string, role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace,
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});
const viewer: WhoAmI = {
  authenticated: true,
  subject: "v@example.com",
  org: "dev",
  roles: ["VIEWER"],
  namespaces: ["ns"],
};
const identity = { org: "dev", namespace: "ns", agent: "loom-ui" };

function open(memoryKey = "k1") {
  return render(<MemoryInspector identity={identity} memoryKey={memoryKey} onClose={() => {}} onChanged={() => {}} />);
}

describe("MemoryInspector reads what is open", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    invalidateShared();
    try {
      sessionStorage.clear();
    } catch {
      /* jsdom */
    }
    useStore.setState({
      authed: true,
      whoami: viewer,
      myNamespaces: [row("ns", "viewer")],
      identity,
      inspectedSection: undefined,
    });
  });
  afterEach(() => cleanup());

  it("opens with memory.get alone; the secondary reads wait for their section", async () => {
    open();
    await waitFor(() => expect(getMemory).toHaveBeenCalledTimes(1));
    await screen.findByText("hello");
    expect(memoryHistory).not.toHaveBeenCalled();
    expect(memoryRelated).not.toHaveBeenCalled();
    expect(memoryLineage).not.toHaveBeenCalled();
    expect(getProvenance).not.toHaveBeenCalled();
    expect(getTaxonomy).not.toHaveBeenCalled();
    expect(listMemories).not.toHaveBeenCalled();
    for (const name of ["Provenance", "Related", "History", "Lineage"]) {
      expect(screen.getByRole("button", { name: new RegExp(name) })).toHaveAttribute("aria-expanded", "false");
    }
  });

  it("shows procedure branches, tool names and summarized outcomes in the drawer", async () => {
    vi.mocked(getMemory).mockResolvedValueOnce({
      ...(await getMemory(identity, "k1")),
      memory_type: "procedural",
      value: {
        name: "Triage a failed job",
        situation: "A scheduled job fails",
        steps: ["Read the job runbook", "Check the job log"],
        revision: 2,
        pending_revision: { prior_revision: 1 },
        run_stats: { total: 9, ok: 7 },
        graph: {
          nodes: [
            { id: "runbook", text: "Read the job runbook", tool: "knowledge.get" },
            { id: "job.get_log", kind: "action", text: "Check the job log" },
            { id: "escalate-job", text: "Escalate to the owner" },
            { id: "escalate-library", text: "Escalate to the owner" },
            { id: "escalate-lead", text: "Escalate to the owner (escalate-job)" },
            { id: "old-runbook", text: "Read the old runbook", dead_end: true },
            { id: "old-contact", text: "Message the old contact", dead_end: true },
          ],
          edges: [
            { src: "runbook", dst: "job.get_log" },
            { src: "job.get_log", dst: "runbook", condition: "Look up a known error", ok_weight: 2, fail_weight: 1 },
            { src: "job.get_log", dst: "escalate-job", condition: "Error is unfamiliar" },
            { src: "job.get_log", dst: "escalate-lead", condition: "Owner is out" },
            { src: "runbook", dst: "escalate-library", condition: "Runbook is missing" },
            { src: "runbook", dst: "old-contact", condition: "Old contact is listed" },
          ],
        },
      },
    });
    open();
    expect(await screen.findByRole("heading", { name: "Triage a failed job" })).toBeVisible();
    expect(screen.getByText("A scheduled job fails")).toBeVisible();
    expect(screen.getByText("knowledge.get")).toBeVisible();
    expect(
      screen.getAllByText("job.get_log").find((code) => code.parentElement?.textContent === "Tool job.get_log"),
    ).toBeVisible();
    expect(screen.getByText("Read the old runbook", { selector: "p" }).closest("li")).toHaveTextContent("Inactive");
    expect(screen.queryByText("Start")).not.toBeInTheDocument();
    expect(screen.getByText("This workflow has no designated starting step.")).toBeVisible();
    expect(screen.getByText("Old contact is listed").closest("li")).toHaveTextContent(
      "Inactive step Message the old contact",
    );
    for (const [condition, id] of [
      ["Error is unfamiliar", "escalate-job"],
      ["Runbook is missing", "escalate-library"],
      ["Owner is out", "escalate-lead"],
    ]) {
      expect(screen.getByText(condition).closest("li")?.querySelector("code")).toHaveTextContent(id);
    }
    expect(screen.getByText("Look up a known error")).toBeVisible();
    expect(screen.getByText("Revision 2 · Under evaluation")).toBeVisible();
    expect(screen.getByText("7 of 9 summarized runs succeeded.")).toBeVisible();
    expect(screen.getByText("Traversals by run outcome · Successful 2 · Unsuccessful 1")).toBeVisible();
    const stored = screen.getByText(/"prior_revision": 1/);
    expect(stored).not.toBeVisible();
    fireEvent.click(screen.getByText("Stored value"));
    expect(stored).toBeVisible();
  });

  it("lists the active start before an inactive root", async () => {
    vi.mocked(getMemory).mockResolvedValueOnce({
      ...(await getMemory(identity, "k1")),
      memory_type: "procedural",
      value: {
        steps: ["Begin", "Finish"],
        graph: {
          nodes: [
            { id: "old", text: "Use the old process", dead_end: true },
            { id: "begin", text: "Begin" },
            { id: "finish", text: "Finish" },
          ],
          edges: [{ src: "begin", dst: "finish" }],
        },
      },
    });
    open();
    expect(await screen.findByRole("heading", { name: "Workflow" })).toBeVisible();
    const inactive = screen.getByText("Use the old process", { selector: "p" }).closest("li");
    expect(inactive?.parentElement?.firstElementChild).toHaveTextContent("Start Begin");
    expect(inactive).toBe(inactive?.parentElement?.lastElementChild);
  });

  it("shows a linear procedure in workflow order even when the stored nodes are reversed", async () => {
    vi.mocked(getMemory).mockResolvedValueOnce({
      ...(await getMemory(identity, "k1")),
      memory_type: "procedural",
      value: {
        steps: ["Begin", "Finish"],
        graph: {
          nodes: [
            { id: "finish", text: "Finish" },
            { id: "begin", text: "Begin" },
          ],
          edges: [{ src: "begin", dst: "finish" }],
        },
      },
    });
    open();
    expect(await screen.findByRole("heading", { name: "Steps" })).toBeVisible();
    expect(screen.getByText("Begin").nextElementSibling).toHaveTextContent("Finish");
    expect(screen.queryByRole("heading", { name: "Workflow" })).not.toBeInTheDocument();
  });

  it("reads a serialized procedure with only steps and leaves missing evidence unreported", async () => {
    vi.mocked(getMemory).mockResolvedValueOnce({
      ...(await getMemory(identity, "k1")),
      memory_type: "procedural",
      value: JSON.stringify({ steps: ["Read the deployment guide", "Check the release status"] }),
    });
    open();
    expect(await screen.findByRole("heading", { name: "Steps" })).toBeVisible();
    expect(screen.getByText("Read the deployment guide")).toHaveRole("listitem");
    expect(screen.getByText("Check the release status")).toHaveRole("listitem");
    expect(screen.queryByRole("heading", { name: "Run evidence" })).not.toBeInTheDocument();
  });

  it("renders a plain linear graph once and labels an empty run summary", async () => {
    const steps = ["Open the job log", "Check for errors"];
    vi.mocked(getMemory).mockResolvedValueOnce({
      ...(await getMemory(identity, "k1")),
      memory_type: "procedural",
      value: {
        steps,
        graph: {
          nodes: steps.map((text, i) => ({ id: `n${i + 1}`, text })),
          edges: [{ src: "n1", dst: "n2", kind: "dep", ok_weight: 0, fail_weight: 0 }],
        },
        run_stats: { total: 0, ok: 0 },
      },
    });
    open();
    expect(await screen.findByRole("heading", { name: "Steps" })).toBeVisible();
    expect(screen.getByText("Open the job log")).toHaveRole("listitem");
    expect(screen.queryByRole("heading", { name: "Workflow" })).not.toBeInTheDocument();
    expect(screen.getByText("No run outcomes summarized yet.")).toBeVisible();
  });

  it("shows the code the memory is linked to and whether it still matches", async () => {
    vi.mocked(getMemory).mockResolvedValueOnce({
      found: true,
      value: "hello",
      memory_type: "semantic",
      confidence: 1,
      pinned: false,
      tags: [],
      created_at: new Date().toISOString(),
      version: 1,
      code: [
        {
          code_namespace: "code-a",
          path: "src/a.py",
          symbol: "a::Reader::read",
          state: "changed",
          changed_since: "abc1234def",
          suggestion: "Reader.read returns bytes now",
        },
        { code_namespace: "code-a", path: "docs/b.md", symbol: "", state: "fresh", changed_since: "" },
      ],
    } as MemoryDetail);
    open();
    await screen.findByText("Linked code");
    expect(screen.getByText("a::Reader::read")).toBeInTheDocument();
    expect(screen.getByText("Code changed since abc1234")).toBeInTheDocument();
    expect(screen.getByText("Suggested: Reader.read returns bytes now")).toBeInTheDocument();
    expect(screen.getByText("docs/b.md")).toBeInTheDocument();
  });

  it("names where moved code is now and what the memory was written as", async () => {
    vi.mocked(getMemory).mockResolvedValueOnce({
      found: true,
      value: "`fetch_rows` retries twice",
      memory_type: "semantic",
      confidence: 1,
      pinned: false,
      tags: [],
      created_at: new Date().toISOString(),
      version: 1,
      code: [
        {
          code_namespace: "code-a",
          path: "src/reader.py",
          symbol: "reader::load_rows",
          start_line: 12,
          end_line: 40,
          state: "moved",
          changed_since: "",
          was_path: "src/reader.py",
          was_symbol: "reader::fetch_rows",
        },
        {
          code_namespace: "code-a",
          path: "src/b.py",
          symbol: "b::keep",
          start_line: 3,
          end_line: 9,
          state: "fresh",
          changed_since: "",
          was_path: "",
          was_symbol: "",
        },
      ],
    } as MemoryDetail);
    open();
    await screen.findByText("Linked code");
    expect(screen.getByText("reader::load_rows")).toBeInTheDocument();
    expect(screen.getByText("code-a · src/reader.py:12-40")).toBeInTheDocument();
    expect(screen.getByText("reader::fetch_rows")).toBeInTheDocument();
    expect(screen.getAllByText(/Written as/)).toHaveLength(1);
  });

  it("Last recalled counts every agent read that served the key, apart from the ranking credit", async () => {
    const base = {
      found: true,
      value: "hello",
      memory_type: "semantic",
      confidence: 1,
      pinned: false,
      tags: [],
      created_at: new Date().toISOString(),
      version: 1,
    };
    // A context pack served it twice: no ranking credit, yet recalled.
    vi.mocked(getMemory).mockResolvedValueOnce({
      ...base,
      recall_count: 0,
      last_recalled_at: null,
      served_count: 2,
      last_served_at: new Date().toISOString(),
    } as MemoryDetail);
    open();
    await screen.findByText("hello");
    expect(screen.getByText(/^2× · /)).toBeInTheDocument();
    expect(screen.getByText("Recall credit")).toBeInTheDocument();
    expect(screen.getByText("None")).toBeInTheDocument();
    expect(screen.queryByText("No agent read recorded")).not.toBeInTheDocument();
    cleanup();
    // Nothing served it.
    vi.mocked(getMemory).mockResolvedValueOnce({ ...base, recall_count: 0, served_count: 0 } as MemoryDetail);
    open();
    await screen.findByText("hello");
    expect(screen.getByText("No agent read recorded")).toBeInTheDocument();
    cleanup();
    // A bulk import seeded a count with no time and no events.
    vi.mocked(getMemory).mockResolvedValueOnce({
      ...base,
      recall_count: 9,
      last_recalled_at: null,
      served_count: 9,
      last_served_at: null,
    } as MemoryDetail);
    open();
    await screen.findByText("hello");
    expect(screen.getAllByText("9×")).toHaveLength(2); // Last recalled and Recall credit
    cleanup();
    // No served figures (an older server, or a failed lookup) and no credit: unknown.
    vi.mocked(getMemory).mockResolvedValueOnce({ ...base, recall_count: 0 } as MemoryDetail);
    open();
    await screen.findByText("hello");
    expect(screen.getByText("Not available")).toBeInTheDocument();
    expect(screen.queryByText("No agent read recorded")).not.toBeInTheDocument();
  });

  it("a saved edit re-reads the served figures, so Last recalled keeps its count", async () => {
    useStore.setState({ myNamespaces: [row("ns", "writer")], whoami: { ...viewer, roles: ["WRITER"] } });
    const served = {
      found: true,
      value: "hello",
      memory_type: "semantic",
      confidence: 1,
      pinned: false,
      tags: [],
      created_at: new Date().toISOString(),
      version: 1,
      recall_count: 0,
      served_count: 2,
      last_served_at: new Date().toISOString(),
    } as MemoryDetail;
    vi.mocked(getMemory).mockResolvedValueOnce(served).mockResolvedValueOnce(served);
    open();
    await screen.findByText(/^2× · /);
    fireEvent.click(screen.getByRole("button", { name: /^Edit$/ }));
    fireEvent.click(await screen.findByRole("button", { name: /Save new version/ }));
    await waitFor(() => expect(getMemory).toHaveBeenCalledTimes(2));
    for (const call of vi.mocked(getMemory).mock.calls) {
      expect(call[2]).toMatchObject({ include_recall_breakdown: true });
    }
    expect(await screen.findByText(/^2× · /)).toBeInTheDocument();
  });

  it("opening History reads it once and shows the versions; a second open reads nothing", async () => {
    open();
    await screen.findByText("hello");
    fireEvent.click(screen.getByRole("button", { name: /History/ }));
    await waitFor(() => expect(memoryHistory).toHaveBeenCalledTimes(1));
    await screen.findByText(/2 versions/);
    fireEvent.click(screen.getByRole("button", { name: /History/ })); // close
    fireEvent.click(screen.getByRole("button", { name: /History/ })); // open again
    await screen.findByText(/2 versions/);
    expect(memoryHistory).toHaveBeenCalledTimes(1);
    expect(memoryRelated).not.toHaveBeenCalled();
  });

  it("an open section is remembered for the session and reads on the next card", async () => {
    const first = open();
    await screen.findByText("hello");
    fireEvent.click(screen.getByRole("button", { name: /Related/ }));
    await waitFor(() => expect(memoryRelated).toHaveBeenCalledTimes(1));
    first.unmount();
    open("k9");
    await waitFor(() => expect(memoryRelated).toHaveBeenCalledTimes(2));
    expect(memoryRelated).toHaveBeenLastCalledWith(identity, "k9", 5);
    expect(memoryHistory).not.toHaveBeenCalled();
  });

  it("the tag vocabulary is read when the add-tag input is focused, not on open", async () => {
    // The vocabulary's source is sharedTagVocabulary's business (the taxonomy, not a
    // 500-row memory.list); this drawer's rule is when it is asked for.
    const vocabularyReads = () => vi.mocked(getTaxonomy).mock.calls.length + vi.mocked(listMemories).mock.calls.length;
    open();
    await screen.findByText("hello");
    expect(vocabularyReads()).toBe(0);
    fireEvent.focusIn(screen.getByLabelText("Add a tag"));
    await waitFor(() => expect(vocabularyReads()).toBe(1));
  });

  it("a read for the key it moved off never lands under the new key", async () => {
    // k1's memory.get resolves after k2's: the drawer keeps k2's value.
    const memory = (value: string): MemoryDetail => ({
      found: true,
      value,
      memory_type: "semantic",
      confidence: null,
      pinned: false,
      tags: [],
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
      version: 1,
    });
    let resolveK1: (m: MemoryDetail) => void = () => {};
    vi.mocked(getMemory)
      .mockImplementationOnce(
        () =>
          new Promise((r) => {
            resolveK1 = r;
          }),
      )
      .mockImplementationOnce(async () => memory("value of k2"));
    const drawer = open("k1");
    drawer.rerender(<MemoryInspector identity={identity} memoryKey="k2" onClose={() => {}} onChanged={() => {}} />);
    await screen.findByText("value of k2");
    await act(async () => resolveK1(memory("value of k1")));
    expect(screen.queryByText("value of k1")).not.toBeInTheDocument();
    expect(screen.getByText("value of k2")).toBeInTheDocument();
  });

  // Fails when the read is made before the disclosure opens, or for another key or namespace.
  it("reads served revisions when the section opens", async () => {
    open();
    await screen.findByText("hello");
    const served = screen.getByRole("button", { name: /Served revisions/ });
    expect(served).toHaveAttribute("aria-expanded", "false");
    expect(getRevisionRuns).not.toHaveBeenCalled();
    fireEvent.click(served);
    expect(await screen.findByText("No served read recorded in the last 30 days.")).toBeVisible();
    expect(getRevisionRuns).toHaveBeenCalledTimes(1);
    expect(vi.mocked(getRevisionRuns).mock.calls[0][0]).toEqual({ org: "dev", namespace: "ns" });
    expect(vi.mocked(getRevisionRuns).mock.calls[0][1]).toMatchObject({ kind: "memory", key: "k1" });
    expect(
      screen.getByText("Harm labels are counted against the key, not a version, and are not in this table."),
    ).toBeVisible();
  });

  // Fails when the section the opener asked for stays folded, or stays asked for on the next memory.
  it("opens on served revisions when asked to", async () => {
    useStore.setState({ inspectedSection: "served" });
    const first = open();
    await screen.findByText("hello");
    expect(screen.getByRole("button", { name: /Served revisions/ })).toHaveAttribute("aria-expanded", "true");
    await waitFor(() => expect(getRevisionRuns).toHaveBeenCalledTimes(1));
    expect(useStore.getState().inspectedSection).toBeUndefined();
    first.unmount();
    open("k9");
    await screen.findByText("hello");
    expect(screen.getByRole("button", { name: /Served revisions/ })).toHaveAttribute("aria-expanded", "false");
    expect(getRevisionRuns).toHaveBeenCalledTimes(1);
  });

  // Fails when the section asked for on the memory the drawer already shows stays folded, or
  // waits for the next memory and unfolds there.
  it("opens on served revisions when asked to on the memory it already shows", async () => {
    const drawer = open();
    await screen.findByText("hello");
    expect(screen.getByRole("button", { name: /Served revisions/ })).toHaveAttribute("aria-expanded", "false");
    act(() => useStore.setState({ inspectedSection: "served" }));
    expect(screen.getByRole("button", { name: /Served revisions/ })).toHaveAttribute("aria-expanded", "true");
    expect(useStore.getState().inspectedSection).toBeUndefined();
    await waitFor(() => expect(getRevisionRuns).toHaveBeenCalledTimes(1));
    drawer.unmount();
    open("k9");
    await screen.findByText("hello");
    expect(screen.getByRole("button", { name: /Served revisions/ })).toHaveAttribute("aria-expanded", "false");
    expect(getRevisionRuns).toHaveBeenCalledTimes(1);
  });

  // Fails when a server that does not know the read keeps the heading, or the next memory
  // opened in the session draws it and asks again.
  it("draws no served revisions section once the server does not know the read", async () => {
    vi.mocked(getRevisionRuns).mockRejectedValueOnce(new ApiError({ status: 404, message: "Not Found" }));
    const first = open();
    await screen.findByText("hello");
    fireEvent.click(screen.getByRole("button", { name: /Served revisions/ }));
    await waitFor(() => expect(screen.queryByRole("button", { name: /Served revisions/ })).toBeNull());
    first.unmount();
    open("k9");
    await screen.findByText("hello");
    expect(screen.queryByRole("button", { name: /Served revisions/ })).toBeNull();
    expect(getRevisionRuns).toHaveBeenCalledTimes(1);
  });
});

describe("MemoryInspector lists the definitions of a definition's name", () => {
  const definition = (extra: Partial<MemoryDetail> = {}): MemoryDetail =>
    ({
      found: true,
      memory_key: "definition/active-user",
      value: { term: "Active user", body: "Signed in within 30 days." },
      memory_type: "definition",
      agent: "-",
      user_id: "-",
      session_id: "-",
      pinned: false,
      tags: [],
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
      version: 1,
      ...extra,
    }) as MemoryDetail;
  const claim = (memory_key: string, body: string | null) => ({
    memory_key,
    memory_id: `id-${memory_key}`,
    version: 1,
    content_sha256: "0".repeat(64),
    term: "Active user",
    aliases: [],
    body,
    applies_to: memory_key.endsWith("finance") ? { team: "finance" } : {},
  });
  const answer = (over: Record<string, unknown> = {}) => ({
    disputes: [
      {
        names: ["active user"],
        state: "suspected",
        claims: [
          claim("definition/active-user", "Signed in within 30 days."),
          claim("definition/active-user-finance", `Paid in the period. ${"x".repeat(700)}`),
        ],
      },
    ],
    compared: 2,
    skipped: 0,
    capped: false,
    unread_names: [],
    ...over,
  });
  const section = () => screen.queryByRole("heading", { name: "Definitions of this name" });
  // The section's chunk, its read and two renders: longer than a query's default wait on a
  // loaded machine.
  const WAIT = { timeout: 5000 };

  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    invalidateShared();
    useStore.setState({ authed: true, whoami: viewer, myNamespaces: [row("ns", "viewer")], identity });
    vi.mocked(getMemory).mockResolvedValue(definition());
  });
  afterEach(() => cleanup());

  it("lists the other definitions of a definition's name", async () => {
    vi.mocked(listDefinitionDisputes).mockResolvedValueOnce(answer());
    const inspect = vi.fn();
    useStore.setState({ inspect });
    open("definition/active-user");
    const other = await screen.findByRole("button", { name: "Open definition/active-user-finance" }, WAIT);
    expect(vi.mocked(listDefinitionDisputes).mock.calls[0]).toEqual([
      { org: "dev", namespace: "ns" },
      expect.objectContaining({ term: "Active user" }),
    ]);
    expect(section()).toBeInTheDocument();
    expect(screen.getByText("Disputed")).toBeInTheDocument();
    expect(screen.getByText("Applies to: team finance")).toBeInTheDocument();
    // The other definition's text is cut at 600 characters; this row is not listed again.
    const body = screen.getByText(/^Paid in the period\./);
    expect(body.textContent).toHaveLength(601);
    expect(body.textContent?.endsWith("…")).toBe(true);
    expect(screen.queryByRole("button", { name: "Open definition/active-user" })).not.toBeInTheDocument();
    fireEvent.click(other);
    expect(inspect).toHaveBeenCalledWith("definition/active-user-finance", { agent: "-", namespace: "ns" });
  });

  it("shows a retry when the read fails", async () => {
    vi.mocked(listDefinitionDisputes)
      .mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }))
      .mockResolvedValueOnce(answer());
    open("definition/active-user");
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }, WAIT));
    await screen.findByRole("button", { name: "Open definition/active-user-finance" }, WAIT);
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(2);
  });

  it("shows no section when the read is refused", async () => {
    for (const status of [403, 404]) {
      vi.mocked(listDefinitionDisputes).mockRejectedValueOnce(new ApiError({ status }));
      open("definition/active-user");
      await screen.findByText("Signed in within 30 days.", { exact: false }, WAIT);
      await waitFor(() => expect(section()).not.toBeInTheDocument(), WAIT);
      expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
      cleanup();
    }
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(2);
  });

  it("shows no section when no other definition holds the name", async () => {
    open("definition/active-user");
    await waitFor(() => expect(listDefinitionDisputes).toHaveBeenCalledTimes(1), WAIT);
    await waitFor(() => expect(section()).not.toBeInTheDocument(), WAIT);
  });

  it("makes no dispute read for a row that is not a namespace-wide definition", async () => {
    const rows: Array<[string, MemoryDetail]> = [
      ["definition/active-user", definition({ memory_type: "semantic" })],
      ["note/active-user", definition()],
      ["definition/active-user", definition({ agent: "billing-bot" })],
      ["definition/active-user", definition({ user_id: "u1" })],
      ["definition/active-user", definition({ value: "Signed in within 30 days." })],
    ];
    for (const [key, detail] of rows) {
      vi.mocked(getMemory).mockResolvedValueOnce(detail);
      open(key);
      await screen.findByText("Signed in within 30 days.", { exact: false }, WAIT);
      expect(section()).not.toBeInTheDocument();
      cleanup();
    }
    expect(listDefinitionDisputes).not.toHaveBeenCalled();
  });

  it("says the name was not compared when its text was not read", async () => {
    vi.mocked(listDefinitionDisputes).mockResolvedValueOnce(answer({ disputes: [], unread_names: ["active user"] }));
    open("definition/active-user");
    expect(
      await screen.findByText("Other definitions hold this name; their text was too long to compare here.", {}, WAIT),
    ).toBeInTheDocument();
    const link = screen.getByRole("link", { name: "Open in the Review queue" });
    expect(new URL(link.getAttribute("href") ?? "", "http://x").searchParams.get("term")).toBe("Active user");
  });
});
