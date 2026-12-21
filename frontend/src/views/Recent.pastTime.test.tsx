import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Coverage, MemoryListEntry, MemoryListResponse } from "../api";
import { usePastTime } from "../components/PastTimeControl";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { Recent } from "./Recent";

// The Memories page with a time in the address: the read carries the time fields, pages by
// the cursor, is never refreshed, and marks each row with what happened to its key since.

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listMemories: vi.fn(),
    memoryChanges: vi.fn(),
    namespaceHistoryCoverage: vi.fn(async () => ({ coverage: COVERAGE })),
    // The change list's Agent select reads the namespace's agents.
    listMemoryAgents: vi.fn(async (): Promise<string[]> => []),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
    isAuthDisabled: () => false,
  };
});
import { listMemories, listMemoryAgents, memoryChanges, namespaceHistoryCoverage } from "../api";

const COVERAGE: Coverage = {
  clock: "record",
  known_as_of: "2030-01-01T09:00:00Z",
  namespace: "team",
  complete: true,
  gaps: [],
  summary: "Record time 2030-01-01T09:00:00Z in team: complete.",
};

const entry = (key: string, more: Partial<MemoryListEntry> = {}): MemoryListEntry => ({
  memory_key: key,
  memory_type: "semantic",
  confidence: 1,
  version: 1,
  created_at: "2029-12-30T10:00:00Z",
  expires_at: null,
  pinned: false,
  tags: [],
  agent: "bot",
  user_id: "-",
  session_id: "-",
  value: `text of ${key}`,
  verdict: "value",
  recorded_at: "2029-12-30T10:00:00Z",
  since: "current",
  ...more,
});

const page = (entries: MemoryListEntry[], more: Partial<MemoryListResponse> = {}): MemoryListResponse => ({
  entries,
  truncated: false,
  total: 0,
  today: 0,
  coverage: COVERAGE,
  next_cursor: null,
  ...more,
});

function at(search: string) {
  window.history.replaceState(null, "", `/${search}`);
  useStore.setState({
    authed: true,
    whoami: { authenticated: true, subject: "w@example.com", org: "dev", roles: ["WRITER"], namespaces: ["team"] },
    myNamespaces: [],
    identity: { org: "dev", namespace: "team", agent: "loom-ui" },
    view: "memories",
  });
}

describe("Memories at another time", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    window.history.replaceState(null, "", "/");
    useStore.setState({ whoami: null, myNamespaces: null, identity: null });
  });

  it("reads with the address's time fields and follows the cursor on Load more", async () => {
    vi.mocked(listMemories)
      .mockResolvedValueOnce(page([entry("a/one")], { truncated: true, next_cursor: "c-2" }))
      .mockResolvedValueOnce(page([entry("b/two")]));
    at("?known_as_of=2030-01-01T09:00:00Z&as_of=2029-06-01");
    render(<Recent />);
    await screen.findByText("a/one");
    const [identity, limit, opts] = vi.mocked(listMemories).mock.calls[0] ?? [];
    expect(identity).toMatchObject({ org: "dev", namespace: "team", user_id: "*", session_id: "*" });
    expect(limit).toBe(100);
    expect(opts).toMatchObject({ knownAsOf: "2030-01-01T09:00:00Z", asOf: "2029-06-01" });
    expect(opts?.cursor).toBeUndefined();
    expect(opts?.offset).toBeUndefined();
    expect(screen.getByText(COVERAGE.summary)).toBeInTheDocument();
    expect(screen.getByText(/Ordered by key/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByText("b/two");
    const [, , next] = vi.mocked(listMemories).mock.calls[1] ?? [];
    expect(next).toMatchObject({ knownAsOf: "2030-01-01T09:00:00Z", asOf: "2029-06-01", cursor: "c-2" });
    expect(screen.getByText("a/one")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
  });

  it("says a page that listed nothing read only part of the namespace, and offers the next", async () => {
    // A page may end at the keys it judges without listing: no entry, and a cursor.
    vi.mocked(listMemories)
      .mockResolvedValueOnce(page([], { truncated: true, next_cursor: "c-2" }))
      .mockResolvedValueOnce(page([], { truncated: true, next_cursor: "c-3" }))
      .mockResolvedValueOnce(page([entry("y/row")], { truncated: true, next_cursor: "c-4" }))
      .mockResolvedValueOnce(page([entry("z/last")]));
    at("?as_of=2029-06-01");
    render(<Recent />);
    const none = await screen.findByText(/^No memory among the keys read last was held then\./);
    expect(none).toHaveTextContent("Load more reads the keys that follow.");
    expect(none).toHaveAttribute("role", "status");
    expect(screen.queryByText(/Nothing was held under this namespace/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(listMemories).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByRole("button", { name: "Load more" })).not.toHaveAttribute("aria-busy"));
    expect(vi.mocked(listMemories).mock.calls[1]?.[2]).toMatchObject({ cursor: "c-2" });
    expect(screen.getByText(/^No memory among the keys read last was held then\./)).toBeInTheDocument();

    // A page that lists a row takes the line away while a further page is still offered.
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByText("y/row");
    expect(vi.mocked(listMemories).mock.calls[2]?.[2]).toMatchObject({ cursor: "c-3" });
    expect(screen.queryByText(/among the keys read/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Load more" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByText("z/last");
    expect(vi.mocked(listMemories).mock.calls[3]?.[2]).toMatchObject({ cursor: "c-4" });
    expect(screen.queryByText(/among the keys read/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
  });

  it("says so when a later page adds no row to those listed", async () => {
    vi.mocked(listMemories)
      .mockResolvedValueOnce(page([entry("a/one")], { truncated: true, next_cursor: "c-2" }))
      .mockResolvedValueOnce(page([], { truncated: true, next_cursor: "c-3" }));
    at("?as_of=2029-06-01");
    render(<Recent />);
    await screen.findByText("a/one");
    expect(screen.queryByText(/among the keys read/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    const none = await screen.findByText(/^No memory among the keys read last was held then\./);
    expect(none).toHaveTextContent("Load more reads the keys that follow.");
    expect(screen.getByText("a/one")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Load more" })).toBeInTheDocument();
  });

  it("keeps an incomplete page's coverage when a later page is complete", async () => {
    const pending: Coverage = {
      ...COVERAGE,
      complete: false,
      gaps: [{ kind: "memory", reason: "pending", count: 1 }],
      summary: "Record time 2030-01-01T09:00:00Z in team: incomplete.",
    };
    vi.mocked(listMemories)
      .mockResolvedValueOnce(page([entry("a/one")], { truncated: true, next_cursor: "c-2", coverage: pending }))
      .mockResolvedValueOnce(page([entry("b/two")]));
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<Recent />);
    await screen.findByText("a/one");
    expect(screen.getByText("incomplete")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByText("b/two");
    // The rows of the first page are still on screen, and so is what they may leave out.
    expect(screen.getByText("incomplete")).toBeInTheDocument();
    expect(screen.getByText(pending.summary)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "1 gap" })).toBeInTheDocument();
    expect(screen.queryByText("complete")).not.toBeInTheDocument();
  });

  it("keeps the focus on Load more through its read, then gives it to the last page's first row", async () => {
    let land: (r: MemoryListResponse) => void = () => {};
    vi.mocked(listMemories)
      .mockResolvedValueOnce(page([entry("a/one")], { truncated: true, next_cursor: "c-2" }))
      .mockReturnValueOnce(new Promise<MemoryListResponse>((resolve) => (land = resolve)));
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<Recent />);
    await screen.findByText("a/one");
    const more = screen.getByRole("button", { name: "Load more" });
    more.focus();
    fireEvent.click(more);
    await waitFor(() => expect(more).toHaveAttribute("aria-busy", "true"));
    // Busy, not disabled: a disabled button would drop the focus to the page.
    expect(more).not.toBeDisabled();
    expect(more).toHaveFocus();
    fireEvent.click(more);
    expect(listMemories).toHaveBeenCalledTimes(2);
    land(page([entry("b/two"), entry("c/three")]));
    await screen.findByText("c/three");
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "b/two" })).toHaveFocus();
  });

  it("is read once: the 8-second refresh of the live list does not run", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(listMemories).mockResolvedValue(page([entry("a/one")]));
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<Recent />);
    await screen.findByText("a/one");
    await vi.advanceTimersByTimeAsync(30_000);
    expect(listMemories).toHaveBeenCalledTimes(1);
  });

  it("marks what happened since and shows no text for a redacted or withheld row", async () => {
    vi.mocked(listMemories).mockResolvedValue(
      page([
        entry("kept"),
        entry("edited", { since: "changed" }),
        entry("gone", { since: "deleted" }),
        entry("scrubbed", { verdict: "redacted", value: null }),
        entry("refused", { withheld: "refused", value: null }),
      ]),
    );
    at("?as_of=2029-06-01");
    render(<Recent />);
    await screen.findByText("kept");
    expect(screen.getByText("text of kept")).toBeInTheDocument();
    expect(screen.getAllByText("recorded 2029-12-30T10:00:00Z · bot")).toHaveLength(5);
    expect(screen.getByText("changed since")).toBeInTheDocument();
    expect(screen.getByText("deleted since")).toBeInTheDocument();
    expect(screen.getByText(/^Redacted:/)).toBeInTheDocument();
    expect(screen.getByText(/^Withheld:/)).toBeInTheDocument();
    expect(screen.queryByText("text of scrubbed")).not.toBeInTheDocument();
    expect(screen.queryByText("text of refused")).not.toBeInTheDocument();
  });

  it("says why a high-sensitivity row shows no text, from the label every entry carries", async () => {
    // The entry memory.list serves for a `high` key under the fields this page asks for:
    // no value, `withheld` unset (that is a refused text), and the label, which the
    // server puts on every entry whatever `fields` names.
    const served = {
      memory_key: "vault",
      memory_type: "semantic",
      value: null,
      agent: "bot",
      user_id: "-",
      session_id: "-",
      recorded_at: "2029-12-30T10:00:00Z",
      sensitivity: "high",
      verdict: "value",
      withheld: null,
      since: "current",
    } as unknown as MemoryListEntry;
    vi.mocked(listMemories).mockResolvedValue(page([served]));
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<Recent />);
    await screen.findByText("vault");
    const [, , opts] = vi.mocked(listMemories).mock.calls[0] ?? [];
    expect(opts?.fields).not.toContain("sensitivity");
    expect(screen.getByText("High sensitivity: open the memory to read it.")).toBeInTheDocument();
    expect(screen.getByTestId("memories-at-time").querySelector("pre")).toBeNull();
  });

  it("turns off the controls that read today's memories, and says why", async () => {
    vi.mocked(listMemories).mockResolvedValue(page([entry("a/one")]));
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<Recent />);
    await screen.findByText("a/one");
    expect(screen.getByLabelText("Search memories")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Status" })).toBeDisabled();
    expect(screen.getByText(/read today's memories/)).toBeInTheDocument();
  });

  it("shows an error, never today's rows, for an answer without coverage", async () => {
    vi.mocked(listMemories).mockResolvedValue(page([entry("todays-row")], { coverage: null }));
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<Recent />);
    expect(await screen.findByRole("alert")).toHaveTextContent(/carries no coverage/);
    expect(screen.queryByText("todays-row")).not.toBeInTheDocument();
    // The message says to try again: Retry reads the same times once more.
    expect(listMemories).toHaveBeenCalledTimes(1);
    vi.mocked(listMemories).mockResolvedValue(page([entry("a/one")]));
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await screen.findByText("a/one");
    expect(listMemories).toHaveBeenCalledTimes(2);
    expect(vi.mocked(listMemories).mock.calls[1]?.[2]).toMatchObject({ knownAsOf: "2030-01-01T09:00:00Z" });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("follows a time another reader of the address writes, as a memory's History does", async () => {
    // The memory inspector reads the same two fields of the address and writes them
    // with Show and Today, while the list behind it stays mounted.
    function History() {
      const [, setTime] = usePastTime();
      return (
        <>
          <button type="button" onClick={() => setTime({ knownAsOf: "2030-01-01T09:00:00Z", asOf: null })}>
            history show
          </button>
          <button type="button" onClick={() => setTime({ knownAsOf: null, asOf: null })}>
            history today
          </button>
        </>
      );
    }
    vi.mocked(listMemories).mockResolvedValue({ entries: [], truncated: false, total: 0, today: 0 });
    at("");
    render(
      <>
        <Recent />
        <History />
      </>,
    );
    await screen.findByRole("button", { name: "Another time" });
    vi.mocked(listMemories).mockResolvedValue(page([entry("a/one")]));
    fireEvent.click(screen.getByRole("button", { name: "history show" }));
    await screen.findByText("a/one");
    expect(screen.getByText(/Ordered by key/)).toBeInTheDocument();
    expect(vi.mocked(listMemories).mock.calls.at(-1)?.[2]).toMatchObject({ knownAsOf: "2030-01-01T09:00:00Z" });
    vi.mocked(listMemories).mockResolvedValue({ entries: [], truncated: false, total: 0, today: 0 });
    fireEvent.click(screen.getByRole("button", { name: "history today" }));
    await screen.findByRole("button", { name: "Another time" });
    expect(screen.queryByText(/Ordered by key/)).not.toBeInTheDocument();
  });

  it("Today goes back to the live list, and the live list offers another time", async () => {
    vi.mocked(listMemories).mockResolvedValue(page([entry("a/one")]));
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<Recent />);
    await screen.findByText("a/one");
    vi.mocked(listMemories).mockResolvedValue({ entries: [], truncated: false, total: 0, today: 0 });
    fireEvent.click(screen.getByRole("button", { name: "Today" }));
    await waitFor(() => expect(window.location.search).toBe(""));
    const live = await screen.findByRole("button", { name: "Another time" });
    await waitFor(() => {
      const last = vi.mocked(listMemories).mock.calls.at(-1);
      expect(last?.[2]?.knownAsOf).toBeUndefined();
    });
    fireEvent.click(live);
    expect(screen.getByLabelText("As recorded at")).toBeInTheDocument();
  });

  it("keeps the required user and session when moving from a past list to its changes", async () => {
    vi.mocked(listMemories).mockResolvedValue(page([entry("a/one")]));
    vi.mocked(memoryChanges).mockResolvedValue({
      since: "2030-01-01T09:00:00Z",
      until: "2030-02-01T09:00:00Z",
      changes: [],
      counts: { added: 0, revised: 0, retired: 0, deleted: 1, restored: 0 },
      truncated: false,
      next_cursor: null,
      coverage: COVERAGE,
    });
    at("?known_as_of=2030-01-01T09:00:00Z");
    useStore.setState({ whoami: { authenticated: true, read_scope: "own_session", read_user_pinned: false } });
    render(<Recent />);
    fireEvent.change(screen.getByLabelText("User id"), { target: { value: "u1" } });
    fireEvent.change(screen.getByLabelText("Session id"), { target: { value: "s1" } });
    fireEvent.click(screen.getByRole("button", { name: "Show memories" }));
    await screen.findByText("a/one");
    const scope = { user_id: "u1", session_id: "s1" };
    expect(vi.mocked(listMemories).mock.calls[0]?.[0]).toMatchObject(scope);
    expect(screen.getByText(COVERAGE.summary)).toBeInTheDocument();
    expect(namespaceHistoryCoverage).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Changed since" }));
    await screen.findByTestId("change-list");
    expect(vi.mocked(memoryChanges).mock.calls[0]?.[0]).toMatchObject(scope);
    expect(listMemoryAgents).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Back to the list" }));
    await screen.findByText("a/one");
    expect(vi.mocked(listMemories).mock.calls.at(-1)?.[0]).toMatchObject(scope);
  });

  it("Changed since lists what changed after the record time, and Back returns to the list", async () => {
    vi.mocked(listMemories).mockResolvedValue(page([entry("a/one")]));
    vi.mocked(memoryChanges).mockResolvedValue({
      since: "2030-01-01T09:00:00Z",
      until: "2030-02-01T09:00:00Z",
      changes: [],
      counts: { added: 0, revised: 0, retired: 0, deleted: 2, restored: 0 },
      truncated: false,
      next_cursor: null,
      coverage: COVERAGE,
    });
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<Recent />);
    await screen.findByText("a/one");
    fireEvent.click(screen.getByRole("button", { name: "Changed since" }));
    expect(await screen.findByTestId("change-list")).toHaveTextContent("deleted 2");
    expect(new URLSearchParams(window.location.search).get("changed_since")).toBe("2030-01-01T09:00:00Z");
    expect(vi.mocked(memoryChanges).mock.calls[0]?.[1]).toBe("2030-01-01T09:00:00Z");
    // The list is not drawn under the changes; Back shows it again at the same time.
    expect(screen.queryByText("a/one")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Back to the list" }));
    await screen.findByText("a/one");
    expect(window.location.search).toBe("?known_as_of=2030-01-01T09%3A00%3A00Z");
  });

  it("keeps Another time out of a narrow page's toolbar and offers it in the row under it", async () => {
    vi.mocked(listMemories).mockResolvedValue({ entries: [], truncated: false, total: 0, today: 0 });
    at("");
    render(<Recent />);
    // The toolbar's button is drawn on a page of 960 px or more: a narrower page's toolbar,
    // a phone's or one beside the Ask AI dock, holds the search.
    const toolbar = await screen.findByRole("button", { name: "Another time" });
    expect(toolbar).toHaveClass("hidden", "@min-[960px]/memories:inline-flex");
    fireEvent.click(screen.getByRole("button", { name: "Filters" }));
    const both = screen.getAllByRole("button", { name: "Another time" });
    expect(both).toHaveLength(2);
    const phone = both.find((button) => button !== toolbar) as HTMLElement;
    expect(phone.closest('[class~="@min-[960px]/memories:hidden"]')).not.toBeNull();
    // A button in the tab order, which opens the same control and says so.
    expect(phone.tagName).toBe("BUTTON");
    expect(phone).not.toHaveAttribute("tabindex", "-1");
    expect(phone).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(phone);
    expect(screen.getByLabelText("As recorded at")).toBeInTheDocument();
    expect(phone).toHaveAttribute("aria-expanded", "true");
  });
});
