// Editing a registered worker source's selection from its row: what the dialog reads, what
// its preview and its save send, and the sentence for each answer. The requests are read at
// `post`, so a body is what the server would get.
import { act, cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { LONG_CALL_MS, post } from "../api";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import type { KnowledgeSourceDetail } from "../lib/knowledgeSources";
import { axeViolations } from "../test/axe";
import { WorkerSourceEditDialog } from "./WorkerSourceEdit";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  post: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const NS = { org: "acme", namespace: "docs" };
const INSPECT = "/v1/knowledge.source.inspect";
const PREVIEW = "/v1/knowledge.source.worker_preview";
const REGISTER = "/v1/knowledge.source.worker_register";
const RESOURCES = "/v1/knowledge.source.worker_resources";

const SOURCE_ID = "0b9d7c1e-5a55-4a0e-9a53-6f0f4d1f3c11";
const WORKER_ID = "5f0c2f0a-3d0e-4b57-8a37-2b6f0d1c9e42";
const CONNECTION_ID = "9a1b2c3d-4e5f-4a6b-8c7d-0e1f2a3b4c5d";
const DIGEST = "ab".repeat(32);
const STALE = "The source changed, or the preview expired: preview again.";
const UPGRADING = "This server is being upgraded: try again.";

/** A refreshed registration as the server answers its owner on inspect. */
const DETAIL: KnowledgeSourceDetail = {
  name: "wiki",
  kind: "mcp",
  credential_mode: "worker",
  access: "mirrored",
  access_rule: { reader_policy: "owner_only", stores_copy: true, later_matches: false },
  config: {},
  created_by: "alice",
  created_at: "2026-01-01T00:00:00Z",
  owned_by_caller: true,
  paused: false,
  worker: {
    mode: "selected_refresh",
    interval_seconds: 900,
    resource_count: 2,
    worker_id: WORKER_ID,
    profile_digest: DIGEST,
    connection_id: CONNECTION_ID,
    status: "ok",
    last_synced_at: "",
    requested_at: "",
    source_id: SOURCE_ID,
    team_access: false,
    resources: ["page/b", "page/a"],
  },
  sync: {
    requested_at: "",
    last_synced_at: "",
    status: "",
    documents_seen: 0,
    changed: 0,
    removed: 0,
    unconverted: 0,
    unconverted_reasons: {},
    skipped: 0,
    error: "",
  },
  documents: [],
};

/** The same source read live by the collection's members too. */
const TEAM: KnowledgeSourceDetail = {
  ...DETAIL,
  access_rule: { reader_policy: "current_team_access", stores_copy: false, later_matches: false },
  worker: { ...DETAIL.worker, mode: "live", interval_seconds: null, team_access: true },
};

const soon = () => Math.floor(Date.now() / 1000) + 600;

const previewed = (over: Record<string, unknown> = {}) => ({
  status: "ok",
  reader_policy: "owner_only",
  stores_copy: true,
  disclosure: "Loom reads each resource through the owner's account and keeps a copy.",
  selected: 2,
  fingerprint: "f".repeat(64),
  evidence: "sealed-evidence",
  expires_at: soon(),
  adds: 1,
  removes: 1,
  keeps: 1,
  team_links_end: false,
  retiring: 2,
  ...over,
});

type Handler = (body: Record<string, unknown>, signal?: AbortSignal) => unknown;

/** Answer each of the dialog's calls; a call with no handler fails the test. */
function serve(handlers: { inspect?: Handler; preview?: Handler; register?: Handler; resources?: Handler }) {
  const byPath: Record<string, Handler | undefined> = {
    [INSPECT]: handlers.inspect ?? (() => DETAIL),
    [PREVIEW]: handlers.preview,
    [REGISTER]: handlers.register,
    [RESOURCES]: handlers.resources,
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

function open() {
  const onOpenChange = vi.fn();
  const onSaved = vi.fn();
  render(
    <WorkerSourceEditDialog open onOpenChange={onOpenChange} {...NS} name="wiki" noun="collection" onSaved={onSaved} />,
  );
  return { onOpenChange, onSaved };
}

const field = () => screen.findByRole<HTMLTextAreaElement>("textbox", { name: "Resource ids" });
const button = (name: string) => screen.getByRole("button", { name });
const type = async (text: string) => fireEvent.change(await field(), { target: { value: text } });

/** Type a selection and preview it, up to the answer. */
async function preview(text = "page/a\npage/c") {
  await type(text);
  fireEvent.click(button("Preview"));
  await waitFor(() => expect(sent(PREVIEW).length).toBeGreaterThan(0));
  await waitFor(() => expect(button("Preview")).not.toBeDisabled());
}

describe("WorkerSourceEditDialog", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    vi.restoreAllMocks();
  });

  // Fails when the field reorders or drops a stored id, when the dialog says nothing of how
  // the source reads, or when an unchanged selection can be previewed.
  it("the dialog opens with the stored selection", async () => {
    let answer!: (detail: KnowledgeSourceDetail) => void;
    serve({ inspect: () => new Promise((resolve) => (answer = resolve)) });
    open();
    expect(screen.getByRole("dialog", { name: "Edit the selection of wiki" })).toBeInTheDocument();
    // While the ids load there is no field, and neither button can be used.
    expect(await screen.findByText("Loading the selection")).toBeInTheDocument();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(button("Preview")).toBeDisabled();
    expect(button("Save")).toBeDisabled();
    await act(async () => answer(DETAIL));
    expect((await field()).value).toBe("page/b\npage/a");
    expect(sent(INSPECT)).toEqual([{ ...NS, name: "wiki" }]);
    expect(screen.getByText("refreshed every 15 minutes")).toBeInTheDocument();
    expect(screen.getByText("Loom keeps a copy of each document.")).toBeInTheDocument();
    expect(screen.getByText("Nothing changed")).toBeInTheDocument();
    expect(button("Preview")).toBeDisabled();
    expect(button("Save")).toBeDisabled();
    expect(await axeViolations(document.body)).toEqual([]);
    cleanup();

    // A live source keeps no copy, and the dialog says so.
    serve({ inspect: () => TEAM });
    open();
    await field();
    expect(screen.getByText("read live")).toBeInTheDocument();
    expect(screen.getByText("Read from the provider when asked; no copy is kept.")).toBeInTheDocument();
  });

  // Fails when the request changes anything of the registration but its selection, drops
  // `replaces`, or when the dialog words a count the server did not answer.
  it("the preview shows its counts and the team sentence", async () => {
    const disclosure = "Each read asks the worker for the current resource through the owner's account.";
    serve({
      inspect: () => TEAM,
      preview: () =>
        previewed({
          reader_policy: "current_team_access",
          stores_copy: false,
          disclosure,
          team_links_end: true,
          retiring: 0,
        }),
    });
    open();
    // Blank lines go and surrounding space is trimmed.
    await preview("page/a\n\n   page/c  \n");
    expect(sent(PREVIEW)).toEqual([
      {
        ...NS,
        name: "wiki",
        worker_id: WORKER_ID,
        profile_digest: DIGEST,
        connection_id: CONNECTION_ID,
        mode: "live",
        interval_seconds: null,
        team_access: true,
        selection: [
          { type: "resource", id: "page/a" },
          { type: "resource", id: "page/c" },
        ],
        replaces: SOURCE_ID,
      },
    ]);
    expect(screen.getByText("Adds 1, removes 1, keeps 1.")).toBeInTheDocument();
    expect(screen.getByText("No stored copy is removed.")).toBeInTheDocument();
    expect(screen.getByText(disclosure)).toBeInTheDocument();
    expect(screen.getByText("Members who linked this source must link it again.")).toBeInTheDocument();
    expect(button("Save")).not.toBeDisabled();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when the registration is sent with another body than the preview's, without its
  // proof, or when the toast says every stored copy goes where the answer counts some.
  it("save registers with the replaced source", async () => {
    const answer = previewed();
    serve({
      preview: () => answer,
      register: () => ({ status: "ok", source_id: SOURCE_ID, name: "wiki", copies: "retiring", retiring: 2 }),
    });
    const { onOpenChange, onSaved } = open();
    await preview();
    expect(screen.getByText("2 stored copies will be removed.")).toBeInTheDocument();
    expect(screen.queryByText("Members who linked this source must link it again.")).toBeNull();
    fireEvent.click(button("Save"));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(sent(REGISTER)).toEqual([
      { ...(sent(PREVIEW)[0] as object), fingerprint: answer.fingerprint, evidence: answer.evidence },
    ]);
    expect((sent(REGISTER)[0] as { replaces: string }).replaces).toBe(SOURCE_ID);
    expect(toast).toHaveBeenCalledWith("Saved wiki. 2 stored copies will be removed.", "ok");
    expect(onOpenChange).toHaveBeenCalledWith(false);
    cleanup();
    vi.clearAllMocks();

    // One copy is one copy, and a kept word says so.
    serve({
      preview: () => previewed({ retiring: 1 }),
      register: () => ({ status: "ok", source_id: SOURCE_ID, name: "wiki", copies: "kept", retiring: 0 }),
    });
    open();
    await preview();
    expect(screen.getByText("1 stored copy will be removed.")).toBeInTheDocument();
    fireEvent.click(button("Save"));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Saved wiki. Stored copies are kept.", "ok"));
  });

  // Fails when a refused save keeps a preview the server no longer honours, or closes the
  // dialog as if it had saved.
  it("a stale answer asks for a new preview", async () => {
    serve({ preview: () => previewed(), register: () => ({ status: "stale" }) });
    const { onOpenChange, onSaved } = open();
    await preview();
    fireEvent.click(button("Save"));
    expect(await screen.findByRole("alert")).toHaveTextContent(STALE);
    expect(screen.queryByText("Adds 1, removes 1, keeps 1.")).toBeNull();
    expect(button("Save")).toBeDisabled();
    // The typed selection stays, and can be previewed again.
    expect((await field()).value).toBe("page/a\npage/c");
    expect(button("Preview")).not.toBeDisabled();
    expect(onSaved).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  // Fails when a preview past its expiry can still be sent: on the timer, or at a click
  // that lands before the timer ran.
  it("an expired preview cannot be saved", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    onTestFinished(() => {
      vi.useRealTimers();
    });
    serve({ preview: () => previewed(), register: () => ({ status: "ok", name: "wiki", copies: "kept" }) });
    open();
    await preview();
    expect(button("Save")).not.toBeDisabled();
    act(() => {
      vi.advanceTimersByTime(601_000);
    });
    expect(screen.getByRole("alert")).toHaveTextContent(STALE);
    expect(screen.queryByText("Adds 1, removes 1, keeps 1.")).toBeNull();
    expect(button("Save")).toBeDisabled();

    // The clock passes the expiry with no timer run in between: the click checks it.
    fireEvent.click(button("Preview"));
    await waitFor(() => expect(sent(PREVIEW)).toHaveLength(2));
    await waitFor(() => expect(button("Save")).not.toBeDisabled());
    expect(screen.queryByRole("alert")).toBeNull();
    vi.setSystemTime(Date.now() + 601_000);
    fireEvent.click(button("Save"));
    expect(screen.getByRole("alert")).toHaveTextContent(STALE);
    expect(button("Save")).toBeDisabled();
    expect(sent(REGISTER)).toEqual([]);
  });

  // Fails when a save could send a preview of another selection than the one shown.
  it("editing after a preview discards it", async () => {
    serve({ preview: () => previewed(), register: () => ({ status: "ok", name: "wiki", copies: "kept" }) });
    open();
    await preview();
    expect(screen.getByText("Adds 1, removes 1, keeps 1.")).toBeInTheDocument();
    await type("page/a\npage/c\npage/d");
    expect(screen.queryByText("Adds 1, removes 1, keeps 1.")).toBeNull();
    expect(screen.queryByText("2 stored copies will be removed.")).toBeNull();
    expect(button("Save")).toBeDisabled();
    // Typing the previewed ids back does not bring the preview back.
    await type("page/a\npage/c");
    expect(button("Save")).toBeDisabled();
    expect(sent(REGISTER)).toEqual([]);
  });

  // Fails when a selection the server refuses whole costs the person a round trip, or is
  // refused without naming what is wrong with it.
  it("a repeated id and a selection over the bound are named and not sent", async () => {
    serve({});
    open();
    await type("page/a\npage/c\n page/a ");
    expect(screen.getByText("page/a is listed more than once.")).toBeInTheDocument();
    expect(await field()).toHaveAccessibleDescription("page/a is listed more than once.");
    expect(button("Preview")).toBeDisabled();
    const many = Array.from({ length: 241 }, (_, n) => `page/${n}`).join("\n");
    await type(many);
    expect(screen.getByText("A source reads at most 240 resources: this lists 241.")).toBeInTheDocument();
    expect(button("Preview")).toBeDisabled();
    await type("  \n\n");
    expect(screen.getByText("List at least one resource id.")).toBeInTheDocument();
    expect(button("Preview")).toBeDisabled();
    // The bound itself is a selection the server takes.
    await type(many.slice(0, many.lastIndexOf("\n")));
    expect(screen.queryByText(/at most 240/)).toBeNull();
    expect(button("Preview")).not.toBeDisabled();
    // The stored ids in another order are a change; in the stored order they are none.
    await type("page/a\npage/b");
    expect(button("Preview")).not.toBeDisabled();
    await type(" page/b\n\npage/a\n");
    expect(screen.getByText("Nothing changed")).toBeInTheDocument();
    expect(button("Preview")).toBeDisabled();
    expect(sent(PREVIEW)).toEqual([]);
  });

  // Fails when a replica that reads no `replaces` is worded as a name clash, or when its
  // preview of a source that is not this one can be saved.
  it("a replica that does not replace selections says the server is being upgraded", async () => {
    const preview1 = vi.fn<Handler>(() => ({ status: "name_taken" }));
    serve({ preview: preview1, register: () => ({ status: "name_taken" }) });
    const { onSaved } = open();
    await preview();
    expect(screen.getByRole("alert")).toHaveTextContent(UPGRADING);
    expect(screen.getByRole("alert")).not.toHaveTextContent("That name is taken");
    expect(button("Save")).toBeDisabled();
    // The preview answered by a current replica, the save by one that is not.
    preview1.mockImplementation(() => previewed());
    fireEvent.click(button("Preview"));
    await waitFor(() => expect(button("Save")).not.toBeDisabled());
    fireEvent.click(button("Save"));
    expect(await screen.findByRole("alert")).toHaveTextContent(UPGRADING);
    expect(onSaved).not.toHaveBeenCalled();
    // An answer that carries no change is a preview of another source than the one edited.
    const { adds: _adds, removes: _removes, keeps: _keeps, ...unrelated } = previewed();
    preview1.mockImplementation(() => unrelated);
    fireEvent.click(button("Preview"));
    await waitFor(() => expect(sent(PREVIEW)).toHaveLength(3));
    await waitFor(() => expect(button("Preview")).not.toBeDisabled());
    expect(screen.getByRole("alert")).toHaveTextContent(UPGRADING);
    expect(button("Save")).toBeDisabled();
  });

  // Fails when an answer that holds no ids opens an empty field, which a save would store
  // as the selection.
  it("an answer without the selection offers a retry", async () => {
    const inspect = vi
      .fn<Handler>()
      // Another replica answered: the block carries neither the ids nor the id.
      .mockImplementationOnce(() => ({ ...DETAIL, worker: { mode: "selected_refresh", resource_count: 2 } }))
      // The caller is no longer the owner.
      .mockImplementationOnce(() => ({ ...DETAIL, worker: { ...DETAIL.worker, resources: null, source_id: null } }))
      .mockImplementation(() => DETAIL);
    serve({ inspect });
    open();
    expect(await screen.findByText("The selection could not be read. Try again.")).toBeInTheDocument();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(button("Preview")).toBeDisabled();
    expect(button("Save")).toBeDisabled();
    fireEvent.click(button("Retry"));
    await waitFor(() => expect(inspect).toHaveBeenCalledTimes(2));
    expect(await screen.findByText("The selection could not be read. Try again.")).toBeInTheDocument();
    fireEvent.click(button("Retry"));
    expect((await field()).value).toBe("page/b\npage/a");
    expect(screen.queryByText("The selection could not be read. Try again.")).toBeNull();
  });

  // Fails when the ids of a private source outlive the dialog in the browser.
  it("the ids are in neither browser store", async () => {
    const stored = vi.spyOn(Storage.prototype, "setItem");
    serve({ preview: () => previewed(), register: () => ({ status: "ok", name: "wiki", copies: "none" }) });
    const { onSaved } = open();
    await preview();
    fireEvent.click(button("Save"));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    const ids = ["page/a", "page/b", "page/c"];
    const holds = (text: string) => ids.some((id) => text.includes(id));
    expect(stored.mock.calls.filter(([key, value]) => holds(key) || holds(value))).toEqual([]);
    for (const store of [localStorage, sessionStorage])
      for (let n = 0; n < store.length; n++) {
        const key = store.key(n) ?? "";
        expect(holds(key) || holds(store.getItem(key) ?? "")).toBe(false);
      }
    expect(holds(decodeURIComponent(window.location.href))).toBe(false);
  });

  // Fails when a check that runs for minutes cannot be stopped, is cut at the default
  // request bound, or when stopping it reads as a failure.
  it("cancel stops a pending preview and keeps the dialog", async () => {
    const bound = vi.spyOn(AbortSignal, "timeout");
    let signalSent: AbortSignal | undefined;
    serve({
      preview: (_body, signal) =>
        new Promise((_resolve, reject) => {
          signalSent = signal;
          signal?.addEventListener("abort", () => reject(signal.reason));
        }),
    });
    const { onOpenChange } = open();
    await type("page/a\npage/c");
    fireEvent.click(button("Preview"));
    expect(
      await screen.findByText("Checking access to each resource. This can take a few minutes for a large selection."),
    ).toBeInTheDocument();
    expect(bound.mock.calls.map(([ms]) => ms)).toContain(LONG_CALL_MS);
    expect(await field()).toBeDisabled();
    expect(button("Save")).toBeDisabled();
    expect(signalSent?.aborted).toBe(false);
    fireEvent.click(button("Cancel"));
    await waitFor(() => expect(signalSent?.aborted).toBe(true));
    await waitFor(() => expect(button("Preview")).not.toBeDisabled());
    expect(screen.queryByText(/Checking access/)).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(onOpenChange).not.toHaveBeenCalled();
    expect((await field()).value).toBe("page/a\npage/c");
    // With no check running, Cancel closes the dialog.
    fireEvent.click(button("Cancel"));
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  // Fails when a refusal reads as a success, loses the server's word, or leaves the owner
  // without the way to change what this dialog does not.
  it("a refused preview says why, and a denied one names what the dialog does not change", async () => {
    const answer = vi.fn<Handler>();
    serve({ preview: answer });
    open();
    await type("page/a\npage/c");
    const refused = async (status: string) => {
      answer.mockImplementationOnce(() => ({ status }));
      const before = sent(PREVIEW).length;
      fireEvent.click(button("Preview"));
      await waitFor(() => expect(sent(PREVIEW)).toHaveLength(before + 1));
      await waitFor(() => expect(button("Preview")).not.toBeDisabled());
      expect(button("Save")).toBeDisabled();
      return screen.getByRole("alert");
    };
    const only =
      "Only the selection changes here: to change the mode, interval, connection or team access, retire the source and register it again.";
    const denied = await refused("denied");
    expect(denied).toHaveTextContent("Access was denied at the source");
    expect(denied).toHaveTextContent(only);
    for (const [status, words] of [
      ["unavailable", "The source worker is unavailable"],
      ["overloaded", "The source worker is busy: it is tried again"],
      ["timeout", "The source worker did not answer in time"],
      // A word this dashboard does not know is shown as sent.
      ["quarantined", "quarantined"],
    ] as const) {
      const alert = await refused(status);
      expect(alert).toHaveTextContent(words);
      expect(alert).not.toHaveTextContent(only);
    }
  });

  // Fails when a failed read or call leaves the dialog silent, or shows a raw response.
  it("a failed read or call shows the error line", async () => {
    const failure = () =>
      new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "the store did not answer" });
    const inspect = vi
      .fn<Handler>()
      .mockImplementationOnce(() => Promise.reject(failure()))
      .mockImplementation(() => DETAIL);
    serve({ inspect, preview: () => Promise.reject(failure()) });
    open();
    expect(await screen.findByRole("alert")).toHaveTextContent("the store did not answer");
    expect(screen.queryByRole("textbox")).toBeNull();
    fireEvent.click(button("Retry"));
    await field();
    expect(screen.queryByRole("alert")).toBeNull();
    await preview();
    expect(screen.getByRole("alert")).toHaveTextContent("the store did not answer");
    expect(button("Save")).toBeDisabled();
  });

  /** The account's list as the picker reads it: two resources the source does not hold. */
  const listed = () => ({
    status: "ok",
    items: [
      { id: "page/c", title: "Charts" },
      { id: "page/a", title: "Almanac" },
    ],
    next_cursor: null,
    complete: true,
  });

  // Fails when the picker lists another account than the source's, keeps a selection of
  // its own, or when the preview sends anything but the lines and the ticks together.
  it("picked ids are the ids the preview sends", async () => {
    serve({ preview: () => previewed(), resources: listed });
    open();
    await field();
    expect(sent(RESOURCES)).toEqual([]);
    fireEvent.click(button("Pick from a list"));
    // A stored id is ticked, in whatever order the account lists it.
    expect(await screen.findByRole("checkbox", { name: "Almanac" })).toBeChecked();
    expect(sent(RESOURCES)).toEqual([
      { ...NS, worker_id: WORKER_ID, profile_digest: DIGEST, connection_id: CONNECTION_ID, query: "" },
    ]);
    fireEvent.click(screen.getByRole("checkbox", { name: "Charts" }));
    expect((await field()).value).toBe("page/b\npage/a\npage/c");
    fireEvent.click(button("Preview"));
    await waitFor(() => expect(sent(PREVIEW)).toHaveLength(1));
    expect((sent(PREVIEW)[0] as { selection: unknown }).selection).toEqual([
      { type: "resource", id: "page/b" },
      { type: "resource", id: "page/a" },
      { type: "resource", id: "page/c" },
    ]);
    await waitFor(() => expect(button("Save")).not.toBeDisabled());
    expect(await axeViolations(document.body)).toEqual([]);
    // Unticking back to the stored selection is no change to preview.
    fireEvent.click(screen.getByRole("checkbox", { name: "Charts" }));
    expect(screen.getByText("Nothing changed")).toBeInTheDocument();
    expect(button("Preview")).toBeDisabled();
  });

  // Fails when a save could send a preview of another selection than the ticks show, or
  // when a tick lands while the selection is being checked.
  it("a pick after a preview clears the preview", async () => {
    let answer!: (out: unknown) => void;
    const check = vi
      .fn<Handler>()
      .mockImplementationOnce(() => previewed())
      .mockImplementation(() => new Promise((resolve) => (answer = resolve)));
    serve({ preview: check, register: () => ({ status: "ok", name: "wiki", copies: "kept" }), resources: listed });
    open();
    await preview();
    expect(screen.getByText("Adds 1, removes 1, keeps 1.")).toBeInTheDocument();
    fireEvent.click(button("Pick from a list"));
    fireEvent.click(await screen.findByRole("checkbox", { name: "Charts" }));
    expect(screen.queryByText("Adds 1, removes 1, keeps 1.")).toBeNull();
    expect(button("Save")).toBeDisabled();
    expect((await field()).value).toBe("page/a");
    // While the selection is checked its ticks hold, as its lines do.
    fireEvent.click(button("Preview"));
    await waitFor(() => expect(sent(PREVIEW)).toHaveLength(2));
    expect(screen.getByRole("checkbox", { name: "Almanac" })).toBeDisabled();
    await act(async () => answer(previewed()));
    await waitFor(() => expect(screen.getByRole("checkbox", { name: "Almanac" })).not.toBeDisabled());
    expect(sent(REGISTER)).toEqual([]);
  });
});
