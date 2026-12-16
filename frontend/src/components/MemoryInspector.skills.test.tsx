import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, SkillDraftResponse, WhoAmI } from "../api";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { MemoryInspector } from "./MemoryInspector";

// A procedural memory's drawer links to the Skills page and starts a skill draft from the
// memory; no other memory's does.

const detail = (memory_type: string): MemoryDetail => ({
  found: true,
  value: "Run the migration before the deploy.",
  memory_type,
  confidence: 1,
  version: 1,
  pinned: false,
  created_at: "2026-09-18T09:00:00Z",
  updated_at: "2026-09-18T09:00:00Z",
  tags: [],
  status: "active",
  agent: "a",
});

vi.mock("./Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getMemory: vi.fn(),
    memoryHistory: vi.fn(async () => ({ rows: [] })),
    memoryRelated: vi.fn(async () => ({ results: [] })),
    memoryLineage: vi.fn(async () => ({ steps: [] })),
    getProvenance: vi.fn(async () => ({ found: false })),
    listMemories: vi.fn(async () => ({ entries: [], total: 0 })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
    draftSkillFromMemories: vi.fn(),
    checkSkill: vi.fn(async () => ({ ok: false, refusals: [], findings: [], operations: [] })),
  };
});
import { draftSkillFromMemories, getMemory } from "../api";

const identity = { org: "dev", namespace: "team", agent: "*" };

describe("MemoryInspector and the Skills page", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ identity: null, inspectedMemoryKey: null, view: "memories" });
  });

  // Fails if the drawer of a procedure an agent saved offers no way to the page that lists
  // skills, or if the link leaves the app instead of opening the page here.
  it("links a procedural memory to the Skills page", async () => {
    vi.mocked(getMemory).mockResolvedValue(detail("procedural"));
    window.history.replaceState(null, "", "/memories");
    useStore.setState({ identity, inspectedMemoryKey: "k", view: "memories" });
    render(<MemoryInspector identity={identity} memoryKey="k" onClose={() => {}} onChanged={() => {}} />);
    const link = await screen.findByRole("link", { name: "See the skills this server holds" });
    expect(link.getAttribute("href")).toMatch(/^\/skills(\?|$)/);
    await userEvent.click(link);
    expect(useStore.getState().view).toBe("skills");
    expect(window.location.pathname).toBe("/skills");
  });

  it("offers no such link on a memory of another type", async () => {
    vi.mocked(getMemory).mockResolvedValue(detail("semantic"));
    useStore.setState({ identity, inspectedMemoryKey: "k", view: "memories" });
    render(<MemoryInspector identity={identity} memoryKey="k" onClose={() => {}} onChanged={() => {}} />);
    await screen.findAllByText("Run the migration before the deploy.");
    expect(screen.queryByRole("link", { name: "See the skills this server holds" })).toBeNull();
  });
});

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "dev",
  roles: ["USER"],
  namespaces: ["team"],
};
const grant = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});
const VALUE = "Run the migration before the deploy.";
const procedure = (over: Partial<MemoryDetail> = {}): MemoryDetail => ({
  ...detail("procedural"),
  memory_id: "id-k",
  user_id: "-",
  session_id: "-",
  ...over,
});
const BUILT: SkillDraftResponse = {
  ok: false,
  refusals: [],
  findings: [],
  name: "",
  description: "",
  content_sha256: "",
  bytes: 0,
  file_count: 1,
  operations: [],
  draft: `---\nname:\ndescription:\n---\n\n## k\n\n${VALUE}\n`,
  evidence: [{ kind: "memory", namespace: "team", id: "id-k" }],
};
const START = "Start a skill draft";

describe("MemoryInspector starts a skill draft", () => {
  const open = (row: MemoryDetail, role: MyNamespaceEntry["role"] = "writer") => {
    resetNamespaceRoleCache();
    vi.mocked(getMemory).mockResolvedValue(row);
    vi.mocked(draftSkillFromMemories).mockResolvedValue(BUILT);
    window.history.replaceState(null, "", "/memories");
    useStore.setState({
      authed: true,
      whoami: person,
      myNamespaces: [grant(role)],
      identity,
      inspectedMemoryKey: "k",
      view: "memories",
    });
    render(<MemoryInspector identity={identity} memoryKey="k" onClose={() => {}} onChanged={() => {}} />);
  };
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null, view: "memories" });
  });

  it("offers the start on a procedural memory only", async () => {
    open(procedure());
    expect(await screen.findByRole("button", { name: START })).not.toHaveAttribute("aria-disabled");
    cleanup();
    open({ ...procedure(), memory_type: "semantic" });
    await screen.findAllByText(VALUE);
    expect(screen.queryByRole("button", { name: START })).toBeNull();
  });

  // Fails if the control is hidden, says no reason, or opens the editor.
  it("keeps the start visible with its reason for a user's memory and a memory labelled high", async () => {
    const reasons: [Partial<MemoryDetail>, MyNamespaceEntry["role"], RegExp][] = [
      [{ user_id: "u1" }, "writer", /^A memory filed under a user is not copied into a skill: erasing that user would/],
      [{ sensitivity: "high" }, "writer", /^A memory labelled high is not copied into a skill\.$/],
      [{ memory_id: undefined }, "writer", /^The memory's id was not answered, so it cannot be named as evidence\.$/],
      [{}, "viewer", /writer/i],
    ];
    for (const [over, role, reason] of reasons) {
      open(procedure(over), role);
      const button = await screen.findByRole("button", { name: START });
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).toHaveAccessibleDescription(reason);
      await userEvent.click(button);
      expect(vi.mocked(draftSkillFromMemories)).not.toHaveBeenCalled();
      expect(screen.queryByRole("dialog", { name: "New skill" })).toBeNull();
      cleanup();
    }
  });

  // Fails if the start reads the memory again, names another memory than the drawer's, or
  // opens the editor on another text or evidence than the server answered.
  it("starts from the row the drawer read, with no further read", async () => {
    open(procedure());
    await userEvent.click(await screen.findByRole("button", { name: START }));
    const dialog = await screen.findByRole("dialog", { name: "New skill" });
    expect((within(dialog).getByLabelText("SKILL.md") as HTMLTextAreaElement).value).toBe(BUILT.draft);
    expect(within(dialog).getByRole("checkbox", { name: "Memory team k id-k" })).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(
      within(dialog).getByText("Started from 1 memory of team. It is named as the draft's evidence."),
    ).toBeInTheDocument();
    expect(vi.mocked(getMemory)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(draftSkillFromMemories)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(draftSkillFromMemories).mock.calls[0].slice(0, 2)).toEqual([
      { org: "dev", namespace: "team" },
      [{ namespace: "team", key: "k" }],
    ]);
  });

  // Fails if the start puts the key or the value in the URL or the history entry.
  it("the seed is not in the address", async () => {
    open(procedure());
    const before = { href: window.location.href, state: window.history.state, entries: window.history.length };
    await userEvent.click(await screen.findByRole("button", { name: START }));
    await screen.findByRole("dialog", { name: "New skill" });
    expect(window.location.href).toBe(before.href);
    expect(window.history.length).toBe(before.entries);
    expect(window.history.state).toEqual(before.state);
    expect(JSON.stringify(window.history.state ?? "")).not.toContain("migration");
    expect(window.location.href).not.toContain("migration");
  });

  // Fails if a server that built no draft opens an editor, or the control stays busy.
  it("says why no draft was started and opens no editor", async () => {
    open(procedure());
    vi.mocked(draftSkillFromMemories).mockResolvedValue({
      ...BUILT,
      draft: "",
      evidence: [],
      ignored_args: ["from_memories"],
    });
    await userEvent.click(await screen.findByRole("button", { name: START }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This server does not render drafts yet, so no draft was started.",
    );
    expect(screen.queryByRole("dialog", { name: "New skill" })).toBeNull();
    await waitFor(() => expect(screen.getByRole("button", { name: START })).not.toHaveAttribute("aria-busy"));
  });
});
