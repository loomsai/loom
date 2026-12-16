// The bulk expire dialog: what a preview sends and shows, when the write is offered, what
// the write sends, and what the dialog says of the server's answer or refusal. The dialog
// runs on the real client over a fake `fetch`, so a test reads the body the server would
// receive.
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryApplyResult, MemoryApplyRow } from "../api";
import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { BulkExpireDialog } from "./BulkExpireDialog";

const WAIT = { timeout: 5000 };
const LEFT_OUT = "Pinned and verified memories are left out and not counted.";

// 2^53 + 1: a version a JSON number rounds, so it travels as text.
const VERSION = "9007199254740993";

const row = (memory_key: string, status: MemoryApplyRow["status"] = "would_apply", over = {}): MemoryApplyRow => ({
  memory_key,
  status,
  version_text: VERSION,
  detail: "",
  pinned: false,
  verified: false,
  has_files: false,
  ...over,
});

const answerOf = (rows: MemoryApplyRow[], over: Partial<MemoryApplyResult> = {}): MemoryApplyResult => {
  const count = (status: MemoryApplyRow["status"]) => rows.filter((r) => r.status === status).length;
  return {
    dry_run: true,
    matched: rows.length,
    applied: count("applied"),
    would_apply: count("would_apply"),
    refused: count("refused"),
    noop: count("noop"),
    failed: count("failed"),
    truncated: false,
    protected: {
      pinned: rows.filter((r) => r.pinned).length,
      verified: rows.filter((r) => r.verified).length,
      has_files: rows.filter((r) => r.has_files).length,
    },
    rows,
    ...over,
  };
};

const PREVIEW = answerOf([
  row("notes/a"),
  row("notes/b", "would_apply", { has_files: true }),
  row("notes/c", "refused", { detail: "locked read_only: audit hold" }),
  row("notes/d", "noop"),
]);

interface Sent {
  org: string;
  namespace: string;
  agent: string;
  /** A preview names a filter and a write names rows. */
  target: { filter: Record<string, unknown>; rows?: unknown };
  dry_run: boolean;
  [field: string]: unknown;
}

// What the server answers each call with, in order; the last one answers every later call.
let answers: Array<(body: Sent) => Response | Promise<Response>>;
const ok = (body: MemoryApplyResult) => () => Response.json(body);
const refuse = (status: number, detail: unknown) => () => Response.json({ detail }, { status });
const fetchMock = vi.fn(async (path: string, init: { body: string }) => {
  if (path !== "/v1/memory.apply") throw new Error(`unexpected call: ${path}`);
  const next = answers.length > 1 ? answers.shift() : answers[0];
  if (!next) throw new Error("no answer set");
  return next(JSON.parse(init.body) as Sent);
});
/** The bodies sent, without the label the client puts on every call. */
const sent = () =>
  fetchMock.mock.calls.map(([, init]) => {
    const { consumer: _label, ...body } = JSON.parse(init.body) as Sent;
    return body as Sent;
  });

const onClose = vi.fn();
const onExpired = vi.fn();

function open(agent = "bot", agents = ["bot", "planner"]) {
  render(
    <BulkExpireDialog
      identity={{ org: "acme", namespace: "team" }}
      agents={agents}
      agent={agent}
      onClose={onClose}
      onExpired={onExpired}
    />,
  );
  return screen.getByRole("dialog", { name: "Expire by filter" });
}

const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const previewButton = () => screen.getByRole("button", { name: "Preview" });
const box = (name: string) => screen.getByRole("checkbox", { name });
/** A filled form: the tag `old` and a reason. */
function fill() {
  type("Tag", "old");
  type("Reason", "old notes");
}
async function preview() {
  await userEvent.click(previewButton());
  return screen.findByRole("table", { name: "Memories the filter selects" }, WAIT);
}
const HEADS = ["Key", "Marks", "Result"];
/** The cells of the row that lists `key`. Click UI repeats the column's header inside each
 *  cell for its phone layout; read past it. */
const cellsOf = (table: HTMLElement, key: string) =>
  within(within(table).getByText(key).closest("tr") as HTMLElement)
    .getAllByRole("cell")
    .map((c, i) => (c.textContent ?? "").replace(HEADS[i], ""));
const writeButton = () => screen.queryByRole("button", { name: /^Expire \d/ });
/** Picks an item of a Click UI Select: its options open in a popover dialog, the last one open. */
async function pick(label: string, option: string) {
  await userEvent.click(screen.getByLabelText(label));
  const options = (await screen.findAllByRole("dialog", undefined, WAIT)).at(-1) as HTMLElement;
  await userEvent.click(await within(options).findByText(option, undefined, WAIT));
}

describe("BulkExpireDialog", () => {
  beforeEach(() => {
    answers = [ok(PREVIEW)];
    vi.stubGlobal("fetch", fetchMock);
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    vi.unstubAllGlobals();
  });

  // Fails when a box starts unticked, a ticked box sends nothing, the file-rules box sends
  // its predicate, or the request names a user, a session or every agent.
  it("the two leave-out boxes are ticked and send pinned false and verified false", async () => {
    open();
    expect(box("Leave out pinned")).toBeChecked();
    expect(box("Leave out verified")).toBeChecked();
    expect(box("Leave out memories with file rules")).not.toBeChecked();
    fill();
    await preview();
    expect(sent()).toEqual([
      {
        org: "acme",
        namespace: "team",
        agent: "bot",
        target: { filter: { tags_all: ["old"], pinned: false, verified: false } },
        action: "expire",
        expire: { ttl_seconds: 86_400 },
        reason: "old notes",
        limit: 1000,
        dry_run: true,
      },
    ]);
  });

  // Fails when the choice is left out of the preview or the write, when its line names
  // another item's effect, or when the hint under Expire in promises a removal.
  it("a chosen At expiry is sent with the preview and the write, and its line says what it does", async () => {
    open();
    fill();
    expect(screen.getByLabelText("Expire in")).toHaveAccessibleDescription(
      "An expired memory is hidden from reads. Until it expires, the expiry can be cleared.",
    );
    expect(screen.getByLabelText("At expiry")).toHaveTextContent("As set on each memory");
    expect(screen.getByLabelText("At expiry")).toHaveAccessibleDescription(
      "Each memory does what it is already set to do when it expires. One with nothing set is removed, with the usual restore window.",
    );
    await pick("At expiry", "Remove its text");
    expect(screen.getByLabelText("At expiry")).toHaveAccessibleDescription(
      "The memory's text is replaced by a marker and it leaves search. Its key, tags and dates stay.",
    );
    await preview();
    await userEvent.click(writeButton() as HTMLElement);
    await screen.findByRole("button", { name: "Done" }, WAIT);
    const expire = { ttl_seconds: 86_400, on_expire: "anonymize" };
    expect(sent().map((body) => [body.expire, body.dry_run])).toEqual([
      [expire, true],
      [expire, false],
    ]);
  });

  // Fails when the write stays offered for what was previewed under another choice.
  it("a changed At expiry clears the preview and the write", async () => {
    open();
    fill();
    await preview();
    expect(writeButton()).toBeInTheDocument();
    await pick("At expiry", "Remove");
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
    expect(screen.queryByText(/match:/)).not.toBeInTheDocument();
    expect(writeButton()).not.toBeInTheDocument();
    await preview();
    expect(sent().map((body) => body.expire)).toEqual([
      { ttl_seconds: 86_400 },
      { ttl_seconds: 86_400, on_expire: "tombstone" },
    ]);
  });

  // Fails when the date is sent as local time, the field does not say which day's start it
  // cuts at, or the prefix goes under another name.
  it("a key prefix and a date are sent, the date as the start of that day in UTC", async () => {
    open();
    expect(screen.getByLabelText("Created before")).toHaveAccessibleDescription(
      "Selects memories created before the start of this day in UTC.",
    );
    type("Key prefix", "notes/");
    type("Created before", "2026-03-01");
    type("Reason", "old notes");
    await preview();
    expect(sent()[0].target.filter).toEqual({
      key_prefix: "notes/",
      created_before: "2026-03-01T00:00:00Z",
      pinned: false,
      verified: false,
    });
  });

  // Fails when a total is missing, a mark has no badge, or an outcome is not worded.
  it("the preview shows the totals and a badge on each protected row", async () => {
    open();
    fill();
    const table = await preview();
    expect(screen.getByText("4 match: 0 pinned, 0 verified, 1 with file rules")).toBeInTheDocument();
    expect(screen.getByText(LEFT_OUT)).toBeInTheDocument();
    expect(cellsOf(table, "notes/a")).toEqual(["notes/a", "", "Will expire"]);
    expect(cellsOf(table, "notes/b")).toEqual(["notes/b", "File rules", "Will expire"]);
    expect(cellsOf(table, "notes/c")).toEqual(["notes/c", "", "Refused: locked read_only: audit hold"]);
    expect(cellsOf(table, "notes/d")).toEqual(["notes/d", "", "Unchanged"]);
    expect(writeButton()).toHaveTextContent("Expire 2 memories");
  });

  // Fails when a box changed under a preview waits for a second press, or keeps its predicate.
  it("unticking a box previews again and lists the pinned rows", async () => {
    answers = [
      ok(PREVIEW),
      ok(answerOf([...PREVIEW.rows, row("notes/e", "would_apply", { pinned: true, verified: true })])),
    ];
    open();
    fill();
    await preview();
    await userEvent.click(box("Leave out pinned"));
    const table = await screen.findByRole("table", {}, WAIT);
    await waitFor(() => expect(cellsOf(table, "notes/e")).toEqual(["notes/e", "PinnedVerified", "Will expire"]), WAIT);
    expect(sent()).toHaveLength(2);
    expect(sent()[1].target.filter).toEqual({ tags_all: ["old"], verified: false });
    expect(screen.getByText("5 match: 1 pinned, 1 verified, 1 with file rules")).toBeInTheDocument();
    expect(screen.getByText("Verified memories are left out and not counted.")).toBeInTheDocument();
    expect(writeButton()).toHaveTextContent("Expire 3 memories");
  });

  // Fails when a box can change the request while its preview is read: a second preview
  // would be in flight, and the older answer could land last.
  it("the boxes are not editable while a preview is read", async () => {
    let answer: (response: Response) => void = () => {};
    answers = [() => new Promise<Response>((resolve) => (answer = resolve))];
    open();
    fill();
    await userEvent.click(previewButton());
    const boxes = ["Leave out pinned", "Leave out verified", "Leave out memories with file rules"];
    await waitFor(() => expect(sent()).toHaveLength(1), WAIT);
    for (const name of boxes) expect(box(name)).toBeDisabled();
    await userEvent.click(box("Leave out pinned"));
    expect(box("Leave out pinned")).toBeChecked();
    expect(sent()).toHaveLength(1);
    answer(Response.json(PREVIEW));
    await screen.findByRole("table", { name: "Memories the filter selects" }, WAIT);
    for (const name of boxes) expect(box(name)).toBeEnabled();
  });

  // Fails when Preview sends a request the server refuses for want of a field.
  it("no selecting field disables Preview and says why", async () => {
    open("");
    expect(previewButton()).toHaveAttribute("aria-disabled", "true");
    expect(previewButton()).toHaveAccessibleDescription("Enter the agent whose memories to expire.");
    type("Agent", "bot");
    type("Reason", "old notes");
    expect(previewButton()).toHaveAccessibleDescription("A filter needs a tag, a type, a key prefix or a date.");
    await userEvent.click(previewButton());
    type("Tag", "old");
    type("Reason", " ");
    expect(previewButton()).toHaveAccessibleDescription("Enter a reason.");
    await userEvent.click(previewButton());
    expect(fetchMock).not.toHaveBeenCalled();
    type("Reason", "old notes");
    expect(previewButton()).not.toHaveAttribute("aria-disabled");
  });

  // Fails when the write stays offered for a request that was never previewed.
  it("a changed field clears the preview and the write", async () => {
    open();
    fill();
    await preview();
    expect(writeButton()).toBeInTheDocument();
    type("Tag", "older");
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
    expect(screen.queryByText(/match:/)).not.toBeInTheDocument();
    expect(writeButton()).not.toBeInTheDocument();
  });

  // Fails when a person can expire a set they were shown only the first 1,000 of.
  it("a truncated preview says to narrow the filter and disables the write", async () => {
    answers = [ok({ ...PREVIEW, truncated: true })];
    open();
    fill();
    await preview();
    expect(screen.getByRole("status")).toHaveTextContent("More than 1,000 match; narrow the filter.");
    const write = writeButton() as HTMLElement;
    expect(write).toHaveAttribute("aria-disabled", "true");
    expect(write).toHaveAccessibleDescription("More than 1,000 match; narrow the filter.");
    await userEvent.click(write);
    expect(sent()).toHaveLength(1);
  });

  // Fails when the write is offered where every match is refused or unchanged, or where
  // nothing matches.
  it("a preview with nothing to expire offers no write", async () => {
    answers = [ok(answerOf([row("notes/c", "refused", { detail: "locked read_only: audit hold" })])), ok(answerOf([]))];
    open();
    fill();
    await preview();
    expect(writeButton()).toHaveAttribute("aria-disabled", "true");
    expect(writeButton()).toHaveAccessibleDescription("Every match is refused or unchanged.");
    type("Tag", "none");
    await userEvent.click(previewButton());
    expect(await screen.findByText("No memory matches.", {}, WAIT)).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
    expect(writeButton()).not.toBeInTheDocument();
  });

  // Fails when the write selects by the filter again, names a row the preview refused or
  // left unchanged, sends a version as a number or a row cap, changes the action, the expiry
  // or the reason, shows the preview's rows as the result, or leaves the list unread.
  it("Expire sends the previewed rows with their versions as text and shows each row's result", async () => {
    answers = [
      ok(
        answerOf([
          row("notes/a"),
          row("notes/b", "would_apply", { has_files: true, version_text: "9007199254740995" }),
          row("notes/c", "refused", { detail: "locked read_only: audit hold" }),
          row("notes/d", "noop"),
        ]),
      ),
      ok(
        answerOf(
          [
            row("notes/a", "applied", { version_text: "9007199254740997" }),
            row("notes/b", "failed", { has_files: true, detail: "OVERLOADED: try again" }),
          ],
          { dry_run: false },
        ),
      ),
    ];
    open();
    fill();
    await preview();
    await userEvent.click(writeButton() as HTMLElement);
    expect(await screen.findByText("1 set to expire, 0 refused, 0 unchanged, 1 failed", {}, WAIT)).toBeInTheDocument();
    expect(sent()).toHaveLength(2);
    const { target: _filter, limit: _cap, dry_run: _dry, ...stated } = sent()[0];
    expect(sent()[1]).toEqual({
      ...stated,
      target: {
        rows: [
          { memory_key: "notes/a", version: VERSION },
          { memory_key: "notes/b", version: "9007199254740995" },
        ],
      },
      dry_run: false,
    });
    // The versions leave as text: the body's own characters, not a parsed number.
    const written = fetchMock.mock.calls[1][1].body;
    expect(written).toContain(`"version":"${VERSION}"`);
    const table = screen.getByRole("table");
    expect(cellsOf(table, "notes/a")).toEqual(["notes/a", "", "Set to expire"]);
    expect(cellsOf(table, "notes/b")).toEqual(["notes/b", "File rules", "Failed: OVERLOADED: try again"]);
    // The answer lists the rows that were sent, and only them.
    expect(within(table).queryByText("notes/c")).not.toBeInTheDocument();
    expect(within(table).queryByText("notes/d")).not.toBeInTheDocument();
    expect(onExpired).toHaveBeenCalledTimes(1);
    // Done is the only action left, and the form is gone.
    const dialog = screen.getByRole("dialog");
    expect(
      within(dialog)
        .getAllByRole("button")
        .filter((b) => !b.hasAttribute("data-modal-close"))
        .map((b) => b.textContent),
    ).toEqual(["Done"]);
    expect(screen.queryByLabelText("Tag")).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  // Fails when a row the server refused reads as expired, loses the server's reason or its
  // mark, or is told apart from any other refusal by words the dialog made up.
  it("a row changed since the preview is listed as refused", async () => {
    const changed = "PRECONDITION_FAILED: the row changed since the preview";
    const gone = "NOT_FOUND: no live memory of this key under this identity";
    answers = [
      ok(answerOf([row("notes/a"), row("notes/b"), row("notes/e")])),
      ok(
        answerOf(
          [
            row("notes/a", "applied"),
            row("notes/b", "refused", { pinned: true, detail: changed }),
            row("notes/e", "refused", { version_text: "", detail: gone }),
          ],
          { dry_run: false, matched: 2 },
        ),
      ),
    ];
    open();
    fill();
    await preview();
    await userEvent.click(writeButton() as HTMLElement);
    expect(await screen.findByText("1 set to expire, 2 refused, 0 unchanged, 0 failed", {}, WAIT)).toBeInTheDocument();
    const table = screen.getByRole("table");
    expect(cellsOf(table, "notes/a").at(-1)).toBe("Set to expire");
    expect(cellsOf(table, "notes/b")).toEqual(["notes/b", "Pinned", `Refused: ${changed}`]);
    expect(cellsOf(table, "notes/e").at(-1)).toBe(`Refused: ${gone}`);
    expect(screen.queryByText("No longer matched")).not.toBeInTheDocument();
    expect(screen.queryByText("Not in the preview")).not.toBeInTheDocument();
  });

  // Fails when the write is offered for a preview of a server one release behind, whose
  // rows carry no version to name them by, or when a click on it sends a request.
  it("a preview without versions cannot be applied", async () => {
    const rows: MemoryApplyRow[] = [
      { memory_key: "notes/a", status: "would_apply", detail: "" },
      { memory_key: "notes/b", status: "would_apply", detail: "", version_text: "" },
    ];
    answers = [ok(answerOf(rows))];
    open();
    fill();
    const table = await preview();
    expect(cellsOf(table, "notes/a").at(-1)).toBe("Will expire");
    const write = writeButton() as HTMLElement;
    expect(write).toHaveAttribute("aria-disabled", "true");
    expect(write).toHaveAccessibleDescription("This server cannot apply a reviewed preview yet.");
    await userEvent.click(write);
    expect(sent()).toHaveLength(1);
    expect(onExpired).not.toHaveBeenCalled();
  });

  // Fails when a server one release behind reads as a namespace with no protected rows.
  it("a server without protected totals says so", async () => {
    const rows: MemoryApplyRow[] = [
      { memory_key: "notes/a", status: "would_apply", detail: "" },
      { memory_key: "notes/b", status: "would_apply", detail: "" },
    ];
    answers = [ok({ ...answerOf(rows), protected: undefined })];
    open();
    fill();
    await userEvent.click(box("Leave out pinned"));
    await userEvent.click(box("Leave out verified"));
    const table = await preview();
    expect(sent()[0].target.filter).toEqual({ tags_all: ["old"] });
    expect(screen.getByText("2 match; this server does not mark protected rows")).toBeInTheDocument();
    expect(screen.queryByText(/left out/)).not.toBeInTheDocument();
    expect(cellsOf(table, "notes/a")).toEqual(["notes/a", "", "Will expire"]);
  });

  // Fails when a refusal is swallowed, empties the form, drops a ticked box to pass, or
  // leaves a write on offer.
  it("a refused or failed preview shows the server's reason, keeps the form and writes nothing", async () => {
    const invalid = (loc: string[], msg: string) =>
      refuse(422, { code: "VALIDATION_FAILED", message: "Input validation failed", errors: [{ loc, msg }] });
    answers = [
      // A server that does not know the predicate a ticked box sends.
      invalid(["target", "filter", "pinned"], "Extra inputs are not permitted"),
      invalid(["reason"], "String should have at most 512 characters"),
      refuse(403, { code: "AUTH_INSUFFICIENT", message: "writer on team is required" }),
      () => Promise.reject(new TypeError("Failed to fetch")),
    ];
    open();
    fill();
    await userEvent.click(previewButton());
    const alert = await screen.findByRole("alert", {}, WAIT);
    expect(alert).toHaveTextContent("target.filter.pinned: Extra inputs are not permitted");
    expect(screen.getByLabelText("Tag")).toHaveValue("old");
    expect(screen.getByLabelText("Reason")).toHaveValue("old notes");
    expect(box("Leave out pinned")).toBeChecked();
    expect(writeButton()).not.toBeInTheDocument();

    // A refusal that names a field is said on that field.
    await userEvent.click(previewButton());
    await waitFor(() => expect(screen.getByLabelText("Reason")).toBeInvalid(), WAIT);
    expect(screen.getByLabelText("Reason")).toHaveAccessibleDescription("String should have at most 512 characters.");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    await userEvent.click(previewButton());
    expect(await screen.findByRole("alert", {}, WAIT)).toHaveTextContent("writer on team is required");
    expect(screen.getByLabelText("Reason")).toBeValid();

    await userEvent.click(previewButton());
    // A preview writes nothing, so its failure never says that work may have been saved.
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/^Lost connection to Loom\.$/), WAIT);
    expect(sent()).toHaveLength(4);
    expect(sent().every((body) => body.dry_run === true && body.target.filter.pinned === false)).toBe(true);
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
    expect(onExpired).not.toHaveBeenCalled();
  });

  // Fails when a failed write reads as done, takes the preview away, or a refusal of the
  // write loses the input the server named.
  it("a write that fails shows the error and leaves the preview in place", async () => {
    answers = [
      ok(PREVIEW),
      refuse(503, { code: "BACKEND_UNAVAILABLE", message: "the store did not answer" }),
      // A server one release behind answers the write: it does not know `target.rows`.
      refuse(422, {
        code: "VALIDATION_FAILED",
        message: "Input validation failed",
        errors: [{ loc: ["target", "rows"], msg: "Extra inputs are not permitted" }],
      }),
    ];
    open();
    fill();
    const table = await preview();
    await userEvent.click(writeButton() as HTMLElement);
    expect(await screen.findByRole("alert", {}, WAIT)).toHaveTextContent("the store did not answer");
    expect(cellsOf(table, "notes/a").at(-1)).toBe("Will expire");
    expect(screen.getByText("4 match: 0 pinned, 0 verified, 1 with file rules")).toBeInTheDocument();
    expect(writeButton()).toHaveTextContent("Expire 2 memories");
    expect(screen.queryByRole("button", { name: "Done" })).not.toBeInTheDocument();
    expect(screen.getByLabelText("Tag")).toHaveValue("old");

    await userEvent.click(writeButton() as HTMLElement);
    await waitFor(
      () => expect(screen.getByRole("alert")).toHaveTextContent("target.rows: Extra inputs are not permitted"),
      WAIT,
    );
    expect(sent().map((body) => body.dry_run)).toEqual([true, false, false]);
    expect(cellsOf(table, "notes/a").at(-1)).toBe("Will expire");
    expect(writeButton()).toHaveTextContent("Expire 2 memories");
  });

  // Fails when the dialog draws every row of the largest answer the server gives.
  it("a preview of 1,000 rows renders the first 100 and the totals", async () => {
    const rows = Array.from({ length: 1000 }, (_, i) => row(`notes/${i}`, "would_apply", { pinned: i % 2 === 0 }));
    answers = [ok(answerOf(rows))];
    open();
    fill();
    await userEvent.click(box("Leave out pinned"));
    const table = await preview();
    const drawn = () => within(table).getAllByRole("row").length - 1;
    expect(drawn()).toBe(100);
    expect(screen.getByText("1,000 match: 500 pinned, 0 verified, 0 with file rules")).toBeInTheDocument();
    expect(writeButton()).toHaveTextContent("Expire 1,000 memories");
    await userEvent.click(screen.getByRole("button", { name: "Show 50 more" }));
    expect(drawn()).toBe(150);
  });
});
