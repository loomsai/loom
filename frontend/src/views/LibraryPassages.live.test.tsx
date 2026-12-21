/**
 * The passage panel's live sources: the picker lists the person's own searchable
 * connected sources of the places searched, a search with sources picked names them in
 * the one `knowledge.search` call, and the answer's live section shows under the
 * passages as the server worded it and is kept in no browser store.
 */
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  searchKnowledge: vi.fn(),
  searchKnowledgeLive: vi.fn(),
}));
vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  listKnowledgeSources: vi.fn(),
}));
import { type KnowledgeLive, type LiveSourceOutcome, searchKnowledge, searchKnowledgeLive } from "../api";
import { listKnowledgeSources } from "../api/knowledgeSources";
import type { KnowledgeSource, KnowledgeSourceList } from "../lib/knowledgeSources";
import { axeViolations } from "../test/axe";
import { LibraryPassages } from "./LibraryPassages";

const identity = { org: "o", namespace: "docs" };
const MARK = "loom_session_protection_marked_v1";

/** A source as `knowledge.source.list` answers the person who connected it. */
function source(name: string, over: Partial<KnowledgeSource> = {}): KnowledgeSource {
  return {
    name,
    kind: "notion",
    credential_mode: "connected",
    owned_by_caller: true,
    access: "mirrored",
    config: {},
    created_by: "alice",
    created_at: "",
    ...over,
  } as KnowledgeSource;
}

/** Each place's sources; a place not named fails its read. */
function sourcesIn(places: Record<string, KnowledgeSource[]>) {
  vi.mocked(listKnowledgeSources).mockImplementation(async (id) => {
    const sources = places[id.namespace];
    if (!sources) throw new TypeError("Failed to fetch");
    return { sources, enabled: true } as KnowledgeSourceList;
  });
}

const outcome = (name: string, status: string, reason = "", hits = 0, namespace = "docs"): LiveSourceOutcome => ({
  namespace,
  name,
  status,
  hits,
  reason,
});

const live = (sources: LiveSourceOutcome[], over: Partial<KnowledgeLive> = {}): KnowledgeLive => ({
  results: [],
  sources,
  reason: "",
  ...over,
});

const HIT = {
  id: "page-1",
  title: "Retention plan",
  url: "https://wiki.example.test/retention",
  provider: "notion",
  content: "Raw events are kept for 30 days.",
  source: { namespace: "docs", name: "wiki" },
};

function open(more: Partial<Parameters<typeof LibraryPassages>[0]> = {}) {
  const props = { identity, navEnabled: true, onHitsShown: vi.fn(), onOpen: vi.fn(), ...more };
  const view = render(
    <main>
      <LibraryPassages {...props} />
    </main>,
  );
  const again = (next: Partial<Parameters<typeof LibraryPassages>[0]>) =>
    view.rerender(
      <main>
        <LibraryPassages {...props} {...next} />
      </main>,
    );
  return { user: userEvent.setup(), again, onOpen: props.onOpen };
}

async function find(user: ReturnType<typeof userEvent.setup>, query = "events") {
  await user.type(screen.getByLabelText("Passage to find"), query);
  await user.click(screen.getByRole("button", { name: "Find" }));
}

const box = (name: string) => screen.findByRole("checkbox", { name });
const outcomes = () =>
  within(screen.getByRole("list", { name: "Live source outcomes" }))
    .getAllByRole("listitem")
    .map((li) => li.textContent);

describe("LibraryPassages live sources", () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    vi.mocked(searchKnowledge).mockResolvedValue({ results: [] });
    vi.mocked(searchKnowledgeLive).mockResolvedValue({ results: [], live: live([]) });
  });
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
    vi.unstubAllGlobals();
    localStorage.clear();
    sessionStorage.clear();
  });

  it("no source picked sends no selection", async () => {
    sourcesIn({ docs: [source("wiki")] });
    const { user } = open();
    await box("wiki in docs");
    await find(user);
    await waitFor(() => expect(searchKnowledge).toHaveBeenCalledTimes(1));
    expect(vi.mocked(searchKnowledge).mock.calls[0][3]).toMatchObject({ namespaces: [] });
    expect(searchKnowledgeLive).not.toHaveBeenCalled();
    // An answer to a search that named no source shows no live section.
    expect(screen.queryByRole("region", { name: "Live sources" })).toBeNull();
  });

  it("two picked sources are sent in pick order in the one search call", async () => {
    sourcesIn({ docs: [source("drive", { kind: "gdrive" }), source("wiki")] });
    const { user } = open();
    await user.click(await box("wiki in docs"));
    await user.click(await box("drive in docs"));
    await find(user, "retention");
    await waitFor(() => expect(searchKnowledgeLive).toHaveBeenCalledTimes(1));
    expect(searchKnowledge).not.toHaveBeenCalled();
    const [id, query, topK, opts] = vi.mocked(searchKnowledgeLive).mock.calls[0];
    expect([id, query, topK]).toEqual([identity, "retention", 10]);
    expect(opts.liveSources).toEqual([
      { namespace: "docs", name: "wiki" },
      { namespace: "docs", name: "drive" },
    ]);
    // Both are sources of the place shown: the request reads no other.
    expect(opts.namespaces).toEqual([]);
  });

  it("names a source's place by its title in a search of one place, before and after a search", async () => {
    sourcesIn({ docs: [source("wiki")] });
    vi.mocked(searchKnowledge).mockResolvedValue({ results: [] });
    const { user } = open({ placeLabel: (n) => (n === "docs" ? "Handbook" : n) });
    await box("wiki in Handbook");
    await find(user);
    await waitFor(() => expect(searchKnowledge).toHaveBeenCalledTimes(1));
    expect(await box("wiki in Handbook")).toBeInTheDocument();
  });

  it("a picked source's place joins the places searched", async () => {
    sourcesIn({ docs: [source("wiki")], team: [source("drive", { kind: "gdrive" })], ops: [] });
    const { user } = open({ namespaces: ["team", "ops"], everywhere: true });
    await user.click(await box("drive in team"));
    await user.click(await box("wiki in docs"));
    await find(user);
    await waitFor(() => expect(searchKnowledgeLive).toHaveBeenCalledTimes(1));
    const opts = vi.mocked(searchKnowledgeLive).mock.calls[0][3];
    // The request reads the picked source's place, once, and never names the place shown.
    expect(opts.namespaces).toEqual(["team", "ops"]);
    expect(opts.liveSources.map((s) => s.namespace)).toEqual(["team", "docs"]);
  });

  it("the picker lists only the caller's own connected sources of a searchable kind", async () => {
    sourcesIn({
      docs: [
        source("wiki"),
        source("drive", { kind: "gdrive" }),
        source("tickets", { kind: "linear" }),
        source("theirs", { owned_by_caller: false }),
        source("unstated", { owned_by_caller: undefined }),
        source("shared", { credential_mode: "shared" }),
        source("copied", { access: "namespace" }),
        source("crawl", { kind: "web" }),
      ],
    });
    open();
    await box("wiki in docs");
    expect(screen.getAllByRole("checkbox")).toHaveLength(3);
    for (const name of ["wiki", "drive", "tickets"]) {
      expect(screen.getByRole("checkbox", { name: `${name} in docs` })).toBeInTheDocument();
    }
    expect(screen.getByRole("group", { name: "Live sources" })).toBeInTheDocument();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("a fourth source cannot be picked", async () => {
    sourcesIn({ docs: ["a", "b", "c", "d"].map((name) => source(name)) });
    const { user } = open();
    for (const name of ["c", "a", "d"]) await user.click(await box(`${name} in docs`));
    const fourth = screen.getByRole("checkbox", { name: "b in docs" });
    expect(fourth).toBeDisabled();
    expect(fourth).toHaveAccessibleDescription("At most three");
    await user.click(fourth);
    expect(fourth).not.toBeChecked();
    // One given up frees the fourth, and the order picked is kept.
    await user.click(screen.getByRole("checkbox", { name: "a in docs" }));
    expect(screen.queryByText("At most three")).toBeNull();
    await user.click(fourth);
    await find(user);
    await waitFor(() => expect(searchKnowledgeLive).toHaveBeenCalledTimes(1));
    expect(vi.mocked(searchKnowledgeLive).mock.calls[0][3].liveSources.map((s) => s.name)).toEqual(["c", "d", "b"]);
  });

  it("a cut-off source shows its line and its reason", async () => {
    sourcesIn({ docs: [source("wiki"), source("drive", { kind: "gdrive" })] });
    vi.mocked(searchKnowledgeLive).mockResolvedValue({
      results: [],
      live: live([outcome("wiki", "searched", "", 1), outcome("drive", "cut_off", "hits")], { results: [HIT] }),
    });
    const { user, onOpen } = open();
    await user.click(await box("wiki in docs"));
    await user.click(await box("drive in docs"));
    await find(user);
    const section = await screen.findByRole("region", { name: "Live sources" });
    expect(outcomes()).toEqual([
      "wiki in docs: searched, 1 hit",
      "drive in docs: cut off, 0 hits (the hit budget was spent before it)",
    ]);
    const [hit] = within(within(section).getByRole("list", { name: "Live source hits" })).getAllByRole("listitem");
    expect(hit).toHaveTextContent("Retention plan");
    expect(hit).toHaveTextContent("wiki in docs");
    expect(hit).toHaveTextContent("Raw events are kept for 30 days.");
    expect(within(hit).getByRole("link", { name: /Source link: Retention plan/ })).toHaveAttribute("href", HIT.url);
    // A live hit is no Library document: nothing in it opens one.
    expect(within(hit).queryByRole("button")).toBeNull();
    expect(onOpen).not.toHaveBeenCalled();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("words each status and reason as the server sent it", async () => {
    sourcesIn({ docs: [source("wiki")] });
    vi.mocked(searchKnowledgeLive).mockResolvedValue({
      results: [],
      live: live(
        [
          outcome("a", "skipped", "kind"),
          outcome("b", "skipped", "owner"),
          outcome("c", "skipped", "inactive"),
          outcome("d", "skipped", "limit"),
          outcome("e", "cut_off", "time"),
          outcome("f", "unavailable"),
          outcome("g", "paused", "quota", 2),
        ],
        { reason: "not_served" },
      ),
    });
    const { user } = open();
    await user.click(await box("wiki in docs"));
    await find(user);
    await screen.findByRole("region", { name: "Live sources" });
    expect(outcomes()).toEqual([
      "a in docs: skipped, 0 hits (not a connected source with its own search)",
      "b in docs: skipped, 0 hits (another person's connected source)",
      "c in docs: skipped, 0 hits (not active)",
      "d in docs: skipped, 0 hits (over the number of sources one search asks)",
      "e in docs: cut off, 0 hits (the search ran out of time)",
      "f in docs: unavailable, 0 hits",
      // Words of a later server are shown as sent.
      "g in docs: paused, 2 hits (quota)",
    ]);
    expect(screen.getByText("This deployment or this token serves no live search.")).toBeInTheDocument();
  });

  it("a not-found source shows no detail", async () => {
    sourcesIn({ docs: [source("wiki")] });
    vi.mocked(searchKnowledgeLive).mockResolvedValue({
      results: [],
      live: live([outcome("wiki", "not_found", "kind", 4)]),
    });
    const { user } = open();
    await user.click(await box("wiki in docs"));
    await find(user);
    await screen.findByRole("region", { name: "Live sources" });
    expect(outcomes()).toEqual(["wiki in docs: not found"]);
    expect(screen.queryByRole("list", { name: "Live source hits" })).toBeNull();
  });

  it("an answer without a live section says so", async () => {
    sourcesIn({ docs: [source("wiki")] });
    vi.mocked(searchKnowledgeLive).mockResolvedValue({ results: [], live: null });
    const { user } = open();
    await user.click(await box("wiki in docs"));
    await find(user);
    const section = await screen.findByRole("region", { name: "Live sources" });
    expect(section).toHaveTextContent("This server does not search live sources by name.");
    // Never shown as a search that found nothing.
    expect(within(section).queryByRole("list")).toBeNull();
  });

  it("the control is absent when the source lists fail or hold no source", async () => {
    sourcesIn({ team: [source("theirs", { owned_by_caller: false })] });
    const { user } = open({ namespaces: ["team"], everywhere: true });
    await waitFor(() => expect(listKnowledgeSources).toHaveBeenCalledTimes(2));
    await find(user);
    await waitFor(() => expect(searchKnowledge).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("group", { name: "Live sources" })).toBeNull();
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(searchKnowledgeLive).not.toHaveBeenCalled();
  });

  it("lists the sources read when some reads fail, from at most ten places, four reads at a time", async () => {
    const others = Array.from({ length: 12 }, (_, i) => `p${i}`);
    let running = 0;
    let most = 0;
    vi.mocked(listKnowledgeSources).mockImplementation(async (id) => {
      most = Math.max(most, ++running);
      await new Promise((resolve) => setTimeout(resolve, 1));
      running--;
      if (id.namespace === "docs") throw new TypeError("Failed to fetch");
      return { sources: [source(`src-${id.namespace}`)], enabled: true } as KnowledgeSourceList;
    });
    open({ namespaces: others, everywhere: true });
    await box("src-p0 in p0");
    expect(vi.mocked(listKnowledgeSources).mock.calls.map(([id]) => id.namespace)).toEqual([
      "docs",
      ...others.slice(0, 9),
    ]);
    expect(most).toBe(4);
    expect(screen.getAllByRole("checkbox")).toHaveLength(9);
  });

  // Fails when a later read of the lists draws its loader at once: each read waits, so a
  // fast answer never flashes one.
  it("waits before it shows a loader for each read of the lists", async () => {
    const pending: (() => void)[] = [];
    vi.mocked(listKnowledgeSources).mockImplementation(
      (id) =>
        new Promise((resolve) => {
          pending.push(() =>
            resolve({ sources: [source(`src-${id.namespace}`)], enabled: true } as KnowledgeSourceList),
          );
        }),
    );
    const { again } = open();
    expect(await screen.findByText("Loading live sources")).toBeInTheDocument();
    for (const answer of pending.splice(0)) answer();
    await box("src-docs in docs");
    again({ namespaces: ["team"], everywhere: true });
    // Checked before any wait, so no time has passed since the read began.
    expect(screen.queryByText("Loading live sources")).toBeNull();
    await waitFor(() => expect(pending).toHaveLength(2));
    expect(await screen.findByText("Loading live sources")).toBeInTheDocument();
    for (const answer of pending.splice(0)) answer();
    await box("src-team in team");
  });

  it("drops a picked source when its place is no longer searched, and Show more sends the same selection", async () => {
    sourcesIn({ docs: [source("wiki")], team: [source("drive", { kind: "gdrive" })] });
    const page = (n: number) =>
      Array.from({ length: n }, (_, i) => ({
        source_uri: "repo://a.md",
        chunk_idx: i,
        content: "x",
        section: "",
        score: 1,
      }));
    vi.mocked(searchKnowledgeLive).mockResolvedValue({ results: page(10), live: live([]) });
    const { user, again } = open({ namespaces: ["team"], everywhere: true, placeLabel: (n) => n.toUpperCase() });
    await user.click(await box("drive in TEAM"));
    await user.click(await box("wiki in DOCS"));
    await find(user);
    await user.click(await screen.findByRole("button", { name: "Show more" }));
    await waitFor(() => expect(searchKnowledgeLive).toHaveBeenCalledTimes(2));
    const [first, more] = vi.mocked(searchKnowledgeLive).mock.calls;
    expect(more[2]).toBe(20);
    expect(more[3].liveSources).toEqual(first[3].liveSources);
    expect(more[3].namespaces).toEqual(["team"]);
    // The other place goes: its source goes with it, and the search asked runs again.
    again({ namespaces: [], everywhere: false, placeLabel: undefined });
    await waitFor(() => expect(searchKnowledgeLive).toHaveBeenCalledTimes(3));
    const last = vi.mocked(searchKnowledgeLive).mock.calls[2][3];
    expect(last.liveSources).toEqual([{ namespace: "docs", name: "wiki" }]);
    expect(last.namespaces).toEqual([]);
    expect(await box("wiki in docs")).toBeChecked();
    expect(screen.queryByRole("checkbox", { name: /drive/ })).toBeNull();
  });

  it("says it is searching live sources while the one call is out", async () => {
    sourcesIn({ docs: [source("wiki")] });
    let answer: (found: { results: []; live: KnowledgeLive }) => void = () => {};
    vi.mocked(searchKnowledgeLive).mockImplementation(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    const { user } = open();
    await user.click(await box("wiki in docs"));
    await find(user);
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Searching live sources"));
    answer({ results: [], live: live([outcome("wiki", "searched")]) });
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("No passage matches."));
    expect(outcomes()).toEqual(["wiki in docs: searched, 0 hits"]);
  });

  // Fails when a search that names live sources cannot be reported: its wrapper is given no
  // callback for the response's request id, so the panel holds nothing to name.
  it("a search of live sources hears its request id and offers the report", async () => {
    sourcesIn({ docs: [source("wiki")] });
    vi.mocked(searchKnowledgeLive).mockImplementation(async (_id, _query, _topK, opts) => {
      opts.onRequestId?.("req-live-1");
      return { results: [], live: live([outcome("wiki", "searched")]) };
    });
    const { user } = open();
    await user.click(await box("wiki in docs"));
    expect(screen.queryByRole("button", { name: "Report missing knowledge…" })).toBeNull();
    await find(user);
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("No passage matches."));
    expect(searchKnowledge).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Report missing knowledge…" })).toBeInTheDocument();
  });

  // Fails when a search parked until its places are read keeps the line of the live
  // search before it: no live request is out.
  it("a search waiting for its places does not say it is searching live sources", async () => {
    sourcesIn({ docs: [source("wiki")] });
    vi.mocked(searchKnowledgeLive).mockResolvedValue({ results: [], live: live([outcome("wiki", "searched")]) });
    const { user, again } = open();
    await user.click(await box("wiki in docs"));
    await find(user);
    await screen.findByRole("region", { name: "Live sources" });
    again({ namespaces: ["team"], everywhere: true, waiting: true });
    await waitFor(() => expect(screen.queryByRole("region", { name: "Live sources" })).toBeNull());
    expect(screen.getByRole("button", { name: "Find" })).toHaveAttribute("aria-busy", "true");
    expect(screen.getByRole("status")).not.toHaveTextContent("Searching live sources");
    expect(searchKnowledgeLive).toHaveBeenCalledTimes(1);
  });

  // Fails when the sources picked in one org are sent with the search that runs again in
  // another org whose place has the same name.
  it("sends no source picked in another org", async () => {
    sourcesIn({ docs: [source("wiki")] });
    const { user, again } = open();
    await user.click(await box("wiki in docs"));
    await find(user);
    await waitFor(() => expect(searchKnowledgeLive).toHaveBeenCalledTimes(1));
    again({ identity: { org: "other", namespace: "docs" } });
    await waitFor(() => expect(searchKnowledge).toHaveBeenCalledTimes(1));
    expect(vi.mocked(searchKnowledge).mock.calls[0][0]).toEqual({ org: "other", namespace: "docs" });
    expect(searchKnowledgeLive).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(vi.mocked(listKnowledgeSources).mock.calls.at(-1)?.[0].org).toBe("other"));
    expect(await box("wiki in docs")).not.toBeChecked();
  });

  // Fails when setting a record time deletes the sources picked in other places: the
  // search at that time reads one place, and the picks return with the places.
  it("keeps the picks while a record time is set", async () => {
    sourcesIn({ docs: [source("wiki")], team: [source("drive", { kind: "gdrive" })] });
    const { user, again } = open({ namespaces: ["team"], everywhere: true });
    await user.click(await box("drive in team"));
    await user.click(await box("wiki in docs"));
    again({ namespaces: [], everywhere: false, knownAsOf: "2031-01-01T00:00:00Z" });
    expect(screen.queryByRole("checkbox")).toBeNull();
    again({ namespaces: ["team"], everywhere: true, knownAsOf: null });
    expect(await box("drive in team")).toBeChecked();
    expect(await box("wiki in docs")).toBeChecked();
    await find(user);
    await waitFor(() => expect(searchKnowledgeLive).toHaveBeenCalledTimes(1));
    expect(vi.mocked(searchKnowledgeLive).mock.calls[0][3].liveSources.map((s) => s.name)).toEqual(["drive", "wiki"]);
  });

  // Fails when a pick in another place is deleted while the places are read again, or
  // after their read failed: the search that runs once they are known would leave it out.
  it.each([
    ["are being read", { waiting: true }],
    ["could not be read", { unavailable: "The places to search could not be read." }],
  ])("keeps the picks while the places %s", async (_state, unknown) => {
    sourcesIn({
      docs: [source("wiki"), source("notes")],
      team: [source("drive", { kind: "gdrive" }), source("tickets", { kind: "linear" })],
    });
    const { user, again } = open({ namespaces: ["team"], everywhere: true });
    await user.click(await box("drive in team"));
    await user.click(await box("wiki in docs"));
    await find(user);
    await waitFor(() => expect(searchKnowledgeLive).toHaveBeenCalledTimes(1));
    again({ namespaces: [], everywhere: true, ...unknown });
    await waitFor(() => expect(screen.queryByRole("checkbox", { name: "drive in team" })).toBeNull());
    // A pick made meanwhile joins the ones held, and the three still count as three.
    await user.click(await box("notes in docs"));
    again({ namespaces: ["team"], everywhere: true, waiting: false, unavailable: null });
    expect(await box("drive in team")).toBeChecked();
    expect(await box("tickets in team")).toBeDisabled();
    await waitFor(() => expect(searchKnowledgeLive).toHaveBeenCalledTimes(2));
    expect(vi.mocked(searchKnowledgeLive).mock.calls[1][3].liveSources.map((s) => s.name)).toEqual([
      "drive",
      "wiki",
      "notes",
    ]);
  });

  it("offers no live source for a search at a record time", async () => {
    sourcesIn({ docs: [source("wiki")] });
    const { user, again } = open();
    await user.click(await box("wiki in docs"));
    vi.mocked(searchKnowledge).mockResolvedValue({
      results: [],
      coverage: { known_as_of: "2031-01-01T00:00:00Z" } as never,
    });
    again({ knownAsOf: "2031-01-01T00:00:00Z" });
    expect(screen.queryByRole("checkbox")).toBeNull();
    await find(user);
    await waitFor(() => expect(searchKnowledge).toHaveBeenCalledTimes(1));
    expect(searchKnowledgeLive).not.toHaveBeenCalled();
  });

  describe("through the request path", () => {
    // The real client, so the answer passes the dashboard's own reading of the mark.
    beforeEach(async () => {
      const actual = await vi.importActual<typeof import("../api")>("../api");
      vi.mocked(searchKnowledgeLive).mockImplementation(actual.searchKnowledgeLive);
      sourcesIn({ docs: [source("wiki")] });
    });

    function answerWith(body: unknown) {
      const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => new Response(JSON.stringify(body)));
      vi.stubGlobal("fetch", fetchMock);
      return fetchMock;
    }

    it("a hit is in neither browser store", async () => {
      const fetchMock = answerWith({
        results: [],
        live: live([outcome("wiki", "searched", "", 1)], { results: [HIT] }),
      });
      const { user } = open();
      await user.click(await box("wiki in docs"));
      await find(user);
      expect(await screen.findByText("Retention plan")).toBeInTheDocument();
      expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toMatchObject({
        namespace: "docs",
        namespace_scope: "this",
        live_sources: [{ namespace: "docs", name: "wiki" }],
      });
      const kept = [localStorage, sessionStorage]
        .flatMap((store) => Array.from({ length: store.length }, (_, i) => store.key(i) ?? ""))
        .flatMap((key) => [key, localStorage.getItem(key) ?? "", sessionStorage.getItem(key) ?? ""])
        .join("\n");
      for (const text of [HIT.title, HIT.content, HIT.url, HIT.id, "wiki"]) expect(kept).not.toContain(text);
      // An answer the server did not mark leaves the browser unmarked.
      expect(localStorage.getItem(MARK)).toBeNull();
    });

    it("a marked answer marks the browser", async () => {
      answerWith({
        results: [],
        live: live([outcome("wiki", "searched", "", 1)], { results: [HIT] }),
        mirrored: true,
      });
      const { user } = open();
      await user.click(await box("wiki in docs"));
      expect(localStorage.getItem(MARK)).toBeNull();
      await find(user);
      expect(await screen.findByText("Retention plan")).toBeInTheDocument();
      expect(localStorage.getItem(MARK)).toBe("1");
    });
  });
});
