// The admin's controls of the schema check panel and the dialog they open: what each one
// sends, when each is offered, and where a refusal is said. The requests are read at `post`,
// so a body is what the server would get.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { post, type MyNamespaceEntry, type WhoAmI } from "../api";
import type { QueryHistorySource } from "../api/queryHistory";
import type { SchemaCheckItem } from "../api/schemaChecks";
import { confirmAction } from "../components/ConfirmDialog";
import { toast, toastError } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { CONTENT_CHANGED, detachConfirm, KEEP_REFUSED, NO_HASH, rowOfRefusal } from "../lib/schemaChecks";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { SchemaCheckPanel } from "./SchemaCheckPanel";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listMine: vi.fn(async () => []),
  post: vi.fn(),
}));
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn() }));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
  toastError: vi.fn(),
}));

type User = ReturnType<typeof userEvent.setup>;

const GET = "/v1/knowledge.schema_checks.get";
const SET = "/v1/knowledge.schema_checks.set";
const SOURCES = "/v1/knowledge.query_history.list";

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "acme",
  roles: ["USER"],
  namespaces: ["team"],
};
const member = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});
const PLACE = { org: "acme", namespace: "team" };
const TARGET = { kind: "document", uri: "recipes/revenue.md" } as const;
const ADDRESS = { ...PLACE, target_kind: "document", target_key: TARGET.uri };
const SHA = "a".repeat(64);
const WRITE = { kind: "document", docId: "d-1", revision: 3 } as const;
const NEEDS_ADMIN = "Needs admin on team. An admin of it can grant that.";

function seed(role: MyNamespaceEntry["role"]) {
  act(() => {
    useStore.setState({
      identity: { ...PLACE, agent: "loom-ui" },
      whoami: person,
      myNamespaces: [member(role)],
    });
  });
}

const item = (state: string, over: Partial<SchemaCheckItem> = {}): SchemaCheckItem => ({
  target_kind: "document",
  target_key: TARGET.uri,
  agent: "-",
  source: "warehouse",
  objects: [
    { database: "sales", table: "orders", column: "amount", type: "Float" },
    { database: "sales", table: "orders", column: "placed_at", type: "" },
  ],
  definition_id: "def-1",
  defined_by: "human:ana@example.com",
  defined_at: "2026-03-01T10:00:00Z",
  of_current_content: true,
  state,
  last_result: null,
  ...over,
});

const registration = (name: string, over: Partial<QueryHistorySource> = {}): QueryHistorySource => ({
  name,
  source_id: `id-${name}`,
  kind: "clickhouse_queries",
  host: "db.example.com",
  port: 9440,
  secure: true,
  user: "reader",
  databases: ["sales", "hr"],
  cluster: "",
  query_log: true,
  created_at: "2026-02-01T10:00:00Z",
  ...over,
});

const refusal = (status: number, code: string, message: string, detail: Record<string, unknown> = {}) =>
  new ApiError({ status, code, message, detail: { code, message, ...detail } });

/** What the server answers, by path: the attached check, the registrations, and each save in
 *  turn (a function is called with the body; an Error is thrown). */
let attached: SchemaCheckItem | null;
let registered: QueryHistorySource[];
let saves: Array<unknown | (() => Promise<unknown>)>;
/** Thrown by the read of the registrations while set. */
let sourcesFailure: Error | null;
/** Thrown by the read of the check while set. */
let readFailure: Error | null;

function serve() {
  vi.mocked(post).mockImplementation(async (path: string) => {
    if (path === GET) {
      if (readFailure) throw readFailure;
      return { found: attached !== null, item: attached, results: [], next_before: null };
    }
    if (path === SOURCES) {
      if (sourcesFailure) throw sourcesFailure;
      return { enabled: true, sources: registered };
    }
    if (path === SET) {
      const next = saves.shift();
      if (next instanceof Error) throw next;
      return typeof next === "function" ? next() : (next ?? { changed: true, item: null });
    }
    throw new Error(`unexpected call ${path}`);
  });
}

const bodies = (path: string) =>
  vi
    .mocked(post)
    .mock.calls.filter((c) => c[0] === path)
    .map((c) => c[1]);

async function show(sha: string | null = SHA) {
  const view = render(<SchemaCheckPanel place={PLACE} target={TARGET} read={{ sha, write: WRITE }} />);
  await waitFor(() => expect(bodies(GET)).toHaveLength(1));
  await waitFor(() => expect(screen.queryByText("Loading schema check")).toBeNull());
  return view;
}

const button = (name: string) => screen.getByRole("button", { name });
const row = (n: number) => within(screen.getByRole("dialog")).getByRole("group", { name: `Row ${n}` });
const field = (n: number, label: string) => within(row(n)).getByLabelText(label);

/** Open the dialog from the panel's control and wait for its form or its empty state. */
async function open(user: User, control: string) {
  await user.click(button(control));
  // The dialog's module loads on the first open: past the default bound on a loaded runner.
  const dialog = await screen.findByRole("dialog", undefined, { timeout: 5_000 });
  await waitFor(() => expect(within(dialog).queryByText("Loading sources")).toBeNull());
  return dialog;
}

/** Pick `option` in a Click UI select, whose options open in a dialog of their own. */
async function pick(user: User, select: HTMLElement, option: string) {
  await user.click(select);
  const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
  await user.click(await within(options).findByText(option));
}

/** Fill row `n`: its database from the select, the rest typed. */
async function fill(user: User, n: number, database: string, table: string, column: string, type = "") {
  await pick(user, field(n, "Database"), database);
  await user.type(field(n, "Table"), table);
  if (column) await user.type(field(n, "Column"), column);
  if (type) await user.type(field(n, "Type"), type);
}

/** What the rows hold, as typed. */
const typed = (n: number) => [
  field(n, "Database").textContent,
  (field(n, "Table") as HTMLInputElement).value,
  (field(n, "Column") as HTMLInputElement).value,
  (field(n, "Type") as HTMLInputElement).value,
];

describe("the schema check controls and dialog", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    attached = null;
    registered = [registration("warehouse")];
    saves = [];
    sourcesFailure = null;
    readFailure = null;
    serve();
    vi.mocked(confirmAction).mockResolvedValue(true);
    seed("admin");
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Fails when the save carries a hash other than the one on screen, drops the source or a
  // row, or sends a null type for a row whose type was left empty.
  it("the request carries the hash on screen, the source and the rows", async () => {
    const user = userEvent.setup();
    const { container } = await show();
    const dialog = await open(user, "Attach check");
    expect(within(dialog).getByText("Schema check · recipes/revenue.md")).toBeVisible();
    await pick(user, screen.getByLabelText("Source"), "warehouse");
    await fill(user, 1, "sales", "orders", "amount", "Float");
    await user.click(button("Add a column"));
    // The new row copies the last row's database and table.
    expect(typed(2)).toEqual(["sales", "orders", "", ""]);
    await user.type(field(2, "Column"), "placed_at");
    // The hint under the rows is what each Type field is described by.
    for (const n of [1, 2])
      expect(field(n, "Type")).toHaveAccessibleDescription(
        expect.stringContaining("Leave the type empty to check only that the column exists."),
      );
    expect(await axeViolations(container.ownerDocument.body)).toEqual([]);
    attached = item("never_run");
    saves = [{ changed: true, item: attached }];
    await user.click(button("Attach check"));

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(bodies(SET)).toEqual([
      {
        ...ADDRESS,
        if_match_sha256: SHA,
        source: "warehouse",
        objects: [
          { database: "sales", table: "orders", column: "amount", type: "Float" },
          { database: "sales", table: "orders", column: "placed_at", type: "" },
        ],
      },
    ]);
    expect(toast).toHaveBeenCalledWith("Check attached", "ok");
    // The panel read the check again.
    expect(await screen.findByRole("button", { name: "Change check" })).toBeVisible();
    expect(bodies(GET)).toHaveLength(2);
    // The read replaced the button the dialog returned focus to: the section keeps the focus.
    await waitFor(() => expect(button("Run check")).toHaveFocus());
    // Typed fields, two selects and an axe pass: past the default bound on a loaded runner.
  }, 15_000);

  // Fails when a refused precondition closes the dialog, clears the rows or shows a raw code.
  it("a 409 shows the reload line and keeps the rows", async () => {
    const user = userEvent.setup();
    attached = item("never_run");
    await show();
    await open(user, "Change check");
    saves = [refusal(409, "PRECONDITION_FAILED", "the content changed", { current_sha256: "b".repeat(64) })];
    await user.click(button("Save changes"));

    expect(await screen.findByRole("alert")).toHaveTextContent(CONTENT_CHANGED);
    expect(typed(1)).toEqual(["sales", "orders", "amount", "Float"]);
    expect(typed(2)).toEqual(["sales", "orders", "placed_at", ""]);
    expect(toast).not.toHaveBeenCalled();
  });

  // Fails when a row's refusal is shown away from the row, or is not tied to a field of it.
  it("a 422 that names a row lands beside that row", async () => {
    const user = userEvent.setup();
    attached = item("never_run");
    await show();
    await open(user, "Change check");
    const words = "objects[1].database: sales is not a database of the source";
    saves = [refusal(422, "VALIDATION_FAILED", words)];
    await user.click(button("Save changes"));

    await waitFor(() => expect(field(2, "Database")).toHaveAccessibleDescription(expect.stringContaining(words)));
    expect(field(2, "Database")).toHaveAttribute("aria-invalid", "true");
    expect(within(row(2)).getByText(words, { exact: false })).toBeVisible();
    expect(within(row(1)).queryByText(words, { exact: false })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails when a row's refusal is read by its place in the rows as they are when the answer
  // comes: a row removed while the save was out moves it to another row, or hides it.
  it("a row's refusal stays with the row that was sent", async () => {
    const user = userEvent.setup();
    attached = item("never_run");
    await show();
    await open(user, "Change check");
    let refuse: (e: Error) => void = () => undefined;
    const held = () => new Promise((_, reject) => (refuse = reject));
    const words = "objects[1].column: sales.orders.placed_at is declared twice";
    saves = [held];
    await user.click(button("Save changes"));
    await user.click(button("Remove row 1"));
    await act(async () => {
      refuse(refusal(422, "VALIDATION_FAILED", words));
    });
    // The row sent second is the first row now.
    await waitFor(() => expect(field(1, "Database")).toHaveAccessibleDescription(expect.stringContaining(words)));
    expect(typed(1)).toEqual(["sales", "orders", "placed_at", ""]);
    expect(screen.queryByRole("alert")).toBeNull();

    // The row the server names is gone when the answer comes: its words show over the rows.
    const gone = "objects[0].column: sales.orders.placed_at is not a column name";
    saves = [held];
    await user.click(button("Save changes"));
    await user.click(button("Add a column"));
    await user.click(button("Remove row 1"));
    await act(async () => {
      refuse(refusal(422, "VALIDATION_FAILED", gone));
    });
    expect(await screen.findByRole("alert")).toHaveTextContent(gone);
    expect(field(1, "Database")).not.toHaveAttribute("aria-invalid");
  });

  // Fails when a refusal about the whole check is dropped or pinned on a row.
  it("a 422 that names no row shows over the rows", async () => {
    const user = userEvent.setup();
    attached = item("never_run");
    await show();
    await open(user, "Change check");
    const words = "team has 500 schema checks; detach one first";
    saves = [refusal(422, "VALIDATION_FAILED", words)];
    await user.click(button("Save changes"));

    expect(await screen.findByRole("alert")).toHaveTextContent(words);
    expect(field(1, "Database")).not.toHaveAttribute("aria-invalid");
    expect(typed(1)).toEqual(["sales", "orders", "amount", "Float"]);
  });

  // Fails when a refusal of the request's shape, which carries its field apart from its
  // message, shows the message alone.
  it("a 422 of the request's shape says the field the server names", async () => {
    const user = userEvent.setup();
    attached = item("never_run");
    await show();
    await open(user, "Change check");
    const shape = (errors: unknown[]) => refusal(422, "VALIDATION_FAILED", "Input validation failed", { errors });
    saves = [shape([{ type: "too_long", loc: ["objects"], msg: "List should have at most 200 items" }])];
    await user.click(button("Save changes"));
    expect(await screen.findByRole("alert")).toHaveTextContent("objects: List should have at most 200 items.");
    expect(field(1, "Database")).not.toHaveAttribute("aria-invalid");
    expect(typed(2)).toEqual(["sales", "orders", "placed_at", ""]);

    // One that names a row lands beside it.
    saves = [shape([{ type: "string_type", loc: ["objects", 1, "type"], msg: "Input should be a valid string" }])];
    await user.click(button("Save changes"));
    await waitFor(() =>
      expect(field(2, "Database")).toHaveAccessibleDescription(
        expect.stringContaining("objects.1.type: Input should be a valid string."),
      ),
    );
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails when a control is hidden from a role that cannot use it, or acts for that role.
  it("a caller who is not an admin sees the controls unavailable with the admin role named", async () => {
    const user = userEvent.setup();
    seed("writer");
    attached = item("out_of_date");
    await show();
    for (const name of ["Keep these objects for the current content", "Change check", "Detach"]) {
      expect(button(name)).toHaveAttribute("aria-disabled", "true");
      expect(button(name)).toHaveAccessibleDescription(NEEDS_ADMIN);
      await user.click(button(name));
    }
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(confirmAction).not.toHaveBeenCalled();
    expect(bodies(SET)).toEqual([]);
    expect(bodies(SOURCES)).toEqual([]);

    cleanup();
    attached = null;
    await show();
    expect(button("Attach check")).toHaveAccessibleDescription(NEEDS_ADMIN);
    await user.click(button("Attach check"));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  // Fails when Detach sends before the answer, or carries a hash or a source.
  it("Detach sends an empty list only after the confirmation", async () => {
    const user = userEvent.setup();
    attached = item("passed");
    await show();
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await user.click(button("Detach"));
    expect(confirmAction).toHaveBeenCalledWith(detachConfirm("recipes/revenue.md"));
    expect(detachConfirm("recipes/revenue.md")).toEqual({
      title: "Detach the schema check of recipes/revenue.md?",
      message: "This item will have no schema check. Results already recorded are kept.",
      confirmLabel: "Detach",
      danger: true,
    });
    expect(bodies(SET)).toEqual([]);

    attached = null;
    saves = [{ changed: true, item: null }];
    await user.click(button("Detach"));
    expect(await screen.findByText("No schema check is attached.")).toBeVisible();
    expect(bodies(SET)).toEqual([{ ...ADDRESS, objects: [] }]);
    expect(toast).toHaveBeenCalledWith("Check detached", "ok");
    // Detach went with the check: the control the section has now takes the focus.
    await waitFor(() => expect(button("Attach check")).toHaveFocus());
  });

  // Fails when a refused detach reads as done.
  it("a refused Detach says so and keeps the check", async () => {
    const user = userEvent.setup();
    attached = item("passed");
    await show();
    const refused = refusal(503, "BACKEND_UNAVAILABLE", "the store is busy; retry", { retry_after_s: 2 });
    saves = [refused];
    await user.click(button("Detach"));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Couldn't detach the check", refused));
    expect(toast).not.toHaveBeenCalled();
    expect(button("Change check")).toBeVisible();
    expect(bodies(GET)).toHaveLength(1);
  });

  // Fails when a namespace without a source shows a form nothing can be saved from.
  it("with no registration the dialog links to the Library and offers no Save", async () => {
    const user = userEvent.setup();
    registered = [];
    await show();
    const dialog = await open(user, "Attach check");
    expect(
      within(dialog).getByText(/^No source is registered for this namespace\. Register one under Query history/),
    ).toBeVisible();
    expect(within(dialog).getByRole("link", { name: "Open the Library" })).toHaveAttribute(
      "href",
      "/library?namespace=team",
    );
    expect(within(dialog).queryByRole("group")).toBeNull();
    expect(within(dialog).queryByRole("button", { name: "Attach check" })).toBeNull();
    expect(bodies(SOURCES)).toEqual([{ ...PLACE, limit: 1000 }]);

    // A plain click opens the Library in place, without a document load.
    const real = useStore.getState().navigate;
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const followed = fireEvent.click(within(dialog).getByRole("link", { name: "Open the Library" }));
    useStore.setState({ navigate: real });
    expect(followed).toBe(false);
    expect(navigate).toHaveBeenCalledWith("knowledge", { query: {}, namespace: "team" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  // Fails when a source that drafts nothing looks like one that does.
  it("a registration that serves checks only is marked", async () => {
    const user = userEvent.setup();
    registered = [registration("warehouse"), registration("ledger", { query_log: false })];
    await show();
    await open(user, "Attach check");
    await user.click(screen.getByLabelText("Source"));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    expect(await within(options).findByText("ledger (schema checks only)")).toBeVisible();
    expect(within(options).getByText("warehouse")).toBeVisible();
    expect(within(options).queryByText("warehouse (schema checks only)")).toBeNull();
  });

  // Fails when a removed registration's name is sent again as if it were live.
  it("a stored source that is no longer registered is said and none is selected", async () => {
    const user = userEvent.setup();
    attached = item("passed", { source: "old-warehouse" });
    await show();
    const dialog = await open(user, "Change check");
    expect(
      within(dialog).getByText(
        "The source old-warehouse is no longer registered. Choose another, or register it again under that name.",
      ),
    ).toBeVisible();
    expect(screen.getByLabelText("Source")).not.toHaveTextContent("old-warehouse");
    expect(button("Save changes")).toHaveAttribute("aria-disabled", "true");
    expect(button("Save changes")).toHaveAccessibleDescription("Choose a source.");
    await user.click(button("Save changes"));
    expect(bodies(SET)).toEqual([]);
  });

  // Fails when Keep sends a hash other than the one on screen, or other objects.
  it("Keep sends the stored objects with the current hash", async () => {
    const user = userEvent.setup();
    attached = item("out_of_date", { of_current_content: false });
    await show();
    const kept = attached;
    attached = item("never_run");
    saves = [{ changed: true, item: attached }];
    await user.click(button("Keep these objects for the current content"));

    await waitFor(() => expect(toast).toHaveBeenCalledWith("Check attached to the current content", "ok"));
    expect(bodies(SET)).toEqual([{ ...ADDRESS, if_match_sha256: SHA, source: kept.source, objects: kept.objects }]);
    expect(screen.queryByRole("dialog")).toBeNull();
    // The panel read the check again: its state is never run.
    await waitFor(() => expect(screen.queryByRole("button", { name: /^Keep these objects/ })).toBeNull());
    expect(bodies(GET)).toHaveLength(2);
    // Keep went with the state it was offered in: a control of the section takes the focus.
    await waitFor(() => expect(button("Run check")).toHaveFocus());
  });

  // Fails when a read that fails after a write leaves the focus on the page: Keep went with
  // the list, and Retry is the section's first control.
  it("a read that fails after a write puts the focus on Retry", async () => {
    const user = userEvent.setup();
    attached = item("out_of_date", { of_current_content: false });
    await show();
    readFailure = refusal(503, "BACKEND_UNAVAILABLE", "the store is busy; retry");
    await user.click(button("Keep these objects for the current content"));

    await waitFor(() => expect(button("Retry")).toHaveFocus());
    expect(bodies(SET)).toHaveLength(1);
    expect(bodies(GET)).toHaveLength(2);
  });

  // Fails when a refused Keep reads as done or hides why.
  it("a refused Keep shows the reload line in the panel", async () => {
    const user = userEvent.setup();
    attached = item("out_of_date", { of_current_content: false });
    await show();
    saves = [refusal(409, "PRECONDITION_FAILED", "the content changed")];
    await user.click(button("Keep these objects for the current content"));
    // The panel has no dialog to close: its line names none.
    expect(await screen.findByRole("alert")).toHaveTextContent(KEEP_REFUSED);
    expect(KEEP_REFUSED).toBe(
      "This content changed after you opened it, so nothing was saved. Reload the item and attach the check to what it says now.",
    );
    expect(toast).not.toHaveBeenCalled();
    expect(bodies(GET)).toHaveLength(1);
  });

  // Fails when two presses on Keep send two writes, or Detach or the dialog's save can be
  // sent over a Keep that is out.
  it("one write of the check is out at a time", async () => {
    const user = userEvent.setup();
    attached = item("out_of_date", { of_current_content: false });
    await show();
    let answer: (v: unknown) => void = () => undefined;
    saves = [() => new Promise((resolve) => (answer = resolve))];
    const keep = button("Keep these objects for the current content");
    // Two presses in one turn: the second lands before the first one's render.
    act(() => {
      fireEvent.click(keep);
      fireEvent.click(keep);
    });
    expect(bodies(SET)).toHaveLength(1);
    await user.click(button("Detach"));
    expect(confirmAction).not.toHaveBeenCalled();
    expect(button("Change check")).toHaveAttribute("aria-busy", "true");
    await user.click(button("Change check"));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(bodies(SET)).toHaveLength(1);

    // Focus a person moved out of the section while the write was out is not taken back.
    const elsewhere = document.body.appendChild(document.createElement("button"));
    elsewhere.focus();
    attached = item("never_run");
    await act(async () => {
      answer({ changed: true, item: attached });
    });
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Check attached to the current content", "ok"));
    // Detach is taken again once the write answered.
    await waitFor(() => expect(bodies(GET)).toHaveLength(2));
    await waitFor(() => expect(screen.queryByRole("button", { name: /^Keep these objects/ })).toBeNull());
    expect(elsewhere).toHaveFocus();
    elsewhere.remove();
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await user.click(button("Detach"));
    expect(confirmAction).toHaveBeenCalledTimes(1);
  });

  // Fails when a check whose target is gone can be changed or kept.
  it("a check on a missing target offers Detach only", async () => {
    attached = item("missing", { of_current_content: false });
    await show();
    expect(button("Detach")).not.toHaveAttribute("aria-disabled");
    for (const name of ["Attach check", "Change check", "Keep these objects for the current content", "Run check"])
      expect(screen.queryByRole("button", { name })).toBeNull();
  });

  // Fails when a check is attached to content no hash binds, or Detach is withheld with it.
  it("content served without a hash offers Detach only", async () => {
    const user = userEvent.setup();
    attached = item("out_of_date", { of_current_content: false });
    await show(null);
    for (const name of ["Keep these objects for the current content", "Change check"]) {
      expect(button(name)).toHaveAttribute("aria-disabled", "true");
      expect(button(name)).toHaveAccessibleDescription(NO_HASH);
      await user.click(button(name));
    }
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(bodies(SET)).toEqual([]);
    expect(button("Detach")).not.toHaveAttribute("aria-disabled");

    cleanup();
    attached = null;
    await show(null);
    expect(button("Attach check")).toHaveAccessibleDescription(NO_HASH);
  });

  // Fails when a save that wrote nothing reads as a change.
  it("an unchanged save says nothing changed", async () => {
    const user = userEvent.setup();
    attached = item("passed");
    await show();
    await open(user, "Change check");
    saves = [{ changed: false, item: attached }];
    await user.click(button("Save changes"));

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(toast).toHaveBeenCalledWith("Nothing changed: this check is already attached.", "info");
    expect(toast).toHaveBeenCalledTimes(1);
    expect(bodies(GET)).toHaveLength(1);
  });

  // Fails when a row the server would refuse whole is sent, or the form allows a check of
  // no column where Detach is meant.
  it("a row without a column cannot be saved", async () => {
    const user = userEvent.setup();
    await show();
    await open(user, "Attach check");
    await pick(user, screen.getByLabelText("Source"), "warehouse");
    await fill(user, 1, "sales", "orders", "");
    const save = within(screen.getByRole("dialog")).getByRole("button", { name: "Attach check" });
    expect(save).toHaveAttribute("aria-disabled", "true");
    expect(save).toHaveAccessibleDescription("Fill in the database, table and column of each row.");
    await user.click(save);
    await user.type(field(1, "Column"), "{Enter}");
    expect(bodies(SET)).toEqual([]);

    await user.click(button("Remove row 1"));
    expect(save).toHaveAccessibleDescription("Add a column. To remove the check, use Detach.");
    await user.click(save);
    expect(bodies(SET)).toEqual([]);
  });

  // Stress: a save refused twice in a row, for two reasons, with a double click on the
  // second. Fails when a refusal clears the form, hides its words, or the second click sends.
  it("a refused save keeps what was typed", async () => {
    const user = userEvent.setup();
    await show();
    await open(user, "Attach check");
    await pick(user, screen.getByLabelText("Source"), "warehouse");
    await fill(user, 1, "hr", "people", "name", "String");
    const save = within(screen.getByRole("dialog")).getByRole("button", { name: "Attach check" });
    const asTyped = ["hr", "people", "name", "String"];

    saves = [refusal(422, "VALIDATION_FAILED", "a sensitive memory takes no check")];
    await user.click(save);
    expect(await screen.findByRole("alert")).toHaveTextContent("a sensitive memory takes no check");
    expect(typed(1)).toEqual(asTyped);

    let answer: (e: Error) => void = () => undefined;
    saves = [() => new Promise((_, reject) => (answer = reject))];
    // Two presses in one turn: the second lands before the first one's render.
    act(() => {
      fireEvent.click(save);
      fireEvent.click(save);
    });
    expect(save).toHaveAttribute("aria-busy", "true");
    expect(bodies(SET)).toHaveLength(2);
    await act(async () => {
      answer(refusal(503, "BACKEND_UNAVAILABLE", "the store is busy; retry", { retry_after_s: 2 }));
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("the store is busy");
    expect(typed(1)).toEqual(asTyped);
    expect(save).not.toHaveAttribute("aria-busy");
    expect(screen.getByRole("dialog")).toBeVisible();
    expect(toast).not.toHaveBeenCalled();
  }, 15_000);

  // Fails when a save refused after its dialog was closed is dropped without a word.
  it("a save refused after the dialog was closed says so", async () => {
    const user = userEvent.setup();
    attached = item("passed");
    await show();
    await open(user, "Change check");
    let refuse: (e: Error) => void = () => undefined;
    saves = [() => new Promise((_, reject) => (refuse = reject))];
    await user.click(button("Save changes"));
    await user.click(button("Cancel"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const refused = refusal(503, "BACKEND_UNAVAILABLE", "the store is busy; retry", { retry_after_s: 2 });
    await act(async () => {
      refuse(refused);
    });
    expect(toastError).toHaveBeenCalledWith("Couldn't change the check", refused);
    expect(toast).not.toHaveBeenCalled();
    expect(bodies(GET)).toHaveLength(1);
  });

  // Fails when a target that takes no check, or a server without the op, shows a raw 404.
  it("a 404 says why the item takes no check", async () => {
    const user = userEvent.setup();
    attached = item("passed");
    await show();
    await open(user, "Change check");
    saves = [refusal(404, "RESOURCE_NOT_FOUND", "no live document recipes/revenue.md in team")];
    await user.click(button("Save changes"));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This item takes no schema check: it is not live any more, it belongs to one user, or it is a copy from a connected source.",
    );
    saves = [refusal(404, "", "")];
    await user.click(button("Save changes"));
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent("This server does not serve schema checks."),
    );
  });

  // Fails when the dialog cannot be opened again after its sources could not be read.
  it("a failed read of the sources is retried from the dialog", async () => {
    const user = userEvent.setup();
    await show();
    sourcesFailure = refusal(503, "BACKEND_UNAVAILABLE", "the store is busy; retry");
    await user.click(button("Attach check"));
    expect(await screen.findByRole("alert")).toHaveTextContent(/^Couldn't load sources: .*the store is busy/);
    sourcesFailure = null;
    await user.click(button("Retry"));
    expect(await screen.findByLabelText("Source")).toBeVisible();
  });
});

describe("rowOfRefusal", () => {
  // Fails when the row of a refusal is read off by one, or a refusal of no row is given one.
  it("reads the row the server names, and none otherwise", () => {
    expect(rowOfRefusal("objects[1].column: sales.orders.amount is declared twice")).toBe(1);
    expect(rowOfRefusal("objects[0].table: a name is a letter or an underscore")).toBe(0);
    expect(rowOfRefusal("objects[12].type: at most 200 characters")).toBe(12);
    // A request-validation refusal names its row apart from its message.
    expect(rowOfRefusal("objects.12.type: Input should be a valid string")).toBeNull();
    expect(rowOfRefusal("Input validation failed")).toBeNull();
    expect(rowOfRefusal("source: old is not a registered source of team")).toBeNull();
    expect(rowOfRefusal("the objects[1] of another")).toBeNull();
  });
});
