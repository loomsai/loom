// Registering a worker source from a connected account: what the dialog offers for what the
// profile approves, what its preview and its save send, and the sentence for each answer.
// The requests are read at `post`, so a body is what the server would get.
import { act, cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { post } from "../api";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { WorkerSourceAddDialog } from "./WorkerSourceAdd";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  post: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const NS = { org: "acme", namespace: "docs" };
const PREVIEW = "/v1/knowledge.source.worker_preview";
const REGISTER = "/v1/knowledge.source.worker_register";
const RESOURCES = "/v1/knowledge.source.worker_resources";

const ACCOUNT = {
  workerId: "5f0c2f0a-3d0e-4b57-8a37-2b6f0d1c9e42",
  profileDigest: "ab".repeat(32),
  connectionId: "9a1b2c3d-4e5f-4a6b-8c7d-0e1f2a3b4c5d",
};
/** What every request sends of the account the dialog was opened on. */
const SENT = {
  ...NS,
  worker_id: ACCOUNT.workerId,
  profile_digest: ACCOUNT.profileDigest,
  connection_id: ACCOUNT.connectionId,
};
const ALL_MODES = ["selected_refresh", "snapshot", "live"];
const NO_LONGER_HOLDS = "The preview no longer holds: preview again.";
const DISCLOSURE = "Each read asks the worker for the current resource through the owner's account.";

const soon = () => Math.floor(Date.now() / 1000) + 600;

const previewed = (over: Record<string, unknown> = {}) => ({
  status: "ok",
  reader_policy: "owner_only",
  stores_copy: false,
  disclosure: DISCLOSURE,
  selected: 2,
  fingerprint: "f".repeat(64),
  evidence: "sealed-evidence",
  expires_at: soon(),
  ...over,
});

type Handler = (body: Record<string, unknown>, signal?: AbortSignal) => unknown;

/** Answer each of the dialog's calls; a call with no handler fails the test. */
function serve(handlers: { preview?: Handler; register?: Handler; resources?: Handler }) {
  const byPath: Record<string, Handler | undefined> = {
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
    .map(([, body]) => body as Record<string, unknown>);

function open(approvedModes: string[] = ALL_MODES, approvedTeamAccess = false) {
  const onOpenChange = vi.fn();
  const onAdded = vi.fn();
  const onUnserved = vi.fn();
  render(
    <WorkerSourceAddDialog
      open
      onOpenChange={onOpenChange}
      {...NS}
      account={ACCOUNT}
      approvedModes={approvedModes}
      approvedTeamAccess={approvedTeamAccess}
      onAdded={onAdded}
      onUnserved={onUnserved}
    />,
  );
  return { onOpenChange, onAdded, onUnserved };
}

const nameField = () => screen.getByRole<HTMLInputElement>("textbox", { name: "Name" });
const idsField = () => screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Resource ids" });
const button = (name: string) => screen.getByRole("button", { name });
const radio = (name: string) => screen.getByRole("radio", { name });
const fill = (name: string, ids: string) => {
  fireEvent.change(nameField(), { target: { value: name } });
  fireEvent.change(idsField(), { target: { value: ids } });
};

/** Press Preview and wait for its answer. */
async function preview() {
  const before = sent(PREVIEW).length;
  fireEvent.click(button("Preview"));
  await waitFor(() => expect(sent(PREVIEW)).toHaveLength(before + 1));
  await waitFor(() => expect(button("Preview")).not.toBeDisabled());
}

describe("WorkerSourceAddDialog", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    vi.restoreAllMocks();
  });

  // Fails when the picker lists another account than the row's, when a tick is not what the
  // preview sends, or when a first registration names a source to replace.
  it("the registration dialog previews the picked ids", async () => {
    serve({
      preview: () => previewed(),
      resources: () => ({
        status: "ok",
        items: [
          { id: "doc:4f2a", title: "Tide tables" },
          { id: "doc:91c0", title: "Lamp room rota" },
        ],
        next_cursor: null,
        complete: true,
      }),
    });
    open();
    expect(screen.getByRole("dialog", { name: "Add a worker source" })).toBeInTheDocument();
    // Nothing is asked of the account until the person asks.
    expect(vi.mocked(post)).not.toHaveBeenCalled();
    expect(button("Preview")).toBeDisabled();
    expect(button("Add source")).toBeDisabled();
    fireEvent.change(nameField(), { target: { value: " Wiki " } });
    fireEvent.click(button("Pick from a list"));
    fireEvent.click(await screen.findByRole("checkbox", { name: "Lamp room rota" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Tide tables" }));
    expect(sent(RESOURCES)).toEqual([{ ...SENT, query: "" }]);
    await preview();
    expect(sent(PREVIEW)).toEqual([
      {
        ...SENT,
        name: "wiki",
        mode: "live",
        interval_seconds: null,
        team_access: false,
        selection: [
          { type: "resource", id: "doc:91c0" },
          { type: "resource", id: "doc:4f2a" },
        ],
      },
    ]);
    expect(button("Add source")).not.toBeDisabled();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when the lines and the ticks hold two lists, so a typed id is lost at a tick or a
  // ticked one at a keystroke.
  it("typed and picked ids are one selection", async () => {
    serve({
      preview: () => previewed(),
      resources: () => ({ status: "ok", items: [{ id: "doc:4f2a", title: "Tide tables" }], complete: true }),
    });
    open();
    fill("wiki", "page/x\ndoc:4f2a");
    fireEvent.click(button("Pick from a list"));
    const tides = await screen.findByRole("checkbox", { name: "Tide tables" });
    expect(tides).toBeChecked();
    fireEvent.click(tides);
    expect(idsField().value).toBe("page/x");
    fireEvent.click(tides);
    expect(idsField().value).toBe("page/x\ndoc:4f2a");
    fireEvent.change(idsField(), { target: { value: "page/x\ndoc:4f2a\npage/y" } });
    expect(tides).toBeChecked();
    await preview();
    expect(sent(PREVIEW)[0].selection).toEqual([
      { type: "resource", id: "page/x" },
      { type: "resource", id: "doc:4f2a" },
      { type: "resource", id: "page/y" },
    ]);
  });

  // Fails when a mode the collection did not approve can be chosen, when a copying mode is
  // the one chosen at the start, or when one approved mode still asks for a choice.
  it("the modes offered are the approved ones, live first", async () => {
    serve({ preview: () => previewed() });
    open(["snapshot", "live", "mirror"]);
    expect(screen.getAllByRole("radio").map((each) => each.getAttribute("aria-label"))).toEqual(["Live", "Snapshot"]);
    expect(radio("Live")).toBeChecked();
    expect(radio("Live")).toHaveAccessibleDescription("Reads a resource when someone asks and keeps no copy.");
    expect(radio("Snapshot")).toHaveAccessibleDescription("Keeps a copy of each resource, read once.");
    cleanup();

    open(["selected_refresh"]);
    expect(screen.queryByRole("radio")).toBeNull();
    expect(
      screen.getByText("Scheduled refresh. Keeps a copy of each resource and reads it again on a schedule."),
    ).toBeInTheDocument();
    fill("wiki", "page/x");
    await preview();
    expect(sent(PREVIEW)[0]).toMatchObject({ mode: "selected_refresh", interval_seconds: 3600 });
  });

  // Fails when a live or snapshot source is sent an interval the server refuses, when the
  // minutes are sent as seconds, or when an interval outside the server's bounds is sent.
  it("an interval is asked for selected refresh only and sent in seconds", async () => {
    serve({ preview: () => previewed() });
    open();
    fill("wiki", "page/x");
    expect(screen.queryByRole("spinbutton")).toBeNull();
    await preview();
    fireEvent.click(radio("Snapshot"));
    expect(screen.queryByRole("spinbutton")).toBeNull();
    await preview();
    fireEvent.click(radio("Scheduled refresh"));
    const every = screen.getByRole<HTMLInputElement>("spinbutton", { name: "Refresh every (minutes)" });
    expect(every.value).toBe("60");
    await preview();
    fireEvent.change(every, { target: { value: "5" } });
    await preview();
    expect(sent(PREVIEW).map(({ mode, interval_seconds }) => [mode, interval_seconds])).toEqual([
      ["live", null],
      ["snapshot", null],
      ["selected_refresh", 3600],
      ["selected_refresh", 300],
    ]);
    for (const out of ["4", "1441", "7.5", ""]) {
      fireEvent.change(every, { target: { value: out } });
      expect(every).toHaveAccessibleDescription("A whole number of minutes, 5 to 1,440.");
      expect(button("Preview")).toBeDisabled();
    }
    fireEvent.change(every, { target: { value: "1440" } });
    expect(button("Preview")).not.toBeDisabled();
  });

  // Fails when team reads are offered where the collection did not approve them or for a
  // mode that keeps a copy, or when a tick made for live is sent with another mode.
  it("team access is offered only for a live source on a profile that approves it", async () => {
    const team = "Other members can read it through their own accounts";
    serve({ preview: () => previewed() });
    open(ALL_MODES, true);
    fill("wiki", "page/x");
    fireEvent.click(screen.getByRole("checkbox", { name: team }));
    await preview();
    fireEvent.click(radio("Snapshot"));
    expect(screen.queryByRole("checkbox", { name: team })).toBeNull();
    await preview();
    expect(sent(PREVIEW).map(({ mode, team_access }) => [mode, team_access])).toEqual([
      ["live", true],
      ["snapshot", false],
    ]);
    cleanup();

    open(ALL_MODES, false);
    expect(screen.queryByRole("checkbox", { name: team })).toBeNull();
  });

  // Fails when the dialog words who reads or what is kept by itself, drops the server's
  // sentence, or lets a source be added before the person saw them or without the server
  // stating both.
  it("the preview shows who reads and whether a copy is kept", async () => {
    const answer = vi.fn<Handler>(() => previewed());
    serve({ preview: answer });
    open(ALL_MODES, true);
    fill("wiki", "page/x\npage/y");
    let stop!: (out: unknown) => void;
    answer.mockImplementationOnce(() => new Promise((resolve) => (stop = resolve)));
    fireEvent.click(button("Preview"));
    expect(await screen.findByText("Checking each resource through your account")).toBeInTheDocument();
    expect(nameField()).toBeDisabled();
    expect(button("Add source")).toBeDisabled();
    const holds = soon();
    await act(async () => stop(previewed({ expires_at: holds })));
    expect(screen.getByText("Only you, through your own account.")).toBeInTheDocument();
    expect(screen.getByText("None: Loom keeps no copy.")).toBeInTheDocument();
    expect(screen.getByText(DISCLOSURE)).toBeInTheDocument();
    expect(screen.getByText("2 selected")).toBeInTheDocument();
    const clock = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" }).format(holds * 1000);
    expect(screen.getByText(clock)).toBeInTheDocument();
    expect(button("Add source")).not.toBeDisabled();
    expect(await axeViolations(document.body)).toEqual([]);

    answer.mockImplementation(() =>
      previewed({ reader_policy: "current_team_access", stores_copy: true, disclosure: "Kept and shared." }),
    );
    fireEvent.click(radio("Snapshot"));
    await preview();
    expect(screen.getByText("Members of the collection, each through their own linked account.")).toBeInTheDocument();
    expect(screen.getByText("Loom stores a copy of each resource.")).toBeInTheDocument();
    expect(screen.getByText("Kept and shared.")).toBeInTheDocument();
    expect(screen.queryByText(DISCLOSURE)).toBeNull();
    expect(button("Add source")).not.toBeDisabled();

    // An answer that leaves either unsaid, or says it in a word this dashboard has no
    // sentence for, is shown and cannot be added.
    answer.mockImplementation(() => previewed({ reader_policy: "everyone" }));
    await preview();
    expect(screen.getByText("This server states a rule this dashboard does not know.")).toBeInTheDocument();
    expect(button("Add source")).toBeDisabled();
    answer.mockImplementation(() => previewed({ stores_copy: null }));
    await preview();
    expect(screen.getByText("Only you, through your own account.")).toBeInTheDocument();
    expect(screen.getByText("This server does not say whether a copy is kept.")).toBeInTheDocument();
    expect(button("Add source")).toBeDisabled();
    fireEvent.click(button("Add source"));
    expect(sent(REGISTER)).toEqual([]);
  });

  // Fails when Add source could register a preview of other values than the fields show.
  it("a change after a preview clears it", async () => {
    serve({ preview: () => previewed(), register: () => ({ status: "ok", name: "wiki" }) });
    open(ALL_MODES, true);
    fill("wiki", "page/x");
    const changes: (() => void)[] = [
      () => fireEvent.change(nameField(), { target: { value: "wiki2" } }),
      () => fireEvent.click(radio("Scheduled refresh")),
      () => fireEvent.change(screen.getByRole("spinbutton"), { target: { value: "30" } }),
      () => fireEvent.click(radio("Live")),
      () => fireEvent.click(screen.getByRole("checkbox", { name: /Other members/ })),
      () => fireEvent.change(idsField(), { target: { value: "page/x\npage/y" } }),
    ];
    for (const change of changes) {
      await preview();
      expect(button("Add source")).not.toBeDisabled();
      change();
      expect(screen.queryByText("Only you, through your own account.")).toBeNull();
      expect(button("Add source")).toBeDisabled();
    }
    // Typing the previewed ids back does not bring the preview back.
    await preview();
    fireEvent.change(idsField(), { target: { value: "page/x" } });
    fireEvent.change(idsField(), { target: { value: "page/x\npage/y" } });
    expect(button("Add source")).toBeDisabled();
    expect(sent(REGISTER)).toEqual([]);
  });

  // Fails when the registration is sent with another body than the preview's, without its
  // proof, or when the list behind the dialog keeps showing no such source.
  it("add registers with the preview's fingerprint and evidence, then reads the list again", async () => {
    const answer = previewed();
    serve({ preview: () => answer, register: () => ({ status: "ok", source_id: "s-1", name: "wiki" }) });
    const { onOpenChange, onAdded, onUnserved } = open();
    fill("Wiki", "page/x\npage/y");
    await preview();
    fireEvent.click(button("Add source"));
    await waitFor(() => expect(onAdded).toHaveBeenCalledTimes(1));
    expect(sent(REGISTER)).toEqual([
      { ...sent(PREVIEW)[0], fingerprint: answer.fingerprint, evidence: answer.evidence },
    ]);
    expect(sent(REGISTER)[0]).not.toHaveProperty("replaces");
    expect(toast).toHaveBeenCalledWith("Source wiki added.", "ok");
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(onUnserved).not.toHaveBeenCalled();
  });

  // Fails when a name another source holds reads as a failure of the account, at the
  // preview or at a save that lost the name meanwhile.
  it("a taken name says so", async () => {
    const taken = "A source already has this name: choose another.";
    const answer = vi.fn<Handler>(() => ({ status: "name_taken" }));
    serve({ preview: answer, register: () => ({ status: "name_taken" }) });
    const { onAdded, onOpenChange } = open();
    fill("wiki", "page/x");
    await preview();
    expect(screen.getByRole("alert")).toHaveTextContent(taken);
    expect(button("Add source")).toBeDisabled();
    answer.mockImplementation(() => previewed());
    await preview();
    expect(screen.queryByRole("alert")).toBeNull();
    fireEvent.click(button("Add source"));
    expect(await screen.findByRole("alert")).toHaveTextContent(taken);
    expect(onAdded).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  // Fails when a refused save keeps a preview the server no longer honours, or closes the
  // dialog as if it had added the source.
  it("a stale answer asks for a new preview", async () => {
    serve({ preview: () => previewed(), register: () => ({ status: "stale" }) });
    const { onAdded, onOpenChange } = open();
    fill("wiki", "page/x");
    await preview();
    fireEvent.click(button("Add source"));
    expect(await screen.findByRole("alert")).toHaveTextContent(NO_LONGER_HOLDS);
    expect(screen.queryByText("Only you, through your own account.")).toBeNull();
    expect(button("Add source")).toBeDisabled();
    // What was entered stays, and can be previewed again.
    expect(nameField().value).toBe("wiki");
    expect(idsField().value).toBe("page/x");
    expect(button("Preview")).not.toBeDisabled();
    expect(onAdded).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  // Fails when a save that Loom was too busy to make reads as the worker's refusal, as one
  // that is tried again by itself, or costs the person the preview they can send again.
  it("a busy save says to try again and keeps the preview", async () => {
    const save = vi.fn<Handler>(() => ({ status: "overloaded" }));
    serve({ preview: () => previewed(), register: save });
    const { onAdded, onOpenChange } = open();
    fill("wiki", "page/x");
    await preview();
    fireEvent.click(button("Add source"));
    expect(await screen.findByRole("alert")).toHaveTextContent("Loom was busy and changed nothing: try again.");
    expect(screen.getByText("Only you, through your own account.")).toBeInTheDocument();
    expect(onAdded).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
    save.mockImplementation(() => ({ status: "ok", name: "wiki" }));
    fireEvent.click(button("Add source"));
    await waitFor(() => expect(onAdded).toHaveBeenCalledTimes(1));
    expect(sent(REGISTER)).toHaveLength(2);
    expect(sent(REGISTER)[1]).toEqual(sent(REGISTER)[0]);
    expect(sent(PREVIEW)).toHaveLength(1);
  });

  // Fails when a preview past its expiry can still be sent: on the timer, or at a click
  // that lands before the timer ran.
  it("an expired preview cannot be saved", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    onTestFinished(() => {
      vi.useRealTimers();
    });
    serve({ preview: () => previewed(), register: () => ({ status: "ok", name: "wiki" }) });
    open();
    fill("wiki", "page/x");
    await preview();
    expect(button("Add source")).not.toBeDisabled();
    act(() => {
      vi.advanceTimersByTime(601_000);
    });
    expect(screen.getByRole("alert")).toHaveTextContent(NO_LONGER_HOLDS);
    expect(button("Add source")).toBeDisabled();

    // The clock passes the expiry with no timer run in between: the click checks it.
    await preview();
    expect(button("Add source")).not.toBeDisabled();
    vi.setSystemTime(Date.now() + 601_000);
    fireEvent.click(button("Add source"));
    expect(screen.getByRole("alert")).toHaveTextContent(NO_LONGER_HOLDS);
    expect(button("Add source")).toBeDisabled();
    expect(sent(REGISTER)).toEqual([]);
  });

  // Fails when a selection or a name the server refuses whole costs the person a round
  // trip, or when an untouched form opens with errors.
  it("a name that breaks the rule, no id and too many ids are named and not sent", async () => {
    serve({});
    open();
    expect(screen.queryByText("List at least one resource id.")).toBeNull();
    expect(screen.queryByText(/2-32 lower-case/)).toBeNull();
    fireEvent.change(nameField(), { target: { value: "1 wiki" } });
    expect(nameField()).toHaveAccessibleDescription(
      "Name: 2-32 lower-case letters, digits, - or _, starting with a letter.",
    );
    fill("wiki", "page/x");
    expect(button("Preview")).not.toBeDisabled();
    fireEvent.change(idsField(), { target: { value: "" } });
    expect(idsField()).toHaveAccessibleDescription("List at least one resource id.");
    expect(button("Preview")).toBeDisabled();
    const many = Array.from({ length: 241 }, (_, n) => `page/${n}`).join("\n");
    fireEvent.change(idsField(), { target: { value: many } });
    expect(idsField()).toHaveAccessibleDescription("A source reads at most 240 resources: this lists 241.");
    expect(button("Preview")).toBeDisabled();
    fireEvent.change(idsField(), { target: { value: many.slice(0, many.lastIndexOf("\n")) } });
    expect(button("Preview")).not.toBeDisabled();
    fireEvent.change(nameField(), { target: { value: "" } });
    expect(button("Preview")).toBeDisabled();
    expect(sent(PREVIEW)).toEqual([]);
  });

  // Fails when a refusal reads as a preview, or loses the server's word.
  it("a refused preview says why", async () => {
    const answer = vi.fn<Handler>();
    serve({ preview: answer });
    open();
    fill("wiki", "page/x");
    for (const [status, words] of [
      ["denied", "Access was denied at the source"],
      ["unavailable", "The source worker is unavailable"],
      // Nothing repeats a preview but the person.
      ["overloaded", "The source worker is busy: try again."],
      ["timeout", "The source worker did not answer in time"],
      // A word this dashboard does not know is shown as sent.
      ["quarantined", "quarantined"],
    ] as const) {
      answer.mockImplementationOnce(() => ({ status }));
      await preview();
      expect(screen.getByRole("alert")).toHaveTextContent(words);
      expect(button("Add source")).toBeDisabled();
    }
    // A failed call shows the error line; a preview writes nothing, so it warns of none.
    answer.mockImplementationOnce(() =>
      Promise.reject(new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "the store did not answer" })),
    );
    await preview();
    expect(screen.getByRole("alert")).toHaveTextContent("the store did not answer");
  });

  // Fails when a save whose answer never came reads as a refusal that wrote nothing, so the
  // person registers the source twice, or when the list behind keeps its old rows.
  it("a lost answer of the save says the outcome is unknown and reads the list", async () => {
    const save = vi.fn<Handler>(() => Promise.reject(new TypeError("Failed to fetch")));
    serve({ preview: () => previewed(), register: save });
    const { onAdded, onOpenChange } = open();
    fill("wiki", "page/x");
    await preview();
    fireEvent.click(button("Add source"));
    expect(await screen.findByRole("alert")).toHaveTextContent("The work may still have committed on the server");
    expect(onAdded).toHaveBeenCalledTimes(1);
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    // The preview is not sent a second time.
    expect(button("Add source")).toBeDisabled();
    // A refusal the server answered wrote nothing: the list is not read again for it.
    save.mockImplementation(() =>
      Promise.reject(new ApiError({ status: 403, code: "FORBIDDEN", message: "not a writer here" })),
    );
    await preview();
    fireEvent.click(button("Add source"));
    expect(await screen.findByRole("alert")).toHaveTextContent("not a writer here");
    expect(onAdded).toHaveBeenCalledTimes(1);
    expect(button("Add source")).not.toBeDisabled();
  });

  // Fails when a server a release behind shows an error for a dialog it cannot serve.
  it("a server without the preview operation closes the dialog and says it is not served", async () => {
    serve({ preview: () => Promise.reject(new ApiError({ status: 404 })) });
    const { onOpenChange, onUnserved } = open();
    fill("wiki", "page/x");
    fireEvent.click(button("Preview"));
    await waitFor(() => expect(onUnserved).toHaveBeenCalledTimes(1));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails when a check that runs for minutes cannot be stopped, or stopping it reads as a
  // failure.
  it("cancel stops a pending preview and keeps the dialog", async () => {
    let signalSent: AbortSignal | undefined;
    serve({
      preview: (_body, signal) =>
        new Promise((_resolve, reject) => {
          signalSent = signal;
          signal?.addEventListener("abort", () => reject(signal.reason));
        }),
    });
    const { onOpenChange } = open();
    fill("wiki", "page/x");
    fireEvent.click(button("Preview"));
    await waitFor(() => expect(signalSent?.aborted).toBe(false));
    fireEvent.click(button("Cancel"));
    await waitFor(() => expect(signalSent?.aborted).toBe(true));
    await waitFor(() => expect(button("Preview")).not.toBeDisabled());
    expect(screen.queryByRole("alert")).toBeNull();
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(nameField().value).toBe("wiki");
    fireEvent.click(button("Cancel"));
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  // Fails when the ids or titles of a private source outlive the dialog in the browser.
  it("ids and titles are in neither browser store", async () => {
    const stored = vi.spyOn(Storage.prototype, "setItem");
    serve({
      preview: () => previewed(),
      register: () => ({ status: "ok", name: "wiki" }),
      resources: () => ({ status: "ok", items: [{ id: "doc:4f2a", title: "Tide tables" }], complete: true }),
    });
    const { onAdded } = open();
    fill("wiki", "page/x");
    fireEvent.click(button("Pick from a list"));
    fireEvent.click(await screen.findByRole("checkbox", { name: "Tide tables" }));
    await preview();
    fireEvent.click(button("Add source"));
    await waitFor(() => expect(onAdded).toHaveBeenCalled());
    cleanup();
    const text = ["page/x", "doc:4f2a", "Tide tables"];
    const holds = (value: string) => text.some((each) => value.includes(each));
    expect(stored.mock.calls.filter(([key, value]) => holds(key) || holds(value))).toEqual([]);
    for (const store of [localStorage, sessionStorage])
      for (let n = 0; n < store.length; n++) {
        const key = store.key(n) ?? "";
        expect(holds(key) || holds(store.getItem(key) ?? "")).toBe(false);
      }
    expect(holds(decodeURIComponent(window.location.href))).toBe(false);
  });
});
