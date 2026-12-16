import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { listConversationMessages, listMemories, type ConversationThreadDetail } from "../api";
import { listTime } from "../lib/format";
import { must } from "../test/must";
import { ThreadReplayDialog, threadTitle } from "./ThreadReplayDialog";
import { toastError } from "./Toast";

// The replay's turns are told apart by a neutral role badge, not by coloured rails; the
// turn a search hit names takes the active stroke, and the first read is a labelled loader.

const getConversationThread = vi.fn<typeof import("../api").getConversationThread>();
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getConversationThread: (...args: Parameters<typeof actual.getConversationThread>) => getConversationThread(...args),
    listMemories: vi.fn(async () => ({ entries: [], truncated: false, total: 0, today: 0 })),
    listConversationMessages: vi.fn(async () => ({ messages: [] })),
  };
});
vi.mock("./SessionBriefPanel", () => ({ SessionBriefPanel: () => null }));
vi.mock("./Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./Toast")>()),
  toastError: vi.fn(),
}));

const identity = { org: "dev", namespace: "ns", agent: "loom-ui" };
const now = new Date().toISOString();
const detail: ConversationThreadDetail = {
  found: true,
  thread_id: "t-1",
  title: "Fix",
  agent: "planner",
  msg_count: 3,
  messages: [
    { msg_id: "1", agent: "planner", role: "user", content: "plan the fix", ts: now },
    { msg_id: "2", agent: "planner", role: "tool", content: "ran the tests", ts: now },
    { msg_id: "3", agent: "planner", role: "assistant", content: "ship it", ts: now },
  ],
} as ConversationThreadDetail;

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("ThreadReplayDialog", () => {
  it("shows Click UI's labelled loader while the thread loads", async () => {
    getConversationThread.mockImplementation(() => new Promise(() => {}));
    render(
      <ThreadReplayDialog identity={identity} thread={{ thread_id: "t-1", namespace: "ns" }} onClose={() => {}} />,
    );
    expect(await screen.findByText("Loading thread")).toBeInTheDocument();
    expect(screen.queryByText("Loading…")).toBeNull();
  });

  it("counts every memory the thread produced, and says when it shows the newest", async () => {
    getConversationThread.mockResolvedValue(detail);
    const entry = (memory_key: string) =>
      ({ memory_key, memory_type: "semantic", confidence: 1, version: 1, created_at: now, tags: [] }) as never;
    vi.mocked(listMemories).mockResolvedValueOnce({
      entries: Array.from({ length: 20 }, (_, i) => entry(`m${i}`)),
      truncated: true,
      total: 37,
      today: 0,
    });
    render(
      <ThreadReplayDialog identity={identity} thread={{ thread_id: "t-1", namespace: "ns" }} onClose={() => {}} />,
    );
    expect(await screen.findByText("Showing the newest 20.")).toBeInTheDocument();
    expect(screen.getByText("37")).toBeInTheDocument();
  });

  it("says a failed read of the thread failed, with Retry that reads it again", async () => {
    getConversationThread.mockRejectedValueOnce(new Error("down")).mockResolvedValue(detail);
    render(
      <ThreadReplayDialog identity={identity} thread={{ thread_id: "t-1", namespace: "ns" }} onClose={() => {}} />,
    );
    expect(await screen.findByText("Couldn't load the thread")).toBeInTheDocument();
    screen.getByRole("button", { name: "Retry" }).click();
    expect(await screen.findByText("plan the fix")).toBeInTheDocument();
    expect(screen.queryByText("Couldn't load the thread")).toBeNull();
  });

  it("moves the focus to the transcript when the last page comes back empty", async () => {
    getConversationThread.mockResolvedValue({ ...detail, msg_count: 5, next_cursor: "c1" } as ConversationThreadDetail);
    vi.mocked(listConversationMessages).mockResolvedValueOnce({ rows: [], next_cursor: null } as never);
    render(
      <ThreadReplayDialog identity={identity} thread={{ thread_id: "t-1", namespace: "ns" }} onClose={() => {}} />,
    );
    const more = await screen.findByRole("button", { name: /^Load more/ });
    more.focus();
    more.click();
    await waitFor(() => expect(screen.queryByRole("button", { name: /^Load more/ })).toBeNull());
    expect(screen.getByLabelText("Transcript")).toHaveFocus();
  });

  it("names each turn's role in a neutral badge on a neutral rail, and strokes the hit's turn", async () => {
    getConversationThread.mockResolvedValue(detail);
    render(
      <ThreadReplayDialog
        identity={identity}
        thread={{
          thread_id: "t-1",
          namespace: "ns",
          hit: { thread_id: "t-1", msg_id: "3", said: "assistant", content_excerpt: "ship it", ts: now },
        }}
        onClose={() => {}}
      />,
    );
    await screen.findByText("ran the tests");
    for (const role of ["You", "Tool"]) {
      expect(screen.getByText(role).closest('[data-testid="ellipsed-badge-content"]')).not.toBeNull();
    }
    const turns = [...document.querySelectorAll<HTMLElement>("[data-msg-id]")];
    expect(turns).toHaveLength(3);
    // The hit's turn alone is marked; styles.css strokes it.
    expect(turns.filter((t) => t.hasAttribute("data-highlighted")).map((t) => t.dataset.msgId)).toEqual(["3"]);
    expect(document.querySelector("[data-highlighted]")).toHaveTextContent("ship it");
  });

  // Fails when the opener's session writer overrides the writer the thread read names per
  // turn, or when a previous build's read, which names none, drops the opener's.
  it("labels a user turn by its own writer, else by the session's", async () => {
    getConversationThread.mockResolvedValue({
      ...detail,
      messages: [
        { msg_id: "1", agent: "planner", by: "", role: "user", content: "my turn", ts: now },
        { msg_id: "2", agent: "planner", role: "user", content: "a previous build's turn", ts: now },
      ],
    } as ConversationThreadDetail);
    render(
      <ThreadReplayDialog
        identity={identity}
        thread={{ thread_id: "t-1", namespace: "ns", by: "ben@example.com" }}
        onClose={() => {}}
      />,
    );
    const turn = async (text: string) => must((await screen.findByText(text)).closest("[data-msg-id]"), text);
    expect(await turn("my turn")).toHaveTextContent("You");
    expect(await turn("a previous build's turn")).toHaveTextContent("ben@example.com");
  });

  it("strokes the turn a centred excerpt was cut from", async () => {
    getConversationThread.mockResolvedValue({
      ...detail,
      messages: [
        {
          msg_id: "1",
          agent: "planner",
          role: "user",
          content: "first line\n\nthe deploy hit ECONNRESET twice, then",
          ts: now,
        },
        { msg_id: "1", agent: "other", role: "user", content: "a different turn", ts: now },
      ],
    } as ConversationThreadDetail);
    render(
      <ThreadReplayDialog
        identity={identity}
        thread={{
          thread_id: "t-1",
          namespace: "ns",
          hit: {
            thread_id: "t-1",
            msg_id: "1",
            said: "user",
            content_excerpt: "…line the deploy hit ECONNRESET…",
            ts: now,
          },
        }}
        onClose={() => {}}
      />,
    );
    await screen.findByText("a different turn");
    expect(document.querySelector("[data-highlighted]")).toHaveTextContent("ECONNRESET");
  });

  it("names the thread's agent in the neutral agent badge, and dates an old thread by its day", async () => {
    const old = new Date(Date.now() - 40 * 86_400_000).toISOString();
    getConversationThread.mockResolvedValue({
      ...detail,
      updated_at: old,
      messages: detail.messages.map((m) => ({ ...m, ts: old })),
    } as ConversationThreadDetail);
    render(
      <ThreadReplayDialog identity={identity} thread={{ thread_id: "t-1", namespace: "ns" }} onClose={() => {}} />,
    );
    const meta = (await screen.findByText("3 messages")).parentElement as HTMLElement;
    const agent = within(meta).getByText("planner");
    expect(agent.closest('.agent-badge [data-testid$="-badge-content"]')).not.toBeNull();
    expect(meta).toHaveTextContent(`updated ${listTime(old)}`);
    // The dialog's times are ListTime, the list's one time rule, the thread's update time
    // included.
    expect(meta.querySelector("time")).toHaveAttribute("dateTime", old);
    const dialog = screen.getByRole("dialog");
    expect(dialog.textContent).not.toMatch(/\d+\/\d+\/\d{4}/);
    const turns = [...dialog.querySelectorAll("[data-msg-id] time")];
    expect(turns.map((t) => t.firstChild?.textContent)).toEqual([listTime(old), listTime(old), listTime(old)]);
    expect(turns.every((t) => !t.hasAttribute("tabindex"))).toBe(true);
  });
});

// A memory's evidence opens the replay at its turn: the turn is highlighted where it loads,
// up to five pages in, and past them a status line says it is further down.
describe("ThreadReplayDialog opened at a turn", () => {
  const turn = (msg_id: string) => ({ msg_id, agent: "planner", role: "user", content: `turn ${msg_id}`, ts: now });
  const page = (ids: string[], next_cursor: string | null) => ({ rows: ids.map(turn), next_cursor }) as never;
  const NOTE = "The turn this memory came from is further down: use Load more.";
  const highlighted = () =>
    [...document.querySelectorAll<HTMLElement>("[data-highlighted]")].map((t) => t.dataset.msgId);

  function openAt(focusMsgId: string, firstPage: string[], next_cursor: string | null) {
    getConversationThread.mockResolvedValue({
      ...detail,
      msg_count: 2000,
      messages: firstPage.map(turn),
      next_cursor,
    } as ConversationThreadDetail);
    render(
      <ThreadReplayDialog
        identity={identity}
        thread={{ thread_id: "t-1", namespace: "ns", focusMsgId }}
        onClose={() => {}}
      />,
    );
  }

  it("highlights the turn on the first page and reads no other", async () => {
    openAt("p1-b", ["p1-a", "p1-b"], "c1");
    await screen.findByText("turn p1-b");
    expect(highlighted()).toEqual(["p1-b"]);
    expect(listConversationMessages).not.toHaveBeenCalled();
    expect(screen.queryByText(NOTE)).toBeNull();
  });

  it("reads on to the turn on page 3 and highlights it", async () => {
    vi.mocked(listConversationMessages)
      .mockResolvedValueOnce(page(["p2-a"], "c2"))
      .mockResolvedValueOnce(page(["p3-a", "p3-b"], "c3"));
    openAt("p3-b", ["p1-a"], "c1");
    await waitFor(() => expect(highlighted()).toEqual(["p3-b"]));
    expect(vi.mocked(listConversationMessages).mock.calls.map((c) => c[3]?.cursor)).toEqual(["c1", "c2"]);
    expect(screen.queryByText(NOTE)).toBeNull();
    // Load more stays for the rest of the thread.
    expect(screen.getByRole("button", { name: /^Load more/ })).toBeInTheDocument();
  });

  it("stops after five pages and says the turn is further down", async () => {
    vi.mocked(listConversationMessages).mockImplementation(async (_id, _agent, _thread, opts) => {
      const n = Number(String(opts?.cursor).slice(1));
      return page([`p${n + 1}-a`], `c${n + 1}`);
    });
    openAt("p9-a", ["p1-a"], "c1");
    expect(await screen.findByText(NOTE)).toHaveAttribute("role", "status");
    expect(listConversationMessages).toHaveBeenCalledTimes(4);
    expect(highlighted()).toEqual([]);
    expect(screen.getByText("turn p5-a")).toBeInTheDocument();
  });

  it("stops seeking after a failed page read, once, and leaves Load more to retry", async () => {
    const refusal = new Error("503");
    vi.mocked(listConversationMessages).mockRejectedValue(refusal);
    openAt("p3-a", ["p1-a"], "c1");
    expect(await screen.findByText(NOTE)).toHaveAttribute("role", "status");
    // Long enough for a retry loop to show itself.
    await new Promise((r) => setTimeout(r, 50));
    expect(listConversationMessages).toHaveBeenCalledTimes(1);
    expect(toastError).toHaveBeenCalledTimes(1);
    expect(toastError).toHaveBeenCalledWith("Load more failed", refusal, { read: true });
    expect(screen.getByRole("button", { name: /^Load more/ })).toBeInTheDocument();
  });

  it("shows no note when the thread ends without the turn", async () => {
    vi.mocked(listConversationMessages).mockResolvedValueOnce(page(["p2-a"], null));
    openAt("gone", ["p1-a"], "c1");
    await screen.findByText("turn p2-a");
    expect(highlighted()).toEqual([]);
    expect(screen.queryByText(NOTE)).toBeNull();
    // A page read on opening moves no focus.
    expect(screen.getByLabelText("Transcript")).not.toHaveFocus();
  });
});

// A thread is named by its title, else by the user's first message on one
// line; never by its id.
describe("threadTitle", () => {
  it("takes the title, else the user's message flattened, else nothing", () => {
    expect(threadTitle("  Release notes ", "ignored")).toBe("Release notes");
    expect(threadTitle("", "Can you draft\n  the notes?")).toBe("Can you draft the notes?");
    expect(threadTitle(undefined, "")).toBe("");
  });
});
