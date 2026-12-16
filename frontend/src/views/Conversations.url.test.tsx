import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getConversationThread, getConversationWindow } from "../api";
import { getBrief } from "../api/briefs";
import { useStore } from "../lib/state";
import { Conversations } from "./Conversations";

// The open thread is the page's URL: opening one writes `?thread=` into the entry (no new
// entry), closing drops it, and a `?thread=` link opens it on arrival. The turns around a
// search hit are too, as `?ref=`.

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listConversationThreads: vi.fn(async () => ({
      threads: [
        {
          thread_id: "t-7",
          agent: "claude-code",
          msg_count: 1,
          first_seen: "2026-09-18T09:00:00Z",
          last_seen: "2026-09-18T09:00:00Z",
          last_role: "user",
          last_content_excerpt: "hello",
          title: "Deploy chat",
        },
      ],
    })),
    getConversationThread: vi.fn(async () => ({
      found: true,
      thread_id: "t-7",
      title: "Deploy chat",
      agent: "claude-code",
      msg_count: 1,
      created_at: null,
      updated_at: null,
      messages: [{ msg_id: "m1", agent: "claude-code", role: "user", content: "ship it", ts: "2026-09-18T09:00:00Z" }],
    })),
    listMemories: vi.fn(async () => ({ entries: [], truncated: false, total: 0, today: 0 })),
    getNamespace: vi.fn(async () => ({ conversation_logging_enabled: true })),
    searchConversations: vi.fn(async () => ({
      hits: [
        {
          thread_id: "t-7",
          msg_id: "m2",
          said: "user",
          content_excerpt: "ship it",
          ts: "2026-09-18T09:00:00Z",
          ref: "session:t-7#2",
          title: "Deploy chat",
        },
      ],
    })),
    getConversationWindow: vi.fn(async () => ({
      found: true,
      thread_id: "t-7",
      title: "Deploy chat",
      source: "conversation",
      namespace: "ns",
      deletable: false,
      turns: [
        {
          ref: "session:t-7#1",
          said: "assistant",
          ts: "2026-09-18T08:59:00Z",
          by: "",
          content: "ready",
          truncated: false,
        },
        {
          ref: "session:t-7#2",
          said: "user",
          ts: "2026-09-18T09:00:00Z",
          by: "",
          content: "ship it",
          truncated: false,
        },
      ],
    })),
  };
});
vi.mock("../api/briefs", () => ({ getBrief: vi.fn() }));
vi.mock("../components/SessionBriefsSection", () => ({ SessionBriefsSection: () => null }));
vi.mock("../components/SessionBriefPanel", () => ({ SessionBriefPanel: () => null }));

describe("Conversations keeps the open thread in its URL", () => {
  beforeEach(() => {
    useStore.setState({
      authed: true,
      whoami: { authenticated: false },
      identity: { org: "dev", namespace: "ns", agent: "loom-ui" },
      view: "sessions",
      pendingConversationThread: null,
      sessionHandoff: null,
    });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("opening a thread writes ?thread=, closing drops it, and neither adds an entry", async () => {
    history.replaceState(null, "", "/conversations");
    const before = history.length;
    render(<Conversations />);
    await userEvent.click(await screen.findByRole("button", { name: /^Deploy chat/ }));
    const dialog = await screen.findByRole("dialog", { name: "Deploy chat" });
    expect(location.search).toBe("?thread=t-7");
    await userEvent.click(within(dialog).getByRole("button", { name: /close/i }));
    await waitFor(() => expect(location.search).toBe(""));
    expect(history.length).toBe(before);
  });

  it("a ?thread= link opens the thread on arrival", async () => {
    history.replaceState(null, "", "/conversations?thread=t-7");
    useStore.getState().bootView("sessions");
    render(<Conversations />);
    const dialog = await screen.findByRole("dialog", { name: "Deploy chat" });
    expect(await within(dialog).findByText("ship it")).toBeInTheDocument();
  });

  // Fails when the close leaves `?namespace=other` behind: the next thread opened on the
  // page would be addressed, and after a reload read, in the namespace the page does not show.
  it("closing a thread read in another namespace makes the entry the page's again", async () => {
    history.replaceState({ loomNamespace: "ns" }, "", "/memories?namespace=ns");
    useStore.setState({ view: "memories" });
    useStore.getState().openConversationThread("t-7", "other");
    render(<Conversations />);
    const dialog = await screen.findByRole("dialog", { name: "Deploy chat" });
    expect(location.search).toBe("?namespace=other&thread=t-7");
    expect(vi.mocked(getConversationThread).mock.calls[0][0]).toMatchObject({ namespace: "other" });
    await userEvent.click(within(dialog).getByRole("button", { name: /close/i }));
    await waitFor(() => expect(location.search).toBe("?namespace=ns"));
    expect(history.state).toMatchObject({ loomNamespace: "ns", loomThread: null });
    // A thread of the page's own, opened next, is addressed and read in the page's namespace.
    await userEvent.click(await screen.findByRole("button", { name: /^Deploy chat/ }));
    await screen.findByRole("dialog", { name: "Deploy chat" });
    expect(location.search).toBe("?namespace=ns&thread=t-7");
    expect(vi.mocked(getConversationThread).mock.calls.at(-1)?.[0]).toMatchObject({ namespace: "ns" });
  });

  it("a ?ref= link opens the turns around it on arrival, and closing drops it", async () => {
    history.replaceState(null, "", `/conversations?ref=${encodeURIComponent("session:t-7#2")}`);
    useStore.getState().bootView("sessions");
    render(<Conversations />);
    const dialog = await screen.findByRole("dialog", { name: "Deploy chat" });
    expect(await within(dialog).findByText("ship it")).toBeInTheDocument();
    expect(vi.mocked(getConversationWindow)).toHaveBeenCalledWith(
      { org: "dev", namespace: "ns" },
      "session:t-7#2",
      expect.objectContaining({ window: 10 }),
    );
    // Boot names the page's namespace in the address; closing leaves it alone.
    expect(location.search).toBe("?namespace=ns&ref=session%3At-7%232");
    await userEvent.click(within(dialog).getByRole("button", { name: /close/i }));
    await waitFor(() => expect(location.search).toBe("?namespace=ns"));
  });

  it("opening a hit writes ?ref=, and Open the whole thread puts ?thread= in its place, adding no entry", async () => {
    history.replaceState(null, "", "/conversations");
    const before = history.length;
    render(<Conversations />);
    const box = screen.getByLabelText("Search conversation transcripts");
    await userEvent.type(box, "ship{Enter}");
    await userEvent.click(await screen.findByRole("button", { name: /^You ship it/ }));
    const turns = await screen.findByRole("dialog", { name: "Deploy chat" });
    expect(new URLSearchParams(location.search).get("ref")).toBe("session:t-7#2");
    await userEvent.click(await within(turns).findByRole("button", { name: "Open the whole thread" }));
    await waitFor(() => expect(location.search).toBe("?thread=t-7"));
    expect(history.length).toBe(before);
  });

  // Fails when a namespace switch leaves the turns open, or `?ref=` in the address: a reload
  // would read namespace A's ref under B.
  it("a namespace switch closes a hit's turns and drops ?ref=", async () => {
    history.replaceState(null, "", "/conversations");
    render(<Conversations />);
    const box = screen.getByLabelText("Search conversation transcripts");
    await userEvent.type(box, "ship{Enter}");
    await userEvent.click(await screen.findByRole("button", { name: /^You ship it/ }));
    await screen.findByRole("dialog", { name: "Deploy chat" });
    expect(new URLSearchParams(location.search).get("ref")).toBe("session:t-7#2");
    act(() => useStore.getState().setIdentity({ org: "dev", namespace: "other", agent: "loom-ui" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Deploy chat" })).toBeNull());
    expect(new URLSearchParams(location.search).has("ref")).toBe(false);
  });

  it("opens the pinned handoff in Conversations after a reload", async () => {
    const head = "c".repeat(40);
    const brief = "handoff/case";
    const key = "~alice~handoff/case";
    const snapshot = `9007199254740997.${"e".repeat(64)}`;
    vi.mocked(getBrief).mockResolvedValueOnce({
      found: true,
      brief_key: brief,
      revision: 1,
      snapshot_id: snapshot,
      snapshot_key: key,
      rendered: "Last recorded verification: pytest passed. Next: ship the fix.",
      project: "proj",
      branch: "fix/case",
      head_sha: head,
      author: "model",
      trigger: "manual",
      source_sessions: [],
      updated_at: null,
      age_seconds: 0,
      revisions: 2,
      events_total: 0,
      source_chars: 0,
      brief_chars: 65,
      deleted: false,
    });
    history.replaceState(
      null,
      "",
      `/conversations?namespace=ns&org=dev&brief=${encodeURIComponent(key)}&revision=1&snapshot=${snapshot}&commit=${head}`,
    );
    useStore.getState().bootView("sessions");
    render(<Conversations />);
    expect(await screen.findByText(/Next: ship the fix/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy restore prompt" })).toBeInTheDocument();
    expect(getBrief).toHaveBeenCalledWith({ org: "dev", namespace: "ns" }, key, {
      revision: 1,
      snapshotId: snapshot,
    });
    useStore.getState().setIdentity({ org: "dev", namespace: "other", agent: "loom-ui" });
    await waitFor(() => expect(screen.queryByText(/Next: ship the fix/)).toBeNull());
    expect(new URLSearchParams(location.search).has("brief")).toBe(false);
  });

  it("does not load a handoff in a different organization", async () => {
    history.replaceState(
      null,
      "",
      `/conversations?namespace=ns&org=elsewhere&brief=handoff%2Fcase&revision=1&snapshot=6.${"e".repeat(64)}&commit=${"c".repeat(40)}`,
    );
    useStore.getState().bootView("sessions");
    render(<Conversations />);
    expect(await screen.findByText(/Open this session handoff in its organization/)).toBeInTheDocument();
    expect(getBrief).not.toHaveBeenCalled();
  });
});
