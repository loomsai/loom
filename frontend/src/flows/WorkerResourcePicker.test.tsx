// Picking a worker source's resources from the person's own account: when the picker
// reads, what each read sends, what a tick does to the dialog's ids, and the sentence for
// each answer. It is rendered inside the resource field both dialogs mount, so the typed
// ids are on the page beside it. The requests are read at `post`, so a body is what the
// server would get.
import { useState } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { post } from "../api";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { WorkerResourceField } from "./WorkerSourceEdit";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  post: vi.fn(),
}));

const NS = { org: "acme", namespace: "docs" };
const RESOURCES = "/v1/knowledge.source.worker_resources";
const MARK = "loom_session_protection_marked_v1";
const ACCOUNT = {
  workerId: "5f0c2f0a-3d0e-4b57-8a37-2b6f0d1c9e42",
  profileDigest: "ab".repeat(32),
  connectionId: "9a1b2c3d-4e5f-4a6b-8c7d-0e1f2a3b4c5d",
};
/** What every read sends beside its query and cursor. */
const SENT = {
  ...NS,
  worker_id: ACCOUNT.workerId,
  profile_digest: ACCOUNT.profileDigest,
  connection_id: ACCOUNT.connectionId,
};

const TIDES = { id: "doc:4f2a", title: "Tide tables" };
const ROTA = { id: "doc:91c0", title: "Lamp room rota" };
const UNTITLED = { id: "doc:77aa", title: "" };
// The source worker answers a resource that has no title with its id as the title.
const ID_TITLED = { id: "doc:88bb", title: "doc:88bb" };

type Answer = (body: Record<string, unknown>, signal?: AbortSignal) => unknown;

const page = (items: { id: string; title: string }[], over: Record<string, unknown> = {}) => ({
  status: "ok",
  items,
  next_cursor: null,
  complete: true,
  ...over,
});

function serve(answer: Answer) {
  vi.mocked(post).mockImplementation(async (path, body, signal) => {
    if (path !== RESOURCES) throw new Error(`unexpected call: ${path}`);
    return answer(body as Record<string, unknown>, signal) as never;
  });
}

/** The bodies the listing was sent, in order. */
const sent = () =>
  vi
    .mocked(post)
    .mock.calls.filter(([to]) => to === RESOURCES)
    .map(([, body]) => body);

/** The resource field as a dialog mounts it, holding the one list of ids. */
function Field({ start }: { start: string[] }) {
  const [ids, setIds] = useState(start);
  return (
    <main>
      <WorkerResourceField {...NS} account={ACCOUNT} ids={ids} onChange={setIds} />
    </main>
  );
}

const mount = (start: string[] = []) => render(<Field start={start} />);
const typed = () => screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Resource ids" });
const opener = () => screen.getByRole("button", { name: "Pick from a list" });
const SEARCH = { name: "Search this account's resources" };
const box = () => screen.getByRole<HTMLInputElement>("textbox", SEARCH);
const tick = (name: string) => screen.findByRole("checkbox", { name });
const pick = () => fireEvent.click(opener());

function search(text: string) {
  fireEvent.change(box(), { target: { value: text } });
  if (text) fireEvent.keyDown(box(), { key: "Enter" });
}

describe("WorkerResourcePicker", () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  // Fails when opening a dialog costs the person's account a call it did not ask for, or
  // when the first read is a search.
  it("nothing is read until the picker opens", async () => {
    let answer!: (out: unknown) => void;
    serve(() => new Promise((resolve) => (answer = resolve)));
    mount(["doc:4f2a"]);
    expect(opener()).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("textbox", SEARCH)).toBeNull();
    expect(sent()).toEqual([]);
    pick();
    await waitFor(() => expect(sent()).toEqual([{ ...SENT, query: "" }]));
    expect(opener()).toHaveAttribute("aria-expanded", "true");
    // While the list loads, the search box and the typed ids stay usable.
    expect(await screen.findByText("Loading resources")).toBeInTheDocument();
    expect(box()).not.toBeDisabled();
    expect(typed()).not.toBeDisabled();
    await act(async () => answer(page([TIDES, ROTA, UNTITLED, ID_TITLED])));
    expect(await tick("Tide tables")).toBeChecked();
    expect(await tick("Lamp room rota")).not.toBeChecked();
    // The id sits under its title, and a resource without a title is named by its id, once.
    expect(await tick("Tide tables")).toHaveAccessibleDescription("doc:4f2a");
    expect(await tick("doc:77aa")).not.toBeChecked();
    expect(await tick("doc:77aa")).not.toHaveAccessibleDescription();
    expect(await tick("doc:88bb")).not.toHaveAccessibleDescription();
    expect(screen.getAllByText("doc:88bb")).toHaveLength(1);
    expect(screen.queryByText("Loading resources")).toBeNull();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a search is sent as a listing, when a key sends it before Enter, or when an
  // emptied box keeps the search's rows.
  it("a query searches and an empty box lists", async () => {
    serve((body) => (body.query ? page([ROTA]) : page([TIDES, ROTA])));
    mount();
    pick();
    await tick("Tide tables");
    fireEvent.change(box(), { target: { value: "  lamp " } });
    expect(sent()).toHaveLength(1);
    fireEvent.keyDown(box(), { key: "Enter" });
    await waitFor(() => expect(sent()).toHaveLength(2));
    expect(sent()[1]).toEqual({ ...SENT, query: "lamp" });
    await waitFor(() => expect(screen.queryByRole("checkbox", { name: "Tide tables" })).toBeNull());
    expect(await tick("Lamp room rota")).toBeInTheDocument();
    search("");
    await waitFor(() => expect(sent()).toHaveLength(3));
    expect(sent()[2]).toEqual({ ...SENT, query: "" });
    expect(await tick("Tide tables")).toBeInTheDocument();
  });

  // Fails when the next page is read without the cursor, with another query, or replaces
  // the rows already shown.
  it("more follows the cursor", async () => {
    serve((body) => (body.cursor === "c-2" ? page([ROTA]) : page([TIDES], { next_cursor: "c-2", complete: false })));
    mount();
    pick();
    search("tables");
    await tick("Tide tables");
    expect(screen.queryByText("This list may not be everything.")).toBeNull();
    const more = screen.getByRole("button", { name: "Show more" });
    more.focus();
    fireEvent.click(more);
    expect(await tick("Lamp room rota")).toBeInTheDocument();
    expect(await tick("Tide tables")).toBeInTheDocument();
    // The button the last page removed held the focus: the first row it added takes it.
    expect(await tick("Lamp room rota")).toHaveFocus();
    expect(sent().slice(1)).toEqual([
      { ...SENT, query: "tables" },
      { ...SENT, query: "tables", cursor: "c-2" },
    ]);
    // The last page offers no further one.
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
    // A new search starts a new list, from its first page.
    search("rota");
    await waitFor(() => expect(sent()).toHaveLength(4));
    expect(sent()[3]).toEqual({ ...SENT, query: "rota" });
  });

  // Fails when a tick changes anything but its own id, or the lines and the ticks disagree.
  it("a tick adds the id and an untick removes it", async () => {
    serve(() => page([TIDES, ROTA]));
    mount(["doc:91c0"]);
    pick();
    fireEvent.click(await tick("Tide tables"));
    expect(typed().value).toBe("doc:91c0\ndoc:4f2a");
    expect(await tick("Tide tables")).toBeChecked();
    fireEvent.click(await tick("Lamp room rota"));
    expect(typed().value).toBe("doc:4f2a");
    expect(await tick("Lamp room rota")).not.toBeChecked();
    // A typed id ticks its row.
    fireEvent.change(typed(), { target: { value: "doc:4f2a\ndoc:91c0\n" } });
    expect(await tick("Lamp room rota")).toBeChecked();
    expect(typed().value).toBe("doc:4f2a\ndoc:91c0\n");
  });

  // Fails when a search, or a tick, drops the ids its rows do not show.
  it("ids picked before stay picked when no row shows them", async () => {
    serve((body) => (body.query ? page([ROTA]) : page([TIDES])));
    mount(["page/x", "doc:4f2a"]);
    pick();
    await tick("Tide tables");
    search("lamp");
    fireEvent.click(await tick("Lamp room rota"));
    expect(typed().value).toBe("page/x\ndoc:4f2a\ndoc:91c0");
    fireEvent.click(await tick("Lamp room rota"));
    expect(typed().value).toBe("page/x\ndoc:4f2a");
  });

  // Fails when a tick can build a selection the server refuses whole, or when a full
  // selection cannot be made smaller.
  it("the 241st pick is refused", async () => {
    serve(() => page([TIDES, ROTA, { id: "page/0", title: "First page" }]));
    mount(Array.from({ length: 239 }, (_, n) => `page/${n}`));
    pick();
    expect(await tick("Tide tables")).not.toBeDisabled();
    expect(screen.queryByText("A source reads at most 240 resources.")).toBeNull();
    fireEvent.click(await tick("Tide tables"));
    expect(screen.getByText("A source reads at most 240 resources.")).toBeInTheDocument();
    expect(await tick("Lamp room rota")).toBeDisabled();
    fireEvent.click(await tick("Lamp room rota"));
    expect(typed().value.split("\n")).toHaveLength(240);
    // A ticked row can still be unticked, which makes room again.
    expect(await tick("First page")).not.toBeDisabled();
    fireEvent.click(await tick("First page"));
    expect(await tick("Lamp room rota")).not.toBeDisabled();
    expect(screen.queryByText("A source reads at most 240 resources.")).toBeNull();
  });

  // Fails when a last page the server did not call whole reads as the whole account.
  it("an incomplete listing says so", async () => {
    const answer = vi.fn<Answer>(() => page([TIDES], { complete: false }));
    serve(answer);
    mount();
    pick();
    await tick("Tide tables");
    expect(screen.getByText("This list may not be everything.")).toBeInTheDocument();
    // An answer that leaves the word out is not a whole list either, with or without rows.
    answer.mockImplementation(() => ({ status: "ok", items: [] }));
    search("nothing");
    expect(await screen.findByText("No resource matches.")).toBeInTheDocument();
    expect(screen.getByText("This list may not be everything.")).toBeInTheDocument();
  });

  // Fails when a whole list is doubted, or an empty account reads as a search that missed.
  it("a complete listing says nothing", async () => {
    const answer = vi.fn<Answer>(() => page([TIDES]));
    serve(answer);
    mount();
    pick();
    await tick("Tide tables");
    expect(screen.queryByText("This list may not be everything.")).toBeNull();
    answer.mockImplementation(() => page([]));
    search("nothing");
    expect(await screen.findByText("No resource matches.")).toBeInTheDocument();
    search("");
    expect(await screen.findByText("This account lists no resources.")).toBeInTheDocument();
    expect(screen.queryByText("This list may not be everything.")).toBeNull();
  });

  // Fails when a server that is only searched loses its search box, or the ids typed so far.
  it("unsupported for a listing leaves the search box and the typed ids", async () => {
    serve((body) => (body.query ? page([ROTA]) : { status: "unsupported", items: [] }));
    mount(["page/x"]);
    pick();
    expect(
      await screen.findByText("This server does not list its resources. Search for them, or type the ids."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    expect(typed().value).toBe("page/x");
    expect(typed()).not.toBeDisabled();
    expect(await axeViolations(document.body)).toEqual([]);
    search("lamp");
    fireEvent.click(await tick("Lamp room rota"));
    expect(typed().value).toBe("page/x\ndoc:91c0");
    expect(screen.queryByText(/does not list its resources/)).toBeNull();
  });

  // Fails when a server that only lists is said to offer nothing, or keeps a search's rows.
  it("unsupported for a search says to clear the box", async () => {
    serve((body) => (body.query ? { status: "unsupported", items: [] } : page([TIDES])));
    mount();
    pick();
    await tick("Tide tables");
    search("lamp");
    expect(
      await screen.findByText("This server cannot be searched. Clear the box to see its list, or type the ids."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).toBeNull();
    search("");
    expect(await tick("Tide tables")).toBeInTheDocument();
    expect(screen.queryByText(/cannot be searched/)).toBeNull();
  });

  // Fails when a refusal reads as an empty account, shows a row, loses the typed ids, or
  // offers to repeat a read that cannot answer differently.
  it.each([
    ["denied", "Not available for this account", false],
    ["unavailable", "The source worker is unavailable", false],
    ["overloaded", "The source worker is busy: try again.", true],
    ["timeout", "The source worker did not answer in time", true],
    ["reconnect", "Needs reconnecting: disconnect, then connect your account again.", false],
    // A word this dashboard does not know is shown as sent.
    ["quarantined", "quarantined", false],
  ])("a refusal leaves the typed ids: %s", async (status, words, again) => {
    const answer = vi.fn<Answer>(() => ({ status, items: [TIDES] }));
    serve(answer);
    mount(["page/x", "page/y"]);
    pick();
    expect(await screen.findByText(words)).toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.queryByText("This account lists no resources.")).toBeNull();
    expect(screen.queryByText("This list may not be everything.")).toBeNull();
    expect(typed().value).toBe("page/x\npage/y");
    fireEvent.change(typed(), { target: { value: "page/x" } });
    expect(typed().value).toBe("page/x");
    expect(screen.queryByRole("button", { name: "Try again" }) !== null).toBe(again);
    if (!again) return;
    // The same read again.
    answer.mockImplementation(() => page([TIDES]));
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await tick("Tide tables")).toBeInTheDocument();
    expect(sent()).toEqual([
      { ...SENT, query: "" },
      { ...SENT, query: "" },
    ]);
    expect(screen.queryByText(words)).toBeNull();
  });

  // Fails when a busy worker on a later page costs the person the pages already read, or
  // when the repeat asks for another page than the one refused.
  it("a busy worker on a later page keeps the rows and repeats that page", async () => {
    const second = vi.fn<Answer>(() => ({ status: "overloaded", items: [] }));
    serve((body, signal) => (body.cursor ? second(body, signal) : page([TIDES], { next_cursor: "c-2" })));
    mount();
    pick();
    await tick("Tide tables");
    const more = screen.getByRole("button", { name: "Show more" });
    more.focus();
    fireEvent.click(more);
    expect(await screen.findByText("The source worker is busy: try again.")).toBeInTheDocument();
    // The button the refusal removed held the focus: the last row shown takes it.
    expect(await tick("Tide tables")).toHaveFocus();
    second.mockImplementation(() => page([ROTA]));
    const again = screen.getByRole("button", { name: "Try again" });
    again.focus();
    fireEvent.click(again);
    expect(await tick("Lamp room rota")).toBeInTheDocument();
    // Try again leaves with the answer it repeats: the search box holds the focus.
    expect(box()).toHaveFocus();
    expect(sent().map((body) => (body as { cursor?: string }).cursor)).toEqual([undefined, "c-2", "c-2"]);
    // A refusal that is not the worker being busy ends the listing: no row stays under it.
    second.mockImplementation(() => ({ status: "denied", items: [] }));
    search("tide");
    await waitFor(() => expect(screen.queryByRole("checkbox", { name: "Lamp room rota" })).toBeNull());
    await tick("Tide tables");
    fireEvent.click(screen.getByRole("button", { name: "Show more" }));
    expect(await screen.findByText("Not available for this account")).toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).toBeNull();
  });

  // Fails when a slow answer for a search the box no longer holds lands under the current
  // one, or when a read nobody waits for is left running.
  it("an answer for an earlier query is dropped", async () => {
    const signals: (AbortSignal | undefined)[] = [];
    let early!: (out: unknown) => void;
    serve((body, signal) => {
      signals.push(signal);
      if (body.query === "tide") return new Promise((resolve) => (early = resolve));
      if (body.query === "slow") return new Promise(() => {});
      return page([ROTA]);
    });
    const view = mount();
    pick();
    await tick("Lamp room rota");
    search("tide");
    await waitFor(() => expect(signals).toHaveLength(2));
    search("lamp");
    await waitFor(() => expect(signals).toHaveLength(3));
    expect(signals[1]?.aborted).toBe(true);
    await act(async () => early(page([TIDES])));
    expect(await tick("Lamp room rota")).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: "Tide tables" })).toBeNull();
    // Closing the list ends its read, and so does closing the dialog.
    search("slow");
    await waitFor(() => expect(signals).toHaveLength(4));
    pick();
    expect(signals[3]?.aborted).toBe(true);
    expect(screen.queryByRole("textbox", SEARCH)).toBeNull();
    pick();
    search("slow");
    await waitFor(() => expect(signals).toHaveLength(6));
    expect(signals[5]?.aborted).toBe(false);
    view.unmount();
    expect(signals[5]?.aborted).toBe(true);
  });

  // Fails when a server a release behind shows an error for a control it never had, or
  // keeps offering it.
  it("a server without the operation hides the picker", async () => {
    serve(() => Promise.reject(new ApiError({ status: 404 })));
    mount(["page/x"]);
    pick();
    await waitFor(() => expect(screen.queryByRole("button", { name: "Pick from a list" })).toBeNull());
    expect(screen.queryByRole("textbox", SEARCH)).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(sent()).toHaveLength(1);
    expect(typed().value).toBe("page/x");
    expect(typed()).not.toBeDisabled();
  });

  // Fails when a failed read is silent, shows a raw response, or cannot be repeated.
  it("a failed read shows the error line", async () => {
    const answer = vi.fn<Answer>(() =>
      Promise.reject(new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "the store did not answer" })),
    );
    serve(answer);
    mount(["page/x"]);
    pick();
    expect(await screen.findByRole("alert")).toHaveTextContent("the store did not answer");
    expect(typed().value).toBe("page/x");
    answer.mockImplementation(() => page([TIDES]));
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await tick("Tide tables")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails when the titles or ids of a private source outlive the dialog in the browser.
  it("titles are in neither browser store", async () => {
    const stored = vi.spyOn(Storage.prototype, "setItem");
    serve(() => page([TIDES, ROTA]));
    const view = mount();
    pick();
    fireEvent.click(await tick("Tide tables"));
    search("lamp");
    await waitFor(() => expect(sent()).toHaveLength(2));
    await tick("Lamp room rota");
    view.unmount();
    const text = [TIDES, ROTA].flatMap((row) => [row.id, row.title]).concat("lamp");
    const holds = (value: string) => text.some((each) => value.includes(each));
    expect(stored.mock.calls.filter(([key, value]) => holds(key) || holds(value))).toEqual([]);
    for (const store of [localStorage, sessionStorage])
      for (let n = 0; n < store.length; n++) {
        const key = store.key(n) ?? "";
        expect(holds(key) || holds(store.getItem(key) ?? "")).toBe(false);
      }
    expect(holds(decodeURIComponent(window.location.href))).toBe(false);
  });

  // Fails when the listing's call leaves the request path that reads the server's flag of
  // private source text, so a browser that showed titles still sends what it sends unasked.
  it("a listing marks the browser", async () => {
    const actual = await vi.importActual<typeof import("../api")>("../api");
    vi.mocked(post).mockImplementation(actual.post);
    const answer = vi.fn(async (_url: string, _init?: RequestInit) => new Response(JSON.stringify(page([TIDES]))));
    vi.stubGlobal("fetch", answer);
    mount();
    pick();
    await tick("Tide tables");
    // An answer the server did not mark leaves the browser unmarked.
    expect(localStorage.getItem(MARK)).toBeNull();
    answer.mockImplementation(async () => new Response(JSON.stringify({ ...page([ROTA]), mirrored: true })));
    search("lamp");
    await tick("Lamp room rota");
    expect(localStorage.getItem(MARK)).toBe("1");
    expect(new Headers(answer.mock.calls[0][1]?.headers).get("X-Loom-Session-Protection")).toBe("v1");
    expect(JSON.parse(String(answer.mock.calls[1][1]?.body))).toMatchObject({ ...SENT, query: "lamp" });
  });
});
