import { act, cleanup, render, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

// The editor's module loads when the test lets it: a start that has its text waits for it.
const editor = vi.hoisted(() => {
  let release = () => {};
  const loaded = new Promise<void>((resolve) => {
    release = resolve;
  });
  return { loaded, release };
});
vi.mock("./SkillEditor", async () => {
  await editor.loaded;
  return { SkillEditor: ({ seed }: { seed: { text: string } }) => <div role="dialog">{seed.text}</div> };
});
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listMemories: vi.fn(),
  getMemory: vi.fn(),
  draftSkillFromMemories: vi.fn(),
}));
import { draftSkillFromMemories, getMemory, listMemories, type MyNamespaceEntry, type WhoAmI } from "../../api";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { usePinnedDraftStart } from "./StartDraft";

const identity = { org: "acme", namespace: "team", agent: "loom-ui" };
const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "acme",
  roles: ["USER"],
  namespaces: ["team"],
};
const writer: MyNamespaceEntry = {
  namespace: "team",
  role: "writer",
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};

function Card() {
  const start = usePinnedDraftStart(identity, 1);
  return (
    <section>
      {start.control}
      {start.notice}
    </section>
  );
}

describe("the start of a skill draft", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  // Fails if the control takes a press between the server's answer and the editor's dialog:
  // a second start would read again, and its answer would land under the first editor.
  it("takes no second press while the editor is opening", async () => {
    resetNamespaceRoleCache();
    act(() => useStore.setState({ identity, whoami: person, myNamespaces: [writer] }));
    vi.mocked(listMemories).mockResolvedValue({
      entries: [
        {
          memory_key: "no-force-push",
          memory_type: "semantic",
          confidence: 1,
          version: 1,
          created_at: "2026-01-02T03:04:05Z",
          expires_at: null,
          pinned: true,
          tags: [],
          agent: "support",
          user_id: "-",
          session_id: "-",
        },
      ],
      truncated: false,
      total: 1,
      today: 0,
    });
    vi.mocked(getMemory).mockResolvedValue({
      found: true,
      memory_id: "id-1",
      agent: "support",
      user_id: "-",
      session_id: "-",
      value: "Never force-push.",
      memory_type: "semantic",
      confidence: 1,
      version: 1,
      pinned: true,
      created_at: null,
    });
    vi.mocked(draftSkillFromMemories).mockResolvedValue({
      ok: false,
      refusals: [],
      findings: [],
      name: "",
      description: "",
      content_sha256: "",
      bytes: 0,
      file_count: 1,
      operations: [],
      draft: "---\nname:\ndescription:\n---\n\n## no-force-push\n\nNever force-push.\n",
      evidence: [{ kind: "memory", namespace: "team", id: "id-1" }],
    });
    render(<Card />);
    const control = () => screen.getByRole("button");
    await userEvent.click(control());
    // The text is answered and the editor's module is not loaded yet.
    await waitFor(() => {
      expect(vi.mocked(draftSkillFromMemories)).toHaveBeenCalledTimes(1);
      expect(control()).toHaveTextContent("Start a skill draft");
    });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(control()).toHaveAttribute("aria-busy", "true");
    await userEvent.click(control());

    editor.release();
    expect(await screen.findByRole("dialog")).toHaveTextContent("Never force-push.");
    expect(vi.mocked(listMemories)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(getMemory)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(draftSkillFromMemories)).toHaveBeenCalledTimes(1);
  });
});
