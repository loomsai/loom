import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { navigationHref, useStore } from "../lib/state";
import { ApiError } from "../lib/errors";
import { ToastViewport } from "../components/Toast";
import { Documents } from "./Documents";

// The Library against the list rules: a row's actions in one always-visible More menu,
// Superseded as a neutral version state, the namespace's figures in the description
// line instead of a footer, the toolbar in every state with the one state pattern
// under it, the `tag:` filter said once, in the field, and the selection.

const api = vi.hoisted(() => ({
  listKnowledge: vi.fn(),
  downloadKnowledge: vi.fn(async () => undefined),
  deleteKnowledge: vi.fn(async () => ({})),
  liveRevision: vi.fn(async () => ({
    revision: 2,
    ingested_at: "2026-09-28T12:00:00Z",
    title: "Refund escalation",
    tags: ["billing"],
  })),
  getKnowledge: vi.fn(async () => ({ found: true, content: "text" })),
  fetchKnowledgePreview: vi.fn(async () => null),
}));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), ...api }));
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));

const doc = (over: Record<string, unknown>) => ({
  description: "",
  tags: [],
  ingested_at: "2026-09-28T12:00:00Z",
  chunk_count: 3,
  superseded: false,
  has_blob: false,
  blob_size: 0,
  blob_content_type: "",
  original_filename: "",
  ...over,
});
const ROWS = [
  doc({
    source_uri: "docs/refunds.md",
    title: "Refund escalation",
    description: "Who approves a refund.",
    tags: ["billing"],
    chunk_count: 48,
    has_blob: true,
    blob_size: 1_900_000,
    blob_content_type: "application/pdf",
    original_filename: "Refund escalation v7.pdf",
  }),
  doc({ source_uri: "https://wiki.example/oncall", title: "", chunk_count: 3 }),
  doc({ source_uri: "docs/ingest-v2.md", title: "Ingest v2 spec", chunk_count: 12, superseded: true }),
];

const toolbar = () => screen.getByLabelText("Search and filters");
// The record time and the date range wait behind the Dates button (the toolbar's, and a
// phone's under it: jsdom draws both).
const openDates = () => userEvent.click(screen.getAllByRole("button", { name: "Dates" })[0]);

describe("Library list", () => {
  beforeEach(() => {
    api.listKnowledge.mockResolvedValue({ rows: ROWS, next_cursor: null });
    useStore.setState({
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      view: "knowledge",
      whoami: { authenticated: false },
    });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ identity: null, whoami: null });
    // The date range keeps its days in the address.
    history.replaceState(null, "", "/");
  });

  it("gives every row one More menu, visible without a hover, holding its actions", async () => {
    render(<Documents />);
    await screen.findByText("Refund escalation");
    expect(screen.getAllByRole("button", { name: /^Actions for / })).toHaveLength(3);
    await userEvent.click(screen.getByRole("button", { name: "Actions for Refund escalation" }));
    const menu = await screen.findByRole("menu", { name: "Actions for Refund escalation" });
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((m) => m.textContent),
    ).toEqual([
      "Preview",
      "Download PDF, 1.8 MB",
      "Replace content",
      "Edit details",
      "Move to…",
      "Add to collection…",
      "Stewardship…",
      "Copy URI",
      "Delete",
    ]);
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Download PDF, 1.8 MB" }));
    expect(api.downloadKnowledge).toHaveBeenCalledWith(
      { org: "acme", namespace: "team" },
      "docs/refunds.md",
      "Refund escalation v7.pdf",
    );
  });

  it("names a text-only document's download for the Markdown it saves", async () => {
    render(<Documents />);
    await screen.findByText("Ingest v2 spec");
    await userEvent.click(screen.getByRole("button", { name: "Actions for Ingest v2 spec" }));
    expect(await screen.findByRole("menuitem", { name: "Download text (.md)" })).toBeInTheDocument();
  });

  it("draws Superseded as a neutral badge and the row's chunks and time on its first line", async () => {
    render(<Documents />);
    const badge = await screen.findByText("Superseded");
    expect(badge.closest('[class*="state_neutral"]')).not.toBeNull();
    const row = screen.getByText("Refund escalation").closest("[data-doc-row]") as HTMLElement;
    expect(row.querySelector("time")).not.toBeNull();
    expect(row).toHaveTextContent("48 chunks");
    // An untitled document falls back to its URI, as code.
    expect(screen.getByText("https://wiki.example/oncall").tagName).toBe("CODE");
  });

  it("says the library's figures in the description line, with no footer", async () => {
    render(<Documents />);
    expect(await screen.findByText("3 documents · 63 chunks · 1.8 MB")).toBeInTheDocument();
    expect(screen.queryByText(/^Showing/)).toBeNull();
    expect(toolbar()).toHaveTextContent("3 shown");
  });

  it("keeps the toolbar up while the first page loads", () => {
    api.listKnowledge.mockImplementation(() => new Promise(() => {}));
    render(<Documents />);
    expect(screen.getByLabelText("Search library")).toBeInTheDocument();
    expect(screen.getByRole("status", { name: "Loading documents" })).toBeInTheDocument();
  });

  it("says a failed read with its request id and a Retry, never the empty library or a count", async () => {
    api.listKnowledge.mockRejectedValueOnce(
      new ApiError({ status: 503, code: "INTERNAL", message: "ClickHouse timed out", requestId: "rid-7" }),
    );
    render(<Documents />);
    expect(await screen.findByText("Couldn't load documents")).toBeInTheDocument();
    expect(screen.getByText("rid-7").tagName).toBe("CODE");
    expect(screen.queryByText("Your library is empty")).toBeNull();
    expect(toolbar()).not.toHaveTextContent(/\d/);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Refund escalation")).toBeInTheDocument();
  });

  it("shows one Add document while the library is empty: the empty state's", async () => {
    api.listKnowledge.mockResolvedValue({ rows: [], next_cursor: null });
    render(<Documents />);
    expect(await screen.findByText("Your library is empty")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: /Add document/ })).toHaveLength(1);
    expect(screen.getByText(/your agents search it, and you can download the original/)).toBeInTheDocument();
    expect(screen.queryByText(/knowledge\.search/)).toBeNull();
  });

  // Fails if someone looking for skills in an empty Library has no way to the page that
  // lists them.
  it("links the empty library to the Skills page", async () => {
    api.listKnowledge.mockResolvedValue({ rows: [], next_cursor: null });
    render(<Documents />);
    const link = await screen.findByRole("link", { name: "See the skills this server holds" });
    expect(link.getAttribute("href")).toMatch(/^\/skills(\?|$)/);
    await userEvent.click(link);
    expect(useStore.getState().view).toBe("skills");
  });

  it("says a tag filter once, in the field, and a filter that matches nothing on one line", async () => {
    render(<Documents />);
    await screen.findByText("Refund escalation");
    await userEvent.type(screen.getByLabelText("Search library"), "tag:billing");
    await waitFor(() => expect(screen.queryByText("Ingest v2 spec")).toBeNull());
    expect(toolbar()).toHaveTextContent("1 match");
    expect(within(toolbar()).queryByText("tag:billing")).toBeNull();
    expect(screen.queryByText(/Filtering:/)).toBeNull();
    await userEvent.type(screen.getByLabelText("Search library"), " zzz");
    expect(await screen.findByText((_, el) => el?.textContent === "No documents match tag:billing zzz")).toBeVisible();
    await userEvent.click(screen.getAllByRole("button", { name: "Clear filters" }).at(-1) as HTMLElement);
    expect(await screen.findByText("Ingest v2 spec")).toBeInTheDocument();
  });

  it("selects a Shift-click range and every row on the page, and clears on Escape", async () => {
    render(<Documents />);
    await screen.findByText("Refund escalation");
    const user = userEvent.setup();
    await user.click(screen.getByRole("checkbox", { name: "Select Refund escalation" }));
    await user.keyboard("{Shift>}");
    await user.click(screen.getByRole("checkbox", { name: "Select https://wiki.example/oncall" }));
    await user.keyboard("{/Shift}");
    expect(toolbar()).toHaveTextContent("2 selected");
    await user.click(within(toolbar()).getByRole("checkbox", { name: "Select all 3 on this page" }));
    expect(toolbar()).toHaveTextContent("3 selected");
    (document.activeElement as HTMLElement | null)?.blur();
    await user.keyboard("{Escape}");
    expect(toolbar()).not.toHaveTextContent("selected");
  });

  // The free-text filter and the sort run over the documents loaded so far: while the cursor
  // holds more, "No documents match" and the count say they cover the loaded ones.
  it("says a search covers only the loaded documents while more are unread", async () => {
    api.listKnowledge.mockResolvedValue({ rows: ROWS, next_cursor: "c-2" });
    render(<Documents />);
    await screen.findByText("Refund escalation");
    await userEvent.type(screen.getByLabelText("Search library"), "refund");
    await waitFor(() => expect(toolbar()).toHaveTextContent("1 match in the first 3"));
    await userEvent.type(screen.getByLabelText("Search library"), " zzz");
    expect(
      await screen.findByText((_, el) => el?.textContent === "No documents match refund zzz in the first 3 loaded"),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Load more" })).toBeInTheDocument();
  });

  // The last page takes Load more with it: focus goes to the document that page added,
  // wherever the sort puts it, not to the row at the old length.
  it("moves focus to the document the last page added when Load more goes", async () => {
    api.listKnowledge.mockResolvedValueOnce({ rows: ROWS, next_cursor: "c-2" }).mockResolvedValueOnce({
      rows: [doc({ source_uri: "docs/new.md", title: "Newest note", ingested_at: "2026-10-01T12:00:00Z" })],
      next_cursor: null,
    });
    render(<Documents />);
    await screen.findByText("Refund escalation");
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByText("Newest note");
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    const added = screen.getByText("Newest note").closest("[data-doc-row]") as HTMLElement;
    await waitFor(() => expect(added.querySelector("[data-row-open]")).toHaveFocus());
  });

  // Click UI's Select items carry no option role; they are addressed by value.
  const pickSort = async (value: string) => {
    await userEvent.click(screen.getAllByRole("button", { name: "Sort documents" })[0]);
    const item = await waitFor(() => {
      const el = document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`);
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    const labels = [...document.querySelectorAll("[cui-select-item]")].map((el) => el.textContent);
    await userEvent.click(item);
    return labels;
  };
  const shownTitles = () =>
    [...document.querySelectorAll<HTMLElement>("[data-doc-row] [data-row-open]")].map(
      (el) => (el.textContent ?? "").split(/\d+ chunks/)[0],
    );

  // The two orders by time are the server's: "Newest at the source" reads the list again by
  // the documents' dates and keeps the rows as the server ordered and paged them, where
  // the upload order would put the later upload first.
  it("the sort offers Latest upload and Newest at the source", async () => {
    const bySource = [
      doc({ source_uri: "docs/early-upload.md", title: "Changed last week", ingested_at: "2026-01-01T12:00:00Z" }),
      doc({ source_uri: "docs/late-upload.md", title: "Changed last year", ingested_at: "2026-09-01T12:00:00Z" }),
    ];
    api.listKnowledge.mockImplementation(async (_id: unknown, opts: { order?: string; cursor?: string }) => {
      if (opts.order !== "recent") return { rows: ROWS, next_cursor: null };
      if (opts.cursor) return { rows: [doc({ source_uri: "docs/older.md", title: "Older still" })], next_cursor: null };
      return { rows: bySource, next_cursor: "s-2" };
    });
    render(<Documents />);
    await screen.findByText("Refund escalation");
    expect(api.listKnowledge.mock.calls.at(-1)?.[1]).toMatchObject({ order: "ingested" });

    const labels = await pickSort("source");
    expect(labels.slice(0, 2)).toEqual(["Latest upload", "Newest at the source"]);
    expect(labels).not.toContain("Newest first");
    await screen.findByText("Changed last week");
    expect(api.listKnowledge.mock.calls.at(-1)?.[1]).toMatchObject({ order: "recent" });
    expect(shownTitles()).toEqual(["Changed last week", "Changed last year"]);
    // The order covers the library, not only the rows loaded: the count does not say "sorted".
    expect(toolbar()).toHaveTextContent("2 shown");

    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByText("Older still");
    expect(api.listKnowledge.mock.calls.at(-1)?.[1]).toMatchObject({ order: "recent", cursor: "s-2" });
    expect(shownTitles()).toEqual(["Changed last week", "Changed last year", "Older still"]);
  });

  // Fails when the date fields take the first document's place before they are asked for,
  // or stay folded under a range or a time that comes into force, on the page (Back,
  // Forward) or with it, the other one in force or not.
  it("keeps the date fields behind Dates until asked for or a range is in force", async () => {
    render(<Documents />);
    await screen.findByText("Refund escalation");
    expect(screen.queryByRole("group", { name: "Document dates" })).toBeNull();
    expect(screen.queryByLabelText("As recorded at")).toBeNull();
    await openDates();
    expect(screen.getByRole("group", { name: "Document dates" })).toBeVisible();
    expect(screen.getByLabelText("As recorded at")).toBeVisible();
    await openDates();
    expect(screen.queryByRole("group", { name: "Document dates" })).toBeNull();

    act(() => {
      history.pushState(null, "", "/?from=2026-03-01");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    expect(screen.getByRole("group", { name: "Document dates" })).toBeVisible();
    expect(screen.getAllByRole("button", { name: "Dates, some in force" })[0]).toHaveAttribute("aria-expanded", "true");

    // Folded under the range, a time coming into force opens them again.
    await userEvent.click(screen.getAllByRole("button", { name: "Dates, some in force" })[0]);
    expect(screen.queryByRole("group", { name: "Document dates" })).toBeNull();
    act(() => {
      history.pushState(null, "", "/?from=2026-03-01&known_as_of=2030-01-01T09:00:00Z");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    expect(screen.getByRole("group", { name: "Document dates" })).toBeVisible();
    history.replaceState(null, "", "/?from=2026-03-01");

    cleanup();
    render(<Documents />);
    await screen.findByText("Refund escalation");
    expect(screen.getByRole("group", { name: "Document dates" })).toBeVisible();
    expect(screen.getAllByRole("button", { name: "Dates, some in force" })[0]).toHaveAttribute("aria-expanded", "true");
  });

  // Fails when the range filters only the rows loaded, when a day is sent as typed instead
  // of as the instant it starts or ends, when Load more reads past the range, or when a
  // reload loses it.
  it("the date range is sent to the list and kept in the URL", async () => {
    const march = [doc({ source_uri: "docs/march.md", title: "Written in March" })];
    api.listKnowledge.mockImplementation(async (_id: unknown, opts: { since?: string; cursor?: string }) => {
      if (!opts.since) return { rows: ROWS, next_cursor: null };
      if (opts.cursor)
        return { rows: [doc({ source_uri: "docs/march-2.md", title: "Also March" })], next_cursor: null };
      return { rows: march, next_cursor: "m-2" };
    });
    render(<Documents />);
    await screen.findByText("Refund escalation");
    expect(api.listKnowledge.mock.calls.at(-1)?.[1]).not.toHaveProperty("since");
    expect(api.listKnowledge.mock.calls.at(-1)?.[1]).not.toHaveProperty("until");

    await openDates();
    const range = () => within(screen.getByRole("group", { name: "Document dates" }));
    fireEvent.change(range().getByLabelText("From"), { target: { value: "2026-03-01" } });
    await screen.findByText("Written in March");
    fireEvent.change(range().getByLabelText("To"), { target: { value: "2026-03-31" } });
    const sent = {
      since: new Date(2026, 2, 1).toISOString(),
      until: new Date(2026, 2, 31, 23, 59, 59, 999).toISOString(),
    };
    await waitFor(() => expect(api.listKnowledge.mock.calls.at(-1)?.[1]).toMatchObject(sent));
    expect(Object.fromEntries(new URLSearchParams(window.location.search))).toEqual({
      from: "2026-03-01",
      to: "2026-03-31",
    });
    expect(shownTitles()).toEqual(["Written in March"]);
    // The Library owns both keys: a navigation to it, and the boot of a reload, keep them.
    expect(navigationHref("knowledge")).toMatch(/^\/library\?(namespace=team&)?from=2026-03-01&to=2026-03-31$/);

    // The next page is read inside the same range.
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await screen.findByText("Also March");
    expect(api.listKnowledge.mock.calls.at(-1)?.[1]).toMatchObject({ ...sent, cursor: "m-2" });

    // A reload reads the range from the address and asks for it at once.
    cleanup();
    api.listKnowledge.mockClear();
    render(<Documents />);
    await screen.findByText("Written in March");
    expect(api.listKnowledge.mock.calls[0]?.[1]).toMatchObject(sent);
    expect(range().getByLabelText("From")).toHaveValue("2026-03-01");
    expect(range().getByLabelText("To")).toHaveValue("2026-03-31");
  });

  // Fails when a range that holds no document reads as an empty library, or when clearing
  // the filters leaves the range on.
  it("says a date range that holds no document as a filter that matches nothing", async () => {
    api.listKnowledge.mockImplementation(async (_id: unknown, opts: { since?: string }) => ({
      rows: opts.since ? [] : ROWS,
      next_cursor: null,
    }));
    history.replaceState(null, "", "/?from=2031-01-01");
    render(<Documents />);
    expect(await screen.findByText(/No documents match the filters in force/)).toBeVisible();
    expect(screen.queryByText("Your library is empty")).toBeNull();
    // The passages are searched whatever the list's range holds.
    expect(screen.getAllByRole("button", { name: "Find a passage" })[0]).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    await screen.findByText("Refund escalation");
    expect(window.location.search).toBe("");
  });

  // A server a release behind names a bound among the inputs it ignored and lists documents
  // of any date: the range is dropped, which the rows match, and the page says why.
  it("drops the date range when the server ignores it", async () => {
    api.listKnowledge.mockImplementation(async (_id: unknown, opts: { since?: string }) => ({
      rows: ROWS,
      next_cursor: null,
      ...(opts.since ? { ignored_args: ["since"] } : {}),
    }));
    render(
      <>
        <Documents />
        <ToastViewport />
      </>,
    );
    await screen.findByText("Refund escalation");
    await openDates();
    const from = within(screen.getByRole("group", { name: "Document dates" })).getByLabelText("From");
    fireEvent.change(from, { target: { value: "2026-03-01" } });
    expect(await screen.findByText("The date range is not available on this deployment yet.")).toBeVisible();
    await waitFor(() => expect(from).toHaveValue(""));
    expect(window.location.search).toBe("");
    expect(api.listKnowledge.mock.calls.at(-1)?.[1]).not.toHaveProperty("since");
  });

  // During a rolling upgrade the first page can come from a server that reads the range and
  // the next from one a release behind. Fails when that page's documents of any date are
  // appended under a range still set.
  it("drops the date range when a later page ignores it", async () => {
    api.listKnowledge.mockImplementation(async (_id: unknown, opts: { since?: string; cursor?: string }) => {
      if (!opts.since) return { rows: ROWS, next_cursor: null };
      if (opts.cursor)
        return {
          rows: [doc({ source_uri: "docs/any-date.md", title: "Of any date" })],
          next_cursor: null,
          ignored_args: ["since"],
        };
      return { rows: [doc({ source_uri: "docs/march.md", title: "Written in March" })], next_cursor: "m-2" };
    });
    history.replaceState(null, "", "/?from=2026-03-01");
    render(
      <>
        <Documents />
        <ToastViewport />
      </>,
    );
    await screen.findByText("Written in March");
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    expect(await screen.findByText("The date range is not available on this deployment yet.")).toBeVisible();
    expect(screen.queryByText("Of any date")).toBeNull();
    // The list starts again without the range.
    await screen.findByText("Refund escalation");
    expect(window.location.search).toBe("");
    expect(api.listKnowledge.mock.calls.at(-1)?.[1]).not.toHaveProperty("since");
    expect(api.listKnowledge.mock.calls.at(-1)?.[1]).not.toHaveProperty("cursor");
    expect(screen.queryByText("Of any date")).toBeNull();
  });

  // A date field reports a day at each digit of its year. Fails when each change event is a
  // read, or when a year half typed is sent and refused as a range that ends before it starts.
  it("reads the list once for a date range typed across its two fields", async () => {
    api.listKnowledge.mockImplementation(async (_id: unknown, opts: { since?: string; until?: string }) => {
      if (opts.since && opts.until && opts.until < opts.since)
        throw new ApiError({ status: 422, code: "DATE_RANGE_EMPTY", message: "until is earlier than since" });
      return { rows: ROWS, next_cursor: null };
    });
    render(<Documents />);
    await screen.findByText("Refund escalation");
    api.listKnowledge.mockClear();
    await openDates();
    const range = within(screen.getByRole("group", { name: "Document dates" }));
    fireEvent.change(range.getByLabelText("From"), { target: { value: "2026-03-01" } });
    for (const day of ["0002-03-31", "0020-03-31", "0202-03-31", "2026-03-31"])
      fireEvent.change(range.getByLabelText("To"), { target: { value: day } });
    await waitFor(() => expect(api.listKnowledge).toHaveBeenCalled());
    // Past the wait a second read would start in.
    await act(() => new Promise((done) => setTimeout(done, 300)));
    expect(api.listKnowledge).toHaveBeenCalledTimes(1);
    expect(api.listKnowledge.mock.calls[0]?.[1]).toMatchObject({
      since: new Date(2026, 2, 1).toISOString(),
      until: new Date(2026, 2, 31, 23, 59, 59, 999).toISOString(),
    });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByText("Refund escalation")).toBeVisible();
  });

  // Fails when a refused range is said a second time as a failed list, with a Retry that
  // sends the same range, or folding Dates hides it and leaves the list blank, or takes
  // the fields, and the focus in them, away once the range is mended.
  it("says a refused date range once, under its fields", async () => {
    api.listKnowledge.mockImplementation(async (_id: unknown, opts: { since?: string; until?: string }) => {
      if (opts.since && opts.until && opts.since > opts.until)
        throw new ApiError({ status: 422, code: "DATE_RANGE_EMPTY", message: "until is earlier than since" });
      return { rows: ROWS, next_cursor: null };
    });
    history.replaceState(null, "", "/?from=2026-03-31&to=2026-03-01");
    render(<Documents />);
    const alert = await screen.findByRole("alert");
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    const dates = screen.getByRole("group", { name: "Document dates" });
    expect(dates).toContainElement(alert);
    expect(alert).toHaveTextContent(/until is earlier than since/);
    expect(within(dates).getByLabelText("To")).toHaveAccessibleDescription(/until is earlier than since/);
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByText(/Couldn't load documents/)).toBeNull();

    // Folded, Dates keeps the refused range's fields and why.
    await userEvent.click(screen.getAllByRole("button", { name: "Dates, some in force" })[0]);
    expect(screen.queryByLabelText("As recorded at")).toBeNull();
    expect(screen.getByRole("group", { name: "Document dates" })).toContainElement(screen.getByRole("alert"));

    // Mended there, the range is read and its fields stay, with the focus in them.
    const to = within(screen.getByRole("group", { name: "Document dates" })).getByLabelText("To");
    to.focus();
    fireEvent.change(to, { target: { value: "2026-04-01" } });
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    expect(api.listKnowledge.mock.calls.at(-1)?.[1]).toMatchObject({
      until: new Date(2026, 3, 1, 23, 59, 59, 999).toISOString(),
    });
    expect(screen.getByRole("group", { name: "Document dates" })).toContainElement(to);
    expect(to).toHaveFocus();
  });

  // A server a release behind names `order` among the inputs it ignored and lists by upload:
  // the sort goes back to the order the rows are in, and the page says why.
  it("goes back to Latest upload when the server ignores the order", async () => {
    api.listKnowledge.mockImplementation(async (_id: unknown, opts: { order?: string }) => ({
      rows: ROWS,
      next_cursor: null,
      ...(opts.order === "recent" ? { ignored_args: ["order"] } : {}),
    }));
    render(
      <>
        <Documents />
        <ToastViewport />
      </>,
    );
    await screen.findByText("Refund escalation");
    await pickSort("source");
    expect(await screen.findByText("Newest at the source is not available on this deployment yet.")).toBeVisible();
    await waitFor(() =>
      expect(screen.getAllByRole("button", { name: "Sort documents" })[0]).toHaveTextContent("Latest upload"),
    );
    expect(api.listKnowledge.mock.calls.at(-1)?.[1]).toMatchObject({ order: "ingested" });
  });

  // A replica that does not know the order refuses the cursor of a list by date: the list
  // of one place starts again from its first page, in the same order, and says so.
  it("reads the list by date again from the top when Load more is refused", async () => {
    const bySource = [doc({ source_uri: "docs/early-upload.md", title: "Changed last week" })];
    api.listKnowledge.mockImplementation(async (_id: unknown, opts: { order?: string; cursor?: string }) => {
      if (opts.order !== "recent") return { rows: ROWS, next_cursor: null };
      if (opts.cursor)
        throw new ApiError({ status: 422, code: "VALIDATION_FAILED", message: "cursor is not one this op issued" });
      return { rows: bySource, next_cursor: "s-2" };
    });
    render(
      <>
        <Documents />
        <ToastViewport />
      </>,
    );
    await screen.findByText("Refund escalation");
    await pickSort("source");
    await screen.findByText("Changed last week");
    const firstPages = () =>
      api.listKnowledge.mock.calls.filter(([, o]) => o.order === "recent" && o.cursor === undefined).length;
    expect(firstPages()).toBe(1);

    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(
      await screen.findByText(
        "The list was read again from the top: the server that answered could not go on from there",
      ),
    ).toBeVisible();
    await waitFor(() => expect(firstPages()).toBe(2));
    const last = api.listKnowledge.mock.calls.at(-1)?.[1];
    expect(last).toMatchObject({ order: "recent" });
    expect(last.cursor).toBeUndefined();
    expect(shownTitles()).toEqual(["Changed last week"]);
  });

  // The reload after a delete is dropped when the namespace changes while it is in flight,
  // so the old namespace's documents never draw under the new one.
  it("drops a reload after a delete that lands once the namespace has changed", async () => {
    let finishOld: (v: unknown) => void = () => {};
    let teamReads = 0;
    api.listKnowledge.mockImplementation(async (id: { namespace: string }) => {
      if (id.namespace === "other") return { rows: [doc({ source_uri: "docs/other.md", title: "Other doc" })] };
      teamReads += 1;
      if (teamReads === 1) return { rows: ROWS, next_cursor: null };
      return new Promise((resolve) => {
        finishOld = resolve;
      });
    });
    render(<Documents />);
    await screen.findByText("Refund escalation");
    await userEvent.click(screen.getByRole("button", { name: "Actions for Refund escalation" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Delete" }));
    await waitFor(() => expect(teamReads).toBe(2));
    act(() => useStore.setState({ identity: { org: "acme", namespace: "other", agent: "loom-ui" } }));
    expect(await screen.findByText("Other doc")).toBeInTheDocument();
    await act(async () => finishOld({ rows: ROWS, next_cursor: null }));
    expect(screen.queryByText("Refund escalation")).toBeNull();
    expect(screen.getByText("Other doc")).toBeInTheDocument();
  });
});
