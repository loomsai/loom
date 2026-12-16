// The Library's stale-list header and the stewardship states of its rows.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { KnowledgeEntry } from "../api";
import type { MarkOut } from "../api/knowledge";
import { listStewardship } from "../api/stewardship";
import { check, COMMIT, mark } from "../components/docs/fixtures";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { act, cleanup, render, renderHook, screen } from "../test/rtl";
import { StaleHeader, useStewardshipStates } from "./LibraryLiving";

vi.mock("../api/stewardship", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/stewardship")>()),
  listStewardship: vi.fn(),
}));

const back = (over: Partial<MarkOut>) => mark({ trust: "back", demotes: false, ...over });
const row = (title: string, marks: MarkOut[]): KnowledgeEntry =>
  ({ namespace: "team", source_uri: `loom://${title}`, title, ingested_at: "", marks }) as KnowledgeEntry;

describe("StaleHeader", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    useStore.setState({ identity: { org: "acme", namespace: "team", agent: "loom-ui" }, myNamespaces: null });
  });
  afterEach(cleanup);

  it("offers the confirm back only for the sections whose change the caller reads, with no axe violation", async () => {
    const unreadable = { change_readable: false, latest_commit: "", latest_commit_author: "" };
    const rows = [
      row("Setup", [back({ mark_id: "b-1", section: "Install" })]),
      row("Runbook", [back({ mark_id: "u-1", section: "Deploy", repos: ["r-1", "r-9"], ...unreadable })]),
    ];
    const { container } = render(
      <StaleHeader org="acme" checks={[check()]} rows={rows} writerReason={() => null} onChanged={() => {}} />,
    );
    expect(screen.getAllByRole("button")).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Confirm all back to anchored text (1)" })).toBeInTheDocument();
    expect(screen.getByText(`Commit ${COMMIT.slice(0, 12)}`)).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });
});

describe("useStewardshipStates", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("reads a few namespaces at a time, and each one once", async () => {
    const answers: (() => void)[] = [];
    vi.mocked(listStewardship).mockImplementation(
      () => new Promise((resolve) => answers.push(() => resolve({ items: [] }))),
    );
    const namespaces = Array.from({ length: 10 }, (_, i) => `ns-${i}`);
    renderHook(() => useStewardshipStates("acme", namespaces));
    await act(async () => {});
    expect(listStewardship).toHaveBeenCalledTimes(6);
    await act(async () => {
      for (const answer of answers.splice(0)) answer();
    });
    expect(listStewardship).toHaveBeenCalledTimes(10);
    expect(new Set(vi.mocked(listStewardship).mock.calls.map(([id]) => id.namespace)).size).toBe(10);
  });

  it("asks for each item's target and state only, and words a document by its state", async () => {
    vi.mocked(listStewardship).mockResolvedValue({
      items: [{ target_kind: "document", target_key: "loom://Setup", state: "due" }],
    });
    const { result } = renderHook(() => useStewardshipStates("acme", ["team"]));
    await act(async () => {});
    expect(listStewardship).toHaveBeenCalledWith(
      { org: "acme", namespace: "team" },
      expect.objectContaining({ fields: ["target_kind", "target_key", "state"] }),
    );
    expect(result.current("team", "loom://Setup")).toBe("due");
  });
});
