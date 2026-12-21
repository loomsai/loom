import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  ConversationHit,
  ConversationThreadDetail,
  ConversationThreadSummary,
  ConversationWindow,
  MemoryListResponse,
} from "../api";
import { useStore } from "../lib/state";
import { Conversations } from "./Conversations";
import { ConfirmViewport } from "../components/ConfirmDialog";
import { ToastViewport } from "../components/Toast";
import { must } from "../test/must";

// Conversations stays mounted while threads open and close and while the namespace
// changes, so every async answer must land only on the thread or namespace it was
// asked for: thread A's detail and memories never render under thread B, and
// namespace A's hits and Record conversations switch never survive into namespace B.

const listConversationThreads = vi.fn();
const getConversationThread = vi.fn<typeof import("../api").getConversationThread>();
const listMemories = vi.fn();
const searchConversations = vi.fn();
const getNamespace = vi.fn();
const setConversationLogging = vi.fn();
const listConversationMessages = vi.fn();
const deleteThread = vi.fn();
const getConversationWindow = vi.fn<typeof import("../api").getConversationWindow>();
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listConversationThreads: (...args: unknown[]) => listConversationThreads(...args),
    getConversationThread: (...args: Parameters<typeof actual.getConversationThread>) => getConversationThread(...args),
    listMemories: (...args: unknown[]) => listMemories(...args),
    searchConversations: (...args: unknown[]) => searchConversations(...args),
    getNamespace: (...args: unknown[]) => getNamespace(...args),
    setConversationLogging: (...args: unknown[]) => setConversationLogging(...args),
    listConversationMessages: (...args: unknown[]) => listConversationMessages(...args),
    deleteThread: (...args: unknown[]) => deleteThread(...args),
    getConversationWindow: (...args: Parameters<typeof actual.getConversationWindow>) => getConversationWindow(...args),
  };
});
const roleHere = vi.hoisted(() => ({ role: "admin" as "admin" | "writer" | "viewer", loading: false }));
vi.mock("../lib/namespaceRole", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/namespaceRole")>()),
  useNamespaceRole: () => roleHere.role,
  useNamespaceRoleRead: () =>
    roleHere.loading ? { role: null, loading: true, rows: null } : { role: roleHere.role, loading: false, rows: [] },
}));
vi.mock("../components/SessionBriefsSection", () => ({ SessionBriefsSection: () => null }));
vi.mock("../components/SessionBriefPanel", () => ({ SessionBriefPanel: () => null }));

function deferred<T>() {
  let resolve: (v: T) => void = () => {};
  const promise = new Promise<T>((r) => (resolve = r));
  return { promise, resolve };
}

const summary = (thread_id: string, title: string): ConversationThreadSummary => ({
  thread_id,
  agent: "claude-code",
  msg_count: 1,
  first_seen: new Date().toISOString(),
  last_seen: new Date().toISOString(),
  last_role: "user",
  last_content_excerpt: `excerpt of ${thread_id}`,
  title,
});

const detail = (thread_id: string, title: string): ConversationThreadDetail => ({
  found: true,
  thread_id,
  title,
  agent: "claude-code",
  msg_count: 1,
  created_at: null,
  updated_at: null,
  messages: [
    {
      msg_id: `${thread_id}-m1`,
      agent: "a",
      role: "user",
      content: `body of ${thread_id}`,
      ts: new Date().toISOString(),
    },
  ],
});

const memories = (key: string): MemoryListResponse => ({
  entries: [
    {
      memory_key: key,
      memory_type: "semantic",
      confidence: 1,
      version: 1,
      created_at: new Date().toISOString(),
      expires_at: null,
      pinned: false,
      tags: [],
      value: "v",
    },
  ],
  truncated: false,
  total: 1,
  today: 1,
});

const noMemories: MemoryListResponse = { entries: [], truncated: false, total: 0, today: 0 };

const hit = (thread_id: string, content_excerpt: string): ConversationHit => ({
  thread_id,
  msg_id: `${thread_id}-m1`,
  said: "user",
  content_excerpt,
  ts: new Date().toISOString(),
});

/** Turns 4 to 6 of a session read around its turn 5, as conversation.get answers a ref. */
const window5 = (thread_id: string, over: Partial<ConversationWindow> = {}): ConversationWindow => ({
  found: true,
  thread_id,
  title: "",
  source: "conversation",
  namespace: "ns-a",
  deletable: false,
  turns: [4, 5, 6].map((n) => ({
    ref: `session:${thread_id}#${n}`,
    said: n % 2 === 0 ? "assistant" : "user",
    ts: new Date().toISOString(),
    by: "",
    content: `turn ${n} of ${thread_id}`,
    truncated: false,
  })),
  ...over,
});

const setNamespace = (namespace: string) =>
  useStore.setState({ identity: { org: "dev", namespace, agent: "loom-ui" } });

// A test that opens a hit's turns leaves `?ref=` in the address, which the next test's mount
// would open.
beforeEach(() => history.replaceState(null, "", "/conversations"));

describe("Conversations: answers follow the current thread and namespace", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useStore.setState({
      authed: true,
      whoami: { authenticated: false },
      identity: { org: "dev", namespace: "ns-a", agent: "loom-ui" },
      view: "sessions",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ identity: null, whoami: null });
  });

  it("drops thread A's detail and memories when they land after thread B opened", async () => {
    listConversationThreads.mockResolvedValue({
      threads: [summary("thread-a", "Title A"), summary("thread-b", "Title B")],
    });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: true });
    const detailA = deferred<ConversationThreadDetail>();
    const memA = deferred<MemoryListResponse>();
    getConversationThread.mockReturnValueOnce(detailA.promise).mockResolvedValueOnce(detail("thread-b", "Title B"));
    listMemories.mockReturnValueOnce(memA.promise).mockResolvedValueOnce(memories("from/b"));

    render(<Conversations />);
    fireEvent.click(await screen.findByText("Title A"));
    await waitFor(() => expect(getConversationThread).toHaveBeenCalledTimes(1));
    const signalA = must(getConversationThread.mock.calls[0][3]?.signal, "thread A signal");
    fireEvent.keyDown(await screen.findByRole("dialog"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(signalA.aborted).toBe(true);

    fireEvent.click(screen.getByText("Title B"));
    const dialog = await screen.findByRole("dialog");
    expect(await screen.findByText("body of thread-b")).toBeInTheDocument();
    expect(await screen.findByText("from/b")).toBeInTheDocument();
    // A produced memory is a label, not a tab stop: twenty of them stood before the transcript.
    expect(screen.getByText("from/b").closest("[tabindex]")).not.toHaveAttribute("role", "note");

    await act(async () => {
      detailA.resolve(detail("thread-a", "Title A"));
      memA.resolve(memories("from/a"));
    });
    expect(screen.queryByText("body of thread-a")).toBeNull();
    expect(screen.queryByText("from/a")).toBeNull();
    expect(dialog).toHaveTextContent("thread-b");
    expect(screen.getByText("body of thread-b")).toBeInTheDocument();
  });

  it("clears namespace A's hits and Record conversations switch on a change to B", async () => {
    listConversationThreads.mockResolvedValue({ threads: [summary("thread-a", "Title A")] });
    const nsB = deferred<{ conversation_logging_enabled: boolean; own: boolean }>();
    getNamespace.mockResolvedValueOnce({ conversation_logging_enabled: true }).mockReturnValueOnce(nsB.promise);
    searchConversations.mockResolvedValueOnce({ hits: [hit("thread-a", "said in A")] });
    setConversationLogging.mockResolvedValue({});

    render(<Conversations />);
    expect(await screen.findByRole("switch", { name: "Record conversations" })).toBeChecked();
    const box = screen.getByLabelText("Search conversation transcripts");
    fireEvent.change(box, { target: { value: "hello" } });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(await screen.findByText("said in A")).toBeInTheDocument();

    const lateA = deferred<{ hits: ConversationHit[] }>();
    searchConversations.mockReturnValueOnce(lateA.promise);
    fireEvent.keyDown(box, { key: "Enter" });
    act(() => setNamespace("ns-b"));
    await waitFor(() => expect(screen.queryByText("said in A")).toBeNull());
    // B's recording value is not loaded yet, so there is nothing to toggle.
    expect(screen.queryByRole("switch", { name: "Record conversations" })).toBeNull();
    await act(async () => lateA.resolve({ hits: [hit("thread-a", "late from A")] }));
    expect(screen.queryByText("late from A")).toBeNull();

    // With sign-in off every namespace is the caller's own: no confirmation.
    await act(async () => nsB.resolve({ conversation_logging_enabled: false, own: true }));
    const recording = await screen.findByRole("switch", { name: "Record conversations" });
    expect(recording).not.toBeChecked();
    fireEvent.click(recording);
    await waitFor(() => expect(setConversationLogging).toHaveBeenCalledTimes(1));
    expect(setConversationLogging.mock.calls[0][0]).toMatchObject({ namespace: "ns-b" });
    expect(setConversationLogging.mock.calls[0][1]).toBe(true);
  });

  it("a failed search in one namespace does not hide the next namespace's threads", async () => {
    listConversationThreads.mockResolvedValue({ threads: [summary("thread-b", "Title B")] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: true });
    searchConversations.mockRejectedValueOnce(new Error("search down"));
    render(<Conversations />);
    const box = screen.getByLabelText("Search conversation transcripts");
    fireEvent.change(box, { target: { value: "hello" } });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(await screen.findByText("Couldn't load search results")).toBeInTheDocument();
    act(() => setNamespace("ns-b"));
    await waitFor(() => expect(screen.queryByText("Couldn't load search results")).toBeNull());
    expect(await screen.findByText("Title B")).toBeInTheDocument();
  });

  it("emptying the box while a search is in flight shows the threads, not its late hits", async () => {
    listConversationThreads.mockResolvedValue({ threads: [summary("thread-a", "Title A")] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: true });
    const late = deferred<{ hits: ConversationHit[] }>();
    searchConversations.mockReturnValueOnce(late.promise);
    render(<Conversations />);
    expect(await screen.findByText("Title A")).toBeInTheDocument();
    const box = screen.getByLabelText("Search conversation transcripts");
    fireEvent.change(box, { target: { value: "hello" } });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(await screen.findByLabelText("Searching transcripts")).toBeInTheDocument();
    fireEvent.change(box, { target: { value: "" } });
    await act(async () => late.resolve({ hits: [hit("thread-z", "late hit")] }));
    expect(screen.queryByText("late hit")).toBeNull();
    expect(screen.queryByLabelText("Searching transcripts")).toBeNull();
    expect(screen.getByText("Title A")).toBeInTheDocument();
  });

  // Fails when a kept turn opens the replay: its session has no thread, so the replay would
  // say it was deleted. It opens the turns around it instead, which offer no whole thread.
  it("opens a kept turn's hit at its ref, with no whole thread to open", async () => {
    listConversationThreads.mockResolvedValue({ threads: [] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: false });
    searchConversations.mockResolvedValueOnce({
      hits: [
        {
          ...hit("session-k", "the retry budget lives in settings"),
          source: "evidence",
          ref: "session:session-k#5",
        },
      ],
    });
    getConversationWindow.mockResolvedValueOnce(window5("session-k", { source: "evidence" }));
    listMemories.mockResolvedValue(noMemories);

    render(<Conversations />);
    const box = screen.getByLabelText("Search conversation transcripts");
    fireEvent.change(box, { target: { value: "retry" } });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(await screen.findByText("Kept for memories; this session was not recorded.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /^You the retry budget lives in settings/ }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("turn 5 of session-k")).toBeInTheDocument();
    const [scope, ref, opts] = must(getConversationWindow.mock.calls[0], "the ref read");
    expect(scope).toMatchObject({ org: "dev", namespace: "ns-a" });
    expect(ref).toBe("session:session-k#5");
    expect(opts).toMatchObject({ window: 10 });
    // The hit's turn, the middle one, is the one ringed.
    const ringed = [...dialog.querySelectorAll("[data-highlighted]")].map((el) => el.textContent);
    expect(ringed).toEqual([expect.stringContaining("turn 5 of session-k")]);
    expect(within(dialog).queryByRole("button", { name: "Open the whole thread" })).toBeNull();
    expect(getConversationThread).not.toHaveBeenCalled();
  });

  it("opens a hit from another namespace in that namespace", async () => {
    listConversationThreads.mockResolvedValue({ threads: [] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: true });
    searchConversations.mockResolvedValueOnce({ hits: [{ ...hit("thread-z", "said in Z"), namespace: "ns-z" }] });
    getConversationThread.mockResolvedValue(detail("thread-z", "Title Z"));
    listMemories.mockResolvedValue(noMemories);

    render(<Conversations />);
    const box = screen.getByLabelText("Search conversation transcripts");
    fireEvent.change(box, { target: { value: "said" } });
    fireEvent.keyDown(box, { key: "Enter" });
    // The result count is announced: the toolbar's status region, mounted with the bar.
    const bar = screen.getByLabelText("Search and filters");
    await waitFor(() => expect(bar.querySelector("[aria-live]")).toHaveTextContent("1 match in 1 thread"));
    fireEvent.click(await screen.findByText("said in Z"));
    expect(await screen.findByText("body of thread-z")).toBeInTheDocument();
    const [scope, agent, threadId] = getConversationThread.mock.calls[0];
    expect(scope).toMatchObject({ namespace: "ns-z" });
    expect([agent, threadId]).toEqual(["*", "thread-z"]);
    expect(listMemories.mock.calls[0][0]).toMatchObject({ namespace: "ns-z" });
    expect(await screen.findByRole("dialog")).toHaveTextContent("ns-z");
  });

  // Fails when the hit's entry names the page's namespace beside the thread: a reload, Back
  // or Forward would then read the thread's id in the page's namespace.
  it("addresses a hit from another namespace in that namespace, and the page's again once closed", async () => {
    history.replaceState({ loomNamespace: "ns-a" }, "", "/conversations?namespace=ns-a");
    listConversationThreads.mockResolvedValue({ threads: [] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: true });
    searchConversations.mockResolvedValueOnce({ hits: [{ ...hit("thread-z", "said in Z"), namespace: "ns-z" }] });
    getConversationThread.mockResolvedValue(detail("thread-z", "Title Z"));
    listMemories.mockResolvedValue(noMemories);

    render(<Conversations />);
    const box = screen.getByLabelText("Search conversation transcripts");
    fireEvent.change(box, { target: { value: "said" } });
    fireEvent.keyDown(box, { key: "Enter" });
    fireEvent.click(await screen.findByText("said in Z"));
    const dialog = await screen.findByRole("dialog");
    expect(location.pathname + location.search).toBe("/conversations?namespace=ns-z&thread=thread-z");
    expect(history.state).toMatchObject({ loomNamespace: "ns-z", loomThread: "thread-z" });
    expect(useStore.getState().identity?.namespace).toBe("ns-a");

    fireEvent.click(within(dialog).getByRole("button", { name: /close/i }));
    await waitFor(() => expect(location.search).toBe("?namespace=ns-a"));
    expect(history.state).toMatchObject({ loomNamespace: "ns-a", loomThread: null });
    history.replaceState(null, "", "/conversations");
  });

  it("opens a listed thread with every agent's turns, and pages it the same way", async () => {
    listConversationThreads.mockResolvedValue({ threads: [summary("thread-y", "Title Y")] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: true });
    getConversationThread.mockResolvedValue({ ...detail("thread-y", "Title Y"), msg_count: 2, next_cursor: "c-1" });
    listMemories.mockResolvedValue(noMemories);
    listConversationMessages.mockResolvedValue({ rows: [], next_cursor: null });

    render(<Conversations />);
    fireEvent.click(await screen.findByText("Title Y"));
    fireEvent.click(await screen.findByRole("button", { name: /Load more/ }));
    await waitFor(() => expect(listConversationMessages).toHaveBeenCalledTimes(1));
    expect(getConversationThread).toHaveBeenCalledTimes(1);
    expect(getConversationThread.mock.calls[0][1]).toBe("*");
    expect(listConversationMessages.mock.calls[0][1]).toBe("*");
    // The page cursor is the one conversation.get issued, never a message id.
    expect(listConversationMessages.mock.calls[0][3]).toMatchObject({ cursor: "c-1" });
  });

  it("labels each assistant turn with the agent that wrote it", async () => {
    listConversationThreads.mockResolvedValue({ threads: [summary("thread-p", "Title P")] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: true });
    const now = new Date().toISOString();
    getConversationThread.mockResolvedValue({
      ...detail("thread-p", "Title P"),
      agent: "planner",
      msg_count: 2,
      messages: [
        { msg_id: "p1", agent: "planner", role: "assistant", content: "plan it", ts: now },
        { msg_id: "p2", agent: "deployer", role: "assistant", content: "shipped", ts: now },
      ],
    });
    listMemories.mockResolvedValue(noMemories);

    render(<Conversations />);
    fireEvent.click(await screen.findByText("Title P"));
    const shipped = await screen.findByText("shipped");
    expect(must(shipped.closest("[id^='msg-']"), "turn p2")).toHaveTextContent("deployer");
    expect(must(screen.getByText("plan it").closest("[id^='msg-']"), "turn p1")).toHaveTextContent("planner");
  });

  /** A thread Ben started in a shared namespace, which the caller later joined. */
  const bensThread = (): ConversationThreadDetail => {
    const now = new Date().toISOString();
    return {
      ...detail("thread-t", "Ben's retry"),
      msg_count: 3,
      messages: [
        { msg_id: "t1", agent: "a", by: "ben@example.com", role: "user", content: "Ben asked this", ts: now },
        { msg_id: "t2", agent: "a", by: "ben@example.com", role: "assistant", content: "the answer", ts: now },
        { msg_id: "t3", agent: "a", by: "", role: "user", content: "I asked this", ts: now },
      ],
    };
  };

  const expectBenOnHisTurns = async () => {
    const replay = await screen.findByRole("dialog", { name: "Ben's retry" });
    const turn = async (text: string) => must((await within(replay).findByText(text)).closest("[id^='msg-']"), text);
    expect(await turn("Ben asked this")).toHaveTextContent("ben@example.com");
    expect(await turn("I asked this")).toHaveTextContent("You");
    expect(within(replay).getAllByText("You")).toHaveLength(1);
  };

  // Fails when a replay opened from the thread list or a memory labels a teammate's turns
  // "You": neither opener knows the session's writer, and the thread read names it per turn.
  it("names a teammate on their turns in a thread opened from the list", async () => {
    listConversationThreads.mockResolvedValue({ threads: [summary("thread-t", "Ben's retry")] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: true });
    getConversationThread.mockResolvedValue(bensThread());
    listMemories.mockResolvedValue(noMemories);

    render(<Conversations />);
    fireEvent.click(await screen.findByText("Ben's retry"));
    await expectBenOnHisTurns();
  });

  it("names a teammate on their turns in a memory's source thread", async () => {
    listConversationThreads.mockResolvedValue({ threads: [] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: true });
    getConversationThread.mockResolvedValue(bensThread());
    listMemories.mockResolvedValue(noMemories);
    useStore.setState({ pendingConversationThread: { threadId: "thread-t" } });

    render(<Conversations />);
    await expectBenOnHisTurns();
  });

  it("opens a memory's source thread with every agent's turns", async () => {
    listConversationThreads.mockResolvedValue({ threads: [] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: true });
    getConversationThread.mockResolvedValue(detail("thread-s", "Title S"));
    listMemories.mockResolvedValue(noMemories);
    useStore.setState({ pendingConversationThread: { threadId: "thread-s" } });

    render(<Conversations />);
    expect(await screen.findByText("body of thread-s")).toBeInTheDocument();
    expect(getConversationThread.mock.calls.map((c) => c[1])).toEqual(["*"]);
  });

  it("says a missing thread is not found, with no message count", async () => {
    listConversationThreads.mockResolvedValue({ threads: [] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: true });
    getConversationThread.mockResolvedValue({ ...detail("thread-x", ""), found: false, msg_count: 0, messages: [] });
    listMemories.mockResolvedValue(noMemories);
    useStore.setState({ pendingConversationThread: { threadId: "thread-x" } });

    render(<Conversations />);
    expect(await screen.findByText(/Thread not found/)).toBeInTheDocument();
    expect(screen.queryByText("0 messages")).toBeNull();
  });

  const emptyWith = async (logging: boolean) => {
    listConversationThreads.mockResolvedValue({ threads: [] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: logging });
    listMemories.mockResolvedValue(noMemories);
    render(<Conversations />);
    const title = logging ? "No conversations yet in this namespace" : "No recorded conversations";
    expect(await screen.findByRole("heading", { name: title })).toBeInTheDocument();
  };

  it("draws no empty state while the recording read is out", async () => {
    listConversationThreads.mockResolvedValue({ threads: [] });
    getNamespace.mockReturnValue(new Promise(() => {}));
    listMemories.mockResolvedValue(noMemories);
    render(<Conversations />);
    await waitFor(() => expect(listConversationThreads).toHaveBeenCalled());
    await act(async () => {
      await new Promise((r) => setTimeout(r, 50));
    });
    expect(screen.queryByRole("heading", { name: "No conversations yet in this namespace" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Connect an agent" })).toBeNull();
  });

  it("with the recording read failed, says what fills the page and offers no connect", async () => {
    listConversationThreads.mockResolvedValue({ threads: [] });
    getNamespace.mockRejectedValue(new Error("unreachable"));
    listMemories.mockResolvedValue(noMemories);
    render(<Conversations />);
    expect(await screen.findByRole("heading", { name: "No conversations yet in this namespace" })).toBeInTheDocument();
    expect(
      screen.getByText(/saves its chat turns, one thread per chat, while Record conversations is on\./),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Connect an agent" })).toBeNull();
  });

  it("with the recording read failed, gives a viewer the viewer's wording and no connect", async () => {
    roleHere.role = "viewer";
    useStore.setState({
      whoami: { authenticated: true, subject: "v@x", org: "dev", roles: ["VIEWER"], namespaces: ["ns-a"] },
    });
    try {
      listConversationThreads.mockResolvedValue({ threads: [] });
      getNamespace.mockRejectedValue(new Error("unreachable"));
      listMemories.mockResolvedValue(noMemories);
      render(<Conversations />);
      expect(
        await screen.findByRole("heading", { name: "No conversations yet in this namespace" }),
      ).toBeInTheDocument();
      expect(screen.getByText(/when someone with writer access connects an agent/)).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Connect an agent" })).toBeNull();
    } finally {
      roleHere.role = "admin";
    }
  });

  it("with recording on and no thread, says what fills the page and offers Connect an agent", async () => {
    await emptyWith(true);
    expect(
      screen.getByText(
        "Conversations appear here when an agent connected to this namespace saves its chat turns, one thread per chat, while Record conversations is on.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/conversation\.append/)).toBeNull();
    expect(screen.getByRole("button", { name: "Connect an agent" })).toBeInTheDocument();
  });

  it("with recording on, offers a viewer no connect and says who fills the page", async () => {
    roleHere.role = "viewer";
    useStore.setState({
      whoami: { authenticated: true, subject: "v@x", org: "dev", roles: ["VIEWER"], namespaces: ["ns-a"] },
    });
    try {
      await emptyWith(true);
      expect(
        screen.getByText(/when someone with writer access connects an agent that saves its chat turns/),
      ).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Connect an agent" })).toBeNull();
    } finally {
      roleHere.role = "admin";
    }
  });

  it("with recording off, says kept turns are searchable, points whoever may set it at the switch, and offers no connect", async () => {
    await emptyWith(false);
    expect(
      await screen.findByText(
        "Turns kept for memories can still be searched above. To keep every turn, turn on Record conversations.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: "Record conversations" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Connect an agent" })).toBeNull();
  });

  it("while the role loads, shows the Record switch locked and says the role is still loading", async () => {
    roleHere.loading = true;
    useStore.setState({
      whoami: { authenticated: true, subject: "w@x", org: "dev", roles: ["WRITER"], namespaces: ["ns-a"] },
    });
    try {
      await emptyWith(false);
      const sw = await screen.findByRole("switch", { name: "Record conversations" });
      expect(sw).toBeDisabled();
      expect(sw).toHaveAccessibleDescription("Your role on this namespace is still loading.");
      expect(setConversationLogging).not.toHaveBeenCalled();
    } finally {
      roleHere.loading = false;
    }
  });

  it("with recording off, tells whoever may not set it that an admin can, and offers no connect", async () => {
    roleHere.role = "writer";
    useStore.setState({
      whoami: { authenticated: true, subject: "w@x", org: "dev", roles: ["WRITER"], namespaces: ["ns-a"] },
    });
    try {
      await emptyWith(false);
      expect(await screen.findByText("Turns kept for memories can still be searched above.")).toBeInTheDocument();
      // The switch stays in view, off-limits, and its info button says what setting it needs.
      const sw = screen.getByRole("switch", { name: "Record conversations" });
      expect(sw).toBeDisabled();
      expect(sw).toHaveAccessibleDescription("Needs admin on ns-a. An admin of it can grant that.");
      fireEvent.click(sw);
      expect(setConversationLogging).not.toHaveBeenCalled();
      expect(screen.queryByRole("button", { name: "Connect an agent" })).toBeNull();
    } finally {
      roleHere.role = "admin";
    }
  });

  const writer = { authenticated: true, subject: "w@x", org: "dev", roles: ["WRITER"], namespaces: ["ns-a"] };

  it("lets a writer flip the switch in their own namespace, with no confirmation", async () => {
    roleHere.role = "writer";
    useStore.setState({ whoami: writer });
    try {
      listConversationThreads.mockResolvedValue({ threads: [] });
      getNamespace.mockResolvedValue({ conversation_logging_enabled: false, own: true });
      setConversationLogging.mockResolvedValue({});
      listMemories.mockResolvedValue(noMemories);
      render(
        <>
          <Conversations />
          <ToastViewport />
        </>,
      );
      const sw = await screen.findByRole("switch", { name: "Record conversations" });
      expect(sw).toBeEnabled();
      expect(sw).not.toHaveAccessibleDescription();
      // In an own namespace the tooltip says nothing of everyone's sessions.
      const user = userEvent.setup();
      const about = screen.getByRole("button", { name: "About recording" });
      await user.hover(about);
      await waitFor(() =>
        expect(about).toHaveAccessibleDescription(
          "Off: Loom keeps only the prompts and replies it learns memories from, searchable by words. On: every turn, with titles, searchable by meaning.",
        ),
      );
      await user.unhover(about);
      fireEvent.click(sw);
      await waitFor(() => expect(setConversationLogging).toHaveBeenCalledTimes(1));
      expect(setConversationLogging.mock.calls[0][1]).toBe(true);
      // Turned off from here, it stays off: the plugin's record_sessions never turns on a
      // switch someone set.
      fireEvent.click(sw);
      await waitFor(() => expect(setConversationLogging).toHaveBeenCalledTimes(2));
      expect(setConversationLogging.mock.calls[1][1]).toBe(false);
      // Off still keeps the turns Loom learns memories from, and the toast says so.
      expect(await screen.findByText("Recording off: new turns are kept only for memories")).toBeInTheDocument();
    } finally {
      roleHere.role = "admin";
    }
  });

  it("keeps a shared namespace's switch with its admins", async () => {
    roleHere.role = "writer";
    useStore.setState({ whoami: writer });
    try {
      listConversationThreads.mockResolvedValue({ threads: [] });
      getNamespace.mockResolvedValue({ conversation_logging_enabled: false, own: false });
      listMemories.mockResolvedValue(noMemories);
      render(<Conversations />);
      const sw = await screen.findByRole("switch", { name: "Record conversations" });
      expect(sw).toBeDisabled();
      expect(sw).toHaveAccessibleDescription("Needs admin on ns-a. An admin of it can grant that.");
      // A server that answers no `own` is read as shared: the switch stays an admin's.
      cleanup();
      getNamespace.mockResolvedValue({ conversation_logging_enabled: false });
      render(<Conversations />);
      expect(await screen.findByRole("switch", { name: "Record conversations" })).toBeDisabled();
    } finally {
      roleHere.role = "admin";
    }
  });

  it("asks an admin to confirm before a shared namespace records everyone, and not to stop", async () => {
    const user = userEvent.setup();
    listConversationThreads.mockResolvedValue({ threads: [] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: false, own: false });
    setConversationLogging.mockResolvedValue({});
    listMemories.mockResolvedValue(noMemories);
    render(
      <>
        <Conversations />
        <ConfirmViewport />
      </>,
    );
    const sw = await screen.findByRole("switch", { name: "Record conversations" });
    // The info button says what turning it on means here.
    const about = screen.getByRole("button", { name: "About recording" });
    await user.hover(about);
    await waitFor(() =>
      expect(about).toHaveAccessibleDescription(
        "Off: Loom keeps only the prompts and replies it learns memories from, searchable by words. On: every turn, with titles, searchable by meaning. When on, it records everyone's coding sessions (prompts and text replies, secrets removed), and its members can search them.",
      ),
    );
    await user.unhover(about);
    await user.click(sw);
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(
      "ns-a records everyone's coding sessions (prompts and text replies, secrets removed), and its members can search them.",
    );
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(setConversationLogging).not.toHaveBeenCalled();
    expect(sw).not.toBeChecked();

    await user.click(sw);
    await user.click(await screen.findByRole("button", { name: "Record everyone's sessions" }));
    await waitFor(() => expect(setConversationLogging).toHaveBeenCalledTimes(1));
    expect(setConversationLogging.mock.calls[0][1]).toBe(true);
    expect(sw).toBeChecked();
    // Turning it off needs no confirmation.
    await user.click(sw);
    await waitFor(() => expect(setConversationLogging).toHaveBeenCalledTimes(2));
    expect(setConversationLogging.mock.calls[1][1]).toBe(false);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("keeps two agents' turns that share an id apart", async () => {
    listConversationThreads.mockResolvedValue({ threads: [summary("thread-d", "Title D")] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: true });
    const now = new Date().toISOString();
    getConversationThread.mockResolvedValue({
      ...detail("thread-d", "Title D"),
      msg_count: 2,
      messages: [
        { msg_id: "1", agent: "planner", role: "user", content: "plan it", ts: now },
        { msg_id: "1", agent: "deployer", role: "user", content: "ship it", ts: now },
      ],
    });
    listMemories.mockResolvedValue(noMemories);

    render(<Conversations />);
    fireEvent.click(await screen.findByText("Title D"));
    await screen.findByText("ship it");
    const ids = [...document.querySelectorAll("[data-msg-id]")].map((el) => el.id);
    expect(ids).toHaveLength(2);
    expect(new Set(ids).size).toBe(2);
  });

  it("moves focus to the transcript, at the first new turn, when Load more brings the last page", async () => {
    listConversationThreads.mockResolvedValue({ threads: [summary("thread-y", "Title Y")] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: true });
    getConversationThread.mockResolvedValue({ ...detail("thread-y", "Title Y"), msg_count: 2, next_cursor: "c-1" });
    listMemories.mockResolvedValue(noMemories);
    const now = new Date().toISOString();
    listConversationMessages.mockResolvedValue({
      rows: [{ msg_id: "y-2", agent: "claude-code", role: "user", content: "second turn", ts: now }],
      next_cursor: null,
    });

    render(<Conversations />);
    fireEvent.click(await screen.findByText("Title Y"));
    const more = await screen.findByRole("button", { name: /Load more/ });
    more.focus();
    fireEvent.click(more);
    const scrolled = vi.fn();
    const scrollIntoView = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = scrolled;
    await screen.findByText("second turn");
    // A tabbable region, so Tab moves on from it inside the dialog.
    const transcript = screen.getByRole("region", { name: "Transcript" });
    await waitFor(() => expect(transcript).toHaveFocus());
    expect(transcript).toHaveAttribute("tabindex", "0");
    expect(scrolled).toHaveBeenCalled();
    Element.prototype.scrollIntoView = scrollIntoView;
  });

  it("rings only the turn a hit names when two agents' turns share its id", async () => {
    listConversationThreads.mockResolvedValue({ threads: [] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: true });
    const now = new Date().toISOString();
    searchConversations.mockResolvedValueOnce({
      hits: [{ thread_id: "thread-s", msg_id: "1", said: "user", content_excerpt: "ship the fix", ts: now }],
    });
    getConversationThread.mockResolvedValue({
      ...detail("thread-s", "Title S"),
      msg_count: 2,
      messages: [
        { msg_id: "1", agent: "planner", role: "user", content: "plan the fix", ts: now },
        { msg_id: "1", agent: "deployer", role: "user", content: "ship the fix", ts: now },
      ],
    });
    listMemories.mockResolvedValue(noMemories);

    render(<Conversations />);
    const box = screen.getByLabelText("Search conversation transcripts");
    fireEvent.change(box, { target: { value: "ship" } });
    fireEvent.keyDown(box, { key: "Enter" });
    // The hit line, not the row's title (an untitled thread is named by what the user said).
    fireEvent.click(await screen.findByRole("button", { name: /^You ship the fix/ }));
    await screen.findAllByText("plan the fix");
    const ringed = [...document.querySelectorAll("[data-highlighted]")].map((el) => el.textContent);
    expect(ringed).toHaveLength(1);
    expect(ringed[0]).toContain("ship the fix");
  });

  // The dashboard has no keyboard shortcuts: / does not focus the search.
  it("leaves the focus where it is on '/'", async () => {
    listConversationThreads.mockResolvedValue({ threads: [summary("thread-a", "Title A")] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: true });
    listMemories.mockResolvedValue(noMemories);

    render(<Conversations />);
    const box = screen.getByLabelText("Search conversation transcripts");
    await screen.findByText("Title A");
    fireEvent.keyDown(document.body, { key: "/" });
    expect(box).not.toHaveFocus();
  });
});

describe("Conversations: one search box, a phrase in quotes, and Only mine", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useStore.setState({
      authed: true,
      whoami: { authenticated: false },
      identity: { org: "dev", namespace: "ns-a", agent: "loom-ui" },
      view: "sessions",
    });
    listConversationThreads.mockResolvedValue({ threads: [] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: true });
    listMemories.mockResolvedValue(noMemories);
    searchConversations.mockResolvedValue({ hits: [] });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ identity: null, whoami: null });
  });

  const search = (text: string) => {
    const box = screen.getByLabelText("Search conversation transcripts");
    fireEvent.change(box, { target: { value: text } });
    fireEvent.keyDown(box, { key: "Enter" });
  };
  /** The query and the options of the latest search sent. */
  const lastSearch = () => {
    const call = must(searchConversations.mock.calls.at(-1), "a search");
    return { query: call[1], opts: call[2] };
  };

  // Fails when the box asks how to search, or sends a mode, instead of the server's default
  // that ranks by words and meaning together.
  it("searches the box by words and meaning, a quoted part as the phrase, and Only mine as mine", async () => {
    const user = userEvent.setup();
    render(<Conversations />);
    expect(screen.queryByRole("group", { name: "Search by" })).toBeNull();
    expect(screen.getByLabelText("Search conversation transcripts")).toHaveAccessibleDescription(
      'Put a phrase in "quotes" to match it exactly.',
    );
    // Ticked with no search on screen, Only mine says it narrows the search, not the threads.
    const mine = screen.getByRole("checkbox", { name: "Only mine" });
    await user.click(mine);
    expect(mine).toHaveAccessibleDescription("Applies to the search.");
    expect(searchConversations).not.toHaveBeenCalled();
    await user.click(mine);
    expect(screen.queryByText("Applies to the search.")).toBeNull();

    search("retry budget");
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(1));
    expect(lastSearch()).toEqual({ query: "retry budget", opts: expect.objectContaining({ mine: false }) });
    expect(lastSearch().opts.phrase).toBeUndefined();
    expect(lastSearch().opts).not.toHaveProperty("search_mode");

    search('"retry budget" timeout');
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(2));
    expect(lastSearch()).toEqual({ query: "timeout", opts: expect.objectContaining({ phrase: "retry budget" }) });

    // Curly quotes, as a pasted line carries them; the phrase alone reads newest first.
    search("\u201cretry budget\u201d");
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(3));
    expect(lastSearch()).toEqual({ query: "", opts: expect.objectContaining({ phrase: "retry budget" }) });

    // Only mine searches the text on screen again.
    await user.click(mine);
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(4));
    expect(lastSearch()).toEqual({ query: "", opts: expect.objectContaining({ phrase: "retry budget", mine: true }) });

    // Empty quotes are no phrase, and their marks are no words.
    search('"  " retry');
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(5));
    expect(lastSearch().opts.phrase).toBeUndefined();
    expect(lastSearch().query).toBe("retry");

    // A blank quoted part before a real one leaves the real one the phrase, with or without
    // words between them: marks pair left to right.
    search('"" "retry budget"');
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(6));
    expect(lastSearch()).toEqual({ query: "", opts: expect.objectContaining({ phrase: "retry budget" }) });
    search('"" retry "budget"');
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(7));
    expect(lastSearch()).toEqual({ query: "retry", opts: expect.objectContaining({ phrase: "budget" }) });

    // A closing curly mark opens a part too, as some quoting conventions do.
    search("\u201dretry budget\u201d");
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(8));
    expect(lastSearch()).toEqual({ query: "", opts: expect.objectContaining({ phrase: "retry budget" }) });

    // An unclosed quote is no phrase, and its mark is no word.
    search('"retry budget');
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(9));
    expect(lastSearch().query).toBe("retry budget");
    expect(lastSearch().opts.phrase).toBeUndefined();

    // A low mark opens a part, closed by a curly one.
    search("\u201eretry budget\u201c");
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(10));
    expect(lastSearch()).toEqual({ query: "", opts: expect.objectContaining({ phrase: "retry budget" }) });

    // A box of marks alone is sent as typed: an empty query would be refused.
    search('"');
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(11));
    expect(lastSearch().query).toBe('"');
    expect(lastSearch().opts.phrase).toBeUndefined();
  });

  // Fails when a hit line bolds the box's text with its quote marks, which match no word, or
  // the empty search's line quotes a quoted search again.
  it("bolds a quoted phrase's words in the hits, and names a quoted search as typed", async () => {
    searchConversations.mockResolvedValueOnce({ hits: [hit("thread-a", "the retry budget ran out at the timeout")] });
    render(<Conversations />);
    search('"retry budget" timeout');
    await screen.findAllByText(/ran out at the/);
    const bold = Array.from(document.querySelectorAll("strong")).map((b) => b.textContent);
    expect(bold).toEqual(expect.arrayContaining(["retry", "budget", "timeout"]));

    // An unclosed quote bolds its words, not the word with the mark.
    searchConversations.mockResolvedValueOnce({ hits: [hit("thread-b", "a retry budget again")] });
    search('"retry budget');
    await screen.findAllByText(/again/);
    const unclosed = Array.from(document.querySelectorAll("strong")).map((b) => b.textContent);
    expect(unclosed).toEqual(expect.arrayContaining(["retry", "budget"]));

    searchConversations.mockResolvedValueOnce({ hits: [] });
    search("\u201cretry budget\u201d");
    await waitFor(() =>
      expect(screen.getByText(/No conversations match/).textContent).toBe(
        "No conversations match \u201cretry budget\u201d",
      ),
    );

    searchConversations.mockResolvedValueOnce({ hits: [] });
    search("\u201eretry budget");
    await waitFor(() =>
      expect(screen.getByText(/No conversations match/).textContent).toBe("No conversations match \u201eretry budget"),
    );

    searchConversations.mockResolvedValueOnce({ hits: [] });
    search("retry budget");
    await waitFor(() =>
      expect(screen.getByText(/No conversations match/).textContent).toBe('No conversations match "retry budget"'),
    );
  });

  it("cuts a quoted phrase longer than the server takes at its last space", async () => {
    render(<Conversations />);
    // 271 characters; the 200th and 201st fall inside "word29", so the cut backs up to the
    // space before it.
    const words = `a ${Array.from({ length: 40 }, (_, i) => `word${i}`).join(" ")}`;
    search(`"${words}"`);
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(1));
    const phrase = String(lastSearch().opts.phrase);
    expect(phrase).toHaveLength(194);
    expect(phrase.endsWith(" word28")).toBe(true);
    expect(words.startsWith(`${phrase} word29`)).toBe(true);
    // The text past the cut is ranked by as words.
    expect(lastSearch().query).toBe(words.slice(195));

    // With no space in reach, a cut would end inside a token no turn holds: the text is
    // searched as words.
    const url = `https://logs.example.com/${Array.from({ length: 30 }, (_, i) => `segment${i}`).join("/")}`;
    search(`"${url}"`);
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(2));
    expect(lastSearch().query).toBe(url);
    expect(lastSearch().opts.phrase).toBeUndefined();

    // A letter outside ASCII or an emoji at the limit is no place to cut: the server's word
    // index keeps it inside its token, so the cut backs up to the space before.
    const accented = `${"a ".repeat(99)}f\u00fcr mehr`;
    search(`"${accented}"`);
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(3));
    expect(lastSearch().opts.phrase).toBe(accented.slice(0, 197));
    const emoji = `${"a ".repeat(99)}b\u{1f600} tail`;
    search(`"${emoji}"`);
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(4));
    expect(lastSearch().opts.phrase).toBe(emoji.slice(0, 197));

    // A space just past the limit keeps all 200 characters.
    const exact = `${"ab ".repeat(66)}ab tail`;
    search(`"${exact}"`);
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(5));
    expect(lastSearch()).toEqual({ query: "tail", opts: expect.objectContaining({ phrase: exact.slice(0, 200) }) });

    // A short start keeps the long rest searched: the phrase filters, the rest ranks.
    search(`"see ${url}"`);
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(6));
    expect(lastSearch()).toEqual({ query: url, opts: expect.objectContaining({ phrase: "see" }) });
  });

  // Fails when a previous build's answer is shown: it ignores the phrase and Only mine, so its
  // turns need not hold the phrase or be the caller's.
  it("says the search is not served yet when the server ignores the phrase or Only mine", async () => {
    const user = userEvent.setup();
    searchConversations.mockResolvedValue({ hits: [hit("thread-x", "an unrelated turn")], ignored_args: ["phrase"] });
    render(<Conversations />);
    search('"retry budget"');
    expect(
      await screen.findByText("This server does not support this search yet; try again shortly."),
    ).toBeInTheDocument();
    expect(screen.queryByText("an unrelated turn")).toBeNull();

    searchConversations.mockResolvedValue({ hits: [hit("thread-x", "another turn")], ignored_args: ["mine"] });
    search("retry budget");
    await user.click(screen.getByRole("checkbox", { name: "Only mine" }));
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(3));
    expect(
      await screen.findByText("This server does not support this search yet; try again shortly."),
    ).toBeInTheDocument();
    expect(screen.queryByText("another turn")).toBeNull();
  });

  // Fails when a teammate's turn is labelled as the viewer's ("You").
  it("teammate hit is not you", async () => {
    searchConversations.mockResolvedValueOnce({
      hits: [
        { ...hit("thread-mine", "I asked this"), said: "user", by: "" },
        { ...hit("thread-mine", "my assistant said this"), said: "assistant", by: "" },
        { ...hit("thread-ben", "Ben asked this"), said: "user", by: "ben@example.com" },
        { ...hit("thread-ben", "Ben's assistant said this"), said: "assistant", by: "ben@example.com" },
      ],
    });
    render(<Conversations />);
    search("asked");
    // Each hit line is named by its speaker, then its text.
    expect(await screen.findByRole("button", { name: /^You I asked this/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^Assistant my assistant said this/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^ben@example\.com Ben asked this/ })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /^Assistant \(ben@example\.com\) Ben's assistant said this/ }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^You Ben/ })).toBeNull();
  });

  it("opens a recorded hit at its ref, and Open the whole thread replays its thread", async () => {
    const user = userEvent.setup();
    searchConversations.mockResolvedValueOnce({
      hits: [{ ...hit("thread-r", "where the retry lives"), ref: "session:thread-r#5", title: "Retry design" }],
    });
    getConversationWindow.mockResolvedValueOnce(
      window5("thread-r", {
        title: "Retry design",
        turns: window5("thread-r").turns.map((t) => (t.said === "assistant" ? { ...t, by: "ben@example.com" } : t)),
      }),
    );
    getConversationThread.mockResolvedValue(detail("thread-r", "Retry design"));
    render(<Conversations />);
    search("retry");
    // The row is named by the hits' title; it opens the turns around its first hit.
    await user.click(await screen.findByRole("button", { name: /^Retry design/ }));
    const dialog = await screen.findByRole("dialog", { name: "Retry design" });
    expect(await within(dialog).findByText("turn 5 of thread-r")).toBeInTheDocument();
    expect(must(getConversationWindow.mock.calls[0], "the ref read")[1]).toBe("session:thread-r#5");
    expect(within(dialog).getByText("You")).toBeInTheDocument();
    expect(within(dialog).getAllByText("Assistant (ben@example.com)")).toHaveLength(2);
    expect(within(dialog).queryByRole("button", { name: "Delete my session" })).toBeNull();

    await user.click(within(dialog).getByRole("button", { name: "Open the whole thread" }));
    const replay = await screen.findByRole("dialog", { name: "Retry design" });
    expect(await within(replay).findByText("body of thread-r")).toBeInTheDocument();
    expect(getConversationThread.mock.calls[0].slice(0, 3)).toEqual([
      { org: "dev", namespace: "ns-a" },
      "*",
      "thread-r",
    ]);
    expect(screen.queryByText("turn 5 of thread-r")).toBeNull();
  });

  // Fails when the replay labels a teammate's turns "You", or opens at its first page with
  // nothing ringed: the thread read names no writer, and the hit names its turn.
  it("replays a teammate's thread from its turns with their name on the user's turns, at the hit's turn", async () => {
    const user = userEvent.setup();
    searchConversations.mockResolvedValueOnce({
      hits: [{ ...hit("thread-b", "body of"), ref: "session:thread-b#5", title: "Ben's retry", by: "ben@example.com" }],
    });
    getConversationWindow.mockResolvedValueOnce(
      window5("thread-b", {
        title: "Ben's retry",
        turns: window5("thread-b").turns.map((t) => ({ ...t, by: "ben@example.com" })),
      }),
    );
    getConversationThread.mockResolvedValue(detail("thread-b", "Ben's retry"));
    render(<Conversations />);
    search("body");
    await user.click(await screen.findByRole("button", { name: /^ben@example\.com body of/ }));
    const turns = await screen.findByRole("dialog", { name: "Ben's retry" });
    await user.click(await within(turns).findByRole("button", { name: "Open the whole thread" }));
    const replay = await screen.findByRole("dialog", { name: "Ben's retry" });
    const card = must((await within(replay).findByText("body of thread-b")).closest("[id^='msg-']"), "the turn");
    expect(card).toHaveTextContent("ben@example.com");
    expect(within(replay).queryByText("You")).toBeNull();
    await waitFor(() => expect(card).toHaveAttribute("data-highlighted"));
  });

  // Fails when the row's "Untitled thread" stands in for the session's own words: a session
  // kept for memories has no title, and its hits here are all the assistant's.
  it("names an untitled session's turns by the first user turn read", async () => {
    searchConversations.mockResolvedValueOnce({
      hits: [
        {
          ...hit("session-e", "the assistant's answer"),
          said: "assistant",
          source: "evidence",
          ref: "session:session-e#4",
        },
      ],
    });
    getConversationWindow.mockResolvedValueOnce(window5("session-e", { source: "evidence" }));
    render(<Conversations />);
    search("answer");
    fireEvent.click(await screen.findByRole("button", { name: /^Assistant the assistant's answer/ }));
    expect(await screen.findByRole("dialog", { name: "turn 5 of session-e" })).toBeInTheDocument();
  });

  it("says when a hit's turn can't be shown", async () => {
    searchConversations.mockResolvedValueOnce({
      hits: [{ ...hit("thread-g", "gone turn"), ref: "session:thread-g#5", title: "Gone" }],
    });
    getConversationWindow.mockResolvedValueOnce({ ...window5("thread-g"), found: false, turns: [] });
    render(<Conversations />);
    search("gone");
    fireEvent.click(await screen.findByRole("button", { name: /^You gone turn/ }));
    const dialog = await screen.findByRole("dialog", { name: "Gone" });
    expect(await within(dialog).findByText("This turn can't be shown. It may have been deleted.")).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: "Open the whole thread" })).toBeNull();
  });

  it("says a failed read of a hit's turns, and Retry reads them again", async () => {
    searchConversations.mockResolvedValueOnce({
      hits: [{ ...hit("thread-f", "flaky turn"), ref: "session:thread-f#5", title: "Flaky" }],
    });
    getConversationWindow
      .mockRejectedValueOnce(new Error("down"))
      .mockResolvedValueOnce(window5("thread-f", { title: "Flaky" }));
    render(<Conversations />);
    search("flaky");
    fireEvent.click(await screen.findByRole("button", { name: /^You flaky turn/ }));
    const dialog = await screen.findByRole("dialog", { name: "Flaky" });
    expect(await within(dialog).findByText("Couldn't load the turns")).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Retry" }));
    expect(await within(dialog).findByText("turn 5 of thread-f")).toBeInTheDocument();
    expect(getConversationWindow).toHaveBeenCalledTimes(2);
  });

  it("says why a search found nothing", async () => {
    searchConversations.mockResolvedValueOnce({
      hits: [],
      empty_note: "Only your own sessions are searched in ns-a (its recording is off).",
    });
    render(<Conversations />);
    search("retry");
    expect(
      await screen.findByText("Only your own sessions are searched in ns-a (its recording is off)."),
    ).toBeInTheDocument();
    expect(screen.getByText(/No conversations match/)).toBeInTheDocument();
  });

  it("says when older matches were left out", async () => {
    searchConversations.mockResolvedValueOnce({ hits: [hit("thread-t", "retry again")], lexical_truncated: true });
    render(<Conversations />);
    search("retry");
    expect(await screen.findByText("Older matches were not searched.")).toBeInTheDocument();
  });
});

// Every thread in the namespace can be reached, a page of 30 at a time: the next page asks
// the server for the threads after the first 30, and a build that predates paging (it
// names offset in ignored_args) ends the paging instead of repeating threads.
describe("Conversations: thread pages", () => {
  const page = (from: number, n: number) =>
    Array.from({ length: n }, (_, i) => summary(`t${from + i}`, `Thread ${from + i}`));
  beforeEach(() => {
    vi.clearAllMocks();
    getNamespace.mockResolvedValue({ conversation_logging_enabled: true });
    useStore.setState({
      authed: true,
      whoami: { authenticated: false },
      identity: { org: "dev", namespace: "ns-a", agent: "loom-ui" },
      view: "sessions",
    });
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ identity: null, whoami: null });
  });

  it("reads the next 30 threads on the next page", async () => {
    listConversationThreads.mockImplementation(async (_id: unknown, opts: { offset?: number }) => ({
      threads: (opts.offset ?? 0) === 0 ? page(0, 30) : page(30, 5),
    }));
    render(<Conversations />);
    expect(await screen.findByText("Thread 0")).toBeInTheDocument();
    const pager = screen.getByRole("navigation", { name: "Thread pages" });
    fireEvent.click(within(pager).getByRole("button", { name: "Next page" }));
    expect(await screen.findByText("Thread 30")).toBeInTheDocument();
    expect(listConversationThreads).toHaveBeenLastCalledWith(
      { org: "dev", namespace: "ns-a" },
      expect.objectContaining({ limit: 30, offset: 30, window_days: 365 }),
    );
    expect(
      within(screen.getByRole("navigation", { name: "Thread pages" }))
        .getAllByRole("button")
        .at(-1),
    ).toBeDisabled();
  });

  it("stops paging when the server names offset in ignored_args", async () => {
    let reads = 0;
    // The server ignores offset: the second read is the first page again, a new thread on top.
    listConversationThreads.mockImplementation(async (_id: unknown, opts: { offset?: number }) => {
      reads += 1;
      if (reads === 1) return { threads: page(0, 30) };
      return {
        threads: [summary("t-new", "Thread new"), ...page(0, 29)],
        ...(opts.offset ? { ignored_args: ["offset"] } : {}),
      };
    });
    render(<Conversations />);
    expect(await screen.findByText("Thread 0")).toBeInTheDocument();
    fireEvent.click(
      within(screen.getByRole("navigation", { name: "Thread pages" }))
        .getAllByRole("button")
        .at(-1)!,
    );
    await waitFor(() => expect(screen.queryByRole("navigation", { name: "Thread pages" })).toBeNull());
    expect(screen.getByText("Thread 0")).toBeInTheDocument();
  });

  it("pages on when the first page's threads moved down to the next page", async () => {
    let reads = 0;
    // 30 new threads arrived between the reads: page 2 now holds what page 1 showed.
    listConversationThreads.mockImplementation(async (_id: unknown, opts: { offset?: number }) => {
      reads += 1;
      if ((opts.offset ?? 0) === 0) return { threads: page(0, 30) };
      return { threads: page(0, 30).map((t) => ({ ...t, title: `${t.title} moved` })) };
    });
    render(<Conversations />);
    expect(await screen.findByText("Thread 0")).toBeInTheDocument();
    fireEvent.click(
      within(screen.getByRole("navigation", { name: "Thread pages" })).getByRole("button", { name: "Next page" }),
    );
    expect(await screen.findByText("Thread 0 moved")).toBeInTheDocument();
    expect(reads).toBe(2);
    expect(screen.getByRole("navigation", { name: "Thread pages" })).toHaveTextContent(/31–60/);
  });

  it("a page typed past a short last page goes nowhere and reads nothing", async () => {
    listConversationThreads.mockImplementation(async (_id: unknown, opts: { offset?: number }) => {
      const from = opts.offset ?? 0;
      return { threads: from === 0 ? page(0, 30) : from === 30 ? page(30, 15) : [] };
    });
    render(<Conversations />);
    expect(await screen.findByText("Thread 0")).toBeInTheDocument();
    fireEvent.click(
      within(screen.getByRole("navigation", { name: "Thread pages" })).getByRole("button", { name: "Next page" }),
    );
    expect(await screen.findByText("Thread 30")).toBeInTheDocument();
    const calls = listConversationThreads.mock.calls.length;
    const field = within(screen.getByRole("navigation", { name: "Thread pages" })).getByRole("spinbutton", {
      name: "Page",
    });
    fireEvent.change(field, { target: { value: "6" } });
    fireEvent.keyDown(field, { key: "Enter" });
    expect(listConversationThreads).toHaveBeenCalledTimes(calls);
    expect(screen.getByText("Thread 30")).toBeInTheDocument();
  });

  it("a second Next while a page loads asks for that page again, and counts the threads right", async () => {
    const pending: Array<() => void> = [];
    listConversationThreads.mockImplementation(
      (_id: unknown, opts: { offset?: number }) =>
        new Promise((resolve) => {
          const from = opts.offset ?? 0;
          const answer = () => resolve({ threads: from === 0 ? page(0, 30) : from === 30 ? page(30, 10) : [] });
          if (from === 0) answer();
          else pending.push(answer);
        }),
    );
    render(<Conversations />);
    expect(await screen.findByText("Thread 0")).toBeInTheDocument();
    const next = () =>
      within(screen.getByRole("navigation", { name: "Thread pages" })).getByRole("button", { name: "Next page" });
    fireEvent.click(next());
    await waitFor(() => expect(pending).toHaveLength(1));
    fireEvent.click(next());
    await new Promise((r) => setTimeout(r, 50));
    const offsets = listConversationThreads.mock.calls.map((c) => (c[1] as { offset?: number }).offset ?? 0);
    expect(offsets.filter((o) => o > 0)).toEqual([30]);
    act(() => pending.forEach((answer) => answer()));
    expect(await screen.findByText("Thread 30")).toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: "Thread pages" })).not.toHaveTextContent(/of 60/);
  });

  it("pages a new agent filter from its first page, not from the page the old filter showed", async () => {
    const mixed = (from: number, n: number) =>
      page(from, n).map((t, i) => ({ ...t, agent: (from + i) % 2 ? "beta" : "alpha" }));
    let answerBeta: () => void = () => {};
    listConversationThreads.mockImplementation(
      (_id: unknown, opts: { offset?: number; agent?: string }) =>
        new Promise((resolve) => {
          const from = opts.offset ?? 0;
          if (opts.agent === "beta") {
            answerBeta = () =>
              resolve({ threads: from === 0 ? page(500, 5).map((t) => ({ ...t, agent: "beta" })) : [] });
            if (from > 0) answerBeta();
          } else resolve({ threads: from < 60 ? mixed(from, 30) : [] });
        }),
    );
    render(<Conversations />);
    expect(await screen.findByText("Thread 0")).toBeInTheDocument();
    fireEvent.click(
      within(screen.getByRole("navigation", { name: "Thread pages" })).getByRole("button", { name: "Next page" }),
    );
    expect(await screen.findByText("Thread 30")).toBeInTheDocument();
    await userEvent.click(screen.getAllByRole("button", { name: "Agent" })[0]);
    // The open list renders last, after the rows that also name the agent.
    await userEvent.click((await screen.findAllByText("beta")).at(-1)!);
    await waitFor(() =>
      expect(listConversationThreads.mock.calls.at(-1)?.[1]).toMatchObject({ agent: "beta", offset: 0 }),
    );
    // The new filter's first page has not answered: the old rows give the pager nothing to page.
    expect(screen.queryByRole("navigation", { name: "Thread pages" })).toBeNull();
    act(() => answerBeta());
    expect(await screen.findByText("Thread 500")).toBeInTheDocument();
    const betaOffsets = listConversationThreads.mock.calls
      .filter((c) => (c[1] as { agent?: string }).agent === "beta")
      .map((c) => (c[1] as { offset?: number }).offset ?? 0);
    expect(betaOffsets).toEqual([0]);
    expect(screen.queryByText(/of 30/)).toBeNull();
  });

  it("pages on past a learned total once new threads arrive at the top", async () => {
    let firstPageReads = 0;
    listConversationThreads.mockImplementation(async (_id: unknown, opts: { offset?: number }) => {
      const from = opts.offset ?? 0;
      if (from > 0) return { threads: [] };
      firstPageReads += 1;
      // The step-back reads page 1 again, and new threads have arrived at its top.
      return { threads: firstPageReads === 1 ? page(0, 30) : page(100, 30) };
    });
    render(<Conversations />);
    expect(await screen.findByText("Thread 0")).toBeInTheDocument();
    fireEvent.click(
      within(screen.getByRole("navigation", { name: "Thread pages" })).getByRole("button", { name: "Next page" }),
    );
    expect(await screen.findByText("Thread 100")).toBeInTheDocument();
    // The total learned from the empty page is out of date: Next pages on.
    expect(
      within(screen.getByRole("navigation", { name: "Thread pages" })).getByRole("button", { name: "Next page" }),
    ).toBeEnabled();
  });

  it("with an exact multiple of 30 threads, the empty page after the last goes back to it", async () => {
    listConversationThreads.mockImplementation(async (_id: unknown, opts: { offset?: number }) => ({
      threads: (opts.offset ?? 0) >= 60 ? [] : page(opts.offset ?? 0, 30),
    }));
    render(<Conversations />);
    expect(await screen.findByText("Thread 0")).toBeInTheDocument();
    fireEvent.click(
      within(screen.getByRole("navigation", { name: "Thread pages" })).getByRole("button", { name: "Next page" }),
    );
    expect(await screen.findByText("Thread 30")).toBeInTheDocument();
    fireEvent.click(
      within(screen.getByRole("navigation", { name: "Thread pages" })).getByRole("button", { name: "Next page" }),
    );
    await waitFor(() =>
      expect(
        within(screen.getByRole("navigation", { name: "Thread pages" })).getByRole("button", { name: "Next page" }),
      ).toBeDisabled(),
    );
    expect(screen.getByText("Thread 30")).toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: "Thread pages" })).toHaveTextContent("31–60 of 60");
    // The page it steps back to is announced, not the empty page asked for.
    expect(within(screen.getByRole("navigation", { name: "Thread pages" })).getByRole("status")).toHaveTextContent(
      "Page 2 of 2",
    );
    expect(screen.queryByText("No conversations yet in this namespace")).toBeNull();
  });
});

describe("Conversations: Delete my session", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    roleHere.role = "writer";
    useStore.setState({
      authed: true,
      whoami: { authenticated: false },
      identity: { org: "dev", namespace: "ns-a", agent: "loom-ui" },
      view: "sessions",
    });
    listConversationThreads.mockResolvedValue({ threads: [] });
    getNamespace.mockResolvedValue({ conversation_logging_enabled: true });
    listMemories.mockResolvedValue(noMemories);
    deleteThread.mockResolvedValue({ total: 3, status: "completed", deleted_at: "2026-01-01T00:00:00" });
  });
  afterEach(() => {
    cleanup();
    roleHere.role = "admin";
    useStore.setState({ identity: null, whoami: null });
  });

  const search = async () => {
    render(
      <>
        <Conversations />
        <ConfirmViewport />
      </>,
    );
    const box = screen.getByLabelText("Search conversation transcripts");
    fireEvent.change(box, { target: { value: "said" } });
    fireEvent.keyDown(box, { key: "Enter" });
  };

  it("offers it on a hit the server says the caller may delete, and searches again after", async () => {
    const user = userEvent.setup();
    searchConversations.mockResolvedValue({
      hits: [
        { ...hit("thread-m", "said by me"), deletable: true },
        { ...hit("thread-o", "said by others"), deletable: false },
      ],
    });
    await search();
    await screen.findByText("said by others");
    // Only the deletable session has the menu.
    expect(screen.queryByRole("button", { name: /Actions for .*said by others/ })).toBeNull();
    await user.click(screen.getByRole("button", { name: /Actions for .*said by me/ }));
    await user.click(await screen.findByRole("menuitem", { name: "Delete my session" }));
    await user.click(await screen.findByRole("button", { name: "Delete" }));
    await waitFor(() => expect(deleteThread).toHaveBeenCalledTimes(1));
    const [scope, agent, threadId] = deleteThread.mock.calls[0];
    expect(scope).toMatchObject({ org: "dev", namespace: "ns-a" });
    expect([agent, threadId]).toEqual(["-", "thread-m"]);
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(2));
  });

  it("keeps a writer's recent-thread Delete unavailable while a deletable hit offers it", async () => {
    const user = userEvent.setup();
    useStore.setState({
      whoami: { authenticated: true, subject: "w@x", org: "dev", roles: ["WRITER"], namespaces: ["ns-a"] },
    });
    listConversationThreads.mockResolvedValue({ threads: [summary("thread-t", "Listed thread")] });
    searchConversations.mockResolvedValue({ hits: [{ ...hit("thread-m", "said by me"), deletable: true }] });
    render(
      <>
        <Conversations />
        <ConfirmViewport />
      </>,
    );
    // The list does not say which sessions the writer wrote, so its Delete is an admin's.
    await user.click(await screen.findByRole("button", { name: "Actions for Listed thread" }));
    const del = await screen.findByRole("menuitem", { name: "Delete" });
    expect(del).toHaveAttribute("aria-disabled", "true");
    expect(del).toHaveAccessibleDescription("Needs admin on ns-a. An admin of it can grant that.");
    await user.click(del);
    expect(deleteThread).not.toHaveBeenCalled();
    await user.keyboard("{Escape}");
    const box = screen.getByLabelText("Search conversation transcripts");
    fireEvent.change(box, { target: { value: "said" } });
    fireEvent.keyDown(box, { key: "Enter" });
    await user.click(await screen.findByRole("button", { name: /Actions for .*said by me/ }));
    expect(await screen.findByRole("menuitem", { name: "Delete my session" })).not.toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("offers it in the thread dialog when conversation.get says so, and closes the dialog after", async () => {
    const user = userEvent.setup();
    searchConversations.mockResolvedValue({ hits: [hit("thread-m", "said by me")] });
    getConversationThread.mockResolvedValueOnce({ ...detail("thread-m", "Mine"), deletable: true });
    await search();
    await user.click(await screen.findByText("said by me"));
    const dialog = await screen.findByRole("dialog", { name: "Mine" });
    await user.click(await within(dialog).findByRole("button", { name: "Delete my session" }));
    await user.click(await screen.findByRole("button", { name: "Delete" }));
    await waitFor(() => expect(deleteThread).toHaveBeenCalledTimes(1));
    expect(deleteThread.mock.calls[0].slice(1)).toEqual(["claude-code", "thread-m"]);
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Mine" })).toBeNull());
  });

  it("offers it in the turns around a hit when conversation.get says so, and searches again after", async () => {
    const user = userEvent.setup();
    searchConversations.mockResolvedValue({ hits: [{ ...hit("thread-m", "said by me"), ref: "session:thread-m#5" }] });
    getConversationWindow.mockResolvedValueOnce(window5("thread-m", { title: "Mine", deletable: true }));
    await search();
    await user.click(await screen.findByText("said by me"));
    const dialog = await screen.findByRole("dialog", { name: "Mine" });
    await user.click(await within(dialog).findByRole("button", { name: "Delete my session" }));
    await user.click(await screen.findByRole("button", { name: "Delete" }));
    await waitFor(() => expect(deleteThread).toHaveBeenCalledTimes(1));
    // One delete of the session by its id, every agent's turns.
    const [scope, agent, threadId] = deleteThread.mock.calls[0];
    expect(scope).toMatchObject({ org: "dev", namespace: "ns-a" });
    expect([agent, threadId]).toEqual(["-", "thread-m"]);
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Mine" })).toBeNull());
    await waitFor(() => expect(searchConversations).toHaveBeenCalledTimes(2));
  });

  it("offers nothing in a thread conversation.get does not call deletable", async () => {
    const user = userEvent.setup();
    searchConversations.mockResolvedValue({ hits: [hit("thread-o", "said by others")] });
    getConversationThread.mockResolvedValueOnce(detail("thread-o", "Theirs"));
    await search();
    await user.click(await screen.findByText("said by others"));
    const dialog = await screen.findByRole("dialog", { name: "Theirs" });
    await within(dialog).findByText("body of thread-o");
    expect(within(dialog).queryByRole("button", { name: "Delete my session" })).toBeNull();
  });
});
