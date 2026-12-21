import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { requestRemoval } from "../api/reports";
import { RECORDING_LINKS_OFF } from "../lib/knowledgeSources";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { Documents } from "./Documents";

// Ask to remove… in the Library: a reader asks from the menu of a recording source's
// transcript or a Slack thread, and from the preview of the namespace's own copy of a
// meeting or a thread. A mirrored copy, which no admin of the namespace removes, offers
// no request.

const api = vi.hoisted(() => ({
  listKnowledge: vi.fn(),
  listCollections: vi.fn(async (): Promise<unknown> => ({ collections: [], next_cursor: null })),
  getKnowledge: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), ...api }));
const sources = vi.hoisted(() => ({ listKnowledgeSources: vi.fn() }));
vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  ...sources,
}));
vi.mock("../api/reports", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/reports")>()),
  requestRemoval: vi.fn(),
}));
vi.mock("../api/queryHistory", () => ({
  listQueryHistory: vi.fn(async () => ({ enabled: false, sources: [] })),
  addQueryHistory: vi.fn(),
  removeQueryHistory: vi.fn(),
}));

const row = (source_uri: string, title: string, source: string) => ({
  source_uri,
  title,
  original_filename: "",
  description: "",
  tags: ["source-kind:design_doc", `source:${source}`],
  has_blob: false,
});
const MEETING = row("https://api.zoom.us/v2/meetings/abc/recordings", "Weekly sync", "calls");
const THREAD = row("slack://T1/C0123ABCD/1700000000.123456", "Launch thread", "team-chat");
const NOTES = row("https://docs.google.com/document/d/1/edit", "Planner notes", "drive");
const ITEM = "Ask to remove…";
const PLACE = { org: "acme", namespace: "team" };
const whoami: WhoAmI = { authenticated: true, subject: "ana", org: "acme", roles: ["USER"], namespaces: ["team"] };
const discussion = {
  kind: "meeting",
  title: "Planner notes",
  topic: "",
  item_time: null,
  recording_link: null,
  recording_files: 0,
  time_precision: "section",
  confidence_available: false,
  low_confidence_spans: [],
  participants: [],
  turns: [],
  next_turns_cursor: null,
};

const VIEWER = { namespace: "team", role: "viewer", status: "active", kind: "memory" } as MyNamespaceEntry;

function show(myNamespaces: MyNamespaceEntry[] = [VIEWER]) {
  useStore.setState({
    identity: { ...PLACE, agent: "loom-ui" },
    view: "knowledge",
    whoami,
    myNamespaces,
  });
  render(<Documents />);
  return userEvent.setup();
}

describe("Library: Ask to remove…", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    api.listKnowledge.mockResolvedValue({ rows: [MEETING, THREAD, NOTES], total: 3, next_cursor: null });
    sources.listKnowledgeSources.mockResolvedValue({
      enabled: true,
      sources: [{ name: "calls", kind: "recording", recording_links: false }],
    });
    vi.mocked(requestRemoval).mockResolvedValue({ report_id: "rep-1", state: "open" });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ identity: null, whoami: null, myNamespaces: null });
    history.replaceState(null, "", "/");
  });

  // Fails when a transcript's or a thread's menu offers no request, another document's
  // menu offers one, or the request names another place, address or noun.
  it("offers the request on a transcript's and a thread's menu, to a viewer", async () => {
    const user = show();
    // The place's recording sources are read: the transcript's row says its links are off.
    expect(await screen.findByText(RECORDING_LINKS_OFF)).toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "Actions for Weekly sync" }));
    await user.click(await screen.findByRole("menuitem", { name: ITEM }));
    const dialog = await screen.findByRole("dialog", { name: "Ask a namespace admin to remove this" });
    expect(within(dialog).getByRole("radio", { name: "Keep this meeting out of Loom" })).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Send request" }));
    await waitFor(() => expect(requestRemoval).toHaveBeenCalledTimes(1));
    expect(vi.mocked(requestRemoval).mock.calls[0]).toEqual([
      PLACE,
      { target: { source_uri: MEETING.source_uri }, remove_what: "my_words" },
    ]);

    await user.click(screen.getByRole("button", { name: "Actions for Launch thread" }));
    await user.click(await screen.findByRole("menuitem", { name: ITEM }));
    const asked = await screen.findByRole("dialog", { name: "Ask a namespace admin to remove this" });
    expect(within(asked).getByRole("radio", { name: "Keep this thread out of Loom" })).toBeInTheDocument();
    await user.click(within(asked).getByRole("button", { name: "Cancel" }));

    await user.click(screen.getByRole("button", { name: "Actions for Planner notes" }));
    await screen.findByRole("menuitem", { name: "Preview" });
    expect(screen.queryByRole("menuitem", { name: ITEM })).toBeNull();
  });

  // Fails when the menu offers the request to a caller with no role on the row's place,
  // who would learn only from the server's refusal, or hides it instead of saying why.
  it("tells a caller with no role on the row's place what the request needs", async () => {
    const user = show([]);
    expect(await screen.findByText(RECORDING_LINKS_OFF)).toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "Actions for Weekly sync" }));
    const item = await screen.findByRole("menuitem", { name: ITEM });
    expect(item).toHaveAttribute("aria-disabled", "true");
    expect(item).toHaveAccessibleDescription("Needs viewer on team. An admin of it can grant that.");
    await user.click(item);
    expect(screen.queryByRole("dialog", { name: "Ask a namespace admin to remove this" })).toBeNull();
    expect(requestRemoval).not.toHaveBeenCalled();
  });

  // Fails when a mirrored copy, served with no properties, offers a request the server
  // would answer as for a missing item, or the namespace's own copy offers none.
  it("offers the request in the preview of the namespace's own copy alone", async () => {
    const own = { found: true, source_uri: NOTES.source_uri, content: "Ana: hi", properties: {}, discussion };
    api.getKnowledge.mockResolvedValue(own);
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Preview Planner notes" }));
    expect(await screen.findByRole("button", { name: ITEM })).toBeInTheDocument();
    cleanup();
    api.getKnowledge.mockResolvedValue({ ...own, properties: null });
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Preview Planner notes" }));
    // The read is on screen: its turns show.
    expect(await screen.findByRole("region", { name: "Turns" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: ITEM })).toBeNull();
  });
});
