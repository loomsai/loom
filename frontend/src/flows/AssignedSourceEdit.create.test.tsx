// Assigning a source to a worker subject from Add a source: the third account swaps the
// add form for the assignment's fields inside the same dialog, a review says who will read
// the copies, and a save sends the reviewed request. The requests are read at `post`, so a
// body is what the server would get.
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { post } from "../api";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { act, cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { AddSourceDialog } from "./KnowledgeSourceDialog";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  post: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const NS = { org: "acme", namespace: "docs" };
const ADD = "/v1/knowledge.source.add";
const PREVIEW = "/v1/knowledge.source.worker_assign_preview";
const ASSIGN = "/v1/knowledge.source.worker_assign";

const CHOICE = "A worker subject's connection";
const DIGEST = "ab".repeat(32);
const EVERYONE =
  "Everyone who can see this repository can read the copies. The provider's permissions are not checked.";
const UNSERVED =
  "This server is a release behind and cannot take an assignment yet. Try again after the upgrade. Nothing was saved.";
const SAVED_NOTHING = "Nothing was saved.";

/** What the filled form sends: trimmed values, the ids as `{ id }`, the default limit. */
const BODY = {
  ...NS,
  name: "notes",
  worker_subject: "sa:fleet:scout",
  reader: "wiki_pages",
  ref: "conn-7",
  generation: 3,
  profile_digest: DIGEST,
  selection: "selected",
  changed_since: false,
  items: [{ id: "page-1" }, { id: "page-2" }],
  max_documents: 2000,
  paused: false,
};

const previewed = (over: Record<string, unknown> = {}) => ({
  name: "notes",
  source_id: "0b9d7c1e-5a55-4a0e-9a53-6f0f4d1f3c11",
  created: true,
  changed: true,
  access_rule: { reader_policy: "collection_wide", stores_copy: true, later_matches: false },
  stores_copy: true,
  includes_later_matches: false,
  item_count: 2,
  ...over,
});
const assigned = (over: Record<string, unknown> = {}) => ({
  name: "notes",
  source_id: "0b9d7c1e-5a55-4a0e-9a53-6f0f4d1f3c11",
  created: true,
  changed: true,
  ...over,
});

type Handler = (body: Record<string, unknown>, signal?: AbortSignal) => unknown;

/** Answer the form's calls; a call with no handler fails the test. `lists`: what
 *  `ops.capabilities` says of access lists. */
function serve(handlers: { preview?: Handler; assign?: Handler; add?: Handler; lists?: "pending" | "enforced" } = {}) {
  const byPath: Record<string, Handler | undefined> = {
    "/v1/connection.list": () => ({ connections: [] }),
    "/v1/ops.capabilities": () => ({ access_lists: handlers.lists ?? "pending" }),
    [ADD]: handlers.add,
    [PREVIEW]: handlers.preview,
    [ASSIGN]: handlers.assign,
  };
  vi.mocked(post).mockImplementation(async (path, body, signal) => {
    const handler = byPath[path];
    if (!handler) throw new Error(`unexpected call: ${path}`);
    return handler(body as Record<string, unknown>, signal) as never;
  });
}

/** The bodies sent to one path, in order. */
const sent = (path: string) =>
  vi
    .mocked(post)
    .mock.calls.filter(([to]) => to === path)
    .map(([, body]) => body);

function open(over: Partial<Parameters<typeof AddSourceDialog>[0]> = {}) {
  const onOpenChange = vi.fn();
  const onAssigned = vi.fn();
  render(
    <AddSourceDialog
      open
      onOpenChange={onOpenChange}
      {...NS}
      label="Acme/x"
      noun="repository"
      onAdded={vi.fn()}
      onAssigned={onAssigned}
      {...over}
    />,
  );
  return { onOpenChange, onAssigned };
}

const choice = () => screen.getByRole("radio", { name: CHOICE });
const text = (name: string) => screen.getByRole<HTMLInputElement>("textbox", { name });
const number = (name: string) => screen.getByRole<HTMLInputElement>("spinbutton", { name });
const nameField = () => screen.getByLabelText<HTMLInputElement>(/^Name/);
const type = (el: HTMLElement, value: string) => fireEvent.change(el, { target: { value } });
const reviewButton = () => screen.getByRole("button", { name: "Review" });
const saveButton = () => screen.getByRole("button", { name: "Save" });
/** The form's review panel: the live region that holds no button. */
const panel = () =>
  screen.getAllByRole("status").find((el) => el.tagName === "DIV" && el.className.includes("space-y-1")) as HTMLElement;
const alerts = () => screen.queryAllByRole("alert").map((a) => a.textContent ?? "");
/** What describes a control: its error and its note, in the order the control names them. */
const describedBy = (el: HTMLElement) =>
  (el.getAttribute("aria-describedby") ?? "")
    .split(" ")
    .filter(Boolean)
    .map((id) => document.getElementById(id)?.textContent ?? "")
    .join(" ");

/** Chooses the worker subject's connection and waits for its form. */
async function choose() {
  await userEvent.click(choice());
  await screen.findByRole("textbox", { name: "Worker subject" });
}

/** Every required field, with padding the form trims. */
function fill() {
  type(nameField(), " Notes ");
  type(text("Worker subject"), " sa:fleet:scout ");
  type(text("Reader"), " wiki_pages ");
  type(text("Connection reference"), " conn-7 ");
  type(number("Generation"), "3");
  type(text("Profile digest"), ` ${DIGEST} `);
  type(text("Items"), "page-1\npage-2");
}

async function review() {
  await waitFor(() => expect(reviewButton()).toBeEnabled());
  fireEvent.click(reviewButton());
  await waitFor(() => expect(reviewButton()).toBeEnabled());
}

/** The form, filled and reviewed against `preview`. */
async function reviewed(handlers: Parameters<typeof serve>[0] = {}) {
  serve({ preview: () => previewed(), ...handlers });
  const props = open();
  await choose();
  fill();
  await review();
  return props;
}

const refusal = (status: number, code: string, message: string, detail: Record<string, unknown> = {}) =>
  new ApiError({ status, code, message, detail });

describe("assigning a source to a worker subject from Add a source", () => {
  beforeEach(() => serve());
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    useStore.setState({ whoami: null, sessionExpired: false });
  });

  // Fails when the choice opens another dialog, remounts the Account group (the radio
  // loses the focus) or leaves a control of the add flow on the form.
  it("the choice swaps the form inside the same dialog and keeps the focus", async () => {
    open();
    const dialog = screen.getByRole("dialog", { name: "Add a document source · Acme/x" });
    expect(screen.getByRole("radiogroup", { name: "Kind" })).toBeInTheDocument();
    screen.getByRole("radio", { name: "Shared credential" }).focus();
    // The key is held until the group has moved: it checks the radio it moves the focus to.
    await userEvent.keyboard("{ArrowDown>}");
    await screen.findByRole("textbox", { name: "Worker subject" });
    await userEvent.keyboard("{/ArrowDown}");
    expect(choice()).toBeChecked();
    expect(choice()).toHaveFocus();
    expect(screen.getByRole("dialog", { name: "Add a document source · Acme/x" })).toBe(dialog);
    expect(dialog).toHaveAccessibleDescription(
      "Name the worker subject, its reader and what it reads. A review says who will read the copies before anything is saved.",
    );
    expect(screen.queryByRole("radiogroup", { name: "Kind" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Check" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Add source" })).toBeNull();
    expect(screen.queryByLabelText(/^Service account key/)).toBeNull();
    expect(screen.queryByRole("radiogroup", { name: "Select content" })).toBeNull();
    expect(screen.queryByRole("switch")).toBeNull();
    // The form's controls, in order under the Account group; Changed since is offered
    // only for a container.
    const controls = [
      screen.getByRole("radiogroup", { name: "Account" }),
      text("Worker subject"),
      text("Reader"),
      text("Connection reference"),
      number("Generation"),
      text("Profile digest"),
      screen.getByRole("radiogroup", { name: "Selection" }),
      text("Items"),
      screen.getByRole("radiogroup", { name: "Who reads" }),
      number("Document limit"),
      screen.getByRole("checkbox", { name: "Start paused" }),
    ];
    controls.slice(1).forEach((control, n) => {
      expect(controls[n].compareDocumentPosition(control) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    });
    // The name and the form's seven fields: no field of the add flow is left.
    expect(dialog.querySelectorAll("input:not([aria-hidden]), textarea")).toHaveLength(8);
    expect(screen.queryByRole("checkbox", { name: "Changed since" })).toBeNull();
    expect(screen.getByRole("group", { name: "From the host" })).toHaveAccessibleDescription(
      "Copy these three values from the host that runs the worker. Loom refuses a turn whose values differ.",
    );
    expect(describedBy(text("Worker subject"))).toBe(
      "The subject of the agent that reads the source. It cannot be your own.",
    );
    expect(describedBy(text("Reader"))).toBe(
      "The reader the host uses for this connection, as the host names it. Its options are set in the worker's profile; a reader that reports them shows them on the source after its first sync.",
    );
    expect(describedBy(text("Profile digest"))).toBe("Enter 64 hexadecimal characters.");
    expect(describedBy(text("Items"))).toBe("1 to 1,000 ids, one a line. Every reader of the namespace sees them.");
    expect(describedBy(number("Document limit"))).toBe("The most documents this source keeps.");
    expect(describedBy(screen.getByRole("checkbox", { name: "Start paused" }))).toBe(
      "Nothing is imported until the source is resumed from its row.",
    );
    expect(number("Document limit")).toHaveValue(2000);
  });

  // Fails when a probe or its "check again." line outlives the account it was made
  // under: the worker form has no Check to make it true again.
  it("a check made under another account leaves nothing on the form", async () => {
    serve({
      add: (body) => ({
        name: "notes",
        kind: "gdrive",
        namespace: "docs",
        config: {},
        dry_run: body.dry_run,
        probe: { documents: 12, more: false, sample: ["Roadmap"] },
        access_rule: { reader_policy: "collection_wide", stores_copy: true, later_matches: true },
      }),
    });
    open();
    type(nameField(), "notes");
    type(screen.getByLabelText(/^Folders/), "1AbCdEfGhIjKlMnOp");
    type(screen.getByLabelText(/^Service account key/), "{}");
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    await choose();
    expect(screen.queryByText(/lists 12 documents/)).toBeNull();
    expect(screen.queryByText("Roadmap")).toBeNull();
    expect(screen.queryByText(/check again\./)).toBeNull();
    expect(screen.queryByRole("list", { name: "Before checking" })).toBeNull();
    expect(panel()).toBeEmptyDOMElement();
  });

  // Fails when a blank required field shows an error, or when Review is offered for a
  // request the server would refuse.
  it("Review waits for every required field", async () => {
    open();
    await choose();
    expect(reviewButton()).toBeDisabled();
    expect(document.querySelector("[aria-invalid=true]")).toBeNull();
    expect(alerts()).toEqual([]);
    fill();
    await waitFor(() => expect(reviewButton()).toBeEnabled());
    const blanks: [() => HTMLElement, string][] = [
      [() => text("Worker subject"), " sa:fleet:scout "],
      [() => text("Reader"), "wiki_pages"],
      [() => text("Connection reference"), "conn-7"],
      [() => number("Generation"), "3"],
      [() => text("Profile digest"), DIGEST],
      [() => text("Items"), "page-1"],
      [() => number("Document limit"), "2000"],
    ];
    for (const [field, value] of blanks) {
      type(field(), "");
      expect(reviewButton()).toBeDisabled();
      expect(document.querySelector("[aria-invalid=true]")).toBeNull();
      type(field(), value);
      expect(reviewButton()).toBeEnabled();
    }
    // The name's problem is the one line of the dialog's list, once the name holds text.
    type(nameField(), "N");
    expect(reviewButton()).toBeDisabled();
    expect(screen.getByRole("list", { name: "Before reviewing" })).toHaveTextContent(
      "Name: 2-32 lower-case letters, digits, - or _, starting with a letter.",
    );
    expect(screen.getByRole("list", { name: "Before reviewing" }).children).toHaveLength(1);
    type(nameField(), "");
    expect(screen.queryByRole("list", { name: "Before reviewing" })).toBeNull();
    expect(post).not.toHaveBeenCalledWith(PREVIEW, expect.anything(), expect.anything());
  });

  // Fails when a short or non-hexadecimal digest is sent, or an upper-case one is refused
  // or sent as typed.
  it("the digest rule", async () => {
    serve({ preview: () => previewed() });
    open();
    await choose();
    fill();
    for (const wrong of ["ab".repeat(31) + "a", `${"ab".repeat(31)}zz`]) {
      type(text("Profile digest"), wrong);
      expect(text("Profile digest")).toHaveAttribute("aria-invalid", "true");
      expect(describedBy(text("Profile digest"))).toBe("Enter 64 hexadecimal characters.");
      expect(screen.getAllByText("Enter 64 hexadecimal characters.")).toHaveLength(1);
      expect(reviewButton()).toBeDisabled();
    }
    type(text("Profile digest"), "AB".repeat(32));
    expect(text("Profile digest")).not.toHaveAttribute("aria-invalid");
    await review();
    expect(sent(PREVIEW)).toEqual([BODY]);
  });

  // Fails when a zero, a fraction, a negative or a number a browser rounds reaches the server.
  it("the generation and the limit are whole numbers from 1", async () => {
    open();
    await choose();
    fill();
    const cases: [string, string][] = [
      ["Generation", "The generation is a whole number from 1."],
      ["Document limit", "The document limit is a whole number from 1."],
    ];
    for (const [label, sentence] of cases) {
      const before = number(label).value;
      for (const wrong of ["0", "1.5", "-1", "9007199254740992"]) {
        type(number(label), wrong);
        expect(number(label)).toHaveAttribute("aria-invalid", "true");
        expect(describedBy(number(label))).toContain(sentence);
        expect(reviewButton()).toBeDisabled();
      }
      type(number(label), before);
      expect(number(label)).not.toHaveAttribute("aria-invalid");
      expect(reviewButton()).toBeEnabled();
    }
  });

  // Fails when a list the server refuses is sent, or its problem is not named on the field.
  it("item bounds", async () => {
    open();
    await choose();
    fill();
    const cases: [string, string][] = [
      ["  \n ", "Name at least one document."],
      [Array.from({ length: 1001 }, (_, n) => `page-${n}`).join("\n"), "At most 1,000 documents."],
      ["page-1\npage-1", "An id is named twice."],
      ["x".repeat(2049), "An id is longer than 2,048 bytes."],
      ["page\u0007one", "An id holds a control character."],
    ];
    for (const [ids, sentence] of cases) {
      type(text("Items"), ids);
      expect(text("Items")).toHaveAttribute("aria-invalid", "true");
      expect(describedBy(text("Items"))).toContain(sentence);
      expect(reviewButton()).toBeDisabled();
    }
    // A container that is blank says nothing until its field holds text.
    await userEvent.click(screen.getByRole("radio", { name: "One container, listed on every pass" }));
    expect(text("Items")).toHaveValue("");
    expect(text("Items")).not.toHaveAttribute("aria-invalid");
    expect(describedBy(text("Items"))).toBe("The id of the one container. Every reader of the namespace sees it.");
    expect(reviewButton()).toBeDisabled();
    type(text("Items"), "  ");
    expect(describedBy(text("Items"))).toContain("Name the container.");
    type(text("Items"), "space-1");
    expect(reviewButton()).toBeEnabled();
    // The documents typed before are kept apart from the container.
    await userEvent.click(screen.getByRole("radio", { name: "Documents named one by one" }));
    expect(text("Items")).toHaveValue("page\u0007one");
  });

  // Fails when a list of documents is sent with the flag a container alone takes.
  it("Changed since is offered and sent only with listed", async () => {
    serve({ preview: () => previewed({ item_count: 1, includes_later_matches: true }) });
    open();
    await choose();
    fill();
    expect(screen.queryByRole("checkbox", { name: "Changed since" })).toBeNull();
    await userEvent.click(screen.getByRole("radio", { name: "One container, listed on every pass" }));
    type(text("Items"), "space-1");
    const since = screen.getByRole("checkbox", { name: "Changed since" });
    expect(describedBy(since)).toBe("Each pass asks the container only for what changed since the last pass.");
    await userEvent.click(since);
    await review();
    expect(sent(PREVIEW)).toEqual([{ ...BODY, selection: "listed", changed_since: true, items: [{ id: "space-1" }] }]);
    expect(panel()).toHaveTextContent("1 container named.");
    await userEvent.click(screen.getByRole("radio", { name: "Documents named one by one" }));
    expect(screen.queryByRole("checkbox", { name: "Changed since" })).toBeNull();
    await review();
    expect(sent(PREVIEW)[1]).toEqual(BODY);
  });

  // Fails when the review sends another request than the fields hold, words the answer
  // wrongly, or writes anything.
  it("Review sends the request and shows who will read the copies", async () => {
    await reviewed();
    expect(sent(PREVIEW)).toEqual([BODY]);
    expect([...panel().children].map((line) => line.textContent)).toEqual([
      EVERYONE,
      "Loom stores a copy of each document.",
      "Only the documents named here are imported.",
      "2 documents named.",
    ]);
    expect(saveButton()).toBeEnabled();
    expect(sent(ASSIGN)).toEqual([]);
    expect(sent(ADD)).toEqual([]);
    expect(alerts()).toEqual([]);
  });

  // Fails when Save builds its request from the fields, or reports the assignment wrongly.
  it("Save sends the reviewed body unchanged", async () => {
    const { onAssigned, onOpenChange } = await reviewed({ assign: () => assigned() });
    fireEvent.click(saveButton());
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(sent(ASSIGN)).toEqual(sent(PREVIEW));
    expect(sent(ASSIGN)).toEqual([BODY]);
    expect(toast).toHaveBeenCalledWith("Assigned notes to sa:fleet:scout. It imports at the worker's next turn.", "ok");
    expect(onAssigned).toHaveBeenCalledWith("notes", undefined, true);
    expect(sent(ADD)).toEqual([]);
  });

  it("a paused assignment says how to start it", async () => {
    serve({ preview: () => previewed(), assign: () => assigned() });
    const { onOpenChange } = open();
    await choose();
    fill();
    const paused = screen.getByRole("checkbox", { name: "Start paused" });
    await userEvent.click(paused);
    await review();
    fireEvent.click(saveButton());
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(sent(ASSIGN)).toEqual([{ ...BODY, paused: true }]);
    expect(toast).toHaveBeenCalledWith(
      "Assigned notes to sa:fleet:scout. It is paused: resume it from its row to start importing.",
      "ok",
    );
  });

  // Fails when a save that changed an assignment made meanwhile, or changed nothing, is
  // reported as a new source.
  it.each([
    [{ created: false, changed: true }, "notes was assigned while you reviewed. This save changed that assignment."],
    [{ created: false, changed: false }, "Nothing changed."],
  ])("a save that finds the name assigned since the review says what it did: %o", async (answer, words) => {
    const { onAssigned, onOpenChange } = await reviewed({ assign: () => assigned(answer) });
    fireEvent.click(saveButton());
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(toast).toHaveBeenCalledWith(words, "info");
    expect(onAssigned).toHaveBeenCalledWith("notes", undefined, true);
  });

  // Fails when the dialog can be dismissed, or a field edited, under a save whose answer
  // would then be reported to nobody.
  it("a save in flight holds the dialog and locks the form", async () => {
    let answer: (out: unknown) => void = () => {};
    const { onOpenChange } = await reviewed({ assign: () => new Promise((resolve) => (answer = resolve)) });
    fireEvent.click(saveButton());
    await waitFor(() => expect(sent(ASSIGN)).toHaveLength(1));
    await userEvent.keyboard("{Escape}");
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    for (const field of [
      nameField(),
      text("Worker subject"),
      text("Reader"),
      text("Connection reference"),
      number("Generation"),
      text("Profile digest"),
      text("Items"),
      number("Document limit"),
      screen.getByRole("checkbox", { name: "Start paused" }),
      ...screen.getAllByRole("radio"),
    ])
      expect(field).toBeDisabled();
    await act(async () => answer(assigned()));
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
  });

  // Fails when a review of another request than the fields hold can be saved.
  it("a change after a review asks for a new review", async () => {
    await reviewed();
    expect(saveButton()).toBeEnabled();
    type(number("Document limit"), "20");
    expect(saveButton()).toBeDisabled();
    expect(panel()).toBeEmptyDOMElement();
    // The same request again shows its review again.
    type(number("Document limit"), "2000");
    expect(saveButton()).toBeEnabled();
    type(nameField(), "handbook");
    expect(saveButton()).toBeDisabled();
    expect(panel()).toBeEmptyDOMElement();
    expect(sent(PREVIEW)).toHaveLength(1);
  });

  // Fails when the create form changes an assignment that exists.
  it("a name already assigned here is not saved", async () => {
    await reviewed({ preview: () => previewed({ created: false, changed: false }) });
    expect([...panel().children].map((line) => line.textContent)).toEqual([
      "A source named notes is already assigned here. Choose another name, or edit its assignment from its row.",
    ]);
    expect(saveButton()).toBeDisabled();
  });

  // Fails when a source is assigned without a statement of who reads its copies.
  it("a rule this dashboard does not word keeps Save off", async () => {
    await reviewed({ preview: () => previewed({ access_rule: { reader_policy: "not_stated" } }) });
    expect([...panel().children].map((line) => line.textContent)).toEqual([
      "This server did not say who can read the copies, so the source cannot be assigned yet. Review again in a moment.",
    ]);
    expect(saveButton()).toBeDisabled();
  });

  // Fails when a refusal closes the dialog, loses the input, raises a toast, or claims
  // nothing was saved in words the server did not earn.
  it("each refusal is worded, in the dialog, with the input kept", async () => {
    let next: ApiError = refusal(403, "SOURCE_WORKER_SELF_ASSIGNED", "the worker subject is the caller");
    serve({
      preview: () => {
        throw next;
      },
    });
    const { onOpenChange } = open();
    await choose();
    fill();
    await review();
    const self = "Assign the source to a subject other than your own. Nothing was saved.";
    expect(alerts()).toEqual([self]);
    expect(text("Worker subject")).toHaveAttribute("aria-invalid", "true");
    expect(describedBy(text("Worker subject"))).toBe(self);
    await waitFor(() => expect(text("Worker subject")).toHaveFocus());

    const onReview: [ApiError, string][] = [
      [
        refusal(409, "SOURCE_RETIRING", "the source is retiring"),
        "A source of this name is being retired. Try again when it is gone. Nothing was saved.",
      ],
      [
        refusal(503, "OVERLOADED", "the fleet is upgrading", { retry_after_s: 30, retryable: false }),
        "The server is upgrading and cannot take an assignment yet. Try again in a few minutes. Nothing was saved.",
      ],
    ];
    for (const [error, words] of onReview) {
      next = error;
      await review();
      expect(alerts()).toEqual([words]);
      expect(text("Worker subject")).not.toHaveAttribute("aria-invalid");
    }
    // A short wait is the server's own answer, and so are a replaced name and any other code.
    for (const error of [
      refusal(503, "OVERLOADED", "the sources lease is busy", { retry_after_s: 1, retryable: false }),
      refusal(409, "SOURCE_REPLACED", "the name is assigned to another worker subject"),
      refusal(422, "BAD_CONFIG", "the reader is not a reader name"),
    ]) {
      next = error;
      await review();
      expect(alerts()).toHaveLength(1);
      expect(alerts()[0]).toContain(error.serverMessage);
      expect(alerts()[0].endsWith(` ${SAVED_NOTHING}`)).toBe(true);
      expect(alerts()[0]).not.toMatch(/upgrading|replaced while you edited/);
    }
    expect(text("Worker subject")).toHaveValue(" sa:fleet:scout ");
    expect(text("Items")).toHaveValue("page-1\npage-2");
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    expect(sent(ASSIGN)).toEqual([]);
  });

  // Fails when a name replaced between the review and the save keeps a review that no
  // longer stands, or when a refused save claims a write.
  it("a save refused as replaced drops the review, and another refusal keeps it", async () => {
    let next: ApiError = refusal(409, "SOURCE_REPLACED", "the name is assigned to another worker subject");
    const { onAssigned, onOpenChange } = await reviewed({
      assign: () => {
        throw next;
      },
    });
    fireEvent.click(saveButton());
    await waitFor(() =>
      expect(alerts()).toEqual([
        "A source of this name was replaced while you edited. Review again. Nothing was saved.",
      ]),
    );
    expect(panel()).toBeEmptyDOMElement();
    expect(saveButton()).toBeDisabled();
    await waitFor(() => expect(reviewButton()).toHaveFocus());

    // A refusal that wrote nothing keeps the review: a second press sends the same body.
    next = refusal(422, "BAD_CONFIG", "the document limit is above the deployment's");
    await review();
    fireEvent.click(saveButton());
    await waitFor(() => expect(alerts()).toHaveLength(1));
    expect(alerts()[0]).toContain("the document limit is above the deployment's");
    expect(alerts()[0].endsWith(` ${SAVED_NOTHING}`)).toBe(true);
    expect(panel()).toHaveTextContent("2 documents named.");
    await waitFor(() => expect(saveButton()).toBeEnabled());
    fireEvent.click(saveButton());
    await waitFor(() => expect(sent(ASSIGN)).toHaveLength(3));
    expect(sent(ASSIGN)[2]).toEqual(BODY);
    expect(onAssigned).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  // Fails when a save whose answer did not arrive is reported as refused or as saved, or
  // leaves a list that may now hold the source unread.
  it.each<[string, () => never]>([
    [
      "a lost connection",
      () => {
        throw new TypeError("Failed to fetch");
      },
    ],
    [
      "a 503 the server did not mark retryable",
      () => {
        throw refusal(503, "OVERLOADED", "the sources lease is busy", { retry_after_s: 1, retryable: false });
      },
    ],
  ])("a lost save answer drops the review and reads the list again: %s", async (_case, fail) => {
    const { onAssigned, onOpenChange } = await reviewed({ assign: fail });
    fireEvent.click(saveButton());
    await waitFor(() => expect(alerts()).toHaveLength(1));
    expect(alerts()[0]).not.toContain(SAVED_NOTHING);
    expect(alerts()[0]).toMatch(/may still have committed|may have been saved/);
    expect(panel()).toBeEmptyDOMElement();
    expect(saveButton()).toBeDisabled();
    await waitFor(() => expect(reviewButton()).toHaveFocus());
    expect(onAssigned).toHaveBeenCalledWith("notes", undefined, false);
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(text("Worker subject")).toHaveValue(" sa:fleet:scout ");
    expect(toast).not.toHaveBeenCalled();
  });

  // Fails when an unknown operation reads as a refusal of the request, or when the
  // server's own answer that the place is missing reads as a release behind.
  it("an unknown op says the server is a release behind", async () => {
    let next = new ApiError({ status: 404 });
    serve({
      preview: () => {
        throw next;
      },
    });
    open();
    await choose();
    fill();
    await review();
    expect(alerts()).toEqual([UNSERVED]);
    expect(sent(ASSIGN)).toEqual([]);
    // The buttons stay: a later press sends again.
    expect(reviewButton()).toBeEnabled();
    next = refusal(404, "RESOURCE_NOT_FOUND", "namespace 'docs' not found");
    await review();
    expect(sent(PREVIEW)).toHaveLength(2);
    expect(alerts()).toHaveLength(1);
    expect(alerts()[0]).not.toContain("release behind");
    expect(alerts()[0].endsWith(` ${SAVED_NOTHING}`)).toBe(true);

    serve({
      preview: () => previewed(),
      assign: () => {
        throw new ApiError({ status: 404 });
      },
    });
    await review();
    fireEvent.click(saveButton());
    await waitFor(() => expect(alerts()).toEqual([UNSERVED]));
    expect(saveButton()).toBeEnabled();
  });

  // Fails when an ended session sends a call, or loses what was typed.
  it("an ended session keeps the input and says to sign in again", async () => {
    await reviewed({ assign: () => assigned() });
    act(() => useStore.setState({ sessionExpired: true }));
    for (const button of [reviewButton(), saveButton()]) {
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).toHaveAccessibleDescription("Sign in again to use this.");
      fireEvent.click(button);
    }
    expect(sent(PREVIEW)).toHaveLength(1);
    expect(sent(ASSIGN)).toEqual([]);
    expect(text("Worker subject")).toHaveValue(" sa:fleet:scout ");
    act(() => useStore.setState({ sessionExpired: false }));
    expect(saveButton()).not.toHaveAttribute("aria-disabled");
    expect(saveButton()).toBeEnabled();
  });

  // Fails when a move through the Account group with the arrow keys loses what was typed.
  it("the draft outlives a switch of account", async () => {
    open();
    await choose();
    fill();
    await userEvent.click(screen.getByRole("radio", { name: "My connected account" }));
    expect(screen.queryByRole("textbox", { name: "Worker subject" })).toBeNull();
    expect(screen.getByRole("radiogroup", { name: "Kind" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Check" })).toBeInTheDocument();
    await choose();
    expect(text("Worker subject")).toHaveValue(" sa:fleet:scout ");
    expect(text("Reader")).toHaveValue(" wiki_pages ");
    expect(text("Connection reference")).toHaveValue(" conn-7 ");
    expect(number("Generation")).toHaveValue(3);
    expect(text("Profile digest")).toHaveValue(` ${DIGEST} `);
    expect(text("Items")).toHaveValue("page-1\npage-2");
    expect(nameField()).toHaveValue(" Notes ");
    expect(reviewButton()).toBeEnabled();
  });

  // Fails when a caller who cannot assign is not told why, or is offered the form.
  it.each([
    ["repository", "Acme/x", "Needs maintainer on Acme/x. A maintainer of it can grant that."],
    ["collection", "Team library", "Needs admin on Team library. An admin of it can grant that."],
  ] as const)("without the standing the choice is listed, disabled, with its reason: %s", async (noun, label, why) => {
    open({ allowShared: false, noun, label });
    await waitFor(() => expect(choice()).toBeDisabled());
    expect(describedBy(choice())).toBe(why);
    // Shared credential is not listed on a fixed place for a caller who is not its admin.
    expect(screen.queryByRole("radio", { name: "Shared credential" })).toBeNull();
    expect(screen.getByRole("radio", { name: "My connected account" })).toBeChecked();
    expect(screen.queryByRole("textbox", { name: "Worker subject" })).toBeNull();
    expect(sent(PREVIEW)).toEqual([]);
  });

  it("with the standing the choice says what it is", async () => {
    open();
    expect(choice()).toBeEnabled();
    await waitFor(() =>
      expect(describedBy(choice())).toBe(
        "A worker subject reads the documents through a connection its host holds and uploads copies. Loom holds no credential.",
      ),
    );
  });

  // Fails on a control without a name, a note not tied to its field, or an invalid field
  // that does not say so.
  it("the form has no accessibility violation", async () => {
    await reviewed();
    expect(panel()).toHaveTextContent(EVERYONE);
    expect(await axeViolations(document.body)).toEqual([]);
    type(text("Profile digest"), "abc");
    type(number("Generation"), "0");
    expect(text("Profile digest")).toHaveAttribute("aria-invalid", "true");
    expect(await axeViolations(document.body)).toEqual([]);
  });

  describe("who reads the copies", () => {
    const MIRRORED = "Only the people each document's list names";
    const mirroredRadio = () => screen.getByRole("radio", { name: MIRRORED });

    // Fails when a source can be made mirrored before every replica stores lists, or the
    // choice is hidden instead of saying why it is not offered.
    it("before every replica stores lists the choice is listed, unavailable, with its reason", async () => {
      serve({ preview: () => previewed(), lists: "pending" });
      open();
      await choose();
      await waitFor(() => expect(sent("/v1/ops.capabilities")).toHaveLength(1));
      expect(screen.getByRole("radio", { name: "Everyone in this namespace" })).toBeChecked();
      expect(describedBy(mirroredRadio())).toBe("Needs every replica on this release");
      await userEvent.click(mirroredRadio());
      expect(mirroredRadio()).not.toBeChecked();
      expect(screen.queryByRole("spinbutton", { name: "Trust each list for" })).toBeNull();
      fill();
      await review();
      // A source read by everyone sends no `access`: a new source reads `namespace`.
      expect(sent(PREVIEW)).toEqual([BODY]);
    });

    // Fails when the bound is sent in the unit typed, the limits show before the server
    // answered them, or a change to the field leaves the answered limits on screen.
    it("a mirrored source sends its access and its bound in seconds, and shows the answered limits", async () => {
      serve({
        lists: "enforced",
        preview: () =>
          previewed({
            access_rule: {
              reader_policy: "source_permission_checked",
              stores_copy: true,
              later_matches: false,
              limits: ["groups_not_expanded"],
            },
            permission_lag_bound_min_s: 600,
            permission_lag_bound_max_s: 604_800,
            permission_lag_bound_default_s: 86_400,
          }),
      });
      open();
      await choose();
      fill();
      await waitFor(() => expect(mirroredRadio()).not.toHaveAttribute("aria-disabled", "true"));
      await userEvent.click(mirroredRadio());
      const trust = await screen.findByRole("spinbutton", { name: "Trust each list for" });
      expect(describedBy(trust)).toBe("Limits show when you review");
      type(trust, "2");
      await review();
      expect(sent(PREVIEW)).toEqual([{ ...BODY, access: "mirrored", permission_lag_bound_s: 7200 }]);
      expect(describedBy(trust)).toBe(
        "Between 10 minutes and 168 hours, the cap a platform admin sets for this deployment; 24 hours when left empty",
      );
      await userEvent.click(screen.getByRole("radio", { name: "Minutes" }));
      expect(describedBy(trust)).toBe("Limits show when you review");
      await review();
      expect(sent(PREVIEW).at(-1)).toEqual({ ...BODY, access: "mirrored", permission_lag_bound_s: 120 });
    });

    // Fails when the server's refusal of the bound shows away from its field, or the
    // field loses what was typed.
    it("a refused bound shows under its field with the input kept", async () => {
      const words =
        "permission_lag_bound_s is at least 600 s on this deployment: each list must be read again before it expires";
      serve({
        lists: "enforced",
        preview: () => {
          throw refusal(422, "BAD_CONFIG", words);
        },
      });
      open();
      await choose();
      fill();
      await waitFor(() => expect(mirroredRadio()).not.toHaveAttribute("aria-disabled", "true"));
      await userEvent.click(mirroredRadio());
      const trust = await screen.findByRole("spinbutton", { name: "Trust each list for" });
      await userEvent.click(screen.getByRole("radio", { name: "Minutes" }));
      type(trust, "5");
      await review();
      expect(trust).toHaveAttribute("aria-invalid", "true");
      expect(describedBy(trust)).toBe(words);
      expect(trust).toHaveValue(5);
      // Said once, under the field, and not again in the form's alert.
      expect(screen.getAllByText(words)).toHaveLength(1);
      expect(alerts().filter((a) => a.includes(words))).toEqual([]);
      expect(await axeViolations(document.body)).toEqual([]);
    });
  });
});
