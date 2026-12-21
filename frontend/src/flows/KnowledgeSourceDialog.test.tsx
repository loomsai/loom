/**
 * Adding a document source checks first — `knowledge.source.add(dry_run)`, nothing
 * stored — and Add sends exactly the form that passed, each kind with its own config.
 * A key is typed into a password field, and no toast, error or text on the page ever
 * carries it. Check probes on open and stops when the dialog closes; Sync now records a
 * request; Retire needs the typed name and keeps the documents unless asked.
 */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";
import {
  addKnowledgeSource,
  checkKnowledgeSource,
  inspectKnowledgeSource,
  removeKnowledgeSource,
  rotateKnowledgeSource,
  syncKnowledgeSourceNow,
  updateKnowledgeSource,
} from "../api/knowledgeSources";
import type { CodeRepoSummary } from "../api/code";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { listTimeTitle } from "../lib/format";
import { sharedCodeRepos } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import {
  notRemovedForGoodMessage,
  REMOVAL_WORDS,
  sourceAddBody,
  type AccessRule,
  type KnowledgeSource,
  type KnowledgeSourceSyncNowResult,
  type SourceForm,
  type WorkerKind,
} from "../lib/knowledgeSources";
import { axeViolations, unlabeledControls } from "../test/axe";
import { EditSourceItemsDialog } from "./EditSourceItemsDialog";
import {
  AddSourceDialog,
  CheckSourceDialog,
  RetireSourceDialog,
  RotateSourceDialog,
  SyncNowDialog,
} from "./KnowledgeSourceDialog";

vi.mock("../api/knowledgeSources", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/knowledgeSources")>();
  return {
    ...actual,
    addKnowledgeSource: vi.fn(),
    checkKnowledgeSource: vi.fn(),
    inspectKnowledgeSource: vi.fn(async () => {
      throw new Error("unread");
    }),
    removeKnowledgeSource: vi.fn(),
    rotateKnowledgeSource: vi.fn(),
    syncKnowledgeSourceNow: vi.fn(),
    updateKnowledgeSource: vi.fn(),
  };
});
vi.mock("../components/Toast", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../components/Toast")>();
  return { ...actual, toast: vi.fn() };
});
vi.mock("../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(async () => []),
}));

const SECRET = "secret-value-7f3a";
const KEY = `{"type": "service_account", "private_key": "${SECRET}"}`;
const ZOOM_KEY = JSON.stringify({ account_id: "account", client_id: "client", client_secret: SECRET });
const FOLDER = "1AbCdEfGhIjKlMnOp";
const NS = { org: "o", namespace: "code-x" };

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const refused = () =>
  new ApiError({ status: 400, code: "CREDENTIAL_REFUSED", message: "the source refused the credential: http_401" });
const selfServiceOff = () =>
  new ApiError({
    status: 422,
    code: "SELF_SERVICE_OFF",
    message:
      "adding a document source or rotating its credential is off on this deployment " +
      "(LOOM_KNOWLEDGE_SOURCE_SELF_SERVICE_ENABLED); ask the operator",
  });

/** Nothing the page shows — its text, a field's value outside the password input, a
 *  toast — carries the key. */
function expectKeyNowhere() {
  expect(document.body.textContent ?? "").not.toContain(SECRET);
  for (const el of document.querySelectorAll("input, textarea")) {
    if ((el as HTMLInputElement).type !== "password") expect((el as HTMLInputElement).value).not.toContain(SECRET);
  }
  for (const call of vi.mocked(toast).mock.calls) expect(String(call[0])).not.toContain(SECRET);
}

async function fill() {
  const user = userEvent.setup();
  fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "design-docs" } });
  await user.click(screen.getByLabelText(/^Folders/));
  await user.paste(FOLDER);
  fireEvent.change(screen.getByLabelText(/^Service account key/), { target: { value: KEY } });
}

/** A shared-credential source's rule, as the server states it on a dry run. */
const SHARED_RULE: AccessRule = {
  reader_policy: "collection_wide",
  reason: "",
  stores_copy: true,
  later_matches: true,
  limits: [],
};

/** An add answer; `stated` replaces the rule it carries, and `{}` is a server that sends none. */
const addResult = (dryRun: boolean, stated: { access_rule?: AccessRule | null } = { access_rule: SHARED_RULE }) => ({
  name: "design-docs",
  kind: "gdrive",
  namespace: "code-x",
  config: {},
  probe: { documents: 12, more: false, sample: ["Storage design"] },
  dry_run: dryRun,
  ...stated,
});

const codeRepo = (name: string, over: Partial<CodeRepoSummary> = {}) =>
  ({
    namespace: `code-${name}`,
    repo: `acme/${name}`,
    repo_key: `github.com/acme/${name}`,
    ...over,
  }) as CodeRepoSummary;

/** The dialog after an add an older server stored without a field: Close only, no success
 *  toast, no line offers a retry or shows a wire name, and `onAdded` was told the add is
 *  not complete, so the page toasts no success either. */
function expectAddedWithout(onAdded: ReturnType<typeof vi.fn>) {
  const dialog = screen.getByRole("dialog");
  // The footer's Close, beside the frame's own close button.
  expect(
    within(dialog)
      .getAllByRole("button", { name: "Close" })
      .map((b) => b.textContent),
  ).toContain("Close");
  expect(within(dialog).queryByRole("button", { name: "Add source" })).toBeNull();
  expect(dialog.textContent).not.toMatch(/Try again|_/);
  expect(toast).not.toHaveBeenCalledWith(expect.anything(), "ok");
  expect(onAdded).toHaveBeenCalledTimes(1);
  expect(onAdded.mock.lastCall?.[3]).toBe(false);
}

function renderAdd(onAdded = vi.fn()) {
  render(<AddSourceDialog open onOpenChange={() => {}} {...NS} label="Acme/x" noun="repository" onAdded={onAdded} />);
  return onAdded;
}

const NO_RULE =
  "This server did not say who can read the copies, so the source cannot be added yet. Check again in a moment.";
const FORM_CHANGED = "The account or form changed since the check: check again.";

describe("AddSourceDialog", () => {
  it("checks before it adds, and adds only the form that passed", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    const onAdded = renderAdd();
    const add = screen.getByRole("button", { name: "Add source" });
    expect(add).toBeDisabled();
    expect(screen.getByRole("button", { name: "Check" })).toBeDisabled();
    await fill();
    expect(screen.getByLabelText(/^Service account key/)).toHaveAttribute("type", "password");
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText(/lists 12 documents/)).toBeInTheDocument();
    expect(screen.getByText("Storage design")).toBeInTheDocument();
    expect(vi.mocked(addKnowledgeSource).mock.calls[0]?.[2]).toBe(true);
    expect(add).toBeEnabled();

    // A change after the check turns Add off again; undoing it turns Add back on.
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "design-notes" } });
    expect(add).toBeDisabled();
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "design-docs" } });
    expect(add).toBeEnabled();
    fireEvent.click(add);
    // The stored source's answer says everyone who can see the place reads the copies.
    await waitFor(() => expect(onAdded).toHaveBeenCalledWith("design-docs", undefined, true, true));
    expect(vi.mocked(addKnowledgeSource).mock.calls[1]?.[2]).toBe(false);
    expectKeyNowhere();
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("a repository card keeps its fixed destination and title", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    renderAdd();
    // No destinations are passed: the place is the card's, said in the title and as a fixed line.
    expect(screen.getByRole("dialog", { name: "Add a document source · Acme/x" })).toBeInTheDocument();
    expect(screen.getByText("Acme/x", { selector: "strong" }).parentElement).toHaveTextContent("Destination: Acme/x");
    expect(
      screen.getByText(
        "The source is added here. To add it somewhere else, close this dialog and open Add a source from that place.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Destination/ })).toBeNull();
    for (const radio of screen.getAllByRole("radio")) expect(radio).toBeEnabled();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    const probe = await screen.findByText(/lists 12 documents/);
    // The review names no destination of its own, and every call goes to the card's namespace.
    expect(probe.closest('[role="status"]')).not.toHaveTextContent("Of the people who can see");
    expect(vi.mocked(addKnowledgeSource).mock.calls.map(([id]) => id)).toEqual([NS]);
  });

  it("unticking and ticking a file kind again leaves the checked form, so Add stays on", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    const add = screen.getByRole("button", { name: "Add source" });
    const docs = screen.getByRole("checkbox", { name: "Documents" });
    fireEvent.click(docs);
    expect(add).toBeDisabled();
    fireEvent.click(docs);
    expect(add).toBeEnabled();
  });

  it("shows a refused check, keeps Add off, and the key appears nowhere", async () => {
    vi.mocked(addKnowledgeSource).mockRejectedValue(refused());
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("refused the credential");
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    expectKeyNowhere();
  });

  it("words a self-service refusal by the document source it refused, not repositories", async () => {
    vi.mocked(addKnowledgeSource).mockRejectedValue(selfServiceOff());
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("The operator turned this off");
    expect(alert).toHaveTextContent("adding a document source");
    expect(alert).not.toHaveTextContent(/repositor/i);
    expectKeyNowhere();
  });

  it("a refused add keeps the passed check, so Add can be tried again", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => {
      if (dryRun) return addResult(true);
      throw new ApiError({ status: 503, code: "OVERLOADED", message: "the namespace's sources are busy" });
    });
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    const add = screen.getByRole("button", { name: "Add source" });
    fireEvent.click(add);
    expect(await screen.findByRole("alert")).toHaveTextContent("busy");
    expect(add).toBeEnabled();
    expect(screen.getByText(/lists 12 documents/)).toBeInTheDocument();
    expectKeyNowhere();
  });

  it("shows the rule the check answered", async () => {
    const access_rule: AccessRule = {
      reader_policy: "source_permission_checked",
      reason: "",
      stores_copy: true,
      later_matches: false,
      limits: ["groups_not_expanded", "link_shares_not_read"],
    };
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun, { access_rule }));
    renderAdd();
    await fill();
    // Before a check the dialog states no rule of its own for the answer to contradict.
    expect(screen.queryByText(/Someone reads a copy only if/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    const probe = await screen.findByText(/lists 12 documents/);
    const review = probe.closest('[role="status"]');
    expect([...(review?.querySelectorAll("p") ?? [])].map((line) => line.textContent)).toEqual([
      "The key reads the folders: design-docs lists 12 documents.",
      "Someone reads a copy only if they can see this repository and the provider's permissions, as Loom last listed them, also admit them.",
      "A file shared only with a group is shown to no one through that group.",
      "A file shared only by link is shown to no one through the link.",
      "Only the files selected are imported.",
    ]);
    expect(screen.getByRole("button", { name: "Add source" })).toBeEnabled();
    expect(screen.queryByText(NO_RULE)).toBeNull();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("a rule that says nobody reads the copies for now still lets the source be added", async () => {
    const access_rule: AccessRule = { reader_policy: "unavailable", reason: "auth_off", stores_copy: true, limits: [] };
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun, { access_rule }));
    const onAdded = renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(
      await screen.findByText("Nobody can read the copies while sign-in is off on this deployment."),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(onAdded).toHaveBeenCalledWith("design-docs", undefined, false, true));
  });

  it.each<[string, { access_rule?: AccessRule | null }]>([
    // A server one release behind sends no such field.
    ["no rule", {}],
    ["a null rule", { access_rule: null }],
    [
      "a rule it does not state",
      { access_rule: { reader_policy: "not_stated", reason: "", stores_copy: null, limits: [] } },
    ],
  ])("a server that states %s keeps Add off and says so", async (_name, stated) => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun, stated));
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    // The probe passed and is shown; only the rule is missing, and none is worded for it.
    const probe = await screen.findByText(/lists 12 documents/);
    expect(probe.closest('[role="status"]')?.querySelectorAll("p")).toHaveLength(1);
    expect(screen.getByText(NO_RULE)).toHaveAttribute("role", "status");
    expect(screen.queryByText(FORM_CHANGED)).toBeNull();
    const add = screen.getByRole("button", { name: "Add source" });
    expect(add).toBeDisabled();
    fireEvent.click(add);
    expect(addKnowledgeSource).toHaveBeenCalledTimes(1);

    // The same form checked again by a server that states the rule can be added.
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(add).toBeEnabled());
    expect(screen.queryByText(NO_RULE)).toBeNull();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("an unknown policy keeps Add off", async () => {
    const access_rule: AccessRule = { reader_policy: "a_later_policy", reason: "", stores_copy: true, limits: [] };
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun, { access_rule }));
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText(NO_RULE)).toHaveAttribute("role", "status");
    expect(screen.queryByText(FORM_CHANGED)).toBeNull();
    const add = screen.getByRole("button", { name: "Add source" });
    expect(add).toBeDisabled();
    fireEvent.click(add);
    expect(addKnowledgeSource).toHaveBeenCalledTimes(1);
  });

  // A shared source's documents describe a repository the person reads: each is tagged with
  // it, so the names it writes as code become anchors there (FR-1).
  it("sends the repository a shared source's documents describe, and none by default", async () => {
    vi.mocked(sharedCodeRepos).mockResolvedValue([codeRepo("api"), codeRepo("secret", { readable: false })]);
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    renderAdd();
    await fill();
    const select = await screen.findByLabelText("Repository its documents describe");
    expect(select).toHaveTextContent("None");
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    expect(sentBody(0)).not.toHaveProperty("repo");
    await userEvent.click(select);
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    expect(within(options).queryByText("acme/secret")).toBeNull();
    await userEvent.click(within(options).getByText("acme/api"));
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(1)).toMatchObject({ repo: "github.com/acme/api", dry_run: true });
    expect(await axeViolations(document.body)).toEqual([]);
    // A connected account's source takes no repository here.
    fireEvent.click(screen.getByRole("radio", { name: "My connected account" }));
    expect(screen.queryByLabelText("Repository its documents describe")).toBeNull();
  });

  it("says the source was added without the repository, as a warning with Close", async () => {
    vi.mocked(sharedCodeRepos).mockResolvedValue([codeRepo("api")]);
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => ({
      ...addResult(dryRun),
      ...(dryRun ? {} : { ignored_args: ["repo"] }),
    }));
    const onAdded = renderAdd();
    await fill();
    await userEvent.click(await screen.findByLabelText("Repository its documents describe"));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    await userEvent.click(within(options).getByText("acme/api"));
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(onAdded).toHaveBeenCalledWith("design-docs", undefined, true, false));
    expect(sentBody(1)).toMatchObject({ repo: "github.com/acme/api", dry_run: false });
    expect(await screen.findByRole("status", { name: "" })).toHaveTextContent("Added without the repository.");
    expectAddedWithout(onAdded);
  });

  // Fails when a field the add sent outside a fixed list reads as stored, or its line
  // offers a step no control takes or shows the switch's words as if mining were missing.
  it("says the source was added without the mining switch it turned off", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => ({
      ...addResult(dryRun),
      ...(dryRun ? {} : { ignored_args: ["mine_decisions"] }),
    }));
    const onAdded = renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("switch", { name: "Mine decisions from these documents" }));
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    const line = await screen.findByText("Added without decision mining off.");
    expect(line.closest('[role="status"]')).not.toBeNull();
    expect(sentBody(1)).toMatchObject({ mine_decisions: false, dry_run: false });
    expectAddedWithout(onAdded);
  });

  it("keeps the form-changed line for a form that changed, not for a missing rule", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun, {}));
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(NO_RULE);
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "design-notes" } });
    expect(screen.getByText(FORM_CHANGED)).toBeInTheDocument();
    expect(screen.queryByText(NO_RULE)).toBeNull();
  });

  // A switch the request dropped would leave mining on; one shown for a source that is
  // never mined would offer a choice the server refuses.
  it("the switch is sent on add and on edit and is absent for an assigned source", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    renderAdd();
    await fill();
    const mining = screen.getByRole("switch", { name: MINING });
    expect(mining).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    // On is the server's default: the body names the switch only when it is off.
    expect(sentBody(0)).not.toHaveProperty("mine_decisions");
    await userEvent.click(mining);
    expect(mining).not.toBeChecked();
    // The check answered for the form with mining on.
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Add source" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(3));
    expect(sentBody(2)).toMatchObject({ mine_decisions: false, dry_run: false });
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
    // A connected account's copies are mirrored and never mined: no switch.
    fireEvent.click(screen.getByRole("radio", { name: "My connected account" }));
    expect(screen.queryByRole("switch", { name: MINING })).toBeNull();
    cleanup();

    const shared = { ...EDITED, credential_mode: "shared", access: "namespace", mine_decisions: true };
    vi.mocked(updateKnowledgeSource).mockResolvedValue({
      ...addResult(false),
      items: [],
      include: [],
      added: [],
      removed: [],
    });
    const edit = (source: KnowledgeSource) =>
      render(<EditSourceItemsDialog {...NS} source={source} canManage onClose={() => {}} onUpdated={() => {}} />);
    edit(shared);
    await userEvent.click(screen.getByRole("switch", { name: MINING }));
    await userEvent.click(screen.getByRole("button", { name: "Review changes" }));
    expect(await screen.findByText(/decision mining turned off\./)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(NS, "decks", { mine_decisions: false });
    cleanup();
    // An assigned source, a mirrored one and an older server's answer have no switch.
    edit({
      ...shared,
      kind: "mcp",
      credential_mode: "worker",
      worker_subject: "sa:w",
      managed_by: "sa:h",
      mine_decisions: false,
    });
    expect(screen.queryByRole("switch", { name: MINING })).toBeNull();
    cleanup();
    edit({ ...shared, access: "mirrored", mine_decisions: false });
    expect(screen.queryByRole("switch", { name: MINING })).toBeNull();
    cleanup();
    edit({ ...shared, mine_decisions: undefined });
    expect(screen.queryByRole("switch", { name: MINING })).toBeNull();
  });

  async function chooseAuthorTags(label: string) {
    await userEvent.click(await screen.findByLabelText("Author tags"));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    await userEvent.click(within(options).getByText(label));
  }

  // An option the request dropped would leave the kind's default; one sent for the kind's
  // default would store a value the person never chose; one shown for a connected account's
  // source would offer a choice the server refuses.
  it("the author tags are sent only once chosen, on add and on edit", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    expect(sentBody(0)).not.toHaveProperty("kind_options");
    await chooseAuthorTags("On");
    // The check did not read the option: the add stays on.
    expect(screen.getByRole("button", { name: "Add source" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(1)).toMatchObject({ kind_options: { author_tags: true }, dry_run: false });
    expect(unlabeledControls(document.body)).toEqual([]);
    fireEvent.click(screen.getByRole("radio", { name: "My connected account" }));
    expect(screen.queryByLabelText("Author tags")).toBeNull();
    cleanup();

    vi.mocked(updateKnowledgeSource).mockResolvedValue({
      ...addResult(false),
      items: [],
      include: [],
      added: [],
      removed: [],
    });
    const edit = (source: KnowledgeSource) =>
      render(<EditSourceItemsDialog {...NS} source={source} canManage onClose={() => {}} onUpdated={() => {}} />);
    edit({ ...EDITED, kind_options: { author_tags: null }, author_tag_types: [] });
    await chooseAuthorTags("Off");
    await userEvent.click(screen.getByRole("button", { name: "Review changes" }));
    expect(await screen.findByText(/author tags turned off\./)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenCalledExactlyOnceWith(NS, "decks", {
      kind_options: { author_tags: false },
    });
    cleanup();
    // A stored value is not offered back to the kind's default, which an update cannot send.
    edit({ ...EDITED, kind_options: { author_tags: true }, author_tag_types: ["", "meeting_transcript"] });
    await userEvent.click(await screen.findByLabelText("Author tags"));
    const options = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
    expect(within(options).queryByText("Kind default")).toBeNull();
    cleanup();
    // A source that takes no options, and an older server's answer, have no select.
    edit({ ...EDITED, kind_options: null });
    expect(screen.queryByLabelText("Author tags")).toBeNull();
    cleanup();
    edit(EDITED);
    expect(screen.queryByLabelText("Author tags")).toBeNull();
  });

  // A first sync without the comments asked for would wait for each file's next change to
  // add them; a box shown for a connected account's source would offer what is refused.
  it("sends the comments choice on a shared Drive add only when ticked", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    renderAdd();
    await fill();
    const box = screen.getByRole("checkbox", { name: "Comments" });
    expect(box).not.toBeChecked();
    expect(screen.getByText(/ends with its comments and their replies, at most 500/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    expect(sentBody(0)).not.toHaveProperty("kind_options");
    await userEvent.click(box);
    // The check did not read the option: the add stays on.
    expect(screen.getByRole("button", { name: "Add source" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(1)).toMatchObject({ kind_options: { include_comments: true }, dry_run: false });
    expect(unlabeledControls(document.body)).toEqual([]);
    cleanup();

    vi.mocked(addKnowledgeSource).mockClear();
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(1)).not.toHaveProperty("kind_options");
    fireEvent.click(screen.getByRole("radio", { name: "My connected account" }));
    expect(screen.queryByRole("checkbox", { name: "Comments" })).toBeNull();
  });
});

const MINING = "Mine decisions from these documents";
/** A source as the list answers it, for the item editor. */
const EDITED: KnowledgeSource = {
  name: "decks",
  kind: "gdrive",
  credential_mode: "shared",
  access: "namespace",
  items: [{ type: "folder", id: FOLDER, recursive: true }],
  include: ["docs"],
  config: {},
  created_by: "",
  created_at: "",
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
};

/** The request body the dialog's `n`th add call sends. */
function sentBody(n: number) {
  const call = vi.mocked(addKnowledgeSource).mock.calls[n];
  if (!call) throw new Error(`no add call ${n}`);
  return sourceAddBody(call[0].org, call[0].namespace, call[1] as SourceForm, call[2]);
}

const PROJECT = "0f8b2c4e-1a2b-4c3d-8e9f-0123456789ab";
const PAGE = "1a2b3c4d5e6f708192a3b4c5d6e7f809";
const DATABASE = "abcdefabcdefabcdefabcdefabcdef01";

describe("AddSourceDialog's kinds", () => {
  async function typeInto(name: RegExp, text: string) {
    const user = userEvent.setup();
    await user.click(screen.getByRole("textbox", { name }));
    await user.paste(text);
  }

  async function checkAndAdd(lead: RegExp) {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText(lead)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(1)).toEqual({ ...sentBody(0), dry_run: false });
  }

  it("offers each kind, Google Drive first", () => {
    renderAdd();
    const kinds = within(screen.getByRole("radiogroup", { name: "Kind" }))
      .getAllByRole("radio")
      .map((r) => r.getAttribute("aria-label"));
    expect(kinds).toEqual(["Google Drive", "Linear", "Notion", "Zoom transcripts", "Slack channels"]);
    expect(screen.getByRole("radio", { name: "Google Drive" })).toHaveAttribute("aria-checked", "true");
  });

  it("adds a project tracker's projects with a read-only API key", async () => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Linear" }));
    expect(screen.queryByLabelText(/^Folders/)).toBeNull();
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "roadmap" } });
    await typeInto(/^Projects/, PROJECT);
    const key = screen.getByLabelText(/^Read-only API key/);
    expect(key).toHaveAttribute("type", "password");
    fireEvent.change(key, { target: { value: SECRET } });
    await checkAndAdd(/The key reads the projects: roadmap lists 12 documents/);
    expect(sentBody(0)).toEqual({
      org: "o",
      namespace: "code-x",
      name: "roadmap",
      kind: "linear",
      config: { project_ids: [PROJECT] },
      credential: SECRET,
      dry_run: true,
    });
    expectKeyNowhere();
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("adds a page store's pages and databases with an integration token", async () => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Notion" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "wiki" } });
    await typeInto(/^Pages/, `https://pages.example/team/Home-${PAGE}`);
    await typeInto(/^Databases/, DATABASE);
    const token = screen.getByLabelText(/^Integration token/);
    expect(token).toHaveAttribute("type", "password");
    fireEvent.change(token, { target: { value: SECRET } });
    await checkAndAdd(/The token reads the pages and databases: wiki lists 12 documents/);
    expect(sentBody(0)).toMatchObject({
      kind: "notion",
      config: { page_ids: [PAGE], database_ids: [DATABASE] },
      credential: SECRET,
    });
    expectKeyNowhere();
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("adds Zoom meetings without a provider choice", async () => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    expect(screen.queryByRole("radio", { name: "meet" })).toBeNull();
    expect(screen.queryByRole("radio", { name: "zoom" })).toBeNull();
    expect(screen.queryByLabelText(/^Meeting spaces/)).toBeNull();
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "standups" } });
    await typeInto(/^Meetings/, "abc-DEF_1");
    const credential = screen.getByLabelText(/^Read-only credential/);
    expect(credential).toHaveAttribute("type", "password");
    fireEvent.change(credential, { target: { value: ZOOM_KEY } });
    // Space ids are refused before anything is sent.
    expect(screen.getByText(/Not a meeting id \(9-12 digits\): abc-DEF_1/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Check" })).toBeDisabled();
    await userEvent.setup().clear(screen.getByRole("textbox", { name: /^Meetings/ }));
    await typeInto(/^Meetings/, "81234567890");
    await checkAndAdd(/The credential reads the meetings: standups lists 12 documents/);
    expect(sentBody(0)).toMatchObject({
      kind: "recording",
      config: { provider: "zoom", ids: ["81234567890"] },
      credential: ZOOM_KEY,
    });
    expectKeyNowhere();
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("sends a Zoom source's recording links, on unless turned off, and fails when they were not added", async () => {
    const onAdded = renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "standups" } });
    await typeInto(/^Meetings/, "81234567890");
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    const links = screen.getByRole("switch", { name: "Recording links" });
    expect(links).toBeChecked();
    expect(
      screen.getByText(/People outside your Zoom account may be asked for the recording's passcode/),
    ).toBeInTheDocument();
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) =>
      dryRun ? addResult(true) : { ...addResult(false), ignored_args: ["recording_links"] },
    );
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/The credential reads the meetings/);
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(1)).toMatchObject({ kind: "recording", recording_links: true, dry_run: false });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Added without recording links. Turn recording links on once every replica runs this build.",
    );
    expectAddedWithout(onAdded);
  });

  it("adds a Zoom source with its links off and warns of nothing an older server ignored", async () => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "standups" } });
    await typeInto(/^Meetings/, "81234567890");
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    fireEvent.click(screen.getByRole("switch", { name: "Recording links" }));
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) =>
      dryRun ? addResult(true) : { ...addResult(false), ignored_args: ["recording_links"] },
    );
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/The credential reads the meetings/);
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(1)).toMatchObject({ recording_links: false });
    expect(screen.queryByText(/Added without/)).toBeNull();
  });

  // Fails when a retention switched on is not sent, sent off, or when a server that
  // ignored it is not reported while the source keeps every document.
  it("sends a retention switched on, and fails when the server did not apply it", async () => {
    const onAdded = renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "standups" } });
    await typeInto(/^Meetings/, "81234567890");
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    const retention = screen.getByRole("switch", { name: "Delete automatically" });
    expect(retention).not.toBeChecked();
    expect(screen.getByText("Transcripts are kept until someone deletes them in Loom.")).toBeInTheDocument();
    fireEvent.click(retention);
    expect(screen.getByRole("spinbutton", { name: /days after the meeting/ })).toHaveValue(30);
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) =>
      dryRun ? addResult(true) : { ...addResult(false), ignored_args: ["retention"] },
    );
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/The credential reads the meetings/);
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(0)).toMatchObject({ retention: { retention_days: 30 }, dry_run: true });
    expect(sentBody(1)).toMatchObject({ retention: { retention_days: 30 }, dry_run: false });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Added without retention. Open Privacy and retention… after the upgrade.",
    );
    expectAddedWithout(onAdded);
    expect(toast).not.toHaveBeenCalledWith(expect.stringContaining("Retention 30 days"), expect.anything());
  });

  // Fails when one line per field, a repeated next step or a retry is shown for an add an
  // older server stored without both its retention and its links.
  it("says once what an add stored without two fields, each next step once", async () => {
    const onAdded = renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "standups" } });
    await typeInto(/^Meetings/, "81234567890");
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    fireEvent.click(screen.getByRole("switch", { name: "Delete automatically" }));
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) =>
      dryRun ? addResult(true) : { ...addResult(false), ignored_args: ["recording_links", "retention"] },
    );
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/The credential reads the meetings/);
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Added without retention and recording links. Open Privacy and retention… after the upgrade. Turn recording links on once every replica runs this build.",
    );
    expectAddedWithout(onAdded);
  });

  // Fails when a Zoom add drops `follow_store`, keeps saying the transcripts stay until
  // someone deletes them, or misreports the reloaded source: an older server drops the
  // nested field without naming it, so only the read-back says it was not applied.
  it.each([
    [false, true],
    [true, false],
  ])("sends follow_store on a Zoom add; the source read back follows: %s, noted: %s", async (following, noted) => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "standups" } });
    await typeInto(/^Meetings/, "81234567890");
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    expect(screen.getByText("Transcripts are kept until someone deletes them in Loom.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("switch", { name: "Delete transcripts Zoom has deleted" }));
    expect(screen.getByText("Transcripts are kept while Zoom has them.")).toBeInTheDocument();
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/The credential reads the meetings/);
    vi.mocked(inspectKnowledgeSource).mockResolvedValueOnce({ follow_store: following } as Awaited<
      ReturnType<typeof inspectKnowledgeSource>
    >);
    fireEvent.click(screen.getByRole("button", { name: "Add source" }));
    await waitFor(() => expect(addKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sentBody(0)).toMatchObject({ retention: { follow_store: true }, dry_run: true });
    expect(sentBody(1)).toMatchObject({ retention: { follow_store: true }, dry_run: false });
    await waitFor(() => expect(inspectKnowledgeSource).toHaveBeenCalledWith(NS, "design-docs"));
    await act(async () => {
      await vi.mocked(inspectKnowledgeSource).mock.results[0]?.value;
    });
    const note =
      "This server can't apply follow-the-store yet. Turn it on in Privacy and retention… after the upgrade.";
    if (noted) expect(toast).toHaveBeenCalledWith(note, "info");
    else expect(toast).not.toHaveBeenCalledWith(note, expect.anything());
  });

  it("adds a source without retention and warns of nothing", async () => {
    renderAdd();
    await fill();
    await checkAndAdd(/The key reads the folders/);
    expect(sentBody(1)).not.toHaveProperty("retention");
    expect(toast).not.toHaveBeenCalledWith(expect.stringContaining("can't apply retention"), "info");
  });

  // Fails when a Notion source's retention leaves out `all`, or a Slack source can turn on a
  // retention this build does not apply.
  it("names every document on a Notion source and offers a Slack source's retention", async () => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Notion" }));
    fireEvent.click(screen.getByRole("switch", { name: "Delete automatically" }));
    expect(
      screen.getByText(
        "Every document. This source holds no meeting transcripts, so retention applies to every document.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("radio", { name: "Slack channels" }));
    expect(screen.getByRole("switch", { name: "Delete automatically" })).toBeEnabled();
    expect(screen.queryByText(/does not apply retention or exclusion rules/)).toBeNull();
  });

  it("routes Meet notes and transcripts through the shared folder form", async () => {
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    expect(screen.getByText(/For Meet notes and transcripts, choose Google Drive/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    fireEvent.click(screen.getByRole("radio", { name: "Google Drive" }));
    expect(screen.getByText(/including Meet notes and transcripts saved as documents/)).toBeInTheDocument();
    expect(screen.getByLabelText(/^Service account key/)).toHaveValue("");
    expect(screen.getByRole("checkbox", { name: "Documents" })).toBeChecked();
    await fill();
    await checkAndAdd(/The key reads the folders: design-docs lists 12 documents/);
    expect(sentBody(0)).toMatchObject({
      kind: "gdrive",
      config: { folder_ids: [FOLDER], include: ["docs", "slides", "pdf", "pptx"] },
      credential: KEY,
    });
    expectKeyNowhere();
  });

  it("a check of one kind does not pass the form once the kind changes", async () => {
    vi.mocked(addKnowledgeSource).mockImplementation(async (_id, _f, dryRun) => addResult(dryRun));
    renderAdd();
    await fill();
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    await screen.findByText(/lists 12 documents/);
    const add = screen.getByRole("button", { name: "Add source" });
    expect(add).toBeEnabled();
    fireEvent.click(screen.getByRole("radio", { name: "Linear" }));
    expect(add).toBeDisabled();
    // The key was typed for the shared folder: another kind never sends it.
    expect(screen.getByLabelText(/^Read-only API key/)).toHaveValue("");
    // Back to the shared folder: the folders typed are still there; the key is asked
    // for again, and the same key gives the form that passed.
    fireEvent.click(screen.getByRole("radio", { name: "Google Drive" }));
    expect(screen.getByLabelText(/^Folders/)).toHaveValue(FOLDER);
    expect(screen.getByLabelText(/^Service account key/)).toHaveValue("");
    fireEvent.change(screen.getByLabelText(/^Service account key/), { target: { value: KEY } });
    expect(add).toBeEnabled();
  });

  it("locks the kind while a Zoom check runs", async () => {
    let answer: (v: ReturnType<typeof addResult>) => void = () => {};
    vi.mocked(addKnowledgeSource).mockImplementation(() => new Promise((resolve) => (answer = resolve)));
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "standups" } });
    await typeInto(/^Meetings/, "81234567890");
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(screen.getByRole("radio", { name: "Notion" })).toBeDisabled();
    expect(screen.queryByRole("radio", { name: "meet" })).toBeNull();
    await act(async () => answer(addResult(true)));
    expect(screen.getByRole("radio", { name: "Notion" })).toBeEnabled();
    expect(screen.queryByRole("radio", { name: "zoom" })).toBeNull();
  });

  it("shows the server's refusal of a config as it comes back", async () => {
    const message = "config.project_ids: at most 20 projects";
    vi.mocked(addKnowledgeSource).mockRejectedValue(new ApiError({ status: 400, code: "BAD_CONFIG", message }));
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Linear" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "roadmap" } });
    await typeInto(/^Projects/, PROJECT);
    fireEvent.change(screen.getByLabelText(/^Read-only API key/), { target: { value: SECRET } });
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    expectKeyNowhere();
  });

  it("shows the server's refusal as it comes back", async () => {
    // What the server answers when the account cannot see the meeting.
    const message =
      "the source could not be listed: meeting 81234567890: http_404; check the id and that the account can see it";
    vi.mocked(addKnowledgeSource).mockRejectedValue(new ApiError({ status: 400, code: "SOURCE_UNREACHABLE", message }));
    renderAdd();
    fireEvent.click(screen.getByRole("radio", { name: "Zoom transcripts" }));
    fireEvent.change(screen.getByLabelText(/^Name/), { target: { value: "standups" } });
    await typeInto(/^Meetings/, "81234567890");
    fireEvent.change(screen.getByLabelText(/^Read-only credential/), { target: { value: ZOOM_KEY } });
    fireEvent.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    // The error was the meeting store's: another kind does not show it.
    fireEvent.click(screen.getByRole("radio", { name: "Notion" }));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("button", { name: "Add source" })).toBeDisabled();
    expectKeyNowhere();
  });
});

describe("RotateSourceDialog", () => {
  it("takes the key in a password field and sends it once", async () => {
    vi.mocked(rotateKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      probe: { documents: 1, more: false, sample: [] },
      rotated_at: "2026-11-01T00:00:00Z",
    });
    const onRotated = vi.fn();
    render(
      <RotateSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        kind="gdrive"
        onRotated={onRotated}
      />,
    );
    const rotate = screen.getByRole("button", { name: "Rotate" });
    expect(rotate).toBeDisabled();
    const field = screen.getByLabelText(/^Service account key/);
    expect(field).toHaveAttribute("type", "password");
    fireEvent.change(field, { target: { value: KEY } });
    fireEvent.click(rotate);
    await waitFor(() => expect(onRotated).toHaveBeenCalled());
    expect(rotateKnowledgeSource).toHaveBeenCalledTimes(1);
    expect(rotateKnowledgeSource).toHaveBeenCalledWith(NS, "design-docs", KEY);
    expectKeyNowhere();
  });

  it("shows a refused key without echoing it", async () => {
    vi.mocked(rotateKnowledgeSource).mockRejectedValue(refused());
    render(
      <RotateSourceDialog open onOpenChange={() => {}} {...NS} name="design-docs" kind="gdrive" onRotated={() => {}} />,
    );
    fireEvent.change(screen.getByLabelText(/^Service account key/), { target: { value: KEY } });
    fireEvent.click(screen.getByRole("button", { name: "Rotate" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("refused the credential");
    expectKeyNowhere();
  });

  it("words a self-service refusal of a rotation without naming repositories", async () => {
    vi.mocked(rotateKnowledgeSource).mockRejectedValue(selfServiceOff());
    render(
      <RotateSourceDialog open onOpenChange={() => {}} {...NS} name="design-docs" kind="gdrive" onRotated={() => {}} />,
    );
    fireEvent.change(screen.getByLabelText(/^Service account key/), { target: { value: KEY } });
    fireEvent.click(screen.getByRole("button", { name: "Rotate" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("The operator turned this off");
    expect(alert).toHaveTextContent("rotating its credential");
    expect(alert).not.toHaveTextContent(/repositor/i);
    expectKeyNowhere();
  });
});

describe("CheckSourceDialog", () => {
  it("probes on open, shows what it found, and probes again on Check again", async () => {
    vi.mocked(checkKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      reachable: true,
      documents: 40,
      more: false,
      sample: ["Storage design"],
      summary: "",
      checked_at: "2026-11-01T00:00:00Z",
    });
    render(<CheckSourceDialog open onOpenChange={() => {}} {...NS} name="design-docs" />);
    expect(await screen.findByText(/Reachable: it lists 40 documents/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Check again" }));
    await waitFor(() => expect(checkKnowledgeSource).toHaveBeenCalledTimes(2));
  });

  it("says why an unreachable source failed", async () => {
    vi.mocked(checkKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      reachable: false,
      documents: 0,
      more: false,
      sample: [],
      summary: "a folder is not shared with the account",
      checked_at: "2026-11-01T00:00:00Z",
    });
    render(<CheckSourceDialog open onOpenChange={() => {}} {...NS} name="design-docs" />);
    expect(await screen.findByText("a folder is not shared with the account")).toBeInTheDocument();
  });

  it("aborts the probe when the dialog closes", async () => {
    let signal: AbortSignal | undefined;
    vi.mocked(checkKnowledgeSource).mockImplementation((_id, _name, opts) => {
      signal = opts?.signal;
      return new Promise(() => {});
    });
    const { unmount } = render(<CheckSourceDialog open onOpenChange={() => {}} {...NS} name="design-docs" />);
    await waitFor(() => expect(signal).toBeDefined());
    expect(signal?.aborted).toBe(false);
    act(() => unmount());
    expect(signal?.aborted).toBe(true);
  });
});

describe("SyncNowDialog", () => {
  it("records a request, full when asked, and says when sync is off", async () => {
    vi.mocked(syncKnowledgeSourceNow).mockResolvedValue({ name: "design-docs", enabled: false });
    const onRequested = vi.fn();
    render(<SyncNowDialog open onOpenChange={() => {}} {...NS} name="design-docs" onRequested={onRequested} />);
    expect(screen.getByText(/this source is the next one Loom syncs/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: /List every document/ }));
    fireEvent.click(screen.getByRole("button", { name: "Request sync" }));
    await waitFor(() => expect(onRequested).toHaveBeenCalled());
    expect(syncKnowledgeSourceNow).toHaveBeenCalledWith(NS, "design-docs", true);
    expect(String(vi.mocked(toast).mock.calls[0]?.[0])).toContain("Sync is off");
  });

  // Times as the server answers them: ISO, to the second, in UTC. One passed, one a day ahead.
  const PAST = "2026-01-01T00:02:00+00:00";
  const LATER = new Date(Date.now() + 86_400_000).toISOString().replace(/\.\d+Z$/, "+00:00");
  const NEXT_PASS = "Requested. It starts at the next scheduled pass.";
  it.each<[string, Partial<KnowledgeSourceSyncNowResult>, WorkerKind | null, string]>([
    ["now", { starts_after: PAST }, null, "Sync starts within a minute"],
    ["later", { starts_after: LATER }, null, `Sync starts at ${listTimeTitle(LATER)}`],
    ["empty", { starts_after: "" }, null, NEXT_PASS],
    // A server that does not answer the time yet: read as an empty one.
    ["a server without the time", {}, null, NEXT_PASS],
    // Nothing starts with sync off, whatever time the server answered.
    [
      "sync disabled",
      { enabled: false, starts_after: PAST },
      null,
      "Requested. Sync is off on this deployment: nothing runs until it is on.",
    ],
    // A worker subject starts an assigned source's turn, not the sync worker.
    ["an assigned source", { starts_after: "" }, "assigned", "Requested. Its worker starts it at its next check."],
    // The answer's word for the copies follows the start.
    [
      "an assigned source whose answer words its copies",
      { starts_after: "", copies: "kept" },
      "assigned",
      "Requested. Its worker starts it at its next check. Stored copies are kept.",
    ],
  ])("the confirmation states the start: %s", async (_case, answer, worker, words) => {
    vi.mocked(syncKnowledgeSourceNow).mockResolvedValue({ name: "design-docs", enabled: true, ...answer });
    render(
      <SyncNowDialog open onOpenChange={() => {}} {...NS} name="design-docs" worker={worker} onRequested={() => {}} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Request sync" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith(words, "ok"));
  });

  // Fails when a registration is offered a full listing the server ignores, or when its
  // request is said to start at the sync worker's pass with nothing said of its copies.
  it("a registered source's sync request offers no full listing", async () => {
    vi.mocked(syncKnowledgeSourceNow).mockResolvedValue({
      name: "wiki",
      enabled: true,
      starts_after: "",
      copies: "kept",
    });
    const onRequested = vi.fn();
    render(
      <SyncNowDialog open onOpenChange={() => {}} {...NS} name="wiki" worker="registered" onRequested={onRequested} />,
    );
    expect(screen.queryByRole("checkbox")).toBeNull();
    // The request waits for the source's turn: it is not moved ahead of the others.
    expect(
      screen.getByText(
        "Records a request: Loom reads every selected resource again at this source's next turn. Nothing is fetched while you wait.",
      ),
    ).toBeInTheDocument();
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Request sync" }));
    await waitFor(() => expect(onRequested).toHaveBeenCalled());
    expect(syncKnowledgeSourceNow).toHaveBeenCalledWith(NS, "wiki", false);
    expect(toast).toHaveBeenCalledWith("Requested. It is read again at its next turn. Stored copies are kept.", "ok");
  });

  // Fails when a source paused after the list was read refuses with words that do not say
  // it is paused, or when a replica that serves no refresh reads as the caller's fault.
  it("a paused refusal reads as paused", async () => {
    vi.mocked(syncKnowledgeSourceNow).mockRejectedValueOnce(
      new ApiError({
        status: 409,
        code: "SOURCE_PAUSED",
        message: "source 'wiki' is paused; resume it with knowledge.source.update (paused: false), then ask again",
      }),
    );
    const onRequested = vi.fn();
    render(
      <SyncNowDialog open onOpenChange={() => {}} {...NS} name="wiki" worker="registered" onRequested={onRequested} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Request sync" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/^Paused: resume it first\./);
    expect(onRequested).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    vi.mocked(syncKnowledgeSourceNow).mockRejectedValueOnce(
      new ApiError({ status: 422, code: "SOURCE_WORKER_OWNED", message: "source 'wiki' is owned by a source worker" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Request sync" }));
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Not changed: the server that answered does not pause or refresh worker sources yet. Try again.",
      ),
    );
  });
});

describe("RetireSourceDialog", () => {
  // Fails when a restorable retirement leaves out what it does to the decisions, or a
  // removal for good says its documents can be restored.
  it("says what retiring the documents does to the decisions mined from them", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValueOnce({
      decisions: { unfrozen: 5, frozen: 1 },
    } as Awaited<ReturnType<typeof inspectKnowledgeSource>>);
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        enabled
        access="mirrored"
        onRetired={vi.fn()}
      />,
    );
    const said =
      "5 decisions mined from them will be retired; 1 a person kept stays. The documents can be restored for 89 days; restoring within 14 days also brings back their decisions.";
    // A mirrored source's copies are retired restorably with it.
    await waitFor(() => expect(inspectKnowledgeSource).toHaveBeenCalledWith(NS, "design-docs", expect.anything()));
    expect(await screen.findByText(said)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: REMOVAL_WORDS.forGood }));
    expect(screen.queryByText(said)).not.toBeInTheDocument();
    expect(screen.getByText(REMOVAL_WORDS.forGoodBody)).toBeInTheDocument();
  });

  // Fails when retiring a source without its documents leaves out that its retention ends
  // and its pending deletion is cancelled, or says so when the documents go too.
  it("says the retention ends and a pending deletion is cancelled when the documents stay", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValueOnce({} as Awaited<ReturnType<typeof inspectKnowledgeSource>>);
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        enabled
        access="namespace"
        retentionDays={30}
        pendingChanges={[
          {
            id: "pc_31",
            cause: "retention",
            deletes_at: "2026-12-13T14:00:00Z",
            documents: 214,
            by_type: { meeting_transcript: 214 },
          },
        ]}
        onRetired={vi.fn()}
      />,
    );
    const ends = "Its retention ends with it: the documents you keep stay until someone deletes them.";
    const cancelled =
      "The pending deletion of 214 meeting transcripts is cancelled; they stay with the documents you keep.";
    expect(screen.getByText(ends)).toBeInTheDocument();
    expect(screen.getByText(cancelled)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: REMOVAL_WORDS.forGood }));
    expect(screen.queryByText(ends)).toBeNull();
    expect(screen.queryByText(cancelled)).toBeNull();
  });

  function renderRetire(enabled: boolean, onRetired: () => void, access: string) {
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        enabled={enabled}
        access={access}
        onRetired={onRetired}
      />,
    );
    return onRetired;
  }

  // Fails when the toast drops the count of an assigned source's copies still live, or
  // says they will be removed once none is left.
  it.each([
    { pending: 0, word: "retiring", said: "Retired design-docs; its copies are removed" },
    { pending: 1, word: "retiring", said: "Retired design-docs; 1 copy is still being removed" },
    { pending: 40, word: "retiring", said: "Retired design-docs; 40 copies are still being removed" },
    // An answer without the word keeps the count too.
    { pending: 40, word: "", said: "Retired design-docs; 40 copies are still being removed" },
    // A source that held no copy: the word says so.
    { pending: 0, word: "none", said: "Retired design-docs. Nothing is stored for this source." },
  ])("retires an assigned source with its copies, $pending left after $word", async ({ pending, word, said }) => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      documents_pending: pending,
      ...(word ? { copies: word } : {}),
    });
    const onRetired = vi.fn();
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        enabled
        access="namespace"
        worker="assigned"
        onRetired={onRetired}
      />,
    );
    expect(
      screen.getByText(
        "Loom stops syncing this source and removes the copies it wrote. Every reader of the namespace reads them until then.",
      ),
    ).toBeInTheDocument();
    // The copies always go: there is nothing to choose.
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(removeKnowledgeSource).toHaveBeenCalledWith(NS, "design-docs", "design-docs", null);
    expect(vi.mocked(toast).mock.calls[0]?.[0]).toBe(said);
  });

  it.each([true, false])("explains mandatory mirrored-copy retirement with sync enabled=%s", async (enabled) => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({ name: "design-docs", documents_pending: 0 });
    const onRetired = renderRetire(enabled, vi.fn(), "mirrored");
    expect(screen.getByText(/Mirrored copies are always queued for retirement/)).toBeInTheDocument();
    // Retired restorably unless they are removed for good.
    expect(screen.getByRole("checkbox", { name: REMOVAL_WORDS.forGood })).not.toBeChecked();
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(removeKnowledgeSource).toHaveBeenCalledWith(NS, "design-docs", "design-docs", null);
    const message = String(vi.mocked(toast).mock.calls[0]?.[0]);
    expect(message).toContain("mirrored copies are queued for retirement");
    expect(message).not.toMatch(/documents stay|no documents left/);
    if (!enabled) expect(message).toContain("once sync is on");
  });

  it.each([
    { enabled: true, requested: false, pending: 0 },
    { enabled: false, requested: false, pending: 7 },
    { enabled: false, requested: true, pending: 7 },
  ])("keeps unknown-policy retirement explicit: %j", async ({ enabled, requested, pending }) => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({ name: "design-docs", documents_pending: pending });
    const onRetired = renderRetire(enabled, vi.fn(), "delegated");
    expect(screen.getByText(/stored access mode is one this dashboard does not know/)).toBeInTheDocument();
    expect(screen.queryByText(/documents it wrote stay/)).not.toBeInTheDocument();
    const request = screen.getByRole("checkbox", { name: REMOVAL_WORDS.forGood });
    expect(request).not.toBeChecked();
    if (requested) fireEvent.click(request);
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(removeKnowledgeSource).toHaveBeenCalledWith(
      NS,
      "design-docs",
      "design-docs",
      requested ? { reason: "privacy", requester: "" } : null,
    );
    expect(String(vi.mocked(toast).mock.calls[0]?.[0])).toBe(
      requested
        ? "Retired design-docs; 7 documents are still being removed for good"
        : "Retired design-docs; its stored access mode decides whether imported copies are retired",
    );
  });

  it("needs the typed name and keeps the documents unless asked", async () => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({ name: "design-docs", documents_pending: 0 });
    const onRetired = renderRetire(true, vi.fn(), "namespace");
    const retire = screen.getByRole("button", { name: "Retire source" });
    expect(retire).toBeDisabled();
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(retire);
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(removeKnowledgeSource).toHaveBeenCalledWith(NS, "design-docs", "design-docs", null);
    expect(vi.mocked(toast).mock.calls[0]?.[0]).toBe("Retired design-docs; its documents stay");
  });

  // Fails when a removal for good is sent without the reason and requester asked, or a
  // requester the server refuses reads as a failure of the server.
  it("removes the documents for good with the reason and requester asked", async () => {
    const before = useStore.getState().whoami;
    onTestFinished(() => useStore.setState({ whoami: before }));
    useStore.setState({
      whoami: { authenticated: true, subject: "ana@example.com", org: "acme", roles: ["admin"] },
    });
    vi.mocked(removeKnowledgeSource)
      .mockRejectedValueOnce(
        new ApiError({
          status: 422,
          code: "BAD_CONFIG",
          message: "requester",
          detail: { reason: "requester_invalid" },
        }),
      )
      .mockResolvedValueOnce({ name: "design-docs", documents_pending: 1, change_id: "pc_7" });
    const onRetired = renderRetire(false, vi.fn(), "namespace");
    fireEvent.click(screen.getByRole("checkbox", { name: REMOVAL_WORDS.forGood }));
    // The requester defaults to the signed-in person, whom the server records.
    const requester = screen.getByLabelText(REMOVAL_WORDS.requester);
    expect(requester).toHaveValue("");
    expect(requester).toHaveAttribute("placeholder", "ana@example.com");
    fireEvent.click(screen.getByRole("radio", { name: "Legal" }));
    fireEvent.change(requester, { target: { value: "bo" } });
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    expect(await screen.findByText(REMOVAL_WORDS.requesterInvalid)).toBeInTheDocument();
    fireEvent.change(requester, { target: { value: "bo@example.com" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(removeKnowledgeSource).toHaveBeenLastCalledWith(NS, "design-docs", "design-docs", {
      reason: "legal",
      requester: "bo@example.com",
    });
    expect(vi.mocked(toast).mock.calls[0]?.[0]).toBe("Retired design-docs; 1 document is still being removed for good");
  });

  // Fails when a server a release behind, which retires the documents restorably and names
  // the reason in `ignored_args`, is said to have removed them for good.
  it("says a server a release behind did not remove the documents for good", async () => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      documents_pending: 7,
      ignored_args: ["reason"],
    });
    const onRetired = renderRetire(true, vi.fn(), "namespace");
    fireEvent.click(screen.getByRole("checkbox", { name: REMOVAL_WORDS.forGood }));
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    const [said, kind] = vi.mocked(toast).mock.calls[0] ?? [];
    expect([said, kind]).toEqual([notRemovedForGoodMessage("design-docs"), "error"]);
    expect(String(said)).toMatch(/not removed for good/);
  });
});

describe("RetireSourceDialog and legal holds", () => {
  it("tells an admin the held documents stay before the documents are retired", async () => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      documents_pending: 7,
      documents_on_hold: 3,
    });
    const onRetired = vi.fn();
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        enabled
        access="namespace"
        documentsOnHold={3}
        onRetired={onRetired}
      />,
    );
    const said = "3 documents are on legal hold; they stay until the hold is released.";
    // Keeping the documents keeps the held ones too: nothing to say yet.
    expect(screen.queryByText(said)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: REMOVAL_WORDS.forGood }));
    expect(screen.getByText(said)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(String(vi.mocked(toast).mock.calls[0]?.[0])).toMatch(/\. 3 documents on legal hold stay\.$/);
  });

  it("tells anyone else after the retirement that documents a namespace admin preserves stay", async () => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      documents_pending: 7,
      documents_on_hold: 3,
    });
    const onRetired = vi.fn();
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        enabled
        access="namespace"
        onRetired={onRetired}
      />,
    );
    fireEvent.click(screen.getByRole("checkbox", { name: REMOVAL_WORDS.forGood }));
    // The list answers the held count to an admin alone: nothing to warn of beforehand.
    expect(screen.queryByText(/on legal hold/)).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(String(vi.mocked(toast).mock.calls[0]?.[0])).toMatch(
      /\. 3 documents preserved by a namespace admin stay\.$/,
    );
  });

  it("says one held document in the singular", async () => {
    vi.mocked(removeKnowledgeSource).mockResolvedValue({
      name: "design-docs",
      documents_pending: 0,
      documents_on_hold: 1,
    });
    const onRetired = vi.fn();
    render(
      <RetireSourceDialog
        open
        onOpenChange={() => {}}
        {...NS}
        name="design-docs"
        enabled
        access="mirrored"
        documentsOnHold={1}
        onRetired={onRetired}
      />,
    );
    expect(screen.getByText("1 document is on legal hold; it stays until the hold is released.")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/to confirm/), { target: { value: "design-docs" } });
    fireEvent.click(screen.getByRole("button", { name: "Retire source" }));
    await waitFor(() => expect(onRetired).toHaveBeenCalled());
    expect(String(vi.mocked(toast).mock.calls[0]?.[0])).toMatch(/ 1 document on legal hold stays\.$/);
  });
});
