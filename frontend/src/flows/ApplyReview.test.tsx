// The review of a bulk change of the rows ticked on the Memories page (a delete, an
// expiry, a label, a lock or a lowered confidence): what the preview sends for each writer
// and shows, which rows the write names and under which key, and what the dialog says of
// each answer, refusal and failure. The dialog runs on the real client over a fake
// `fetch`, so a test reads the body and the headers the server would receive.
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryApplyResult, MemoryApplyRow } from "../api";
import { axeViolations } from "../test/axe";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { ApplyReview, type ReviewRow, type ReviewWriter } from "./ApplyReview";
import type { ApplyAction } from "./ApplyRowsTable";

const WAIT = { timeout: 5000 };
// 2^53 + 1: a version a JSON number rounds, so it travels as text.
const VERSION = "9007199254740993";
const ROLE = "Needs writer on team. You are a viewer.";
const LISTED_BEFORE = "Refused: Changed since it was listed. Close the review, read it and tick it again.";

const writer = (agent: string, user_id = "-", session_id = "-"): ReviewWriter => ({
  namespace: "team",
  agent,
  user_id,
  session_id,
});
const BOT = writer("bot");
const PLANNER = writer("planner", "u1");
const BOT_S2 = writer("bot", "-", "s2");
const pick = (memory_key: string, by: ReviewWriter | null = BOT): ReviewRow => ({
  id: JSON.stringify([by, memory_key]),
  memory_key,
  writer: by,
});
/** Rows of three writers; two of them hold `notes/a`. */
const THREE = [pick("notes/a"), pick("notes/b"), pick("plans/c", PLANNER), pick("notes/a", BOT_S2)];

interface Sent {
  org: string;
  namespace: string;
  agent: string;
  user_id: string;
  session_id: string;
  target: { keys?: string[]; rows?: Array<{ memory_key: string; version: unknown }> };
  dry_run: boolean;
  [field: string]: unknown;
}

const row = (memory_key: string, status: MemoryApplyRow["status"], over: Partial<MemoryApplyRow> = {}) => ({
  memory_key,
  status,
  version_text: VERSION,
  detail: "",
  pinned: false,
  verified: false,
  has_files: false,
  ...over,
});
const answerOf = (rows: MemoryApplyRow[], dry_run: boolean): MemoryApplyResult => {
  const count = (status: MemoryApplyRow["status"]) => rows.filter((r) => r.status === status).length;
  return {
    dry_run,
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
  };
};

// What the server holds, by `<agent>/<key>`: how a preview answers a key (null: no live row
// under that writer) and how a write answers a row. A key not named would change, and does.
let previewed: Record<string, Partial<MemoryApplyRow> | null>;
let written: Record<string, Partial<MemoryApplyRow>>;
// What answers the nth call in place of the server above.
let script: Record<number, (body: Sent) => Response | Promise<Response>>;

function serve(body: Sent): Response {
  const of = (key: string) => `${body.agent}/${key}`;
  const rows = body.dry_run
    ? (body.target.keys ?? []).flatMap((key) => {
        const held = previewed[of(key)];
        return held === null ? [] : [row(key, "would_apply", held)];
      })
    : (body.target.rows ?? []).map((r) => row(r.memory_key, "applied", written[of(r.memory_key)]));
  return Response.json(answerOf(rows, body.dry_run));
}
const fetchMock = vi.fn(async (path: string, init: { body: string; headers?: HeadersInit }) => {
  if (path !== "/v1/memory.apply") throw new Error(`unexpected call: ${path}`);
  const body = JSON.parse(init.body) as Sent;
  return (script[fetchMock.mock.calls.length - 1] ?? serve)(body);
});
/** The calls sent: each body without the label the client puts on every call, and its key. */
const sent = () =>
  fetchMock.mock.calls.map(([, init]) => {
    const { consumer: _label, ...body } = JSON.parse(init.body) as Sent;
    return { body: body as Sent, key: new Headers(init.headers).get("Idempotency-Key") };
  });
const writes = () => sent().filter((call) => !call.body.dry_run);

const onClose = vi.fn();
const dialogOf = (action: ApplyAction, rows: ReviewRow[], unavailable: string | null = null) => (
  <ApplyReview
    identity={{ org: "acme", namespace: "team" }}
    action={action}
    rows={rows}
    unavailable={unavailable}
    onClose={onClose}
  />
);
const open = (rows: ReviewRow[] = THREE, action: ApplyAction = "delete") => render(dialogOf(action, rows));

const reason = (value: string) => fireEvent.change(screen.getByLabelText("Reason"), { target: { value } });
const previewButton = () => screen.getByRole("button", { name: /^Preview/ });
const writeButton = () => screen.queryByRole("button", { name: /^(Delete|Expire|Apply to) \d/ });
async function preview(why = "stale notes") {
  reason(why);
  await userEvent.click(previewButton());
  return screen.findByRole("table", { name: "Selected memories" }, WAIT);
}
async function write() {
  await userEvent.click(writeButton() as HTMLElement);
  return screen.findByRole("button", { name: "Done" }, WAIT);
}
const HEADS = ["Key", "Writer", "Marks", "Result"];
/** The heads of a table that draws a lowering's Confidence column. */
const CONFIDENCE_HEADS = ["Key", "Writer", "Marks", "Confidence", "Result"];
/** The cells of each row that lists `key`. Click UI repeats the column's header inside each
 *  cell for its phone layout; read past it. */
const cellsOf = (table: HTMLElement, key: string, heads = HEADS) =>
  within(table)
    .getAllByText(key)
    .map((cell) =>
      within(cell.closest("tr") as HTMLElement)
        .getAllByRole("cell")
        .map((c, i) => (c.textContent ?? "").replace(heads[i], "")),
    );
const headsOf = (table: HTMLElement) =>
  within(table)
    .getAllByRole("columnheader")
    .map((head) => head.textContent);
/** A radio of one of the change's choice groups. */
const choice = (group: string, option: string) =>
  within(screen.getByRole("radiogroup", { name: group })).getByRole("radio", { name: option });
const choose = (group: string, option: string) => userEvent.click(choice(group, option));
const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
/** Picks an item of a Click UI Select: its options open in a popover dialog, the last one open. */
async function select(label: string, option: string) {
  await userEvent.click(screen.getByLabelText(label));
  const options = (await screen.findAllByRole("dialog", undefined, WAIT)).at(-1) as HTMLElement;
  await userEvent.click(await within(options).findByText(option, undefined, WAIT));
}
/** Previews again the form as it stands. */
async function previewAgain() {
  await userEvent.click(previewButton());
  return screen.findByRole("table", { name: "Selected memories" }, WAIT);
}
const TAGS = "Tags (comma-separated)";
const unavailableWith = (button: HTMLElement | null, why: string | RegExp) => {
  expect(button).toHaveAttribute("aria-disabled", "true");
  expect(button).toHaveAccessibleDescription(why);
};

describe("ApplyReview", () => {
  beforeEach(() => {
    previewed = {};
    written = {};
    script = {};
    vi.stubGlobal("fetch", fetchMock);
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  // Fails when a call carries another writer's key, `dry_run: false` or an idempotency
  // key, or when a filter or a limit widens what the ticked rows select.
  it("previews the selected rows, one call a writer", async () => {
    open();
    expect(screen.getByRole("dialog", { name: "Delete 4 memories" })).toBeInTheDocument();
    expect(screen.getByText("Deleted memories can be restored for 14 days from Recently deleted.")).toBeVisible();
    await preview();
    const stated = { org: "acme", namespace: "team", action: "delete", reason: "stale notes", dry_run: true };
    expect(sent()).toEqual([
      {
        key: null,
        body: { ...stated, agent: "bot", user_id: "-", session_id: "-", target: { keys: ["notes/a", "notes/b"] } },
      },
      {
        key: null,
        body: { ...stated, agent: "planner", user_id: "u1", session_id: "-", target: { keys: ["plans/c"] } },
      },
      { key: null, body: { ...stated, agent: "bot", user_id: "-", session_id: "s2", target: { keys: ["notes/a"] } } },
    ]);
  });

  // Fails when a mark has no badge, a lock's words are lost, or a total is not the sum of
  // the writers' answers.
  it("shows the protected marks and the totals", async () => {
    previewed = {
      "bot/notes/a": { pinned: true },
      "bot/notes/b": { status: "refused", detail: "locked read_only: audit hold", verified: true },
      "planner/plans/c": { status: "noop", has_files: true },
    };
    open([pick("notes/a"), pick("notes/b"), pick("plans/c", PLANNER)]);
    const table = await preview();
    expect(screen.getByRole("status")).toHaveTextContent(
      "3 selected: 1 will be deleted, 1 refused, 1 unchanged, 0 not found; 1 pinned, 1 verified, 1 with file rules",
    );
    expect(cellsOf(table, "notes/a")).toEqual([["notes/a", "bot", "Pinned", "Will delete"]]);
    expect(cellsOf(table, "notes/b")).toEqual([
      ["notes/b", "bot", "Verified", "Refused: locked read_only: audit hold"],
    ]);
    expect(cellsOf(table, "plans/c")).toEqual([["plans/c", "planner · user u1", "File rules", "Unchanged"]]);
    expect(writeButton()).toHaveTextContent("Delete 1 memory");
  });

  // Fails when a row with no live row under its writer is dropped from the table, counted
  // as changeable, or sent in the write; a row that names no writer is in no call at all.
  it("lists a selected row the preview did not answer as not found", async () => {
    previewed = { "bot/notes/b": null };
    open([pick("notes/a"), pick("notes/b"), pick("loose/d", null)]);
    const table = await preview();
    expect(cellsOf(table, "notes/b")).toEqual([["notes/b", "bot", "", "Not found"]]);
    expect(cellsOf(table, "loose/d")).toEqual([["loose/d", "", "", "Not found"]]);
    expect(screen.getByRole("status")).toHaveTextContent(
      "3 selected: 1 will be deleted, 0 refused, 0 unchanged, 2 not found",
    );
    expect(sent().map((call) => call.body.target)).toEqual([{ keys: ["notes/a", "notes/b"] }]);
    await write();
    expect(writes().map((call) => call.body.target)).toEqual([{ rows: [{ memory_key: "notes/a", version: VERSION }] }]);
  });

  // Fails when a row of a namespace the caller cannot write is sent in a preview, whose
  // refusal would drop the other writers' answers, or when it is not counted as refused.
  it("lists a row the caller cannot write as refused, with why, and sends no call for it", async () => {
    const away = { ...pick("plans/x", null), refused: "Needs writer on other. You are a viewer." };
    open([pick("notes/a"), away]);
    const table = await preview();
    expect(cellsOf(table, "plans/x")).toEqual([
      ["plans/x", "", "", "Refused: Needs writer on other. You are a viewer."],
    ]);
    expect(screen.getByRole("status")).toHaveTextContent(
      "2 selected: 1 will be deleted, 1 refused, 0 unchanged, 0 not found",
    );
    await write();
    expect(sent().map((call) => [call.body.agent, call.body.target])).toEqual([
      ["bot", { keys: ["notes/a"] }],
      ["bot", { rows: [{ memory_key: "notes/a", version: VERSION }] }],
    ]);
    expect(cellsOf(table, "plans/x")[0].at(-1)).toBe("Refused: Needs writer on other. You are a viewer.");
  });

  // Fails when another namespace's refusal of the caller drops the previews of the other
  // writers, or when a row of that namespace is sent in a write.
  it("another namespace that refuses the caller answers for its own rows only", async () => {
    const away = { ...PLANNER, namespace: "other" };
    script[1] = () =>
      Response.json({ detail: { code: "AUTH_INSUFFICIENT", message: "needs writer on other" } }, { status: 403 });
    open([pick("notes/a"), pick("plans/c", away), pick("notes/a", BOT_S2)]);
    const table = await preview();
    expect(screen.queryByRole("alert")).toBeNull();
    const [key, by, , result] = cellsOf(table, "plans/c")[0];
    expect([key, by]).toEqual(["plans/c", "other · planner · user u1"]);
    expect(result).toMatch(/^Refused: .*needs writer on other/);
    expect(cellsOf(table, "notes/a").map((cells) => cells.at(-1))).toEqual(["Will delete", "Will delete"]);
    expect(screen.getByRole("status")).toHaveTextContent(
      "3 selected: 2 will be deleted, 1 refused, 0 unchanged, 0 not found",
    );
    expect(sent().map((call) => call.body.namespace)).toEqual(["team", "other", "team"]);
    await write();
    expect(writes().map((call) => [call.body.namespace, call.body.session_id])).toEqual([
      ["team", "-"],
      ["team", "s2"],
    ]);
    expect(cellsOf(table, "plans/c")[0].at(-1)).toMatch(/^Refused: .*needs writer on other/);
  });

  // Fails when a writer refused on its second call keeps the marks or the changeable rows
  // of its first call: its rows all read refused, so none is counted as pinned or written.
  it("a writer refused part way keeps nothing of its earlier answer", async () => {
    const away = { ...PLANNER, namespace: "other" };
    const theirs = Array.from({ length: 501 }, (_, i) => pick(`plans/${i}`, away));
    for (let i = 0; i < 500; i++) previewed[`planner/plans/${i}`] = { pinned: true };
    script[1] = () =>
      Response.json({ detail: { code: "AUTH_INSUFFICIENT", message: "needs writer on other" } }, { status: 403 });
    open([...theirs, pick("notes/a")]);
    await preview();
    expect(sent().map((call) => [call.body.namespace, call.body.target.keys?.length])).toEqual([
      ["other", 500],
      ["other", 1],
      ["team", 1],
    ]);
    expect(screen.getByRole("status")).toHaveTextContent(
      "502 selected: 1 will be deleted, 501 refused, 0 unchanged, 0 not found; 0 pinned, 0 verified, 0 with file rules",
    );
    await write();
    expect(writes().map((call) => [call.body.namespace, call.body.target.rows?.length])).toEqual([["team", 1]]);
  });

  // Fails when a version is sent as a number, when a refused or unchanged row is sent, or
  // when a limit, a filter or `keys` is.
  it("apply sends the rows it previewed with their versions as text", async () => {
    previewed = {
      "bot/notes/b": { status: "refused", detail: "locked no_delete: kept" },
      "planner/plans/c": { status: "noop" },
    };
    open();
    const table = await preview();
    await write();
    const stated = { org: "acme", namespace: "team", action: "delete", reason: "stale notes", dry_run: false };
    const rows = [{ memory_key: "notes/a", version: VERSION }];
    expect(writes().map((call) => call.body)).toEqual([
      { ...stated, agent: "bot", user_id: "-", session_id: "-", target: { rows } },
      { ...stated, agent: "bot", user_id: "-", session_id: "s2", target: { rows } },
    ]);
    expect(cellsOf(table, "notes/a").map((cells) => cells.at(-1))).toEqual(["Deleted", "Deleted"]);
    expect(cellsOf(table, "notes/b")[0].at(-1)).toBe("Refused: locked no_delete: kept");
    expect(cellsOf(table, "plans/c")[0].at(-1)).toBe("Unchanged");
    expect(screen.getByRole("status")).toHaveTextContent("2 deleted, 1 refused, 1 unchanged, 0 failed");
  });

  // Fails when a row whose preview answers another version than the one the page listed
  // is offered for the write: the person read the listed version.
  it("a row written since the page listed it is refused and sent in no write", async () => {
    open([
      { ...pick("notes/a"), listed: VERSION },
      { ...pick("notes/b"), listed: "41" },
      { ...pick("plans/c", PLANNER), listed: VERSION },
    ]);
    const table = await preview();
    expect(cellsOf(table, "notes/b")[0].at(-1)).toBe(LISTED_BEFORE);
    expect(screen.getByRole("status")).toHaveTextContent(
      "3 selected: 2 will be deleted, 1 refused, 0 unchanged, 0 not found",
    );
    expect(writeButton()).toHaveTextContent("Delete 2 memories");
    await write();
    expect(writes().map((call) => [call.body.agent, call.body.target.rows])).toEqual([
      ["bot", [{ memory_key: "notes/a", version: VERSION }]],
      ["planner", [{ memory_key: "plans/c", version: VERSION }]],
    ]);
    expect(cellsOf(table, "notes/b")[0].at(-1)).toBe(LISTED_BEFORE);
  });

  // Fails when Preview again takes a row written since the page listed it at the version
  // it has now, or keeps a row listed as changed since the preview out of the new review.
  it("preview again holds a row to the listed version unless the write found it changed", async () => {
    written = {
      "planner/plans/c": { status: "refused", detail: "PRECONDITION_FAILED: the memory changed since it was read" },
    };
    open([
      { ...pick("notes/a"), listed: VERSION },
      { ...pick("notes/b"), listed: "41" },
      { ...pick("plans/c", PLANNER), listed: VERSION },
    ]);
    await preview();
    await write();
    // What the write found: `plans/c` holds a later version.
    const later = "9007199254740995";
    previewed = { "planner/plans/c": { version_text: later } };
    written = {};
    await userEvent.click(screen.getByRole("button", { name: "Preview again" }));
    await waitFor(() => expect(writeButton()).toHaveTextContent("Delete 1 memory"), WAIT);
    const table = screen.getByRole("table", { name: "Selected memories" });
    expect(cellsOf(table, "notes/b")[0].at(-1)).toBe(LISTED_BEFORE);
    expect(cellsOf(table, "plans/c")[0].at(-1)).toBe("Will delete");
    await write();
    expect(writes().at(-1)?.body.target.rows).toEqual([{ memory_key: "plans/c", version: later }]);
  });

  // Fails when the expiry or the reason is not sent with the preview and the write.
  it("an expiry sends the time chosen and the reason", async () => {
    open([pick("notes/a")], "expire");
    expect(screen.getByRole("dialog", { name: "Expire 1 memory" })).toBeInTheDocument();
    const table = await preview("superseded");
    expect(cellsOf(table, "notes/a")[0].at(-1)).toBe("Will expire");
    await userEvent.click(screen.getByRole("button", { name: "Expire 1 memory" }));
    await screen.findByRole("button", { name: "Done" }, WAIT);
    expect(sent().map(({ body }) => [body.action, body.expire, body.reason, body.dry_run])).toEqual([
      ["expire", { ttl_seconds: 86_400 }, "superseded", true],
      ["expire", { ttl_seconds: 86_400 }, "superseded", false],
    ]);
    expect(cellsOf(table, "notes/a")[0].at(-1)).toBe("Set to expire");
    expect(screen.getByRole("status")).toHaveTextContent("1 set to expire, 0 refused, 0 unchanged, 0 failed");
  });

  // Fails when a preview carries a key, or two writes share one: the server refuses a key
  // sent with another body.
  it("each write carries its own key and the preview none", async () => {
    open();
    await preview();
    await write();
    const keys = sent().map((call) => call.key);
    expect(keys.slice(0, 3)).toEqual([null, null, null]);
    const made = keys.slice(3) as string[];
    expect(made).toHaveLength(3);
    const [of] = made[0].split(":");
    expect(of).toMatch(/^[0-9a-f]{32}$/);
    expect(made).toEqual([`${of}:0`, `${of}:1`, `${of}:2`]);
  });

  // Fails when a row written since the preview reads as a plain refusal, or when the
  // second preview asks again for a row the write changed, or takes a new reason.
  it("lists the rows refused as changed with preview again", async () => {
    written = {
      "bot/notes/b": { status: "refused", detail: "PRECONDITION_FAILED: the memory changed since it was read" },
    };
    open([pick("notes/a"), pick("notes/b"), pick("plans/c", PLANNER)]);
    await preview();
    await write();
    const changed = screen.getByRole("table", { name: "Changed since the preview" });
    expect(cellsOf(changed, "notes/b")[0].at(-1)).toBe(
      "Refused: PRECONDITION_FAILED: the memory changed since it was read",
    );
    expect(within(screen.getByRole("table", { name: "Selected memories" })).queryByText("notes/b")).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent("2 deleted, 1 refused, 0 unchanged, 0 failed");

    const before = sent().length;
    await userEvent.click(screen.getByRole("button", { name: "Preview again" }));
    await waitFor(() => expect(writeButton()).toHaveTextContent("Delete 1 memory"), WAIT);
    expect(screen.getByRole("dialog", { name: "Delete 1 memory" })).toBeInTheDocument();
    expect(
      sent()
        .slice(before)
        .map(({ body, key }) => [body.agent, body.target, body.reason, body.dry_run, key]),
    ).toEqual([["bot", { keys: ["notes/b"] }, "stale notes", true, null]]);
    // The new preview's write has a key of its own.
    await write();
    const keys = writes().map((call) => (call.key as string).split(":")[0]);
    expect(new Set(keys).size).toBe(2);
  });

  // Fails when a press while the calls run, or after they answered, sends a write again.
  it("a second click on a finished apply sends nothing", async () => {
    let release = () => {};
    script[1] = (body) =>
      new Promise<Response>((answer) => {
        release = () => answer(serve(body));
      });
    open([pick("notes/a")]);
    await preview();
    const button = writeButton() as HTMLElement;
    await userEvent.click(button);
    await waitFor(() => expect(writes()).toHaveLength(1));
    fireEvent.click(button);
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    await act(async () => release());
    const done = await screen.findByRole("button", { name: "Done" }, WAIT);
    expect(writeButton()).toBeNull();
    expect(screen.queryByRole("button", { name: /^Preview/ })).toBeNull();
    expect(writes()).toHaveLength(1);
    await userEvent.click(done);
    expect(onClose).toHaveBeenCalledExactlyOnceWith(true);
  });

  // Fails when rows read more than ten minutes ago can still be written.
  it("a preview older than ten minutes must be made again", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    open([pick("notes/a")]);
    reason("stale notes");
    fireEvent.click(previewButton());
    await screen.findByRole("table", { name: "Selected memories" }, WAIT);
    expect(writeButton()).not.toHaveAttribute("aria-disabled");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10 * 60_000);
    });
    unavailableWith(writeButton(), "This preview is more than ten minutes old.");
    fireEvent.click(writeButton() as HTMLElement);
    expect(writes()).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "Preview again" }));
    await waitFor(() => expect(writeButton()).not.toHaveAttribute("aria-disabled"), WAIT);
    expect(sent().map((call) => call.body.dry_run)).toEqual([true, true]);
  });

  // Fails when a role that cannot write here, at the open or from then on, can send a
  // preview or a write.
  it("a caller below writer cannot apply", async () => {
    const view = render(dialogOf("delete", [pick("notes/a")], ROLE));
    reason("stale notes");
    unavailableWith(previewButton(), ROLE);
    await userEvent.click(previewButton());
    expect(sent()).toHaveLength(0);

    view.rerender(dialogOf("delete", [pick("notes/a")]));
    await userEvent.click(previewButton());
    await screen.findByRole("table", { name: "Selected memories" }, WAIT);
    view.rerender(dialogOf("delete", [pick("notes/a")], ROLE));
    unavailableWith(writeButton(), ROLE);
    await userEvent.click(writeButton() as HTMLElement);
    expect(writes()).toHaveLength(0);
  });

  // Fails when a review of more writers than ten sends a preview.
  it("says to select rows of at most ten writers", async () => {
    open(Array.from({ length: 11 }, (_, i) => pick("notes/a", writer(`agent-${i}`))));
    expect(screen.getByRole("status")).toHaveTextContent("Select rows of at most ten writers.");
    reason("stale notes");
    unavailableWith(previewButton(), "Select rows of at most ten writers.");
    await userEvent.click(previewButton());
    expect(sent()).toHaveLength(0);
  });

  // Fails when a preview with no live row offers a write.
  it("says no row matches", async () => {
    previewed = { "bot/notes/a": null, "bot/notes/b": null };
    open([pick("notes/a"), pick("notes/b")]);
    reason("stale notes");
    await userEvent.click(previewButton());
    expect(await screen.findByText("No row matches.", {}, WAIT)).toBeInTheDocument();
    expect(writeButton()).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
  });

  // Fails when a write stays on offer for a reason that was not previewed.
  it("a changed reason clears the preview and the write", async () => {
    open([pick("notes/a")]);
    await preview();
    expect(writeButton()).not.toBeNull();
    reason("another reason");
    expect(writeButton()).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
    expect(previewButton()).toHaveTextContent("Preview");
    // No reason: nothing to preview.
    reason("  ");
    unavailableWith(previewButton(), "Enter a reason.");
    expect(screen.getByLabelText("Reason")).toHaveAccessibleDescription(/^A reason is needed\./);
  });

  // Fails when a server one release behind, whose rows carry no version, is sent a write.
  it("a preview without versions cannot be applied", async () => {
    previewed = { "bot/notes/a": { version_text: undefined } };
    open([pick("notes/a")]);
    await preview();
    unavailableWith(writeButton(), "This server cannot apply a reviewed preview yet.");
    await userEvent.click(writeButton() as HTMLElement);
    expect(writes()).toHaveLength(0);
  });

  // Fails when a refused preview loses the server's reason or what was typed.
  it("a refused preview shows the server's reason and keeps the form", async () => {
    script[0] = () =>
      Response.json({ detail: { code: "AUTH_INSUFFICIENT", message: "needs writer on team" } }, { status: 403 });
    open([pick("notes/a")]);
    reason("stale notes");
    await userEvent.click(previewButton());
    expect(await screen.findByRole("alert", {}, WAIT)).toHaveTextContent("needs writer on team");
    expect(screen.getByLabelText("Reason")).toHaveValue("stale notes");
    expect(writeButton()).toBeNull();
  });

  // Fails when the first writer's outcomes are lost, when the retry carries another key or
  // body, or when the third call is sent before the retry answers.
  it("keeps the outcomes of the writers already applied when one call fails, and retries with the same key", async () => {
    let release = () => {};
    // Calls 0 to 2 preview; 3 to 5 write. The second write is lost, and its retry held.
    script[4] = () => Promise.reject(new TypeError("Failed to fetch"));
    script[5] = (body) =>
      new Promise<Response>((answer) => {
        release = () => answer(serve(body));
      });
    open();
    const table = await preview();
    await userEvent.click(writeButton() as HTMLElement);
    const retry = await screen.findByRole("button", { name: "Retry" }, WAIT);
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(writes()).toHaveLength(2);
    expect(cellsOf(table, "notes/b")[0].at(-1)).toBe("Deleted");
    expect(cellsOf(table, "plans/c")[0].at(-1)).toBe("Will delete");
    expect(screen.queryByRole("button", { name: "Done" })).toBeNull();

    await userEvent.click(retry);
    await waitFor(() => expect(writes()).toHaveLength(3));
    // The retry is out: the third writer's call waits for it.
    expect(writes()[2]).toEqual(writes()[1]);
    expect(writes()[2].body.agent).toBe("planner");
    await act(async () => release());
    await screen.findByRole("button", { name: "Done" }, WAIT);
    expect(writes()).toHaveLength(4);
    expect(writes()[3].body.session_id).toBe("s2");
    expect(new Set(writes().map((call) => call.key)).size).toBe(3);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(cellsOf(table, "notes/a").map((cells) => cells.at(-1))).toEqual(["Deleted", "Deleted"]);
    expect(screen.getByRole("status")).toHaveTextContent("4 deleted, 0 refused, 0 unchanged, 0 failed");
  });

  // Fails when a large selection draws every row at once, loses a total, or sends more
  // keys in one preview than the server takes.
  it("a preview of 1,000 rows renders the first 100 and the totals", async () => {
    const rows = Array.from({ length: 1000 }, (_, i) => pick(`notes/${i}`));
    for (let i = 0; i < 1000; i += 2) previewed[`bot/notes/${i}`] = { pinned: true };
    open(rows);
    const table = await preview();
    expect(within(table).getAllByRole("row").length - 1).toBe(100);
    expect(screen.getByRole("status")).toHaveTextContent(
      "1,000 selected: 1,000 will be deleted, 0 refused, 0 unchanged, 0 not found; 500 pinned, 0 verified, 0 with file rules",
    );
    expect(sent().map((call) => call.body.target.keys?.length)).toEqual([500, 500]);
    expect(writeButton()).toHaveTextContent("Delete 1,000 memories");
    await userEvent.click(screen.getByRole("button", { name: "Show 50 more" }));
    expect(within(table).getAllByRole("row").length - 1).toBe(150);
  });
});

// The three changes the review offers as one choice, the Confidence column of a lowering,
// and what an expiry does at expiry.
describe("ApplyReview, a label, a lock or a lowered confidence", () => {
  beforeEach(() => {
    previewed = {};
    written = {};
    script = {};
    vi.stubGlobal("fetch", fetchMock);
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    vi.unstubAllGlobals();
  });
  const ONE = [pick("notes/a")];

  // Fails when the review opens on another change, a change is missing from the choice, the
  // title keeps the first change's words, or a form has a control axe cannot name.
  it("opens on Label, names the dialog after the choice and offers the three changes", async () => {
    open(THREE, "label");
    expect(screen.getByRole("dialog", { name: "Label 4 memories" })).toBeInTheDocument();
    const offered = within(screen.getByRole("radiogroup", { name: "Change" })).getAllByRole("radio");
    expect(offered.map((radio) => radio.getAttribute("aria-label"))).toEqual(["Label", "Lock", "Lower confidence"]);
    expect(choice("Change", "Label")).toBeChecked();
    expect(screen.queryByText(/^Deleted memories can be restored/)).toBeNull();
    expect(screen.queryByLabelText("Expire in")).toBeNull();
    expect(await axeViolations(document.body)).toEqual([]);

    await choose("Change", "Lock");
    expect(screen.getByRole("dialog", { name: "Lock 4 memories" })).toBeInTheDocument();
    await choose("Lasts", "For");
    expect(await axeViolations(document.body)).toEqual([]);

    await choose("Change", "Lower confidence");
    expect(screen.getByRole("dialog", { name: "Lower the confidence of 4 memories" })).toBeInTheDocument();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a tag keeps its spaces or repeats, the mode or the block is missing from a
  // preview or a write, a preview carries a key, or a write names keys or a number version.
  it("a label previews and applies with its tags and mode", async () => {
    open(THREE, "label");
    type(TAGS, " q3, stale ,q3,, ");
    const table = await preview("quarter close");
    const stated = {
      org: "acme",
      namespace: "team",
      action: "label",
      reason: "quarter close",
      label: { tags: ["q3", "stale"], mode: "add" },
    };
    const writers = [
      { agent: "bot", user_id: "-", session_id: "-" },
      { agent: "planner", user_id: "u1", session_id: "-" },
      { agent: "bot", user_id: "-", session_id: "s2" },
    ];
    const keys = [["notes/a", "notes/b"], ["plans/c"], ["notes/a"]];
    expect(sent()).toEqual(
      writers.map((by, i) => ({ key: null, body: { ...stated, ...by, target: { keys: keys[i] }, dry_run: true } })),
    );
    expect(cellsOf(table, "notes/b")).toEqual([["notes/b", "bot", "", "Will label"]]);
    expect(screen.getByRole("status")).toHaveTextContent(
      "4 selected: 4 will be labelled, 0 refused, 0 unchanged, 0 not found; 0 pinned, 0 verified, 0 with file rules",
    );
    expect(writeButton()).toHaveTextContent("Apply to 4 memories");
    await write();
    expect(writes()).toEqual(
      writers.map((by, i) => ({
        key: expect.stringMatching(new RegExp(`^[0-9a-f]{32}:${i}$`)),
        body: {
          ...stated,
          ...by,
          target: { rows: keys[i].map((memory_key) => ({ memory_key, version: VERSION })) },
          dry_run: false,
        },
      })),
    );
    expect(cellsOf(table, "notes/b")[0].at(-1)).toBe("Labelled");

    cleanup();
    fetchMock.mockClear();
    open(ONE, "label");
    type(TAGS, "q3, stale");
    expect(choice("Mode", "Replace all")).toHaveAccessibleDescription("Every tag on each memory is replaced.");
    await choose("Mode", "Replace all");
    await preview("quarter close");
    expect(sent()[0].body.label).toEqual({ tags: ["q3", "stale"], mode: "replace" });
  });

  // Fails when a lock that lasts until it is unlocked names a time, the chosen time or mode
  // is not the one sent, or the write sends another block than the preview.
  it("a lock sends its mode, and a time only when For is chosen", async () => {
    open(ONE, "label");
    await choose("Change", "Lock");
    expect(choice("Mode", "Read-only")).toBeChecked();
    expect(choice("Mode", "Read-only")).toHaveAccessibleDescription("No change and no delete.");
    expect(choice("Lasts", "Until unlocked")).toBeChecked();
    expect(screen.queryByLabelText("Lock for")).toBeNull();
    expect(screen.getByText("Only a namespace admin can unlock a memory.")).toBeVisible();
    expect(screen.getByLabelText("Reason")).toHaveAccessibleDescription(
      "A reason is needed. It is stored as each memory's lock reason.",
    );
    const table = await preview("audit hold");
    expect(cellsOf(table, "notes/a")[0].at(-1)).toBe("Will lock");
    expect(sent()[0].body.lock).toEqual({ mode: "read_only" });

    await choose("Mode", "No delete");
    expect(writeButton()).toBeNull();
    await choose("Lasts", "For");
    expect(screen.getByLabelText("Lock for")).toHaveTextContent("1 day");
    await select("Lock for", "1 week");
    await previewAgain();
    await write();
    const lock = { mode: "no_delete", ttl_seconds: 604_800 };
    expect(
      sent()
        .slice(1)
        .map(({ body }) => [body.action, body.lock, body.reason, body.dry_run]),
    ).toEqual([
      ["lock", lock, "audit hold", true],
      ["lock", lock, "audit hold", false],
    ]);
    expect(screen.getByRole("status")).toHaveTextContent(/^1 of 1 locked\.$/);
  });

  // Fails when a lowering is sent as a positive delta, the floor on screen is not the one
  // sent, or one kind's amount overwrites the other's.
  it("lower confidence sends a factor or a negative delta, and the floor shown", async () => {
    open(ONE, "label");
    await choose("Change", "Lower confidence");
    expect(choice("Confidence", "Multiply by")).toBeChecked();
    expect(screen.getByLabelText("Amount")).toHaveValue(0.5);
    expect(screen.getByLabelText("Amount")).toHaveAccessibleDescription("A number from 0.01 to 1.");
    expect(screen.getByLabelText("Not below")).toHaveValue(0.05);
    expect(screen.getByLabelText("Not below")).toHaveAccessibleDescription(
      "A number from 0 to 1. No memory ends below it.",
    );
    expect(screen.getByText("A memory with lower confidence ranks lower in search. It is not deleted.")).toBeVisible();
    const table = await preview("superseded");
    expect(cellsOf(table, "notes/a")[0].at(-1)).toBe("Will lower");
    expect(sent()[0].body.demote).toEqual({ confidence_factor: 0.5, floor: 0.05 });

    await choose("Confidence", "Subtract");
    expect(writeButton()).toBeNull();
    expect(screen.getByLabelText("Amount")).toHaveValue(0.1);
    type("Amount", "0.2");
    type("Not below", "0.1");
    await choose("Confidence", "Multiply by");
    expect(screen.getByLabelText("Amount")).toHaveValue(0.5);
    await choose("Confidence", "Subtract");
    expect(screen.getByLabelText("Amount")).toHaveValue(0.2);
    await previewAgain();
    await write();
    const demote = { confidence_delta: -0.2, floor: 0.1 };
    expect(
      sent()
        .slice(1)
        .map(({ body }) => [body.action, body.demote, body.dry_run]),
    ).toEqual([
      ["demote", demote, true],
      ["demote", demote, false],
    ]);
  });

  // Fails when Preview sends a label with no tag or a change with no reason, or when a
  // role that cannot write here is told to fill the form.
  it("Preview says what the change still needs and sends nothing", async () => {
    const view = render(dialogOf("label", ONE));
    reason("quarter close");
    unavailableWith(previewButton(), "Enter at least one tag.");
    await userEvent.click(previewButton());
    type(TAGS, "q3");
    reason("  ");
    unavailableWith(previewButton(), "Enter a reason.");
    await userEvent.click(previewButton());
    await choose("Change", "Lower confidence");
    reason("superseded");
    type("Amount", "1.5");
    unavailableWith(previewButton(), "Enter an amount from 0.01 to 1.");
    await userEvent.click(previewButton());
    expect(sent()).toHaveLength(0);

    // The role's reason comes first, whatever the form holds.
    view.rerender(dialogOf("label", ONE, ROLE));
    unavailableWith(previewButton(), ROLE);
    type("Amount", "0.5");
    unavailableWith(previewButton(), ROLE);
    await userEvent.click(previewButton());
    expect(sent()).toHaveLength(0);
  });

  // Fails when a write stays on offer for a change that was not previewed, or when the
  // fields of a change are emptied by a look at another.
  it("another choice clears the preview and keeps what was typed", async () => {
    open(ONE, "label");
    type(TAGS, "q3, stale");
    await choose("Mode", "Remove");
    await preview("quarter close");
    expect(writeButton()).not.toBeNull();
    await choose("Change", "Lock");
    expect(writeButton()).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
    expect(previewButton()).toHaveTextContent("Preview");
    expect(screen.getByLabelText("Reason")).toHaveValue("quarter close");
    await choose("Change", "Label");
    expect(screen.getByLabelText(TAGS)).toHaveValue("q3, stale");
    expect(choice("Mode", "Remove")).toBeChecked();
    expect(sent()).toHaveLength(1);
  });

  // Fails when a refusal loses the server's words, or when a write of no row is on offer.
  it("a refused row says why in the server's words, and with every row refused Apply is unavailable with why", async () => {
    previewed = { "bot/notes/a": { status: "refused", detail: "locked read_only: audit hold" } };
    open(ONE, "label");
    await choose("Change", "Lower confidence");
    const table = await preview("superseded");
    expect(cellsOf(table, "notes/a")).toEqual([["notes/a", "bot", "", "Refused: locked read_only: audit hold"]]);
    expect(writeButton()).toHaveTextContent("Apply to 0 memories");
    unavailableWith(writeButton(), "No selected memory can be changed.");
    await userEvent.click(writeButton() as HTMLElement);
    expect(writes()).toHaveLength(0);
  });

  // Fails when the summary counts a refused or an unchanged row as changed, draws a
  // sentence for a count of zero, or leaves the focus on a button that is gone.
  it("the summary says how many changed, how many did not and how many needed no change, and takes the focus", async () => {
    const three = [pick("notes/a"), pick("notes/b"), pick("plans/c", PLANNER)];
    written = {
      "bot/notes/b": { status: "refused", detail: "locked read_only: audit hold" },
      "planner/plans/c": { status: "noop" },
    };
    open(three, "label");
    type(TAGS, "q3");
    const table = await preview("quarter close");
    await write();
    expect(screen.getByRole("status")).toHaveTextContent(/^1 of 3 labelled\. 1 not labelled\. 1 needed no change\.$/);
    expect(cellsOf(table, "notes/a")[0].at(-1)).toBe("Labelled");
    expect(cellsOf(table, "notes/b")[0].at(-1)).toBe("Refused: locked read_only: audit hold");
    expect(cellsOf(table, "plans/c")[0].at(-1)).toBe("No change");
    expect(screen.getByRole("status")).toHaveFocus();
    // The fields left with the write.
    expect(screen.queryByRole("radiogroup")).toBeNull();
    expect(screen.queryByLabelText("Reason")).toBeNull();

    cleanup();
    written = {};
    open(three, "label");
    await choose("Change", "Lock");
    await preview("audit hold");
    await write();
    expect(screen.getByRole("status")).toHaveTextContent(/^3 of 3 locked\.$/);
    expect(screen.getByRole("status")).toHaveFocus();
  });

  // Fails when a row not found by the preview is left out of the rows not changed.
  it("the summary counts a row the preview did not answer as not changed", async () => {
    previewed = { "bot/notes/b": null };
    open([pick("notes/a"), pick("notes/b")], "label");
    type(TAGS, "q3");
    await preview("quarter close");
    await write();
    expect(screen.getByRole("status")).toHaveTextContent(/^1 of 2 labelled\. 1 not labelled\.$/);
  });

  // Fails when the two numbers are worked out in the browser, drawn for a row that carries
  // none, or lost when the write answers.
  it("the Confidence column shows before and after for the rows that carry them", async () => {
    const move = { confidence: 0.8, confidence_after: 0.4 };
    previewed = {
      "bot/notes/a": move,
      "bot/notes/b": { status: "refused", detail: "locked read_only: audit hold" },
      // Under the floor: the after-value is above the before-value, and is shown as sent.
      "planner/plans/c": { confidence: 0.02, confidence_after: 0.05 },
    };
    written = { "bot/notes/a": move, "planner/plans/c": { confidence: 0.02, confidence_after: 0.05 } };
    open([pick("notes/a"), pick("notes/b"), pick("plans/c", PLANNER)], "label");
    await choose("Change", "Lower confidence");
    const table = await preview("superseded");
    expect(headsOf(table)).toEqual(CONFIDENCE_HEADS);
    expect(cellsOf(table, "notes/a", CONFIDENCE_HEADS)).toEqual([["notes/a", "bot", "", "0.80 to 0.40", "Will lower"]]);
    expect(cellsOf(table, "notes/b", CONFIDENCE_HEADS)).toEqual([
      ["notes/b", "bot", "", "", "Refused: locked read_only: audit hold"],
    ]);
    expect(cellsOf(table, "plans/c", CONFIDENCE_HEADS)[0].slice(-2)).toEqual(["0.02 to 0.05", "Will lower"]);
    await write();
    expect(cellsOf(table, "notes/a", CONFIDENCE_HEADS)).toEqual([["notes/a", "bot", "", "0.80 to 0.40", "Lowered"]]);
  });

  // Fails when the column is drawn empty for a label, or for a lowering a server one
  // release behind answers without the two numbers.
  it("no Confidence column when no row carries the two numbers", async () => {
    open(ONE, "label");
    type(TAGS, "q3");
    expect(headsOf(await preview("quarter close"))).toEqual(HEADS);

    cleanup();
    // One number alone is no pair.
    previewed = { "bot/notes/a": { confidence: 0.8, confidence_after: null } };
    open([pick("notes/a"), pick("notes/b")], "label");
    await choose("Change", "Lower confidence");
    const table = await preview("superseded");
    expect(headsOf(table)).toEqual(HEADS);
    expect(cellsOf(table, "notes/b")).toEqual([["notes/b", "bot", "", "Will lower"]]);
  });

  // Fails when a row the dialog refuses keeps the confidence of the version it was not
  // listed at.
  it("a row changed since it was listed shows no confidence", async () => {
    previewed = { "bot/notes/a": { confidence: 0.8, confidence_after: 0.4 } };
    open([{ ...pick("notes/a"), listed: "41" }], "label");
    await choose("Change", "Lower confidence");
    const table = await preview("superseded");
    expect(headsOf(table)).toEqual(HEADS);
    expect(cellsOf(table, "notes/a")).toEqual([["notes/a", "bot", "", LISTED_BEFORE]]);
  });

  // Fails when a refused preview loses the server's reason or empties the change's fields.
  it("a refused preview keeps the change as typed", async () => {
    script[0] = () =>
      Response.json(
        {
          detail: {
            code: "VALIDATION_FAILED",
            message: "Input validation failed",
            errors: [{ loc: ["label", "tags", 0], msg: "String should have at most 64 characters" }],
          },
        },
        { status: 422 },
      );
    open(ONE, "label");
    type(TAGS, "q3, stale");
    await choose("Mode", "Replace all");
    reason("quarter close");
    await userEvent.click(previewButton());
    expect(await screen.findByRole("alert", {}, WAIT)).toHaveTextContent(
      "Not accepted: label.tags.0: String should have at most 64 characters.",
    );
    expect(screen.getByLabelText(TAGS)).toHaveValue("q3, stale");
    expect(choice("Mode", "Replace all")).toBeChecked();
    expect(screen.getByLabelText("Reason")).toHaveValue("quarter close");
    expect(writeButton()).toBeNull();
  });

  // Fails when a server one release behind, whose rows carry no version, is sent a change.
  it("a change previewed without versions cannot be applied", async () => {
    previewed = { "bot/notes/a": { version_text: undefined } };
    open(ONE, "label");
    await choose("Change", "Lock");
    await preview("audit hold");
    unavailableWith(writeButton(), "This server cannot apply a reviewed preview yet.");
    await userEvent.click(writeButton() as HTMLElement);
    expect(writes()).toHaveLength(0);
  });

  // Fails when the choice is left out of the preview or the write, when its line names
  // another item's effect, or when a write stays on offer for a choice that was not previewed.
  it("an expiry of the ticked rows sends what was chosen at expiry", async () => {
    open(ONE, "expire");
    expect(screen.getByLabelText("At expiry")).toHaveTextContent("As set on each memory");
    expect(screen.getByLabelText("At expiry")).toHaveAccessibleDescription(
      "Each memory does what it is already set to do when it expires. One with nothing set is removed, with the usual restore window.",
    );
    await preview("superseded");
    await select("At expiry", "Lower its confidence");
    expect(writeButton()).toBeNull();
    expect(screen.getByLabelText("At expiry")).toHaveAccessibleDescription(
      "The memory stays and its confidence is lowered, so it ranks lower in search.",
    );
    await previewAgain();
    await write();
    expect(sent().map(({ body }) => [body.action, body.expire, body.dry_run])).toEqual([
      ["expire", { ttl_seconds: 86_400 }, true],
      ["expire", { ttl_seconds: 86_400, on_expire: "demote" }, true],
      ["expire", { ttl_seconds: 86_400, on_expire: "demote" }, false],
    ]);
  });
});
