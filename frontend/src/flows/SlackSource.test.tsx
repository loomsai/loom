/**
 * A slack source on the dashboard: Add checks the channels and shows the notice before
 * the person says each channel's members were told, and sends the statement only for the
 * form that passed; a refused check names each channel; a stored source's check lists each
 * channel's status; Edit items removes a channel by its id, names a link to a held channel,
 * and checks added links, with a changed mining switch, and a wider window through the
 * update's own check, saying what a check saved; Source details list the channels with
 * their read floors, the oldest day Slack returned and the copies kept past it, the notice,
 * what each stopped channel's status means, Read again and Remove from this source, and up
 * to when Slack's deletions and edits are reflected. The notice itself is
 * SlackNotice.test.tsx's.
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  addKnowledgeSource,
  checkKnowledgeSource,
  inspectKnowledgeSource,
  listKnowledgeSources,
  parseKnowledgeSourceLinks,
  updateKnowledgeSource,
} from "../api/knowledgeSources";
import { ApiError } from "../lib/errors";
import { listTimeTitle, utcDay } from "../lib/format";
import {
  sourceAddBody,
  type AccessRule,
  type KnowledgeSource,
  type KnowledgeSourceDetail,
  type SourceCaller,
  type SourceForm,
} from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { axeViolations, unlabeledControls } from "../test/axe";
import { EditSourceItemsDialog } from "./EditSourceItemsDialog";
import { AddSourceDialog, CheckSourceDialog } from "./KnowledgeSourceDialog";
import { NO_NOTICE } from "./SlackNotice";
import { SourceDetailsDialog } from "./SourceDetailsDialog";

vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  addKnowledgeSource: vi.fn(),
  checkKnowledgeSource: vi.fn(),
  inspectKnowledgeSource: vi.fn(),
  listKnowledgeSources: vi.fn(),
  parseKnowledgeSourceLinks: vi.fn(),
  updateKnowledgeSource: vi.fn(),
}));
vi.mock("../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(async () => []),
}));

const NS = { org: "acme", namespace: "eng" };
const TOKEN = "xoxb-1234567890-abcdefghij";
const DESIGN = "C0123ABCD";
const ENG = "C0456EFGH";
const NOTICE =
  "Loom now reads the public messages of this channel, including threads started in the 30 days before today, so that people and agents with access to Engineering in Loom can search and cite them.";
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
const channel = (id: string, name: string, status = "ok", read_from = "") => ({ id, name, status, read_from });

function addAnswer(dryRun: boolean) {
  return {
    name: "eng-slack",
    kind: "slack",
    namespace: "eng",
    config: {},
    probe: {
      documents: 0,
      more: false,
      sample: [],
      channels: [channel(DESIGN, "design"), channel(ENG, "eng")],
      participants: "unavailable" as const,
      missing_scope: "users:read.email",
    },
    channels: [channel(DESIGN, "design"), channel(ENG, "eng")],
    backfill_days: 30,
    notice: NOTICE,
    dry_run: dryRun,
    access_rule: RULE,
  };
}

function sentBody(n: number) {
  const call = vi.mocked(addKnowledgeSource).mock.calls[n];
  if (!call) throw new Error(`no add call ${n}`);
  return sourceAddBody(call[0].org, call[0].namespace, call[1] as SourceForm, call[2]);
}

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

async function fillSlack() {
  render(<AddSourceDialog open onOpenChange={() => {}} {...NS} label="Eng" noun="namespace" onAdded={vi.fn()} />);
  fireEvent.click(screen.getByRole("radio", { name: "Slack channels" }));
  fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "eng-slack" } });
  fireEvent.change(screen.getByRole("textbox", { name: "Channels" }), {
    target: { value: `https://acme.slack.com/archives/${DESIGN}\n${ENG}` },
  });
  fireEvent.change(screen.getByLabelText(/^Bot token/), { target: { value: TOKEN } });
}

describe("adding a slack source", () => {
  it("checks the channels, shows the notice, and adds only once the members were said to be told", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addAnswer(dryRun));
    await fillSlack();
    // A slack source takes a shared credential and channels: no account or content choice.
    expect(screen.queryByRole("radiogroup", { name: "Account" })).toBeNull();
    expect(screen.queryByRole("radiogroup", { name: "Select content" })).toBeNull();
    expect(screen.getByLabelText(/^Bot token/)).toHaveAttribute("type", "password");
    expect(screen.getByRole("spinbutton", { name: "Days of earlier threads to read, 0 to 3,650" })).toHaveValue(30);
    fireEvent.change(screen.getByLabelText(/^Contact for removal requests/), { target: { value: "privacy@acme.io" } });
    const add = screen.getByRole("button", { name: "Add source" });
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(
      await screen.findByText(
        "The token reads 2 channels: #design, #eng. Loom reads no message until the source is added.",
      ),
    ).toBeInTheDocument();
    const listed = within(screen.getByRole("list", { name: "Channels" })).getAllByRole("listitem");
    expect(listed.map((li) => li.textContent)).toEqual([`#design (${DESIGN})`, `#eng (${ENG})`]);
    expect(screen.queryByRole("list", { name: "Sample documents" })).toBeNull();
    expect(screen.getByRole("status", { name: "" }).textContent ?? "").not.toMatch(/documents/);
    expect(screen.getByText("Without users:read.email, people cannot be found by email address.")).toBeInTheDocument();
    expect(screen.getByText(`${NOTICE} You can also write to privacy@acme.io.`)).toBeInTheDocument();
    expect(sentBody(0)).toMatchObject({ members_notified: false, dry_run: true });
    expect(sentBody(0)).not.toHaveProperty("contact");

    // Add waits for the statement, which names the channels and the window.
    expect(add).toBeDisabled();
    expect(screen.getByText("Tick this box once the notice is posted in each channel.")).toBeInTheDocument();
    const box = screen.getByRole("checkbox", {
      name: "I've told the members of #design and #eng that Loom reads these channels, including threads started in the last 30 days",
    });
    expect(box.getAttribute("aria-describedby") ?? "").not.toBe("");
    fireEvent.click(box);
    expect(add).toBeEnabled();

    // A change of a channel clears the statement, and Check is asked again.
    fireEvent.change(screen.getByRole("textbox", { name: "Channels" }), { target: { value: DESIGN } });
    expect(add).toBeDisabled();
    expect(screen.queryByRole("checkbox", { name: /I've told the members/ })).toBeNull();
    fireEvent.change(screen.getByRole("textbox", { name: "Channels" }), {
      target: { value: `https://acme.slack.com/archives/${DESIGN}\n${ENG}` },
    });
    expect(screen.getByRole("checkbox", { name: /I've told the members/ })).not.toBeChecked();
    fireEvent.click(screen.getByRole("checkbox", { name: /I've told the members/ }));
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.click(add);
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(1)).toEqual({
      org: "acme",
      namespace: "eng",
      name: "eng-slack",
      kind: "slack",
      items: [
        { type: "channel", id: DESIGN },
        { type: "channel", id: ENG },
      ],
      credential: TOKEN,
      backfill_days: 30,
      members_notified: true,
      dry_run: false,
    });
  });

  // Fails when an add an older server stored without the statement or the window reads as a
  // success, offers a retry of an add the server would now refuse, or names a step no
  // control takes.
  it("says an add stored without the window and the statement, and offers no step", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => ({
      ...addAnswer(dryRun),
      ...(dryRun ? {} : { ignored_args: ["members_notified", "backfill_days"] }),
    }));
    await fillSlack();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    fireEvent.click(await screen.findByRole("checkbox", { name: /I've told the members/ }));
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    const line = await screen.findByText(
      "Added without the days of earlier threads to read and the statement that members were told.",
    );
    expect(line.closest('[role="status"]')).not.toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("button", { name: "Add source" })).toBeNull();
  });

  it("ties each slack field to its help, and a changed contact clears the statement", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addAnswer(dryRun));
    await fillSlack();
    const help = (el: HTMLElement) => document.getElementById(el.getAttribute("aria-describedby") ?? "")?.textContent;
    expect(help(screen.getByRole("textbox", { name: "Channels" }))).toBe(
      "Links or ids, one per line; up to 50. Link a channel, not a message.",
    );
    expect(help(screen.getByRole("spinbutton", { name: "Days of earlier threads to read, 0 to 3,650" }))).toBe(
      "Also used for channels added later and for Read again; you can change it. A thread started earlier is never read, even if people reply to it later.",
    );
    const contact = screen.getByLabelText(/^Contact for removal requests/);
    expect(contact).toHaveAttribute("placeholder", "privacy@example.com");
    expect(help(contact)).toBe("An email address or a channel. It is added to the notice; Loom does not store it.");
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    fireEvent.click(await screen.findByRole("checkbox", { name: /I've told the members/ }));
    expect(screen.getByRole("button", { name: "Add source" })).toBeEnabled();
    // The notice the box was ticked for changed: it is ticked again for the new text.
    fireEvent.change(contact, { target: { value: "#privacy" } });
    expect(screen.getByRole("checkbox", { name: /I've told the members/ })).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    expect(screen.getByText(`${NOTICE} You can also write to #privacy.`)).toBeInTheDocument();
  });

  it("names each channel a refused check could not read, with the app to invite", async () => {
    vi.mocked(addKnowledgeSource).mockRejectedValue(
      new ApiError({
        status: 422,
        code: "SOURCE_UNREACHABLE",
        message: "the source could not be listed",
        detail: {
          reason: "not_in_channel",
          bot_name: "loom",
          channels: [
            { id: DESIGN, name: "design", reason: "not_in_channel" },
            { id: ENG, name: "eng", reason: "channel_private" },
          ],
        },
      }),
    );
    await fillSlack();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    const alert = await screen.findByRole("alert");
    expect(
      within(alert)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual([
      "The app is not in #design. Invite it with /invite @loom, then check again.",
      "#eng is private. Loom reads public channels only.",
    ]);
    expect(screen.queryByRole("checkbox", { name: /I've told the members/ })).toBeNull();
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("keeps the statement off when the server could not build the notice", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => ({ ...addAnswer(dryRun), notice: "" }));
    await fillSlack();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText(NO_NOTICE)).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: /I've told the members/ })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
  });
});

describe("checking a stored slack source", () => {
  const check = (channels: ReturnType<typeof channel>[]) =>
    vi.mocked(checkKnowledgeSource).mockResolvedValue({
      name: "eng-slack",
      reachable: true,
      summary: "",
      checked_at: "",
      documents: 0,
      more: false,
      sample: [],
      channels,
      participants: "available",
      missing_scope: "",
    });

  it("says every channel is readable", async () => {
    check([channel(DESIGN, "design"), channel(ENG, "eng"), channel("C0789IJKL", "ops")]);
    render(<CheckSourceDialog open onOpenChange={() => {}} {...NS} name="eng-slack" kind="slack" />);
    expect(await screen.findByText("Reachable: 3 channels, all readable.")).toBeInTheDocument();
    const items = within(screen.getByRole("list", { name: "Channels" })).getAllByRole("listitem");
    expect(items.map((li) => li.textContent)).toEqual(["#design", "#eng", "#ops"]);
  });

  it("warns of a channel that cannot be read and gives each channel's status", async () => {
    check([channel(DESIGN, "design"), channel(ENG, "leadership", "channel_private"), channel("C0789IJKL", "ops")]);
    render(<CheckSourceDialog open onOpenChange={() => {}} {...NS} name="eng-slack" kind="slack" />);
    expect(await screen.findByText("1 of 3 channels cannot be read.")).toBeInTheDocument();
    const items = within(screen.getByRole("list", { name: "Channels" })).getAllByRole("listitem");
    expect(items.map((li) => li.textContent)).toEqual(["#design: readable", "#leadership: private", "#ops: readable"]);
    expect(await axeViolations(document.body)).toEqual([]);
  });
});

const SOURCE: KnowledgeSource = {
  name: "eng-slack",
  kind: "slack",
  credential_mode: "shared",
  access: "namespace",
  config: {},
  items: [
    { type: "channel", id: DESIGN, read_from: "2026-11-01T00:00:00+00:00" },
    { type: "channel", id: ENG, read_from: "2026-11-01T00:00:00+00:00" },
  ],
  channels: [
    channel(DESIGN, "design", "ok", "2026-11-01T00:00:00+00:00"),
    channel(ENG, "leadership", "channel_private", "2026-11-01T00:00:00+00:00"),
  ],
  backfill_days: 30,
  notice: NOTICE,
  mine_decisions: true,
  created_by: "ada",
  created_at: "",
  sync: SYNC,
};

function editSlack(source: KnowledgeSource = SOURCE) {
  const onClose = vi.fn();
  const onUpdated = vi.fn();
  render(<EditSourceItemsDialog {...NS} source={source} canManage onClose={onClose} onUpdated={onUpdated} />);
  return { onClose, onUpdated };
}

const UPDATED = {
  name: "eng-slack",
  items: [],
  include: [],
  config: {},
  added: [],
  removed: [],
  probe: { documents: 0, more: false, sample: [] },
};
const NEW_LINK = "https://acme.slack.com/archives/C0789IJKL";

describe("editing a slack source's channels", () => {
  it("lists each channel with its status, and removes one by its id alone", async () => {
    vi.mocked(updateKnowledgeSource).mockResolvedValue(UPDATED);
    const { onUpdated } = editSlack();
    expect(screen.getByRole("checkbox", { name: `#design (${DESIGN})` })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: `#leadership (${ENG}): private` }));
    // A removal needs no check and no statement.
    expect(screen.queryByRole("checkbox", { name: /I've told the members/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(onUpdated).toHaveBeenCalled());
    expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({
      remove_items: [{ type: "channel", id: ENG }],
    });
  });

  it("checks added links through the update, shows the notice, and saves with the statement", async () => {
    vi.mocked(parseKnowledgeSourceLinks).mockResolvedValue({
      links: [{ link: NEW_LINK, kind: "slack", item: { type: "channel", id: "C0789IJKL" }, unreadable: "" }],
    });
    vi.mocked(updateKnowledgeSource)
      .mockRejectedValueOnce(
        new ApiError({
          status: 422,
          code: "BAD_CONFIG",
          message: "members_notified: true is required",
          detail: { reason: "members_not_notified", notice: NOTICE, channels: [channel("C0789IJKL", "ops")] },
        }),
      )
      .mockResolvedValueOnce(UPDATED);
    const { onUpdated } = editSlack();
    await userEvent.setup().type(screen.getByRole("textbox", { name: "Channel links to add, one per line" }), NEW_LINK);
    fireEvent.click(screen.getByRole("button", { name: "Review changes" }));
    const box = await screen.findByRole("checkbox", {
      name: "I've told the members of #ops that Loom reads this channel, including threads started in the last 30 days",
    });
    // The check sent the links alone, without the statement.
    expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({ add_links: [NEW_LINK] });
    expect(screen.getByText(NOTICE)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
    fireEvent.click(box);
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(onUpdated).toHaveBeenCalled());
    expect(vi.mocked(updateKnowledgeSource).mock.calls[1]?.[2]).toEqual({
      add_links: [NEW_LINK],
      members_notified: true,
    });
  });

  // Fails when a switch alone that rewrote the notice closes without the new text, or one
  // that left it as it was keeps the dialog open.
  it("shows the notice a mining switch rewrote, with Done, and closes when it did not change", async () => {
    const plain = NOTICE.replace(/ A language model[^.]*\./, "");
    vi.mocked(updateKnowledgeSource)
      .mockResolvedValueOnce({ ...UPDATED, notice: `${plain} Mining is off.` } as never)
      .mockResolvedValueOnce({ ...UPDATED, notice: NOTICE } as never);
    const { onClose, onUpdated } = editSlack();
    const user = userEvent.setup();
    await user.click(screen.getByRole("switch", { name: "Mine decisions from these documents" }));
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await screen.findByText("The notice changed. Post the new text in #design:")).toBeInTheDocument();
    expect(screen.getByText(`${plain} Mining is off.`)).toBeInTheDocument();
    expect(onUpdated).toHaveBeenCalledTimes(1);
    expect(onClose).not.toHaveBeenCalled();
    expect(await axeViolations(document.body)).toEqual([]);
    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(onClose).toHaveBeenCalledTimes(1);
    cleanup();

    const again = editSlack();
    await user.click(screen.getByRole("switch", { name: "Mine decisions from these documents" }));
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(again.onClose).toHaveBeenCalled());
    expect(screen.queryByText(/^The notice changed/)).toBeNull();
  });

  // Fails when the new notice's lead leaves out a followed channel the source reads: its
  // members were shown the old text too.
  it("names the followed channels read where a mining switch's new notice goes", async () => {
    const plain = NOTICE.replace(/ A language model[^.]*\./, "");
    vi.mocked(updateKnowledgeSource).mockResolvedValueOnce({ ...UPDATED, notice: `${plain} Mining is off.` } as never);
    const read = "2026-11-02T00:00:00+00:00";
    editSlack({
      ...SOURCE,
      items: [...(SOURCE.items ?? []), { type: "follow", include: ["eng-*"], exclude: [] }],
      channels: [
        ...(SOURCE.channels ?? []),
        { ...channel("C0000ENG1", "eng-api", "ok", read), follow: "reading" },
        { ...channel("C0000ENG2", "eng-web"), follow: "pending_notice" },
      ],
    });
    // A followed channel is no row to remove.
    expect(screen.queryByRole("checkbox", { name: /eng-api/ })).toBeNull();
    const user = userEvent.setup();
    await user.click(screen.getByRole("switch", { name: "Mine decisions from these documents" }));
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    expect(
      await screen.findByText("The notice changed. Post the new text in #design and #eng-api:"),
    ).toBeInTheDocument();
  });

  // Fails when the last channel of a source that keeps its follow item cannot be removed,
  // or when removing every channel of a source without one is offered.
  it("removes the last channel of a source that keeps its follow item", async () => {
    vi.mocked(updateKnowledgeSource).mockResolvedValue(UPDATED);
    const design = {
      ...SOURCE,
      items: (SOURCE.items ?? []).slice(0, 1),
      channels: (SOURCE.channels ?? []).slice(0, 1),
    };
    editSlack(design);
    fireEvent.click(screen.getByRole("checkbox", { name: `#design (${DESIGN})` }));
    expect(screen.getByText(/^A source keeps at least one item/)).toBeInTheDocument();
    cleanup();

    const { onUpdated } = editSlack({
      ...design,
      items: [...design.items, { type: "follow", include: ["eng-*"], exclude: [] }],
      channels: [
        ...design.channels,
        { ...channel("C0000ENG1", "eng-api", "ok", "2026-11-02T00:00:00+00:00"), follow: "reading" },
      ],
    });
    fireEvent.click(screen.getByRole("checkbox", { name: `#design (${DESIGN})` }));
    expect(screen.queryByText(/^A source keeps at least one item/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(onUpdated).toHaveBeenCalled());
    expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({
      remove_items: [{ type: "channel", id: DESIGN }],
    });
  });

  // Fails when a switch an older server ignored reads as saved, or its line shows the wire name.
  it("says a mining switch the server did not apply in the switch's own words", async () => {
    vi.mocked(updateKnowledgeSource).mockResolvedValueOnce({ ...UPDATED, ignored_args: ["mine_decisions"] } as never);
    const { onClose, onUpdated } = editSlack();
    const user = userEvent.setup();
    await user.click(screen.getByRole("switch", { name: "Mine decisions from these documents" }));
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Not applied by this server: Mine decisions from these documents. Try again after the upgrade.",
    );
    expect(onUpdated).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("checks added links with a changed switch, so the notice is the one the save makes true", async () => {
    const mined = `${NOTICE} A language model reads them to find decisions.`;
    vi.mocked(parseKnowledgeSourceLinks).mockResolvedValue({
      links: [{ link: NEW_LINK, kind: "slack", item: { type: "channel", id: "C0789IJKL" }, unreadable: "" }],
    });
    vi.mocked(updateKnowledgeSource)
      .mockRejectedValueOnce(
        new ApiError({
          status: 422,
          code: "BAD_CONFIG",
          message: "members_notified: true is required",
          detail: { reason: "members_not_notified", notice: mined, channels: [channel("C0789IJKL", "ops")] },
        }),
      )
      .mockResolvedValueOnce(UPDATED);
    const { onUpdated } = editSlack({ ...SOURCE, mine_decisions: false });
    const user = userEvent.setup();
    await user.click(screen.getByRole("switch", { name: "Mine decisions from these documents" }));
    await user.type(screen.getByRole("textbox", { name: "Channel links to add, one per line" }), NEW_LINK);
    fireEvent.click(screen.getByRole("button", { name: "Review changes" }));
    fireEvent.click(await screen.findByRole("checkbox", { name: /I've told the members of #ops/ }));
    expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({
      add_links: [NEW_LINK],
      mine_decisions: true,
    });
    expect(screen.getByText(mined)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(onUpdated).toHaveBeenCalled());
    expect(vi.mocked(updateKnowledgeSource).mock.calls[1]?.[2]).toEqual({
      add_links: [NEW_LINK],
      mine_decisions: true,
      members_notified: true,
    });
  });

  it("asks for the notice again when the switch moves after the check", async () => {
    vi.mocked(parseKnowledgeSourceLinks).mockResolvedValue({
      links: [{ link: NEW_LINK, kind: "slack", item: { type: "channel", id: "C0789IJKL" }, unreadable: "" }],
    });
    vi.mocked(updateKnowledgeSource).mockRejectedValue(
      new ApiError({
        status: 422,
        code: "BAD_CONFIG",
        message: "members_notified: true is required",
        detail: { reason: "members_not_notified", notice: NOTICE, channels: [channel("C0789IJKL", "ops")] },
      }),
    );
    editSlack();
    const user = userEvent.setup();
    await user.type(screen.getByRole("textbox", { name: "Channel links to add, one per line" }), NEW_LINK);
    fireEvent.click(screen.getByRole("button", { name: "Review changes" }));
    fireEvent.click(await screen.findByRole("checkbox", { name: /I've told the members of #ops/ }));
    await user.click(screen.getByRole("switch", { name: "Mine decisions from these documents" }));
    expect(screen.queryByRole("checkbox", { name: /I've told the members/ })).toBeNull();
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
  });

  it("names a link to a channel the source holds and sends no check for it", async () => {
    const held = `https://acme.slack.com/archives/${DESIGN}`;
    vi.mocked(parseKnowledgeSourceLinks).mockResolvedValue({
      links: [{ link: held, kind: "slack", item: { type: "channel", id: DESIGN }, unreadable: "" }],
    });
    editSlack();
    const user = userEvent.setup();
    await user.click(screen.getByRole("switch", { name: "Mine decisions from these documents" }));
    await user.type(screen.getByRole("textbox", { name: "Channel links to add, one per line" }), held);
    fireEvent.click(screen.getByRole("button", { name: "Review changes" }));
    expect(
      await screen.findByText(`${held}: #design is already a channel of this source; remove this link.`),
    ).toBeInTheDocument();
    expect(updateKnowledgeSource).not.toHaveBeenCalled();
    expect(screen.queryByRole("checkbox", { name: /I've told the members/ })).toBeNull();
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
  });

  it("names each channel a refused check could not read, with no statement", async () => {
    vi.mocked(parseKnowledgeSourceLinks).mockResolvedValue({
      links: [{ link: NEW_LINK, kind: "slack", item: { type: "channel", id: "C0789IJKL" }, unreadable: "" }],
    });
    vi.mocked(updateKnowledgeSource).mockRejectedValue(
      new ApiError({
        status: 422,
        code: "SOURCE_UNREACHABLE",
        message: "the source could not be listed",
        detail: { reason: "archived", channels: [{ id: "C0789IJKL", name: "ops", reason: "archived" }] },
      }),
    );
    editSlack();
    await userEvent.setup().type(screen.getByRole("textbox", { name: "Channel links to add, one per line" }), NEW_LINK);
    fireEvent.click(screen.getByRole("button", { name: "Review changes" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("#ops is archived. There is nothing new to read.");
    expect(screen.queryByRole("checkbox", { name: /I've told the members/ })).toBeNull();
  });

  // Fails when an update an older server stored without the statement keeps the links it
  // stored for another Save, offers a retry no control can make, or says it was saved.
  it("takes the channels a save stored without the statement, and offers no step", async () => {
    vi.mocked(parseKnowledgeSourceLinks).mockResolvedValue({
      links: [{ link: NEW_LINK, kind: "slack", item: { type: "channel", id: "C0789IJKL" }, unreadable: "" }],
    });
    vi.mocked(updateKnowledgeSource)
      .mockRejectedValueOnce(
        new ApiError({
          status: 422,
          code: "BAD_CONFIG",
          message: "members_notified: true is required",
          detail: { reason: "members_not_notified", notice: NOTICE, channels: [channel("C0789IJKL", "ops")] },
        }),
      )
      .mockResolvedValueOnce({
        ...UPDATED,
        channels: [...SOURCE.channels!, channel("C0789IJKL", "ops")],
        ignored_args: ["members_notified"],
      });
    const { onClose, onUpdated } = editSlack();
    const links = screen.getByRole("textbox", { name: "Channel links to add, one per line" });
    await userEvent.setup().type(links, NEW_LINK);
    fireEvent.click(screen.getByRole("button", { name: "Review changes" }));
    fireEvent.click(await screen.findByRole("checkbox", { name: /I've told the members/ }));
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    const line = await screen.findByText(/^Saved without the statement that members were told\.$/);
    // A warning, not a failure: the channels stand, and the form holds nothing to save.
    expect(line.closest('[role="status"]')).not.toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(links).toHaveValue("");
    expect(screen.getByRole("checkbox", { name: /^#ops/ })).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
    expect(onUpdated).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  // Fails when a switch an older server missed beside links it stored is dropped from the
  // form, or Save sends the stored links again.
  it("keeps a switch a save stored without, and sends it alone again", async () => {
    vi.mocked(parseKnowledgeSourceLinks).mockResolvedValue({
      links: [{ link: NEW_LINK, kind: "slack", item: { type: "channel", id: "C0789IJKL" }, unreadable: "" }],
    });
    const added = [...SOURCE.channels!, channel("C0789IJKL", "ops")];
    vi.mocked(updateKnowledgeSource)
      .mockRejectedValueOnce(
        new ApiError({
          status: 422,
          code: "BAD_CONFIG",
          message: "members_notified: true is required",
          detail: { reason: "members_not_notified", notice: NOTICE, channels: [channel("C0789IJKL", "ops")] },
        }),
      )
      .mockResolvedValueOnce({ ...UPDATED, channels: added, ignored_args: ["mine_decisions"] })
      .mockResolvedValueOnce({ ...UPDATED, channels: added });
    const { onClose } = editSlack();
    const user = userEvent.setup();
    await user.click(screen.getByRole("switch", { name: "Mine decisions from these documents" }));
    await user.type(screen.getByRole("textbox", { name: "Channel links to add, one per line" }), NEW_LINK);
    await user.click(screen.getByRole("button", { name: "Review changes" }));
    await user.click(await screen.findByRole("checkbox", { name: /I've told the members/ }));
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Saved without Mine decisions from these documents. Try again after the upgrade.",
    );
    expect(screen.getByRole("switch", { name: "Mine decisions from these documents" })).not.toBeChecked();
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(vi.mocked(updateKnowledgeSource).mock.calls.at(-1)?.[2]).toEqual({ mine_decisions: false });
  });

  // Fails when a wider window saves without the members' statement, or a narrower one asks
  // for it.
  it("asks for the notice when the window widens, and saves a narrower one alone", async () => {
    const wider = NOTICE.replace("30 days", "400 days");
    vi.mocked(updateKnowledgeSource)
      .mockRejectedValueOnce(
        new ApiError({
          status: 422,
          code: "BAD_CONFIG",
          message: "members_notified: true is required",
          detail: { reason: "members_not_notified", notice: wider, channels: [channel(DESIGN, "design")] },
        }),
      )
      .mockResolvedValueOnce({ ...UPDATED, backfill_days: 400 })
      .mockResolvedValueOnce({ ...UPDATED, backfill_days: 7 });
    vi.mocked(listKnowledgeSources).mockResolvedValue({ enabled: true, sources: [SOURCE] });
    const { onUpdated } = editSlack();
    const user = userEvent.setup();
    const field = () => screen.getByRole("spinbutton", { name: "Days of earlier threads to read, 0 to 3,650" });
    expect(field()).toHaveValue(30);
    await user.clear(field());
    await user.type(field(), "400");
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Review changes" }));
    const box = await screen.findByRole("checkbox", {
      name: "I've told the members of #design that Loom reads this channel, including threads started in the last 400 days",
    });
    // The check sent the window alone, without the statement.
    expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({ backfill_days: 400 });
    expect(screen.getByText(wider)).toBeInTheDocument();
    await user.click(box);
    expect(await axeViolations(document.body)).toEqual([]);
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(onUpdated).toHaveBeenCalled());
    expect(vi.mocked(updateKnowledgeSource).mock.calls[1]?.[2]).toEqual({ backfill_days: 400, members_notified: true });
    cleanup();

    const narrower = editSlack();
    await user.clear(field());
    await user.type(field(), "7");
    expect(screen.getByRole("button", { name: "Review changes" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(narrower.onUpdated).toHaveBeenCalled());
    expect(vi.mocked(updateKnowledgeSource).mock.calls[2]?.[2]).toEqual({ backfill_days: 7 });
  });

  // Fails when a check of a wider window alone is sent over a stored window another change
  // moved since the dialog opened: that check no longer widens, so the server would save it
  // and undo the other change, from a button that only reviews.
  it("reads the stored window again before checking a wider one, and sends no check once it moved", async () => {
    vi.mocked(listKnowledgeSources).mockResolvedValue({ enabled: true, sources: [{ ...SOURCE, backfill_days: 90 }] });
    vi.mocked(updateKnowledgeSource).mockResolvedValue({ ...UPDATED, backfill_days: 60 });
    const { onUpdated } = editSlack();
    const user = userEvent.setup();
    const field = screen.getByRole("spinbutton", { name: "Days of earlier threads to read, 0 to 3,650" });
    await user.clear(field);
    await user.type(field, "60");
    await user.click(screen.getByRole("button", { name: "Review changes" }));
    expect(
      await screen.findByText(
        "This source now reads back 90 days: another change set it since this dialog opened. Review your change again.",
      ),
    ).toBeInTheDocument();
    expect(updateKnowledgeSource).not.toHaveBeenCalled();
    expect(field).toHaveValue(60);
    // Against 90 days, 60 narrows: no notice, and only Save sends it.
    expect(screen.getByRole("button", { name: "Review changes" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(onUpdated).toHaveBeenCalled());
    expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({ backfill_days: 60 });
  });

  // Fails when a check the server saved is ignored, or loses the removals it did not send: a
  // window another change moved between the read and the check needs no notice, so the
  // server saves it, and the dialog must say so, take the saved window and keep the
  // channels picked for removal for Save.
  it("says what a check saved and keeps the removals it did not send", async () => {
    vi.mocked(listKnowledgeSources).mockResolvedValue({ enabled: true, sources: [SOURCE] });
    vi.mocked(updateKnowledgeSource)
      .mockResolvedValueOnce({ ...UPDATED, items: SOURCE.items ?? [], channels: SOURCE.channels, backfill_days: 60 })
      .mockResolvedValueOnce({ ...UPDATED, backfill_days: 60 });
    const { onUpdated, onClose } = editSlack();
    const user = userEvent.setup();
    const leadership = screen.getByRole("checkbox", { name: `#leadership (${ENG}): private` });
    await user.click(leadership);
    const field = screen.getByRole("spinbutton", { name: "Days of earlier threads to read, 0 to 3,650" });
    await user.clear(field);
    await user.type(field, "60");
    await user.click(screen.getByRole("button", { name: "Review changes" }));
    expect(
      await screen.findByText(
        "Saved: threads read back 60 days. The source changed since this dialog opened, so this needed no notice. The selected channels were not removed: Save removes them.",
      ),
    ).toBeInTheDocument();
    expect(vi.mocked(updateKnowledgeSource).mock.calls).toHaveLength(1);
    expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({ backfill_days: 60 });
    expect(onUpdated).toHaveBeenCalledTimes(1);
    expect(onClose).not.toHaveBeenCalled();
    expect(field).toHaveValue(60);
    expect(screen.queryByRole("checkbox", { name: /^I've told the members/ })).toBeNull();
    expect(screen.getByRole("checkbox", { name: `#leadership (${ENG}): private` })).toBeChecked();
    expect(screen.getByRole("button", { name: "Review changes" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(vi.mocked(updateKnowledgeSource).mock.calls[1]?.[2]).toEqual({
      remove_items: [{ type: "channel", id: ENG }],
    });
  });

  it("refuses a window past ten years before any call", async () => {
    editSlack();
    const user = userEvent.setup();
    const field = screen.getByRole("spinbutton", { name: "Days of earlier threads to read, 0 to 3,650" });
    await user.clear(field);
    await user.type(field, "3651");
    expect(screen.getByText("Read back 0 to 3,650 days.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Review changes" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
    expect(updateKnowledgeSource).not.toHaveBeenCalled();
  });
});

describe("a slack source's details", () => {
  const ADMIN: SourceCaller = { subject: "ada", admin: true, writer: true, platformAdmin: false, closed: false };

  it("lists its channels with when reading started, its window and its notice", async () => {
    const detail: KnowledgeSourceDetail = { ...SOURCE, documents: [] };
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail);
    render(
      <SourceDetailsDialog
        org="acme"
        namespace="eng"
        name="eng-slack"
        noun="namespace"
        caller={ADMIN}
        onChanged={() => {}}
        onClose={() => {}}
      />,
    );
    expect(await screen.findByText(`#design (${DESIGN})`)).toBeInTheDocument();
    expect(screen.getAllByText(`Reading since ${listTimeTitle("2026-11-01T00:00:00+00:00")}`)).toHaveLength(2);
    expect(screen.getByText("Threads started up to 30 days before each channel was added")).toBeInTheDocument();
    expect(screen.getByText("Post this in a channel again whenever its members need it.")).toBeInTheDocument();
    expect(screen.getByText(NOTICE)).toBeInTheDocument();
    expect(document.body.textContent ?? "").not.toContain("read_from:");
  });

  it("shows each channel's read floor, the oldest day Slack returned and the copies kept past it", async () => {
    const from = "2026-11-01T00:00:00+00:00";
    const detail: KnowledgeSourceDetail = {
      ...SOURCE,
      backfill_days: 3650,
      read_floor_days: 30,
      channels: [
        { ...channel(DESIGN, "design", "ok", from), read_floor: "2026-10-02", oldest_seen: "2019-03-04" },
        { ...channel(ENG, "eng", "ok", from), read_floor: "2026-10-02", oldest_seen: "", beyond_api_window: 25 },
      ],
      documents: [],
    };
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail);
    render(
      <SourceDetailsDialog
        org="acme"
        namespace="eng"
        name="eng-slack"
        noun="namespace"
        caller={ADMIN}
        onChanged={() => {}}
        onClose={() => {}}
      />,
    );
    expect(await screen.findByText(`#design (${DESIGN})`)).toBeInTheDocument();
    expect(screen.getAllByText(`Reading back to ${utcDay("2026-10-02")}`)).toHaveLength(2);
    expect(screen.getByText(`Oldest seen ${utcDay("2019-03-04")}`)).toBeInTheDocument();
    expect(screen.getAllByText(/^Oldest seen/)).toHaveLength(1);
    expect(screen.getByText("25 copies kept that Slack no longer returns")).toBeInTheDocument();
    expect(
      screen.getByText("Threads started up to 3,650 days before each channel was added; retention keeps 30 days"),
    ).toBeInTheDocument();
  });
});

describe("a slack source's stopped channels", () => {
  const ADMIN: SourceCaller = { subject: "ada", admin: true, writer: true, platformAdmin: false, closed: false };
  const OLD = "C0000OLD1";
  const GONE = "C0000GON1";
  const STOPPED: KnowledgeSourceDetail = {
    ...SOURCE,
    channels: [
      channel(DESIGN, "design", "ok", "2026-11-01T00:00:00+00:00"),
      channel(ENG, "leadership", "channel_private", "2026-11-01T00:00:00+00:00"),
      channel(OLD, "old-proj", "archived", "2026-11-01T00:00:00+00:00"),
      channel(GONE, "", "channel_not_found", "2026-11-01T00:00:00+00:00"),
    ],
    documents: [],
  };

  function details(caller: SourceCaller = ADMIN, focusChannels = false) {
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
        focusChannels={focusChannels}
      />,
    );
    return { onChanged };
  }

  it("words each status and offers Read again or Remove only where they serve", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(STOPPED);
    details();
    expect(
      await screen.findByText(
        "#leadership became private. Loom removes the threads it read from it and reads it no more.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("#old-proj is archived. Its threads stay, and nothing new is read.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Read #leadership again" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Read #old-proj again" })).toBeNull();
    expect(screen.queryByRole("button", { name: `Read ${GONE} again` })).toBeNull();
    expect(screen.getByRole("button", { name: `Remove ${GONE} from this source` })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove #design from this source" })).toBeNull();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("offers a reader no action: Coverage shows the progress line alone", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(STOPPED);
    details({ ...ADMIN, admin: false, writer: false });
    const coverage = (await screen.findByRole("heading", { name: "Coverage" })).closest("section") as HTMLElement;
    expect(within(coverage).getByText("Progress", { selector: "dt" })).toBeInTheDocument();
    expect(within(coverage).queryByRole("heading", { name: /^Channels/ })).toBeNull();
    expect(screen.queryByText(`#design (${DESIGN})`)).toBeNull();
    expect(screen.queryByRole("button", { name: /^Read .* again$/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /from this source$/ })).toBeNull();
  });

  it("removes a deleted channel by its id, reloads the list in place and focuses the heading", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(STOPPED);
    vi.mocked(updateKnowledgeSource).mockResolvedValue(UPDATED);
    const kept = STOPPED.channels!.filter((c) => c.id !== GONE);
    vi.mocked(listKnowledgeSources).mockResolvedValue({ enabled: true, sources: [{ ...SOURCE, channels: kept }] });
    const { onChanged } = details();
    await userEvent.click(await screen.findByRole("button", { name: `Remove ${GONE} from this source` }));
    expect(vi.mocked(updateKnowledgeSource).mock.calls[0]?.[2]).toEqual({
      remove_items: [{ type: "channel", id: GONE }],
    });
    await waitFor(() => expect(screen.queryByText(GONE)).toBeNull());
    expect(listKnowledgeSources).toHaveBeenCalledTimes(1);
    expect(onChanged).toHaveBeenCalled();
    await waitFor(() => expect(document.activeElement).toHaveTextContent(/^Channels/));
  });

  it("reads a channel again and returns the focus to its row", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(STOPPED);
    vi.mocked(updateKnowledgeSource)
      .mockRejectedValueOnce(
        new ApiError({
          status: 422,
          code: "BAD_CONFIG",
          message: "members_notified: …",
          detail: { reason: "members_not_notified", notice: NOTICE },
        }),
      )
      .mockResolvedValueOnce(UPDATED);
    const now = "2026-12-15T12:00:00+00:00";
    const read = STOPPED.channels!.map((c) => (c.id === ENG ? channel(ENG, "leadership", "ok", now) : c));
    vi.mocked(listKnowledgeSources).mockResolvedValue({ enabled: true, sources: [{ ...SOURCE, channels: read }] });
    details();
    await userEvent.click(await screen.findByRole("button", { name: "Read #leadership again" }));
    const dialog = await screen.findByRole("dialog", { name: "Read #leadership again" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Check" }));
    await userEvent.click(await within(dialog).findByRole("checkbox"));
    await userEvent.click(within(dialog).getByRole("button", { name: "Read again" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Read #leadership again" })).toBeNull());
    await waitFor(() => expect(document.activeElement).toHaveTextContent(`#leadership (${ENG})`));
    expect(document.activeElement).toHaveTextContent(`Reading since ${listTimeTitle(now)}`);
    expect(screen.queryByText(/#leadership became private/)).toBeNull();
  });

  it("focuses the Channels heading when opened to read a channel again", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(STOPPED);
    details(ADMIN, true);
    await waitFor(() => expect(document.activeElement).toHaveTextContent(/^Channels/));
  });

  it("says up to when Slack's deletions and edits are reflected", async () => {
    // An hour ago: past `SLACK_BEHIND_MS` the line says "Behind" instead.
    const walked = new Date(Date.now() - 3600 * 1000).toISOString();
    const old = "2026-12-01T00:00:00+00:00";
    vi.mocked(inspectKnowledgeSource).mockResolvedValue({
      ...STOPPED,
      sync: {
        ...SYNC,
        status: "ok",
        slack_changes_reflected_at: walked,
        slack_reply_edits_reflected_at: new Date().toISOString(),
        slack_old_reply_edits_reflected_at: old,
      },
    });
    details();
    expect(await screen.findByText("Messages deleted in Slack are removed from Loom.")).toBeInTheDocument();
    expect(screen.getByText(new RegExp(`reflected up to ${listTimeTitle(walked)}`))).toBeInTheDocument();
    expect(
      screen.getByText(
        `Edits of replies in threads quiet for more than 7 days are reflected up to ${listTimeTitle(old)}.`,
      ),
    ).toBeInTheDocument();
  });

  it("says the times show once every channel was reread", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(STOPPED);
    details();
    expect(
      await screen.findByText(
        "Loom has not yet reread every channel; the time up to which deletions and edits are reflected shows here once it has.",
      ),
    ).toBeInTheDocument();
  });
});
