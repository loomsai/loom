/**
 * Following a slack source's channels by name on the dashboard: the add form's Follow
 * channels switch sends a follow item and adds it with no statement, a pattern the server
 * would refuse is named before any call, and a refusal the server words is shown; Edit
 * items adds a changed follow item and removes it when the switch is turned off, unless
 * it is the last item of a source that names no channel; Source details list the channels
 * waiting for their notice to the place's administrator, in pages with Select all over
 * every page, and confirm the chosen ones through the notice and the statement, while a
 * reader sees their count alone. A run that confirms every waiting channel keeps its
 * outcome shown until Done, and a channel removed from the source leaves the waiting list
 * as it was.
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  addKnowledgeSource,
  inspectKnowledgeSource,
  listKnowledgeSources,
  updateKnowledgeSource,
} from "../api/knowledgeSources";
import { ApiError } from "../lib/errors";
import { listTimeTitle } from "../lib/format";
import {
  sourceAddBody,
  type AccessRule,
  type KnowledgeSource,
  type KnowledgeSourceChannel,
  type KnowledgeSourceDetail,
  type SourceCaller,
  type SourceForm,
} from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { axeViolations, unlabeledControls } from "../test/axe";
import { EditSourceItemsDialog } from "./EditSourceItemsDialog";
import { AddSourceDialog } from "./KnowledgeSourceDialog";
import { FOLLOW_CHANNELS_LABEL } from "./SourceRegistrationFields";
import { SourceDetailsDialog } from "./SourceDetailsDialog";

vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  addKnowledgeSource: vi.fn(),
  inspectKnowledgeSource: vi.fn(),
  listKnowledgeSources: vi.fn(),
  updateKnowledgeSource: vi.fn(),
}));
vi.mock("../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(async () => []),
}));

const NS = { org: "acme", namespace: "eng" };
const TOKEN = "xoxb-1234567890-abcdefghij";
const DESIGN = "C0123ABCD";
const NOTICE = "Loom now reads the public messages of this channel, so that people with access to Eng can search them.";
const RULE: AccessRule = { reader_policy: "collection_wide", reason: "", stores_copy: true, limits: [] };
const SYNC = {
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
};
const FOLLOW = { type: "follow", include: ["eng-*"], exclude: [] };
const ADMIN: SourceCaller = { subject: "ada", admin: true, writer: true, platformAdmin: false, closed: false };
const UPDATED = {
  name: "eng-slack",
  items: [],
  include: [],
  config: {},
  added: [],
  removed: [],
  probe: { documents: 0, more: false, sample: [] },
};

const pending = (n: number, since = "2026-12-01T09:00:00+00:00"): KnowledgeSourceChannel => ({
  id: `C${String(n).padStart(8, "0")}`,
  name: `eng-${n}`,
  status: "ok",
  read_from: "",
  follow: "pending_notice",
  pending_since: since,
});

const SOURCE: KnowledgeSource = {
  name: "eng-slack",
  kind: "slack",
  credential_mode: "shared",
  access: "namespace",
  config: {},
  items: [{ type: "channel", id: DESIGN, read_from: "2026-11-01T00:00:00+00:00" }, FOLLOW],
  channels: [{ id: DESIGN, name: "design", status: "ok", read_from: "2026-11-01T00:00:00+00:00" }],
  backfill_days: 0,
  notice: NOTICE,
  mine_decisions: true,
  created_by: "ada",
  created_at: "",
  sync: SYNC,
};

function addAnswer(dryRun: boolean) {
  return {
    name: "eng-slack",
    kind: "slack",
    namespace: "eng",
    config: {},
    probe: { documents: 0, more: false, sample: [], channels: [] },
    channels: [],
    backfill_days: 30,
    notice: NOTICE,
    dry_run: dryRun,
    access_rule: RULE,
  };
}

function sentAdd(n: number) {
  const call = vi.mocked(addKnowledgeSource).mock.calls[n];
  if (!call) throw new Error(`no add call ${n}`);
  return sourceAddBody(call[0].org, call[0].namespace, call[1] as SourceForm, call[2]);
}

const sentUpdates = () => vi.mocked(updateKnowledgeSource).mock.calls.map((call) => call[2]);

beforeEach(() => {
  vi.resetAllMocks();
  useStore.setState({
    authed: true,
    sessionExpired: false,
    identity: { ...NS, agent: "loom-ui" },
    whoami: { authenticated: true, subject: "ada", org: "acme", roles: ["admin"] },
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null });
});

function fillFollow(include: string) {
  render(<AddSourceDialog open onOpenChange={() => {}} {...NS} label="Eng" noun="namespace" onAdded={vi.fn()} />);
  fireEvent.click(screen.getByRole("radio", { name: "Slack channels" }));
  fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "eng-slack" } });
  fireEvent.change(screen.getByLabelText(/^Bot token/), { target: { value: TOKEN } });
  fireEvent.click(screen.getByRole("switch", { name: FOLLOW_CHANNELS_LABEL }));
  fireEvent.change(screen.getByRole("textbox", { name: "Include" }), { target: { value: include } });
}

describe("adding a slack source that follows channels by name", () => {
  it("sends the follow item and adds it with no statement, since nothing is read yet", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addAnswer(dryRun));
    fillFollow("eng-*\nops-?");
    const channels = screen.getByRole("textbox", { name: "Channels (optional)" });
    expect(channels).toHaveValue("");
    // The follow item takes one of the 50 items, so the help names the 49 left.
    expect(document.getElementById(channels.getAttribute("aria-describedby") ?? "")?.textContent).toBe(
      "Links or ids, one per line; up to 49 beside the follow item. Link a channel, not a message.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    const add = screen.getByRole("button", { name: "Add source" });
    await waitFor(() => expect(add).toBeEnabled());
    expect(screen.queryByRole("checkbox", { name: /I've told the members/ })).toBeNull();
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.click(add);
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentAdd(1)).toMatchObject({
      items: [{ type: "follow", include: ["eng-*", "ops-?"], exclude: [] }],
      members_notified: false,
      dry_run: false,
    });
  });

  it("names a pattern the server would refuse and sends nothing", () => {
    fillFollow("Eng Team");
    expect(screen.getByText("Include, line 1: use a-z, 0-9, -, _, * and ?.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Check" })).toBeDisabled();
    expect(addKnowledgeSource).not.toHaveBeenCalled();
  });

  it("shows the server's refusal of a follow item in its own words", async () => {
    vi.mocked(addKnowledgeSource).mockRejectedValue(
      new ApiError({
        status: 400,
        code: "BAD_CONFIG",
        message: "items: a slack source holds at most one follow item",
      }),
    );
    fillFollow("eng-*");
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText(/a slack source holds at most one follow item/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
  });
});

describe("editing a slack source's follow item", () => {
  function edit(source: KnowledgeSource = SOURCE) {
    const onUpdated = vi.fn();
    render(<EditSourceItemsDialog {...NS} source={source} canManage onClose={vi.fn()} onUpdated={onUpdated} />);
    return { onUpdated };
  }

  it("adds a changed follow item", async () => {
    vi.mocked(updateKnowledgeSource).mockResolvedValue(UPDATED);
    const { onUpdated } = edit();
    const include = screen.getByRole("textbox", { name: "Include" });
    expect(include).toHaveValue("eng-*");
    fireEvent.change(include, { target: { value: "eng-*\nplatform-*" } });
    fireEvent.change(screen.getByRole("textbox", { name: "Exclude" }), { target: { value: "eng-social" } });
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(onUpdated).toHaveBeenCalled());
    expect(sentUpdates()).toEqual([
      { add_items: [{ type: "follow", include: ["eng-*", "platform-*"], exclude: ["eng-social"] }] },
    ]);
  });

  it("removes the follow item when the switch is turned off", async () => {
    vi.mocked(updateKnowledgeSource).mockResolvedValue(UPDATED);
    const { onUpdated } = edit();
    fireEvent.click(screen.getByRole("switch", { name: FOLLOW_CHANNELS_LABEL }));
    expect(screen.queryByRole("textbox", { name: "Include" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(onUpdated).toHaveBeenCalled());
    expect(sentUpdates()).toEqual([{ remove_items: [{ type: "follow" }] }]);
  });

  it("keeps the follow item of a source that names no channel", () => {
    edit({ ...SOURCE, items: [FOLLOW], channels: [{ ...pending(1), follow: "reading" }] });
    fireEvent.click(screen.getByRole("switch", { name: FOLLOW_CHANNELS_LABEL }));
    expect(screen.getByText(/^A source keeps at least one item/)).toBeInTheDocument();
    const save = screen.getByRole("button", { name: "Save changes" });
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(updateKnowledgeSource).not.toHaveBeenCalled();
  });

  it("turns following on for a source that names its channels", async () => {
    vi.mocked(updateKnowledgeSource).mockResolvedValue(UPDATED);
    const { onUpdated } = edit({ ...SOURCE, items: (SOURCE.items ?? []).slice(0, 1) });
    expect(screen.queryByRole("textbox", { name: "Include" })).toBeNull();
    fireEvent.click(screen.getByRole("switch", { name: FOLLOW_CHANNELS_LABEL }));
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(onUpdated).toHaveBeenCalled());
    expect(sentUpdates()).toEqual([{ add_items: [{ type: "follow", include: [], exclude: [] }] }]);
  });
});

describe("a slack source's channels waiting for their notice", () => {
  const detail = (channels: KnowledgeSourceChannel[]): KnowledgeSourceDetail => ({
    ...SOURCE,
    channels: [...(SOURCE.channels ?? []), ...channels],
    follow: {
      include: ["eng-*"],
      exclude: [],
      resolved_at: "2026-12-01T09:00:00+00:00",
      read: "ok",
      pending: channels.length,
      oldest_pending_since: channels[0]?.pending_since ?? "",
      skipped_count: 0,
      skipped: [],
      overlap: [],
    },
    documents: [],
  });

  function details(caller: SourceCaller = ADMIN) {
    const onChanged = vi.fn();
    render(
      <SourceDetailsDialog
        org="acme"
        namespace="eng"
        name="eng-slack"
        noun="namespace"
        caller={caller}
        onChanged={onChanged}
        onClose={() => {}}
      />,
    );
    return { onChanged };
  }

  it("confirms the chosen channels and reads the details again", async () => {
    vi.mocked(inspectKnowledgeSource)
      .mockResolvedValueOnce(detail([pending(1, "2026-12-01T09:00:00+00:00"), pending(2), pending(3)]))
      .mockResolvedValue(detail([pending(2)]));
    vi.mocked(updateKnowledgeSource).mockImplementation(async (_id, _name, body) => ({
      ...UPDATED,
      confirmed: body.confirm_channels ?? [],
    }));
    const { onChanged } = details();
    const heading = await screen.findByRole("heading", { name: /^Channels waiting for their notice/ });
    const section = heading.closest("section") as HTMLElement;
    expect(within(section).getAllByText(`Waiting since ${listTimeTitle("2026-12-01T09:00:00+00:00")}`)).toHaveLength(3);
    const confirmOpen = within(section).getByRole("button", { name: "Confirm…" });
    expect(confirmOpen).toBeDisabled();
    fireEvent.click(within(section).getByRole("checkbox", { name: "#eng-1 (C00000001)" }));
    fireEvent.click(within(section).getByRole("checkbox", { name: "#eng-3 (C00000003)" }));
    expect(within(section).getByRole("status")).toHaveTextContent("2 selected");
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.click(confirmOpen);
    const dialog = await screen.findByRole("dialog", { name: "Confirm channels" });
    fireEvent.click(within(dialog).getByRole("checkbox", { name: /^I've told the members/ }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Confirm 2 channels" }));
    expect(await within(dialog).findByText("Batch 1 of 1: 2 confirmed.")).toBeInTheDocument();
    expect(sentUpdates()).toEqual([
      expect.objectContaining({ confirm_channels: ["C00000001", "C00000003"], members_notified: true }),
    ]);
    await waitFor(() => expect(inspectKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(onChanged).toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Done" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Confirm channels" })).toBeNull());
    const left = await screen.findByRole("heading", { name: /^Channels waiting for their notice/ });
    const after = left.closest("section") as HTMLElement;
    expect(within(after).getAllByRole("checkbox", { name: /^#eng-/ })).toHaveLength(1);
    // Nothing left is chosen, so Confirm… is disabled and the list's heading takes the focus.
    expect(within(after).getByRole("button", { name: "Confirm…" })).toBeDisabled();
    await waitFor(() => expect(left).toHaveFocus());
  });

  it("keeps the dialog open until Done when the run confirms every waiting channel", async () => {
    vi.mocked(inspectKnowledgeSource)
      .mockResolvedValueOnce(detail([pending(1), pending(2)]))
      .mockResolvedValue(detail([]));
    vi.mocked(updateKnowledgeSource).mockImplementation(async (_id, _name, body) => ({
      ...UPDATED,
      confirmed: body.confirm_channels ?? [],
    }));
    details();
    const section = (await screen.findByRole("heading", { name: /^Channels waiting for their notice/ })).closest(
      "section",
    ) as HTMLElement;
    fireEvent.click(within(section).getByRole("checkbox", { name: "Select all (2)" }));
    fireEvent.click(within(section).getByRole("button", { name: "Confirm…" }));
    const dialog = await screen.findByRole("dialog", { name: "Confirm channels" });
    fireEvent.click(within(dialog).getByRole("checkbox", { name: /^I've told the members/ }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Confirm 2 channels" }));
    // The details read again list nothing waiting: the list leaves, and the dialog stays.
    await waitFor(() => expect(inspectKnowledgeSource).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByRole("heading", { name: /^Channels waiting/ })).toBeNull());
    expect(screen.getByRole("dialog", { name: "Confirm channels" })).toBe(dialog);
    expect(within(dialog).getByText("Batch 1 of 1: 2 confirmed.")).toBeInTheDocument();
    expect(within(dialog).getByText("Every chosen channel is confirmed.")).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Done" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Confirm channels" })).toBeNull());
    await waitFor(() => expect(screen.getByRole("heading", { name: /^Channels/ })).toHaveFocus());
  });

  it("keeps the waiting list when a deleted channel is removed from the source", async () => {
    const gone: KnowledgeSourceChannel = {
      id: "C0GONE001",
      name: "",
      status: "channel_not_found",
      read_from: "2026-11-01T00:00:00+00:00",
    };
    const waiting = detail([pending(1), pending(2)]);
    vi.mocked(inspectKnowledgeSource).mockResolvedValue({
      ...waiting,
      items: [{ type: "channel", id: gone.id, read_from: gone.read_from }, FOLLOW],
      channels: [gone, pending(1), pending(2)],
    });
    vi.mocked(updateKnowledgeSource).mockResolvedValue(UPDATED);
    // The list answers the channels read, never those waiting for their notice.
    vi.mocked(listKnowledgeSources).mockResolvedValue({ enabled: true, sources: [{ ...SOURCE, channels: [] }] });
    details();
    fireEvent.click(await screen.findByRole("button", { name: `Remove ${gone.id} from this source` }));
    await waitFor(() => expect(listKnowledgeSources).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.queryByText(gone.id, { exact: false })).toBeNull());
    expect(sentUpdates()).toEqual([{ remove_items: [{ type: "channel", id: gone.id }] }]);
    const section = screen
      .getByRole("heading", { name: /^Channels waiting for their notice/ })
      .closest("section") as HTMLElement;
    expect(within(section).getAllByRole("checkbox", { name: /^#eng-/ })).toHaveLength(2);
    expect(inspectKnowledgeSource).toHaveBeenCalledTimes(1);
  });

  it("selects every waiting channel across its pages", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(
      // Each a minute after the one before, so the oldest wait comes first.
      detail(
        Array.from({ length: 150 }, (_, i) => pending(i + 1, new Date(Date.UTC(2026, 11, 1, 9, i)).toISOString())),
      ),
    );
    details();
    const section = (await screen.findByRole("heading", { name: /^Channels waiting for their notice/ })).closest(
      "section",
    ) as HTMLElement;
    expect(within(section).getAllByRole("checkbox", { name: /^#eng-/ })).toHaveLength(50);
    fireEvent.click(within(section).getByRole("checkbox", { name: "Select all (150)" }));
    expect(within(section).getByRole("status")).toHaveTextContent("150 selected");
    fireEvent.click(within(section).getByRole("button", { name: "Next" }));
    expect(within(section).getByText("Page 2 of 3")).toBeInTheDocument();
    const second = within(section).getAllByRole("checkbox", { name: /^#eng-/ });
    expect(second[0]).toHaveAccessibleName("#eng-51 (C00000051)");
    expect(
      second.every((box) => box.getAttribute("aria-checked") === "true" || (box as HTMLInputElement).checked),
    ).toBe(true);
  });

  it("shows a reader the count alone, with no channel and no confirmation", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail([pending(1), pending(2)]));
    details({ ...ADMIN, admin: false, writer: false });
    expect(await screen.findByText("2 channels wait for an admin to confirm their notice.")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: /^Channels waiting for their notice/ })).toBeNull();
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.queryByRole("button", { name: "Confirm…" })).toBeNull();
  });

  it("lists nothing when no channel waits", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail([]));
    details();
    expect(await screen.findByText(`#design (${DESIGN})`)).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: /^Channels waiting for their notice/ })).toBeNull();
    expect(screen.queryByText(/wait for an admin/)).toBeNull();
  });
});
