import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { RECORDING_LINKS_OFF } from "../lib/knowledgeSources";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { Documents } from "./Documents";

// The Library's row of a recording source's transcript: a title written before topics
// reads the meeting's topic first, and with the source's recording links off the row and
// its preview's turns say it has no link. Neither applies to a document another kind of
// source wrote.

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
vi.mock("../api/queryHistory", () => ({
  listQueryHistory: vi.fn(async () => ({ enabled: false, sources: [] })),
  addQueryHistory: vi.fn(),
  removeQueryHistory: vi.fn(),
}));

const copy = (source_uri: string, title: string, topic: string, source: string) => ({
  source_uri,
  title,
  topic,
  original_filename: "",
  description: "",
  tags: ["source-kind:design_doc", `source:${source}`],
  has_blob: false,
});
const ZOOM = copy(
  "https://api.zoom.us/v2/meetings/abc/recordings",
  "Meeting 84512345678 2026-11-03 14:00 UTC",
  "Weekly sync",
  "calls",
);
// A title made from the topic already reads it first, whatever the topic says.
const TITLED = copy(
  "https://api.zoom.us/v2/meetings/def/recordings",
  "Meeting 1:1 with Jane · 2026-11-04 09:00 UTC",
  "Meeting 1:1 with Jane",
  "calls",
);
const MEET = copy("https://docs.google.com/document/d/1/edit", "Meeting 1 notes", "Planner sync", "drive");
const listed = (links: boolean) => ({
  enabled: true,
  sources: [
    { name: "calls", kind: "recording", recording_links: links },
    { name: "drive", kind: "gdrive", recording_links: false },
  ],
});

const PLACE = { org: "acme", namespace: "team" };
const whoami: WhoAmI = { authenticated: true, subject: "alice", org: "acme", roles: ["WRITER"], namespaces: ["team"] };

function show() {
  useStore.setState({
    identity: { org: "acme", namespace: "team", agent: "loom-ui" },
    view: "knowledge",
    whoami,
    myNamespaces: [{ namespace: "team", role: "writer", status: "active", kind: "memory" } as MyNamespaceEntry],
  });
  render(<Documents />);
}

describe("Library: a recording source's transcript row", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    api.listKnowledge.mockResolvedValue({ rows: [ZOOM, TITLED, MEET], total: 3, next_cursor: null });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ identity: null, whoami: null, myNamespaces: null });
    history.replaceState(null, "", "/");
  });

  // Fails when the topic prefix is chosen by the title alone, so another source's document
  // titled `Meeting 1 …` gains its map's topic, a title made from the topic shows it twice,
  // or the links-off line shows on another source's row.
  it("reads the topic first and says when links are off, for a recording source's row only", async () => {
    sources.listKnowledgeSources.mockResolvedValue(listed(false));
    show();
    expect(await screen.findByText(`Weekly sync · ${ZOOM.title}`)).toBeInTheDocument();
    expect(screen.getByText(MEET.title)).toBeInTheDocument();
    expect(screen.queryByText(/Planner sync/)).toBeNull();
    expect(screen.getByText(TITLED.title)).toBeInTheDocument();
    expect(screen.getAllByText(RECORDING_LINKS_OFF)).toHaveLength(2);
    // The rows' one place's sources.
    for (const [place] of sources.listKnowledgeSources.mock.calls) expect(place).toEqual(PLACE);
  });

  // Fails when the preview's turns read the place's source list again: the Library's
  // other reads of it, made after the rows', answer that the links are on.
  it("tells the preview's turns that links are off from the rows' source list read", async () => {
    sources.listKnowledgeSources.mockResolvedValueOnce(listed(false)).mockResolvedValue(listed(true));
    const discussion = {
      kind: "meeting",
      title: ZOOM.title,
      topic: ZOOM.topic,
      item_time: "2026-11-03T14:00:00Z",
      recording_link: null,
      recording_files: 1,
      time_precision: "turn",
      confidence_available: false,
      low_confidence_spans: [],
      participants: [],
      turns: [],
      next_turns_cursor: null,
    };
    api.getKnowledge.mockResolvedValue({ found: true, source_uri: ZOOM.source_uri, content: "Ana: hi", discussion });
    show();
    const name = `Weekly sync · ${ZOOM.title}`;
    await waitFor(() => expect(screen.getAllByText(RECORDING_LINKS_OFF)).toHaveLength(2));
    fireEvent.click(screen.getByRole("button", { name: `Preview ${name}` }));
    const turns = await screen.findByRole("region", { name: "Turns" });
    expect(await within(turns).findByText(RECORDING_LINKS_OFF)).toBeInTheDocument();
  });

  // Fails when a source whose links are on, or whose list cannot be read, reads as off.
  it("says nothing of links while they are on or unknown", async () => {
    sources.listKnowledgeSources.mockResolvedValue(listed(true));
    show();
    expect(await screen.findByText(`Weekly sync · ${ZOOM.title}`)).toBeInTheDocument();
    expect(screen.queryByText(RECORDING_LINKS_OFF)).toBeNull();
    cleanup();
    sources.listKnowledgeSources.mockReset();
    sources.listKnowledgeSources.mockRejectedValue(new Error("down"));
    show();
    expect(await screen.findByText(ZOOM.title)).toBeInTheDocument();
    await waitFor(() => expect(sources.listKnowledgeSources).toHaveBeenCalled());
    expect(screen.queryByText(RECORDING_LINKS_OFF)).toBeNull();
  });
});
