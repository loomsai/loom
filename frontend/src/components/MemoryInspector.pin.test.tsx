import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { ApiError } from "../lib/errors";
import { UNDECIDED_TIP } from "../lib/format";
import { MemoryInspector } from "./MemoryInspector";
import { toast } from "./Toast";

// Pin writes the inspected row back through memory.pin, which stores a whole new
// version: the row it hands over must be the one the drawer read, tags and all.

const LIVE: MemoryDetail = {
  found: true,
  value: "oat milk, no sugar",
  memory_type: "preference",
  confidence: 0.8,
  version: 3,
  pinned: false,
  created_at: "2026-09-18T09:00:00Z",
  updated_at: "2026-09-18T09:00:00Z",
  tags: ["coffee"],
  source_trace: "conversation:t1",
  status: "active",
  agent: "claude-desktop",
};

// The real committedAnyway: a committed write's answer counts as done.
vi.mock("./Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
  ToastViewport: () => null,
}));

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getMemory: vi.fn(async () => LIVE),
    pinMemory: vi.fn(async () => ({ version: 4, pinned: true })),
    setMemory: vi.fn(async () => ({ version: 4, pinned: false })),
    unpinMemory: vi.fn(async () => ({ unpinned: true, reason: "", memory_id: "m1", version: 5 })),
    verifyMemory: vi.fn(),
    memoryHistory: vi.fn(async () => ({ rows: [] })),
    memoryRelated: vi.fn(async () => ({ results: [] })),
    memoryLineage: vi.fn(async () => ({ steps: [] })),
    getProvenance: vi.fn(async () => ({ found: false })),
    listMemories: vi.fn(async () => ({ entries: [], total: 0 })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
  };
});
import { getMemory, pinMemory, setMemory, unpinMemory, verifyMemory } from "../api";

const member: MyNamespaceEntry = {
  namespace: "team-alerts",
  role: "writer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "dev",
  roles: ["USER"],
  namespaces: ["team-alerts"],
};
const identity = { org: "dev", namespace: "team-alerts", agent: "loom-ui" };

describe("MemoryInspector pin", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    vi.mocked(getMemory).mockResolvedValue(LIVE);
    useStore.setState({
      authed: true,
      whoami: person,
      myNamespaces: [member],
      identity,
      inspectedMemoryKey: "coffee_pref",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
  });

  it("hands memory.pin the row it read, so its tags, confidence and source trace survive", async () => {
    render(<MemoryInspector identity={identity} memoryKey="coffee_pref" onClose={() => {}} onChanged={() => {}} />);
    await waitFor(() => expect(getMemory).toHaveBeenCalled());
    await screen.findByText("oat milk, no sugar");

    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Pin" }));

    await waitFor(() => expect(pinMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(pinMemory).mock.calls[0]).toEqual([identity, "coffee_pref", LIVE]);
  });

  it("stays pinned when memory.pin committed with only search behind, and rolls back a failure", async () => {
    // An admin, who may unpin, so the menu shows which state the drawer holds.
    useStore.setState({ myNamespaces: [{ ...member, role: "admin" }] });
    const onChanged = vi.fn();
    const pending = new ApiError({ status: 503, code: "PUBLICATION_PENDING", detail: {} });
    vi.mocked(pinMemory).mockRejectedValueOnce(pending);
    render(<MemoryInspector identity={identity} memoryKey="coffee_pref" onClose={() => {}} onChanged={onChanged} />);
    await screen.findByText("oat milk, no sugar");
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Pin" }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    // Shown pinned: the menu offers Unpin, not Pin again.
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(await screen.findByRole("menuitem", { name: "Unpin" })).toBeInTheDocument();
    await userEvent.keyboard("{Escape}");
    cleanup();
    onChanged.mockClear();
    vi.mocked(pinMemory).mockRejectedValueOnce(new ApiError({ status: 500, code: "INTERNAL", detail: {} }));
    render(<MemoryInspector identity={identity} memoryKey="coffee_pref" onClose={() => {}} onChanged={onChanged} />);
    await screen.findByText("oat milk, no sugar");
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Pin" }));
    await waitFor(() => expect(pinMemory).toHaveBeenCalledTimes(2));
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(await screen.findByRole("menuitem", { name: "Pin" })).toBeInTheDocument();
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("unpins the row it read, by that row's own agent, user and session", async () => {
    useStore.setState({ myNamespaces: [{ ...member, role: "admin" }] });
    vi.mocked(getMemory).mockResolvedValue({ ...LIVE, pinned: true, user_id: "alice", session_id: "s1" });
    render(<MemoryInspector identity={identity} memoryKey="coffee_pref" onClose={() => {}} onChanged={() => {}} />);
    await screen.findByText("oat milk, no sugar");

    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Unpin" }));

    await waitFor(() => expect(unpinMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(unpinMemory).mock.calls[0]).toEqual([
      { ...identity, agent: "claude-desktop", user_id: "alice", session_id: "s1" },
      "coffee_pref",
    ]);
  });
});

// An idea a coding session stored from the assistant alone: undecided by the server's stage.
// A person's pin or text edit writes its kept tags, which decide it.
const IDEA: MemoryDetail = {
  ...LIVE,
  value: "Move CI caching to a Redis sidecar — floated by the assistant",
  tags: ["source:claude-code", "source_role:assistant"],
  said_by: "assistant",
  stage: "undecided",
  kept_tags: ["source:claude-code", "source_role:assistant", "source_role:user"],
};
const SHARED_LINE = "Saving marks this memory decided: it will load at session start for everyone using team-alerts.";

describe("MemoryInspector on an undecided memory", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    vi.mocked(getMemory).mockResolvedValue(IDEA);
    useStore.setState({
      authed: true,
      whoami: person,
      myNamespaces: [member],
      identity,
      inspectedMemoryKey: "ci_caching",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
  });

  const open = async (at = identity) => {
    render(<MemoryInspector identity={at} memoryKey="ci_caching" onClose={() => {}} onChanged={() => {}} />);
    await screen.findByText(String(IDEA.value));
  };
  const edit = async () => {
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    await screen.findByRole("button", { name: "Save new version" });
  };
  // Saves the edit and answers the tags it wrote.
  const saveTags = async () => {
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(setMemory).toHaveBeenCalledTimes(1));
    return vi.mocked(setMemory).mock.calls[0]![3]?.tags;
  };

  it("offers Pin and decide, says where the memory now loads, and shows it decided", async () => {
    await open();
    expect(screen.getByText("Undecided")).toBeInTheDocument();
    // After the pin the row reads decided, with its kept tags.
    vi.mocked(getMemory).mockResolvedValue({
      ...IDEA,
      pinned: true,
      stage: "decided",
      tags: IDEA.kept_tags,
      kept_tags: [],
    });
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Pin and decide" }));

    await waitFor(() => expect(pinMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(pinMemory).mock.calls[0]).toEqual([identity, "ci_caching", IDEA]);
    expect(toast).toHaveBeenCalledWith(
      "Pinned and decided: it loads at session start for everyone using team-alerts.",
      "ok",
    );
    await waitFor(() => expect(screen.queryByText("Undecided")).toBeNull());
  });

  it("keeps the plain Pin for a row that does not read undecided", async () => {
    vi.mocked(getMemory).mockResolvedValue(LIVE);
    render(<MemoryInspector identity={identity} memoryKey="coffee_pref" onClose={() => {}} onChanged={() => {}} />);
    await screen.findByText("oat milk, no sugar");
    expect(screen.queryByText("Undecided")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(await screen.findByRole("menuitem", { name: "Pin" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Pin and decide" })).toBeNull();
  });

  it("the line under Save appears only for a row that reads undecided, and the save decides it", async () => {
    await open();
    await edit();
    expect(screen.getByText(SHARED_LINE)).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Keep it undecided" })).not.toBeChecked();
    expect(await saveTags()).toEqual(IDEA.kept_tags);
  });

  it("says the memory loads for your sessions in your own namespace", async () => {
    const own = { ...identity, namespace: "personal-o" };
    useStore.setState({ myNamespaces: [{ ...member, namespace: "personal-o" }], identity: own });
    await open(own);
    await edit();
    expect(
      screen.getByText("Saving marks this memory decided: it will load at session start for your sessions."),
    ).toBeInTheDocument();
  });

  it("keep it undecided sends the row's tags", async () => {
    await open();
    await edit();
    await userEvent.click(screen.getByRole("checkbox", { name: "Keep it undecided" }));
    expect(screen.queryByText(SHARED_LINE)).toBeNull();
    expect(await saveTags()).toEqual(IDEA.tags);
  });

  it("shows no line on a pinned idea, whose edit still sends its kept tags", async () => {
    vi.mocked(getMemory).mockResolvedValue({ ...IDEA, pinned: true, stage: "decided" });
    await open();
    expect(screen.queryByText("Undecided")).toBeNull();
    await edit();
    expect(screen.queryByText(SHARED_LINE)).toBeNull();
    expect(screen.queryByRole("checkbox", { name: "Keep it undecided" })).toBeNull();
    expect(await saveTags()).toEqual(IDEA.kept_tags);
  });

  it("sends the row's own tags on a tag edit: changing a tag decides nothing", async () => {
    await open();
    await userEvent.type(screen.getByLabelText("Add a tag"), "redis{Enter}");
    await waitFor(() => expect(setMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(setMemory).mock.calls[0]![3]).toMatchObject({ tags: [...(IDEA.tags ?? []), "redis"] });
  });

  // kept_tags follow the row's tags: a save after a tag edit writes the tag it added.
  it("reads the row again after a tag edit, so a later save keeps the new tag", async () => {
    await open();
    const reads = vi.mocked(getMemory).mock.calls.length;
    const tagged = [...(IDEA.tags ?? []), "redis"];
    vi.mocked(getMemory).mockResolvedValue({ ...IDEA, tags: tagged, kept_tags: [...tagged, "source_role:user"] });
    await userEvent.type(screen.getByLabelText("Add a tag"), "redis{Enter}");
    await waitFor(() => expect(getMemory).toHaveBeenCalledTimes(reads + 1));
    await edit();
    await userEvent.click(screen.getByRole("button", { name: "Save new version" }));
    await waitFor(() => expect(setMemory).toHaveBeenCalledTimes(2));
    expect(vi.mocked(setMemory).mock.calls[1]![3]?.tags).toEqual([...tagged, "source_role:user"]);
  });

  it("reads the row again after a person's verify, which decides it", async () => {
    vi.mocked(getMemory).mockResolvedValue({ ...IDEA, content_sha256: "abc" });
    vi.mocked(verifyMemory).mockResolvedValue({
      found: true,
      changed: true,
      verified_by: "human:o@example.com",
      verified_at: "2026-09-18T10:00:00Z",
      verification: "human",
      content_sha256: "abc",
    });
    await open();
    expect(screen.getByText("Undecided")).toBeInTheDocument();
    vi.mocked(getMemory).mockResolvedValue({
      ...IDEA,
      content_sha256: "abc",
      stage: "decided",
      kept_tags: [],
      verified_by: "human:o@example.com",
      verification: "human",
    });
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Verify" }));
    await waitFor(() => expect(screen.queryByText("Undecided")).toBeNull());
  });

  it("prints the drawer's tags as the list does, and removes the stored tag", async () => {
    vi.mocked(getMemory).mockResolvedValue({ ...IDEA, tags: [...(IDEA.tags ?? []), "decision:proposed"] });
    await open();
    expect(screen.getByRole("button", { name: "Remove said=assistant" })).toBeInTheDocument();
    expect(screen.queryByText("source_role:assistant")).toBeNull();
    expect(screen.queryByText("decision:proposed")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Remove undecided" }));
    await waitFor(() => expect(setMemory).toHaveBeenCalledTimes(1));
    expect(vi.mocked(setMemory).mock.calls[0]![3]).toMatchObject({ tags: IDEA.tags });
  });

  it("leaves out decision:proposed on a pinned row, which reads decided", async () => {
    vi.mocked(getMemory).mockResolvedValue({
      ...IDEA,
      pinned: true,
      stage: "decided",
      tags: [...(IDEA.tags ?? []), "decision:proposed"],
    });
    await open();
    expect(screen.queryByText("undecided")).toBeNull();
    expect(screen.queryByRole("button", { name: "Remove undecided" })).toBeNull();
  });

  it("explains undecided on an info button the keyboard reaches", async () => {
    await open();
    const about = screen.getByRole("button", { name: "About undecided" });
    const user = userEvent.setup();
    for (let i = 0; i < 12 && document.activeElement !== about; i++) await user.tab();
    expect(about).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent(UNDECIDED_TIP);
  });
});
