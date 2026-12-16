/**
 * A slack source on the dashboard: Add checks the channels and shows the notice before
 * the person says each channel's members were told, and sends the statement only for the
 * form that passed; a refused check names each channel; a stored source's check lists each
 * channel's status; Edit items removes a channel by its id, names a link to a held channel,
 * and checks added links, with a changed mining switch, through the update's own check;
 * Source details list the channels and the notice, what each stopped channel's status
 * means, Read again and Remove from this source, and up to when Slack's deletions and
 * edits are reflected. The notice itself is SlackNotice.test.tsx's.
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
import { listTimeTitle } from "../lib/format";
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
    expect(screen.getByRole("spinbutton", { name: "Days of earlier threads to read, 0 to 365" })).toHaveValue(30);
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

  it("ties each slack field to its help, and a changed contact clears the statement", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addAnswer(dryRun));
    await fillSlack();
    const help = (el: HTMLElement) => document.getElementById(el.getAttribute("aria-describedby") ?? "")?.textContent;
    expect(help(screen.getByRole("textbox", { name: "Channels" }))).toBe(
      "Links or ids, one per line; up to 50. Link a channel, not a message.",
    );
    expect(help(screen.getByRole("spinbutton", { name: "Days of earlier threads to read, 0 to 365" }))).toBe(
      "Fixed once the source is added; it also applies to channels added later and to Read again. A thread started earlier is never read, even if people reply to it later.",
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

  it("keeps the dialog when the server did not apply the statement", async () => {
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
      .mockResolvedValueOnce({ ...UPDATED, ignored_args: ["members_notified"] });
    const { onClose } = editSlack();
    await userEvent.setup().type(screen.getByRole("textbox", { name: "Channel links to add, one per line" }), NEW_LINK);
    fireEvent.click(screen.getByRole("button", { name: "Review changes" }));
    fireEvent.click(await screen.findByRole("checkbox", { name: /I've told the members/ }));
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(
      await screen.findByText(
        "The server that answered did not apply members_notified: a Loom process runs an older build; retry once the rollout is done.",
      ),
    ).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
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

  it("offers a reader no action", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(STOPPED);
    details({ ...ADMIN, admin: false, writer: false });
    await screen.findByText(`#design (${DESIGN})`);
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
    const walked = "2026-12-15T02:00:00+00:00";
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
