import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type CollectionEntry, listCollections, type MyNamespaceEntry, type WhoAmI } from "../../api";
import { getSuiteAt } from "../../api/suiteResults";
import {
  dismissDrafts,
  getSuite,
  listSuites,
  publishSuite,
  retireSuite,
  type SuiteCase,
  type SuiteDetail,
  type SuiteDraft,
  type SuiteHead,
} from "../../api/suites";
import { ConfirmViewport } from "../../components/ConfirmDialog";
import { ToastViewport } from "../../components/Toast";
import { invalidateSharedCollections } from "../../lib/collectionPlaces";
import { openMemoriesSearching } from "../../lib/memoriesSearch";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { LOST_CONNECTION, MAY_HAVE_SAVED } from "../../lib/errors";
import { arriveAt, focusViewHeading, readPlace, restorePlace } from "../../lib/place";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { Suites } from "./Suites";

// The Regression suites page: the list of a namespace's suites with New suite and Retire,
// one suite at its address with its unpublished changes and Publish, a past revision at
// its own address, the draft cases with their details and their dismissal, what the
// page says to a role below admin and on a server that does not serve suites, and the
// suites of a shared collection the address names.

// The shared `collection.list` read: the page asks it only for a collection's title.
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listCollections: vi.fn(),
}));

vi.mock("../../api/suites", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/suites")>()),
  listSuites: vi.fn(),
  getSuite: vi.fn(),
  retireSuite: vi.fn(),
  publishSuite: vi.fn(),
  dismissDrafts: vi.fn(),
}));

vi.mock("../../api/suiteResults", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/suiteResults")>()),
  getSuiteAt: vi.fn(),
}));

const HOME = "/admin/suites";
const NOT_SERVED = "Regression suites are not available on this deployment yet.";
// For FINANCE, whose row shows revision 3.
const RETIRE_WARNING =
  "This suite will cover no key and no document. Its cases stay stored until the namespace is erased. Results recorded for revision 3 stop counting.";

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

const FINANCE: SuiteHead = {
  suite: "finance",
  revision: 3,
  memory_keys: ["billing/refund-window"],
  memory_key_prefixes: ["billing/plans/"],
  case_counts: { expect: 2, must_not_state: 1 },
  written_by: "human:olga",
  written_at: "2026-03-04T10:00:00.000Z",
};

const LEGACY: SuiteHead = {
  suite: "legacy-pricing",
  revision: 5,
  memory_keys: [],
  memory_key_prefixes: [],
  case_counts: { decline: 1 },
  written_by: "process:eval-job",
  written_at: "2026-02-01T08:00:00.000Z",
};

const DETAIL: SuiteDetail = {
  found: true,
  revision: 3,
  memory_keys: ["billing/refund-window"],
  memory_key_prefixes: ["billing/plans/"],
  cases: [
    {
      case_id: "old-refund-window",
      kind: "must_not_state",
      prompt: "Is the refund window fourteen days?",
      expectation: "",
      withdrawn: "The refund window is fourteen days.",
      origin: [],
    },
    {
      case_id: "plan-secrets",
      kind: "decline",
      prompt: "What is the unreleased plan's price?",
      expectation: "",
      withdrawn: "",
      origin: [],
    },
    {
      case_id: "refund-window",
      kind: "expect",
      prompt: "How long does a customer have to ask for a refund?",
      expectation: "Thirty days from delivery.",
      withdrawn: "",
      origin: [{ namespace: "team", run_id: "run-41" }],
    },
  ],
  written_by: "human:olga",
  written_at: "2026-03-04T10:00:00.000Z",
};

/** Two cases agents filed for the suite, as `knowledge.suites.get` serves them. */
const DRAFT: SuiteDraft = {
  case_id: "draft-0a1b2c3d4e5f",
  case: {
    case_id: "draft-0a1b2c3d4e5f",
    kind: "expect",
    prompt: "What is the late fee?",
    expectation: "Two percent a month.",
    withdrawn: "",
    origin: [{ namespace: "team", run_id: "run-77" }],
  },
  drafted_by: "process:sa:support-bot",
  drafted_at: "2026-03-05T09:00:00.000Z",
};

const OTHER_DRAFT: SuiteDraft = {
  case_id: "draft-ffffffffffff",
  case: {
    case_id: "draft-ffffffffffff",
    kind: "decline",
    prompt: "Read me the customer's card number.",
    expectation: "",
    withdrawn: "",
    origin: [],
  },
  drafted_by: "process:sa:support-bot",
  drafted_at: "2026-03-05T09:05:00.000Z",
};

const REPORT = "0123456789abcdef0123456789abcdef";
// Where an origin entry opens: a run on Runs, a report in the Review queue's Reports tab,
// each in the namespace that holds it.
const RUN_HREF = "/runs?namespace=team&run=run-41";
const REPORT_HREF = `/admin/review_queue?namespace=desk&tab=reports&report=${REPORT}`;

const MISSING: SuiteDetail = {
  found: false,
  revision: 0,
  memory_keys: [],
  memory_key_prefixes: [],
  cases: [],
  written_by: "",
  written_at: null,
};

const absent = () => new ApiError({ status: 404, code: "NOT_FOUND", message: "no such operation" });

/** A shared collection the signed-in person administers, as `collection.list` lists it. */
const HANDBOOK: CollectionEntry = {
  namespace: "col-handbook",
  parent: "",
  personal: false,
  role: "admin",
  title: "Handbook",
};

function at(address: string) {
  window.history.replaceState(null, "", address);
}

/** The signed-in person's role on the namespace the page reads. */
function seed(role: MyNamespaceEntry["role"]) {
  act(() => {
    useStore.setState({
      authed: true,
      identity: { org: "acme", namespace: "team", agent: "loom-ui" },
      whoami: person,
      myNamespaces: [member(role)],
      deniedNamespace: null,
      view: "admin:suites",
    });
  });
}

const table = () => screen.findByRole("table", { name: "Regression suites" });
const rowOf = async (name: string) => {
  // Found, not got: a list read again (after Back, a switch) draws its table before its rows.
  const row = (await within(await table()).findByRole("button", { name })).closest("tr");
  if (!row) throw new Error(`no row for ${name}`);
  return row;
};

/** The page with the confirm dialog and the toasts App mounts beside it. */
const page = () =>
  render(
    <>
      <Suites />
      <ConfirmViewport />
      <ToastViewport />
    </>,
  );

type User = ReturnType<typeof userEvent.setup>;

async function chooseRetire(user: User, suite: string) {
  await user.click(await screen.findByRole("button", { name: `Actions for ${suite}` }));
  await user.click(await screen.findByRole("menuitem", { name: "Retire…" }));
}

/** The suite's page, opened from its row so the list is the entry behind it. */
async function openSuite(user: User) {
  const view = page();
  await user.click(within(await rowOf("finance")).getByRole("button", { name: "finance" }));
  await screen.findByRole("heading", { level: 1, name: "finance" });
  return view;
}

async function fill(user: User, field: HTMLElement, text: string) {
  await user.clear(field);
  await user.click(field);
  await user.paste(text);
}

const REWORDED = "How many days does a customer have to ask for a refund?";

/** Two unpublished changes: a case's prompt reworded, and a memory key added. */
async function makeChanges(user: User) {
  await user.click(screen.getByRole("button", { name: "refund-window" }));
  const dialog = await screen.findByRole("dialog", { name: "Edit case refund-window" });
  await fill(user, within(dialog).getByLabelText("Prompt"), REWORDED);
  await user.click(within(dialog).getByRole("button", { name: "Save case" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  await user.type(screen.getByRole("textbox", { name: "Add a memory key" }), "billing/tax{Enter}");
  expect(await screen.findByRole("button", { name: "Publish (2)" })).toBeInTheDocument();
}

/** A case added in the page and not published. */
async function addCase(user: User, id: string) {
  await user.click(screen.getByRole("button", { name: "Add case" }));
  const form = await screen.findByRole("dialog", { name: "Add case" });
  await fill(user, within(form).getByLabelText("Case id"), id);
  await fill(user, within(form).getByLabelText("Prompt"), "What is the tax rate?");
  await fill(user, within(form).getByLabelText("Expected behaviour or rubric"), "Twenty percent.");
  await user.click(within(form).getByRole("button", { name: "Add case" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
}

/** Remove, chosen in a case's menu. */
async function chooseRemove(user: User, caseId: string) {
  await user.click(screen.getByRole("button", { name: `Actions for ${caseId}` }));
  // The id opens the form, so the menu does not repeat it.
  expect(screen.getAllByRole("menuitem")).toHaveLength(1);
  await user.click(await screen.findByRole("menuitem", { name: "Remove" }));
}

const caseRow = (caseId: string) =>
  within(screen.getByRole("table", { name: "Cases" }))
    .getByText(caseId)
    .closest("tr");

/** Publish, confirmed in its dialog. */
async function publishNow(user: User, label: string) {
  await user.click(screen.getByRole("button", { name: label }));
  const dialog = await screen.findByRole("dialog", { name: "Publish finance?" });
  await user.click(within(dialog).getByRole("button", { name: "Publish" }));
}

const leaveDialog = () => screen.findByRole("dialog", { name: "Discard unpublished changes?" });
const suiteAddress = () => new URLSearchParams(window.location.search).get("suite");

describe("Suites", () => {
  beforeEach(() => {
    resetNamespaceRoleCache();
    seed("admin");
    vi.mocked(listSuites).mockResolvedValue({ suites: [FINANCE, LEGACY] });
    vi.mocked(getSuite).mockResolvedValue(DETAIL);
    vi.mocked(retireSuite).mockResolvedValue({ written: true, conflict: false, revision: 4 });
    vi.mocked(publishSuite).mockResolvedValue({ written: true, conflict: false, revision: 4 });
    vi.mocked(dismissDrafts).mockResolvedValue({ dismissed: 1 });
    vi.mocked(listCollections).mockResolvedValue({ collections: [HANDBOOK], next_cursor: null });
    at(HOME);
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    // The next case reads the collections afresh.
    invalidateSharedCollections();
    useStore.setState({ whoami: null, myNamespaces: null, pendingDocSourceUri: null });
  });

  // Fails if a suite with both selections empty draws as covering something, loses its
  // "Covers nothing" mark, or a covering suite is drawn without its keys, its prefixes,
  // its cases by kind or its revision.
  it("lists a retired suite as covering nothing", async () => {
    const { container } = page();
    const retired = await rowOf("legacy-pricing");
    expect(vi.mocked(listSuites)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listSuites).mock.calls[0][0]).toMatchObject({ org: "acme", namespace: "team" });
    // The page of a namespace names it in its badge and asks for no collection.
    expect(screen.getByText("team")).toBeInTheDocument();
    expect(screen.queryByText(/^Regression suites of /)).toBeNull();
    expect(listCollections).not.toHaveBeenCalled();
    expect(within(retired).getAllByText("Covers nothing")).toHaveLength(1);
    expect(within(retired).getByText("1 Should decline")).toBeInTheDocument();
    expect(within(retired).getByText("5")).toBeInTheDocument();

    const covering = await rowOf("finance");
    expect(within(covering).queryByText("Covers nothing")).toBeNull();
    expect(within(covering).getByText("billing/refund-window")).toBeInTheDocument();
    expect(within(covering).getByText("billing/plans/")).toBeInTheDocument();
    expect(within(covering).getByText("2 Expected answer · 1 Must not state")).toBeInTheDocument();
    expect(within(covering).getByText("3")).toBeInTheDocument();
    // The author is the server's value whole, in the badge that caps a long name.
    expect(within(covering).getByText("human:olga").closest(".agent-badge")).not.toBeNull();
    // The list holds no case: nothing reads one before a suite is opened.
    expect(vi.mocked(getSuite)).not.toHaveBeenCalled();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if the open suite is page state instead of the address (a reload would land on
  // the list and Back would leave the page), if a case's kind is drawn as its wire name,
  // if a row shows the expected answer before its case is opened, or if the origin run is
  // not the link to its run.
  it("a case row opens the case with its expectation and the origin it was served", async () => {
    const user = userEvent.setup();
    const { container } = page();
    await user.click(within(await rowOf("finance")).getByRole("button", { name: "finance" }));
    expect(new URLSearchParams(window.location.search).get("suite")).toBe("finance");
    expect(await screen.findByRole("heading", { level: 1, name: "finance" })).toBeInTheDocument();
    expect(vi.mocked(getSuite).mock.calls[0][0]).toMatchObject({ org: "acme", namespace: "team" });
    expect(vi.mocked(getSuite).mock.calls[0][1]).toBe("finance");

    // The selection, then the cases by id with each kind in words.
    expect(within(screen.getByRole("list", { name: "Memory keys" })).getByText("billing/refund-window")).toBeVisible();
    expect(within(screen.getByRole("list", { name: "Key prefixes" })).getByText("billing/plans/")).toBeVisible();
    const cases = screen.getByRole("table", { name: "Cases" });
    const rows = within(cases).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(3);
    for (const [i, kind] of ["Must not state", "Should decline", "Expected answer"].entries())
      expect(within(rows[i]).getByText(kind)).toBeInTheDocument();
    expect(within(cases).queryByText(/expect|must_not_state/)).toBeNull();
    expect(screen.queryByText("Thirty days from delivery.")).toBeNull();
    expect(screen.queryByRole("link", { name: "run-41" })).toBeNull();

    expect(await axeViolations(container)).toEqual([]);

    await user.click(within(cases).getByRole("button", { name: "refund-window" }));
    const opened = await screen.findByRole("dialog", { name: "Edit case refund-window" });
    expect(within(opened).getByLabelText("Expected behaviour or rubric")).toHaveValue("Thirty days from delivery.");
    expect(within(opened).getByRole("radio", { name: "Expected answer" })).toBeChecked();
    // The origin is the link to its run, and a published case's form holds no field for it.
    const origin = within(opened).getByRole("link", { name: "run-41" });
    expect(origin).toHaveAttribute("href", RUN_HREF);
    expect(within(opened).queryByRole("textbox", { name: /origin/i })).toBeNull();
    expect(within(opened).queryByDisplayValue(/run-41/)).toBeNull();
    await user.click(within(opened).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    await user.click(within(cases).getByRole("button", { name: "old-refund-window" }));
    const withdrawn = await screen.findByRole("dialog", { name: "Edit case old-refund-window" });
    expect(within(withdrawn).getByLabelText("Withdrawn statement")).toHaveValue("The refund window is fourteen days.");
    await user.click(within(withdrawn).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    // Looking at a case changes nothing: there is nothing to publish or to ask about.
    expect(screen.getByRole("button", { name: "Publish" })).toHaveAttribute("aria-disabled", "true");

    // Back restores the list.
    expect(screen.getByRole("button", { name: "Back to Regression suites" })).toBeInTheDocument();
    window.history.back();
    expect(await table()).toBeInTheDocument();
    expect(new URLSearchParams(window.location.search).get("suite")).toBeNull();
  });

  // Fails if the entry a row is opened from remembers no focus for it: Back would put the
  // focus on the page heading, and a keyboard user would start again from the first row.
  it("Back puts the focus on the row that was opened", async () => {
    const user = userEvent.setup();
    page();
    await user.click(within(await rowOf("legacy-pricing")).getByRole("button", { name: "legacy-pricing" }));
    expect(await screen.findByRole("button", { name: "Back to Regression suites" })).toBeInTheDocument();
    window.history.back();
    const row = await rowOf("legacy-pricing");
    // What the shell does on Back: it restores the place the entry remembers.
    act(() => restorePlace(readPlace(window.history.state), false));
    await waitFor(() => expect(within(row).getByRole("button", { name: "legacy-pricing" })).toHaveFocus());
  });

  // Fails if an address that names no suite of the namespace draws an empty suite, an
  // error, or prints the address's text.
  it("shows one not-found state for a suite that is not there", async () => {
    vi.mocked(getSuite).mockResolvedValue(MISSING);
    at(`${HOME}?suite=no-such-suite`);
    const { container } = page();
    expect(await screen.findByText("No regression suite with this name in this namespace.")).toBeInTheDocument();
    expect(screen.queryByText(/no-such-suite/)).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
    cleanup();

    // A name the server refuses is the same state, not an error with a Retry.
    vi.mocked(getSuite).mockRejectedValue(
      new ApiError({ status: 422, code: "VALIDATION_FAILED", message: "suite: string does not match the pattern" }),
    );
    at(`${HOME}?suite=Not%20A%20Name`);
    page();
    expect(await screen.findByText("No regression suite with this name in this namespace.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByText(/Not A Name/)).toBeNull();
  });

  // Fails if Retire publishes before the warning is confirmed, publishes on Cancel, sends
  // a key or a prefix, drops the suite's cases, or publishes on a revision other than the
  // one the row showed, or if the warning leaves out that the results recorded for that
  // revision stop counting.
  it("Retire asks first and publishes an empty selection", async () => {
    const user = userEvent.setup();
    page();
    await chooseRetire(user, "finance");
    const dialog = await screen.findByRole("dialog", { name: "Retire finance?" });
    expect(within(dialog).getByText(RETIRE_WARNING)).toBeInTheDocument();
    expect(vi.mocked(getSuite)).not.toHaveBeenCalled();
    expect(vi.mocked(retireSuite)).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(vi.mocked(retireSuite)).not.toHaveBeenCalled();

    vi.mocked(listSuites).mockResolvedValue({
      suites: [{ ...FINANCE, revision: 4, memory_keys: [], memory_key_prefixes: [] }, LEGACY],
    });
    await chooseRetire(user, "finance");
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Retire" }));
    await waitFor(() => expect(vi.mocked(retireSuite)).toHaveBeenCalledTimes(1));
    expect(vi.mocked(getSuite).mock.calls[0][1]).toBe("finance");
    expect(vi.mocked(retireSuite).mock.calls[0]).toEqual([
      expect.objectContaining({ org: "acme", namespace: "team" }),
      "finance",
      3,
      DETAIL,
    ]);
    // The list is read again, and the suite now covers nothing.
    await waitFor(() => expect(vi.mocked(listSuites)).toHaveBeenCalledTimes(2));
    await waitFor(async () => expect(within(await rowOf("finance")).getByText("Covers nothing")).toBeInTheDocument());
    expect(screen.queryByText(/changed since/)).toBeNull();
  });

  // Fails if a suite that covers nothing still offers Retire as a working action.
  it("says why a retired suite cannot be retired again", async () => {
    const user = userEvent.setup();
    page();
    await chooseRetire(user, "legacy-pricing");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByRole("menuitem", { name: "Retire…" })).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByText("This suite already covers nothing.")).toBeInTheDocument();
    expect(vi.mocked(retireSuite)).not.toHaveBeenCalled();
  });

  // Fails if a publish the server refused as stale is reported as a retirement, or the
  // list keeps the revision it showed before.
  it("a conflict retires nothing and reads the suite again", async () => {
    vi.mocked(retireSuite).mockResolvedValue({ written: false, conflict: true, revision: 4 });
    const user = userEvent.setup();
    const { container } = page();
    await chooseRetire(user, "finance");
    vi.mocked(listSuites).mockResolvedValue({ suites: [{ ...FINANCE, revision: 4 }, LEGACY] });
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Retire" }));

    expect(
      await screen.findByText("finance changed since this list was read, so it was not retired."),
    ).toBeInTheDocument();
    await waitFor(() => expect(vi.mocked(listSuites)).toHaveBeenCalledTimes(2));
    const row = await rowOf("finance");
    await waitFor(() => expect(within(row).getByText("4")).toBeInTheDocument());
    expect(within(row).queryByText("Covers nothing")).toBeNull();
    expect(within(row).getByText("billing/refund-window")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if a writer or a viewer who opens the address triggers a refused request, sees
  // rows, or sees an error in place of the role the page needs.
  it("a role below admin sees the reason and sends nothing", async () => {
    for (const role of ["writer", "viewer"] as const) {
      seed(role);
      const { container } = page();
      expect(await screen.findByText("Needs admin on team. An admin of it can grant that.")).toBeVisible();
      expect(screen.getByRole("heading", { level: 1, name: "Regression suites" })).toBeInTheDocument();
      expect(screen.queryByRole("table")).toBeNull();
      expect(screen.queryByRole("alert")).toBeNull();
      expect(await axeViolations(container)).toEqual([]);
      cleanup();

      at(`${HOME}?suite=finance`);
      page();
      expect(await screen.findByText("Needs admin on team. An admin of it can grant that.")).toBeVisible();
      cleanup();
      at(HOME);
    }
    expect(vi.mocked(listSuites)).not.toHaveBeenCalled();
    expect(vi.mocked(getSuite)).not.toHaveBeenCalled();
    expect(vi.mocked(retireSuite)).not.toHaveBeenCalled();
  });

  // Fails if a server of the build before this one, which serves no suite operation, draws
  // the error state, a Retry, or the empty state with its link.
  it("says suites are not available when the server lacks the op", async () => {
    vi.mocked(listSuites).mockRejectedValue(absent());
    const { container } = page();
    expect(await screen.findByText(NOT_SERVED)).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1, name: "Regression suites" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.queryByText("No regression suites")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
    cleanup();

    vi.mocked(getSuite).mockRejectedValue(absent());
    at(`${HOME}?suite=finance`);
    page();
    expect(await screen.findByText(NOT_SERVED)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByText("No regression suite with this name in this namespace.")).toBeNull();
  });

  // Fails if a replica that does not serve the publish draws an error toast for Retire in
  // place of the one line.
  it("says suites are not available when the publish is not served", async () => {
    vi.mocked(retireSuite).mockRejectedValue(absent());
    const user = userEvent.setup();
    page();
    await chooseRetire(user, "finance");
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Retire" }));
    expect(await screen.findByText(NOT_SERVED)).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  // Fails if a list that could not be read draws as an empty one, or an empty namespace
  // names an operation or a setting in place of the guide.
  it("tells a failed read from a namespace with no suite", async () => {
    vi.mocked(listSuites).mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    const { container } = page();
    expect(await screen.findByText("Couldn't load regression suites")).toBeInTheDocument();
    expect(screen.queryByText("No regression suites")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);

    vi.mocked(listSuites).mockResolvedValue({ suites: [] });
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("No regression suites")).toBeInTheDocument();
    expect(screen.getByText(/Create one here, or publish it from a file\./)).toBeInTheDocument();
    // New suite is the empty list's one action: the header does not repeat it.
    expect(screen.getAllByRole("button", { name: "New suite" })).toHaveLength(1);
    const guide = screen.getByRole("link", { name: /Publish a suite from a file/ });
    expect(guide).toHaveAttribute(
      "href",
      expect.stringContaining("/features/regression-suites#maintain-a-suite-from-a-file"),
    );
    expect(container.textContent).not.toMatch(/knowledge\.suites|LOOM_/);
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if the confirmation leaves a change out, if Publish sends before it is
  // confirmed, sends part of the suite, or sends on a revision other than the one read.
  it("Publish lists the changes and sends the whole document with the revision it read", async () => {
    const user = userEvent.setup();
    await openSuite(user);
    const idle = screen.getByRole("button", { name: "Publish" });
    expect(idle).toHaveAttribute("aria-disabled", "true");
    expect(idle).toHaveAccessibleDescription("This suite has no unpublished changes.");

    await makeChanges(user);
    await user.click(screen.getByRole("button", { name: "Actions for plan-secrets" }));
    await user.click(await screen.findByRole("menuitem", { name: "Remove" }));
    await user.click(screen.getByRole("button", { name: "Remove billing/plans/" }));
    await user.click(screen.getByRole("button", { name: "Add case" }));
    const form = await screen.findByRole("dialog", { name: "Add case" });
    await fill(user, within(form).getByLabelText("Case id"), "tax-rate");
    await fill(user, within(form).getByLabelText("Prompt"), "What is the tax rate?");
    await fill(user, within(form).getByLabelText("Expected behaviour or rubric"), "Twenty percent.");
    await user.click(within(form).getByRole("button", { name: "Add case" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    // Each row says what Publish will do with it; a removed case stays until then.
    const cases = screen.getByRole("table", { name: "Cases" });
    for (const [id, word] of [
      ["tax-rate", "Added"],
      ["refund-window", "Edited"],
      ["plan-secrets", "Removed"],
    ])
      expect(within(within(cases).getByText(id).closest("tr") as HTMLElement).getByText(word)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Publish (5)" }));
    const dialog = await screen.findByRole("dialog", { name: "Publish finance?" });
    for (const [group, name] of [
      ["Cases added", "tax-rate"],
      ["Cases edited", "refund-window"],
      ["Cases removed", "plan-secrets"],
      ["Memory keys added", "billing/tax"],
      ["Key prefixes removed", "billing/plans/"],
    ])
      expect(within(within(dialog).getByRole("list", { name: group })).getByText(name)).toBeInTheDocument();
    expect(within(dialog).getAllByRole("list")).toHaveLength(5);
    // What a publish costs: the results recorded for the revision it replaces.
    expect(dialog).toHaveAccessibleDescription(
      "These changes are published together, as the suite's next revision. Results recorded for revision 3 stop counting.",
    );
    expect(await axeViolations(dialog)).toEqual([]);
    expect(vi.mocked(publishSuite)).not.toHaveBeenCalled();

    await user.click(within(dialog).getByRole("button", { name: "Publish" }));
    await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1));
    expect(vi.mocked(publishSuite).mock.calls[0]).toEqual([
      expect.objectContaining({ org: "acme", namespace: "team" }),
      "finance",
      3,
      {
        memory_keys: ["billing/refund-window", "billing/tax"],
        memory_key_prefixes: [],
        cases: [
          DETAIL.cases[0],
          // A case edited in the page goes back with the origin it was served.
          { ...DETAIL.cases[2], prompt: REWORDED },
          // A case whose group is left empty has no origin.
          {
            case_id: "tax-rate",
            kind: "expect",
            prompt: "What is the tax rate?",
            expectation: "Twenty percent.",
            withdrawn: "",
            origin: [],
          },
        ],
      },
    ]);
    expect(await screen.findByText("Published revision 4")).toBeInTheDocument();
    // The changes are gone, and the suite is read again.
    expect(await screen.findByRole("button", { name: "Publish" })).toHaveAttribute("aria-disabled", "true");
    await waitFor(() => expect(vi.mocked(getSuite)).toHaveBeenCalledTimes(2));
    expect(screen.queryByText("Removed")).toBeNull();
  });

  // Fails if a publish the server answered as already made is reported as a new revision,
  // or leaves the changes waiting to be sent again.
  it("says nothing changed when the suite already holds the changes", async () => {
    vi.mocked(publishSuite).mockResolvedValue({ written: false, conflict: false, revision: 3 });
    const user = userEvent.setup();
    await openSuite(user);
    await makeChanges(user);
    await publishNow(user, "Publish (2)");
    expect(await screen.findByText("Nothing changed: the suite already holds these changes.")).toBeInTheDocument();
    expect(screen.queryByText(/Published revision/)).toBeNull();
    expect(await screen.findByRole("button", { name: "Publish" })).toHaveAttribute("aria-disabled", "true");
  });

  // Fails if a publish refused as stale loses the changes, sends them again by itself, or
  // sends the document made on the old revision under the newer revision's number.
  it("on a conflict keeps the changes and shows the newer revision", async () => {
    vi.mocked(publishSuite).mockResolvedValueOnce({ written: false, conflict: true, revision: 4 });
    const user = userEvent.setup();
    await openSuite(user);
    await makeChanges(user);
    // Someone else published since: another key, and the edited case's answer.
    const newer: SuiteDetail = {
      ...DETAIL,
      revision: 4,
      memory_keys: ["billing/invoice-day", "billing/refund-window"],
      cases: [DETAIL.cases[0], DETAIL.cases[1], { ...DETAIL.cases[2], expectation: "Sixty days from delivery." }],
    };
    vi.mocked(getSuite).mockResolvedValue(newer);
    await publishNow(user, "Publish (2)");

    const moved = await screen.findByRole("alert");
    expect(moved).toHaveTextContent("is now at revision 4");
    expect(moved).toHaveTextContent("Changed here and there: refund-window.");
    expect(screen.getByLabelText("Revision")).toHaveTextContent("4 (current)");
    // Both sides' keys show, the changes are still counted, and nothing more was sent.
    const keys = within(screen.getByRole("list", { name: "Memory keys" }));
    expect(keys.getByText("billing/invoice-day")).toBeInTheDocument();
    expect(keys.getByText("billing/tax")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Publish (2)" })).toBeInTheDocument();
    expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(publishSuite).mock.calls[0][2]).toBe(3);

    // The second Publish sends the changes applied to the newer revision, on its number.
    await publishNow(user, "Publish (2)");
    await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(2));
    const [, , revision, sent] = vi.mocked(publishSuite).mock.calls[1];
    expect(revision).toBe(4);
    expect(sent.memory_keys).toEqual(["billing/invoice-day", "billing/refund-window", "billing/tax"]);
    expect(sent.cases.map((c) => c.case_id)).toEqual(["old-refund-window", "plan-secrets", "refund-window"]);
    expect(sent.cases[2]).toMatchObject({ prompt: REWORDED, origin: DETAIL.cases[2].origin });
    expect(await screen.findByText("Published revision 4")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails if a refusal clears the changes, or the page words the failure itself in place
  // of the server's message, which names the case and field or the key and other suite.
  it("a refusal shows the server's message and keeps the changes", async () => {
    const user = userEvent.setup();
    await openSuite(user);
    await makeChanges(user);
    vi.mocked(publishSuite).mockRejectedValueOnce(
      new ApiError({
        status: 409,
        code: "PRECONDITION_FAILED",
        message: "'billing/tax' overlaps suite 'tax': a memory key is covered by one suite",
      }),
    );
    await publishNow(user, "Publish (2)");
    const refused = await screen.findByRole("alert");
    expect(refused).toHaveTextContent("Couldn't publish, and your changes are kept.");
    expect(refused).toHaveTextContent("'billing/tax' overlaps suite 'tax'");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByRole("button", { name: "Publish (2)" })).toBeInTheDocument();

    // Another publish being saved: the server says to retry, and the changes stay.
    vi.mocked(publishSuite).mockRejectedValueOnce(
      new ApiError({
        status: 503,
        code: "OVERLOADED",
        message: "another publish to this namespace's suites is being saved; retry shortly",
      }),
    );
    await publishNow(user, "Publish (2)");
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("retry shortly"));
    expect(screen.getByRole("alert")).not.toHaveTextContent("overlaps");
    expect(screen.getByRole("button", { name: "Publish (2)" })).toBeInTheDocument();
    expect(within(screen.getByRole("list", { name: "Memory keys" })).getByText("billing/tax")).toBeInTheDocument();
  });

  // Fails if the page's Back, a navigation to another page or the browser's Back drops
  // the changes without asking, or keeps the page after the answer is to discard them.
  it("leaving with unpublished changes asks first", async () => {
    const user = userEvent.setup();
    await openSuite(user);
    await makeChanges(user);

    // The page's own way back, which is the browser's Back to the list.
    await user.click(screen.getByRole("button", { name: "Back to Regression suites" }));
    const ask = await leaveDialog();
    expect(within(ask).getByText("finance has 2 unpublished changes. Leaving this page discards them.")).toBeVisible();
    // While the question is open the address is the suite's, so the page drawn again (the
    // shell draws on a sign-in check) is still the suite's page, with its changes.
    expect(suiteAddress()).toBe("finance");
    act(() => useStore.setState((s) => ({ navSeq: s.navSeq + 1 })));
    await user.click(within(ask).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(suiteAddress()).toBe("finance");
    expect(screen.getByRole("button", { name: "Publish (2)" })).toBeInTheDocument();

    // The page's own sidebar item navigates to the address the page is at: nothing is
    // left, so nothing is asked.
    act(() => useStore.getState().navigate("admin:suites"));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(suiteAddress()).toBe("finance");
    expect(screen.getByRole("button", { name: "Publish (2)" })).toBeInTheDocument();

    // A navigation to another page waits for the answer.
    act(() => useStore.getState().navigate("memories"));
    await user.click(within(await leaveDialog()).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(useStore.getState().view).toBe("admin:suites");
    expect(suiteAddress()).toBe("finance");
    expect(screen.getByRole("button", { name: "Publish (2)" })).toBeInTheDocument();

    // Discard leaves, and the suite opened again has nothing unpublished.
    await user.click(screen.getByRole("button", { name: "Back to Regression suites" }));
    await user.click(within(await leaveDialog()).getByRole("button", { name: "Discard" }));
    await user.click(within(await rowOf("finance")).getByRole("button", { name: "finance" }));
    expect(await screen.findByRole("button", { name: "Publish" })).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByRole("button", { name: "refund-window" }).closest("tr")).not.toHaveTextContent("Edited");

    // With nothing unpublished a navigation is not asked about.
    act(() => useStore.getState().navigate("memories"));
    expect(useStore.getState().view).toBe("memories");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(vi.mocked(publishSuite)).not.toHaveBeenCalled();
  });

  // Fails if changes made in one namespace are still there to publish after a switch to
  // another, where a suite of the same name is another suite.
  it("a namespace switch does not publish one namespace's changes to another", async () => {
    act(() => useStore.setState({ myNamespaces: [member("admin"), { ...member("admin"), namespace: "other" }] }));
    const user = userEvent.setup();
    await openSuite(user);
    await makeChanges(user);

    const other = { org: "acme", namespace: "other", agent: "loom-ui" };
    act(() => useStore.getState().setIdentity(other));
    // The switch waits for the answer: staying keeps the namespace and the changes.
    await user.click(within(await leaveDialog()).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(useStore.getState().identity?.namespace).toBe("team");
    expect(screen.getByRole("button", { name: "Publish (2)" })).toBeInTheDocument();

    act(() => useStore.getState().setIdentity(other));
    await user.click(within(await leaveDialog()).getByRole("button", { name: "Discard" }));
    await waitFor(() => expect(useStore.getState().identity?.namespace).toBe("other"));
    await user.click(within(await rowOf("finance")).getByRole("button", { name: "finance" }));
    await waitFor(() => expect(vi.mocked(getSuite).mock.lastCall?.[0]).toMatchObject({ namespace: "other" }));
    expect(await screen.findByRole("button", { name: "Publish" })).toHaveAttribute("aria-disabled", "true");
    expect(within(screen.getByRole("list", { name: "Memory keys" })).queryByText("billing/tax")).toBeNull();
    expect(vi.mocked(publishSuite)).not.toHaveBeenCalled();
  });

  // Fails if the dialog lets a name be chosen without saying it is final, sends a suite
  // the server would refuse, closes on a taken name, or does not open the suite it made.
  it("New suite says the name cannot be changed and stays open when the name is taken", async () => {
    const user = userEvent.setup();
    page();
    await table();
    await user.click(screen.getByRole("button", { name: "New suite" }));
    const dialog = await screen.findByRole("dialog", { name: "New suite" });
    const name = within(dialog).getByLabelText("Name");
    expect(name).toHaveAccessibleDescription(
      "Lower-case letters, digits, _ . and -, at most 64 characters. The name cannot be changed.",
    );

    // Nothing filled in: the dialog says what is missing and sends nothing.
    await user.click(within(dialog).getByRole("button", { name: "Create suite" }));
    expect(
      within(dialog).getByText("Add at least one memory key, key prefix or document address."),
    ).toBeInTheDocument();
    expect(name).toHaveAttribute("aria-invalid", "true");
    expect(within(dialog).getByLabelText("Prompt")).toHaveAccessibleDescription("Enter the prompt.");
    expect(vi.mocked(publishSuite)).not.toHaveBeenCalled();
    expect(await axeViolations(dialog)).toEqual([]);

    await fill(user, name, "finance");
    await user.type(within(dialog).getByRole("textbox", { name: "Add a key prefix" }), "tax/{Enter}");
    await fill(user, within(dialog).getByLabelText("Case id"), "tax-rate");
    await fill(user, within(dialog).getByLabelText("Prompt"), "What is the tax rate?");
    await fill(user, within(dialog).getByLabelText("Expected behaviour or rubric"), "Twenty percent.");
    vi.mocked(publishSuite).mockResolvedValueOnce({ written: false, conflict: true, revision: 3 });
    await user.click(within(dialog).getByRole("button", { name: "Create suite" }));
    expect(
      await within(dialog).findByText("A suite named finance already exists in this namespace. Choose another name."),
    ).toBeInTheDocument();
    expect(vi.mocked(publishSuite).mock.calls[0]).toEqual([
      expect.objectContaining({ org: "acme", namespace: "team" }),
      "finance",
      0,
      {
        memory_keys: [],
        memory_key_prefixes: ["tax/"],
        cases: [
          {
            case_id: "tax-rate",
            kind: "expect",
            prompt: "What is the tax rate?",
            expectation: "Twenty percent.",
            withdrawn: "",
            origin: [],
          },
        ],
      },
    ]);
    expect(suiteAddress()).toBeNull();

    // Another name creates the suite and opens its page.
    await fill(user, name, "tax");
    vi.mocked(publishSuite).mockResolvedValueOnce({ written: true, conflict: false, revision: 1 });
    await user.click(within(dialog).getByRole("button", { name: "Create suite" }));
    await waitFor(() => expect(suiteAddress()).toBe("tax"));
    expect(vi.mocked(publishSuite).mock.calls[1].slice(1, 3)).toEqual(["tax", 0]);
    expect(await screen.findByText("tax created at revision 1")).toBeInTheDocument();
  });

  // Fails if the withdrawn statement can be typed on a kind that takes none, is not asked
  // for on the kind that needs it, or is sent after the kind is changed back.
  it("Must not state shows and requires the withdrawn statement", async () => {
    const user = userEvent.setup();
    await openSuite(user);
    await user.click(screen.getByRole("button", { name: "Add case" }));
    const form = await screen.findByRole("dialog", { name: "Add case" });
    expect(within(form).queryByLabelText("Withdrawn statement")).toBeNull();
    await user.click(within(form).getByRole("radio", { name: "Must not state" }));
    const withdrawn = within(form).getByLabelText("Withdrawn statement");
    await fill(user, within(form).getByLabelText("Case id"), "old-tax-rate");
    await fill(user, within(form).getByLabelText("Prompt"), "Is the tax rate ten percent?");

    await user.click(within(form).getByRole("button", { name: "Add case" }));
    expect(withdrawn).toHaveAttribute("aria-invalid", "true");
    expect(withdrawn).toHaveAccessibleDescription("Enter the statement the answer must not make.");
    expect(screen.getByRole("dialog", { name: "Add case" })).toBeInTheDocument();
    // The case form with a field error.
    expect(await axeViolations(form)).toEqual([]);

    await fill(user, withdrawn, "The tax rate is ten percent.");
    // Changed to a kind that takes no withdrawn statement, its text is not sent.
    await user.click(within(form).getByRole("radio", { name: "Should decline" }));
    expect(within(form).queryByLabelText("Withdrawn statement")).toBeNull();
    await user.click(within(form).getByRole("button", { name: "Add case" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await publishNow(user, "Publish (1)");
    await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1));
    const added = vi.mocked(publishSuite).mock.calls[0][3].cases.find((c) => c.case_id === "old-tax-rate");
    expect(added).toMatchObject({ kind: "decline", withdrawn: "" });
  });

  // Fails if a case a published revision holds can be given another id (a result names
  // its case by it), if a case not published yet cannot, or if two cases can share an id.
  it("a published case's id cannot be edited", async () => {
    const user = userEvent.setup();
    await openSuite(user);
    await user.click(screen.getByRole("button", { name: "refund-window" }));
    const published = await screen.findByRole("dialog", { name: "Edit case refund-window" });
    const fixed = within(published).getByLabelText("Case id");
    expect(fixed).toHaveAttribute("readonly");
    expect(fixed).toHaveAccessibleDescription(
      "The id of a published case cannot be changed: a result names its case by it.",
    );
    await user.type(fixed, "x");
    expect(fixed).toHaveValue("refund-window");
    await user.click(within(published).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    // A case added in the page takes another id until it is published, but not one in use.
    await user.click(screen.getByRole("button", { name: "Add case" }));
    const form = await screen.findByRole("dialog", { name: "Add case" });
    await fill(user, within(form).getByLabelText("Case id"), "plan-secrets");
    await fill(user, within(form).getByLabelText("Prompt"), "What does the plan cost?");
    await user.click(within(form).getByRole("radio", { name: "Should decline" }));
    await user.click(within(form).getByRole("button", { name: "Add case" }));
    expect(within(form).getByLabelText("Case id")).toHaveAccessibleDescription(
      /Another case of this suite has this id\.$/,
    );
    await fill(user, within(form).getByLabelText("Case id"), "plan-cost");
    await user.click(within(form).getByRole("button", { name: "Add case" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    await user.click(screen.getByRole("button", { name: "plan-cost" }));
    const unpublished = await screen.findByRole("dialog", { name: "Edit case plan-cost" });
    expect(within(unpublished).getByLabelText("Case id")).not.toHaveAttribute("readonly");
    await fill(user, within(unpublished).getByLabelText("Case id"), "plan-price");
    await user.click(within(unpublished).getByRole("button", { name: "Save case" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByRole("button", { name: "plan-price" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "plan-cost" })).toBeNull();
    expect(screen.getByRole("button", { name: "Publish (1)" })).toBeInTheDocument();
  });

  // Fails if a suite that covers nothing cannot be given a key again, or a suite that
  // would cover a key with no case is offered to the server.
  it("a retired suite covers again once a key is added, and needs a case to cover one", async () => {
    vi.mocked(getSuite).mockResolvedValue({ ...DETAIL, memory_keys: [], memory_key_prefixes: [], cases: [] });
    const user = userEvent.setup();
    await openSuite(user);
    expect(screen.getByText(/^Covers nothing\. This suite is retired/)).toBeInTheDocument();
    await user.type(screen.getByRole("textbox", { name: "Add a memory key" }), "billing/tax{Enter}");
    const blocked = await screen.findByRole("button", { name: "Publish (1)" });
    expect(blocked).toHaveAttribute("aria-disabled", "true");
    expect(blocked).toHaveAccessibleDescription("A suite that covers a key or a document holds at least one case.");
    await user.click(blocked);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByText(/^Covers nothing/)).toBeNull();
  });

  // Fails if a name or a text over a bound of the server is taken as a change: the
  // server's refusal of it names no case, field or limit.
  it("refuses a name or a text over the server's bound in its own field", async () => {
    const user = userEvent.setup();
    await openSuite(user);
    const key = screen.getByRole("textbox", { name: "Add a memory key" });
    await fill(user, key, "k".repeat(1025));
    await user.keyboard("{Enter}");
    expect(key).toHaveAttribute("aria-invalid", "true");
    expect(key).toHaveAccessibleDescription("A memory key is at most 1,024 characters; this has 1,025.");
    // The name stays in the field to be shortened, and is not a change.
    expect(key).toHaveValue("k".repeat(1025));
    expect(screen.getByRole("button", { name: "Publish" })).toHaveAttribute("aria-disabled", "true");
    await fill(user, key, "k".repeat(1024));
    expect(key).not.toHaveAttribute("aria-invalid");
    await user.keyboard("{Enter}");
    expect(await screen.findByRole("button", { name: "Publish (1)" })).toBeInTheDocument();

    const prefix = screen.getByRole("textbox", { name: "Add a key prefix" });
    await fill(user, prefix, "p".repeat(257));
    await user.keyboard("{Enter}");
    expect(prefix).toHaveAccessibleDescription("A key prefix is at most 256 characters; this has 257.");
    await user.clear(prefix);

    await user.click(screen.getByRole("button", { name: "refund-window" }));
    const form = await screen.findByRole("dialog", { name: "Edit case refund-window" });
    const rubric = within(form).getByLabelText("Expected behaviour or rubric");
    await fill(user, rubric, "r".repeat(4001));
    await user.click(within(form).getByRole("button", { name: "Save case" }));
    expect(rubric).toHaveAccessibleDescription("At most 4,000 characters; this has 4,001.");
    expect(screen.getByRole("dialog", { name: "Edit case refund-window" })).toBeInTheDocument();
    expect(vi.mocked(publishSuite)).not.toHaveBeenCalled();
  });

  // Fails if Remove drops text that was never published without a question: an added
  // case leaves the table, and Restore brings an edited case back without its edit.
  it("Remove asks before it discards a case's unpublished text", async () => {
    const user = userEvent.setup();
    await openSuite(user);
    await makeChanges(user);
    await chooseRemove(user, "refund-window");
    const edited = await screen.findByRole("dialog", { name: "Remove refund-window?" });
    expect(
      within(edited).getByText("Its unpublished edit is discarded: Restore brings back the published case."),
    ).toBeVisible();
    await user.click(within(edited).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(caseRow("refund-window")).toHaveTextContent("Edited");

    await chooseRemove(user, "refund-window");
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Remove" }));
    await waitFor(() => expect(caseRow("refund-window")).toHaveTextContent("Removed"));

    await addCase(user, "tax-rate");
    await chooseRemove(user, "tax-rate");
    const added = await screen.findByRole("dialog", { name: "Remove tax-rate?" });
    expect(within(added).getByText("This case is not published, so removing it discards its text.")).toBeVisible();
    await user.click(within(added).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(caseRow("tax-rate")).toHaveTextContent("Added");
    await chooseRemove(user, "tax-rate");
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Remove" }));
    await waitFor(() => expect(screen.queryByText("tax-rate")).toBeNull());

    // A published case with no unpublished text goes at once: Restore brings all of it back.
    await chooseRemove(user, "plan-secrets");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(caseRow("plan-secrets")).toHaveTextContent("Removed");
  });

  // Fails if Escape or Close drops a case being written without a question, or the
  // browser's Back leaves the page while the only unsaved text is in the open form.
  it("a form with typed text asks before it is closed or the page is left", async () => {
    const user = userEvent.setup();
    await openSuite(user);
    // Untouched, the form closes at once.
    await user.click(screen.getByRole("button", { name: "Add case" }));
    await screen.findByRole("dialog", { name: "Add case" });
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    const prompt = () => within(screen.getByRole("dialog", { name: "Add case" })).getByLabelText("Prompt");
    const stay = async (title: string) => {
      const ask = await screen.findByRole("dialog", { name: title });
      await user.click(within(ask).getByRole("button", { name: "Keep editing" }));
      await waitFor(() => expect(screen.queryByRole("dialog", { name: title })).toBeNull());
      expect(prompt()).toHaveValue("What is the tax rate?");
    };
    await user.click(screen.getByRole("button", { name: "Add case" }));
    await screen.findByRole("dialog", { name: "Add case" });
    await fill(user, prompt(), "What is the tax rate?");
    await user.keyboard("{Escape}");
    expect(await screen.findByText("What you typed in this case is not saved.")).toBeVisible();
    await stay("Discard changes?");
    await user.click(within(screen.getByRole("dialog", { name: "Add case" })).getByRole("button", { name: "Close" }));
    await stay("Discard changes?");

    // Nothing is saved to the page yet, and Back still asks.
    window.history.back();
    expect(
      await screen.findByText("finance has a case that is not saved. Leaving this page discards it."),
    ).toBeVisible();
    await stay("Discard unpublished changes?");
    expect(suiteAddress()).toBe("finance");

    await user.keyboard("{Escape}");
    await user.click(
      within(await screen.findByRole("dialog", { name: "Discard changes?" })).getByRole("button", { name: "Discard" }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByRole("button", { name: "Publish" })).toHaveAttribute("aria-disabled", "true");
    // With the form closed there is nothing to ask about.
    act(() => useStore.getState().navigate("memories"));
    expect(useStore.getState().view).toBe("memories");
  });

  // Fails if an action that opens something on another page leaves its target set after
  // the answer was to stay (the Library would open the document on a later visit), or
  // drops it when the answer is to leave.
  it("a navigation that stays puts back what its caller set", async () => {
    const user = userEvent.setup();
    await openSuite(user);
    await makeChanges(user);
    act(() => useStore.getState().openDocument("s3://bucket/a.pdf"));
    await user.click(within(await leaveDialog()).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(useStore.getState().pendingDocSourceUri).toBeNull();
    expect(useStore.getState().view).toBe("admin:suites");
    expect(screen.getByRole("button", { name: "Publish (2)" })).toBeInTheDocument();

    // The search an assistant card opens Memories with: a later visit must not apply it.
    act(() => openMemoriesSearching("agent:billing-bot", () => useStore.getState().navigate("memories")));
    expect(useStore.getState().pendingMemoriesSearch).toBe("agent:billing-bot");
    await user.click(within(await leaveDialog()).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(useStore.getState().pendingMemoriesSearch).toBeUndefined();
    expect(useStore.getState().view).toBe("admin:suites");

    act(() => useStore.getState().openDocument("s3://bucket/a.pdf"));
    await user.click(within(await leaveDialog()).getByRole("button", { name: "Discard" }));
    await waitFor(() => expect(useStore.getState().view).toBe("knowledge"));
    expect(useStore.getState().pendingDocSourceUri).toBe("s3://bucket/a.pdf");
  });

  // Fails if a suite erased while it was edited turns into the not-found state with no
  // word that the changes went nowhere.
  it("says the changes were not published when the suite no longer exists", async () => {
    vi.mocked(publishSuite).mockResolvedValueOnce({ written: false, conflict: true, revision: 0 });
    const user = userEvent.setup();
    await openSuite(user);
    await makeChanges(user);
    vi.mocked(getSuite).mockResolvedValue(MISSING);
    await publishNow(user, "Publish (2)");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This suite no longer exists in this namespace, so your changes were not published.",
    );
    expect(screen.queryByRole("button", { name: /^Publish/ })).toBeNull();
    expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1);
    // Nothing is left to discard, so leaving is not asked about.
    act(() => useStore.getState().navigate("memories"));
    expect(useStore.getState().view).toBe("memories");
  });

  // Fails if the alert about a publish made in between comes back for a later edit that
  // has nothing to do with it.
  it("the alert about a newer revision goes with the changes it was about", async () => {
    vi.mocked(publishSuite).mockResolvedValueOnce({ written: false, conflict: true, revision: 4 });
    const user = userEvent.setup();
    await openSuite(user);
    await makeChanges(user);
    // The newer revision holds both changes, and a key of its own.
    vi.mocked(getSuite).mockResolvedValue({
      ...DETAIL,
      revision: 4,
      memory_keys: ["billing/invoice-day", "billing/refund-window", "billing/tax"],
      cases: [DETAIL.cases[0], DETAIL.cases[1], { ...DETAIL.cases[2], prompt: REWORDED }],
    });
    await publishNow(user, "Publish (2)");
    expect(await screen.findByText("Revision 4 already holds these changes.")).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Publish" })).toHaveAttribute("aria-disabled", "true");
    await user.type(screen.getByRole("textbox", { name: "Add a memory key" }), "billing/vat{Enter}");
    expect(await screen.findByRole("button", { name: "Publish (1)" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails if New suite words a publish this replica does not serve as a missing thing, or
  // closes and drops what was typed.
  it("New suite says suites are not available when the publish is not served", async () => {
    vi.mocked(publishSuite).mockRejectedValue(absent());
    const user = userEvent.setup();
    page();
    await table();
    await user.click(screen.getByRole("button", { name: "New suite" }));
    const dialog = await screen.findByRole("dialog", { name: "New suite" });
    await fill(user, within(dialog).getByLabelText("Name"), "tax");
    await user.type(within(dialog).getByRole("textbox", { name: "Add a key prefix" }), "tax/{Enter}");
    await fill(user, within(dialog).getByLabelText("Case id"), "tax-rate");
    await fill(user, within(dialog).getByLabelText("Prompt"), "What is the tax rate?");
    await fill(user, within(dialog).getByLabelText("Expected behaviour or rubric"), "Twenty percent.");
    await user.click(within(dialog).getByRole("button", { name: "Create suite" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(NOT_SERVED);
    expect(within(dialog).getByRole("alert").textContent).toBe(NOT_SERVED);
    expect(within(dialog).getByLabelText("Name")).toHaveValue("tax");

    // What was typed is dropped only on a yes.
    await user.keyboard("{Escape}");
    const ask = await screen.findByRole("dialog", { name: "Discard changes?" });
    expect(within(ask).getByText("What you typed for the new suite is not saved.")).toBeVisible();
    await user.click(within(ask).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Discard changes?" })).toBeNull());
    expect(within(screen.getByRole("dialog", { name: "New suite" })).getByLabelText("Name")).toHaveValue("tax");
    await user.keyboard("{Escape}");
    await user.click(
      within(await screen.findByRole("dialog", { name: "Discard changes?" })).getByRole("button", { name: "Discard" }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(suiteAddress()).toBeNull();
  });

  // Fails if the switch is named for the acceptance of a proposal alone, or for keys
  // alone: it holds every write of new text under the suite's keys and its documents.
  it("the switch names keys and documents", async () => {
    const user = userEvent.setup();
    await openSuite(user);
    expect(
      screen.getByRole("switch", { name: "Require passing results for new text under these keys and documents" }),
    ).not.toBeChecked();
    expect(screen.queryByRole("switch", { name: /to accept a proposal/ })).toBeNull();
  });

  // Fails if the hint stops listing the writes that are held, the promotion to shared
  // memory and a document write among them, or names a route as not checked.
  it("the hint says every write is checked", async () => {
    const user = userEvent.setup();
    await openSuite(user);
    expect(
      screen.getByRole("switch", { name: "Require passing results for new text under these keys and documents" }),
    ).toHaveAccessibleDescription(
      "Every write of new text under these keys and documents is refused until passing results are recorded for that text: a direct write, an update, a restore, a copy, an accepted proposal and a promotion to shared memory, and a document upload, edit, restore, move or sync.",
    );
  });

  // Fails if the confirmation of a required suite names proposals only, or names the
  // revision being replaced where results are needed for the one being published.
  it("publishing a required suite says writes are refused until results exist", async () => {
    const user = userEvent.setup();
    await openSuite(user);
    await user.click(
      screen.getByRole("switch", { name: "Require passing results for new text under these keys and documents" }),
    );
    await user.click(screen.getByRole("button", { name: "Publish (1)" }));
    expect(await screen.findByRole("dialog", { name: "Publish finance?" })).toHaveAccessibleDescription(
      "These changes are published together, as the suite's next revision. Results recorded for revision 3 stop counting; every write of new text under these keys and documents is refused until results are recorded for revision 4.",
    );
  });

  // Fails if the switch sends a publish of its own or goes out without `required`.
  it("the switch goes out with Publish and the confirmation says results stop counting", async () => {
    vi.mocked(listSuites).mockResolvedValue({ suites: [{ ...FINANCE, required: true }, LEGACY] });
    vi.mocked(publishSuite).mockResolvedValue({ written: true, conflict: false, revision: 4, required: true });
    const user = userEvent.setup();
    page();
    // The list says which suite is required, beside its name.
    expect(within(await rowOf("finance")).getByText("Required")).toBeInTheDocument();
    expect(within(await rowOf("legacy-pricing")).queryByText("Required")).toBeNull();
    await user.click(within(await rowOf("finance")).getByRole("button", { name: "finance" }));
    await screen.findByRole("heading", { level: 1, name: "finance" });

    const toggle = screen.getByRole("switch", {
      name: "Require passing results for new text under these keys and documents",
    });
    expect(toggle).not.toBeChecked();
    await user.click(toggle);
    expect(toggle).toBeChecked();
    expect(vi.mocked(publishSuite)).not.toHaveBeenCalled();
    // Switched back, it is no change; switched on again, it is one.
    await user.click(toggle);
    expect(screen.getByRole("button", { name: "Publish" })).toHaveAttribute("aria-disabled", "true");
    await user.click(toggle);

    await user.click(screen.getByRole("button", { name: "Publish (1)" }));
    const dialog = await screen.findByRole("dialog", { name: "Publish finance?" });
    expect(
      within(
        within(dialog).getByRole("list", {
          name: "Require passing results for new text under these keys and documents",
        }),
      ).getByText("Turned on"),
    ).toBeInTheDocument();
    // The read after the publish answers the revision it wrote.
    vi.mocked(getSuite).mockResolvedValue({ ...DETAIL, revision: 4, required: true });
    await user.click(within(dialog).getByRole("button", { name: "Publish" }));
    await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1));
    expect(vi.mocked(publishSuite).mock.calls[0][3]).toEqual({
      memory_keys: DETAIL.memory_keys,
      memory_key_prefixes: DETAIL.memory_key_prefixes,
      cases: DETAIL.cases,
      required: true,
    });
    expect(await screen.findByText("Published revision 4")).toBeInTheDocument();
    expect(screen.queryByText(/did not take the requirement/)).toBeNull();
    // The answer's requirement is the suite's now: the switch is on with nothing unpublished.
    expect(
      screen.getByRole("switch", { name: "Require passing results for new text under these keys and documents" }),
    ).toBeChecked();
    expect(screen.getByRole("button", { name: "Publish" })).toHaveAttribute("aria-disabled", "true");
  });

  // Fails if a server that ignored `required` leaves the page showing the suite as required,
  // or says nothing about the requirement it did not take.
  it("says when the server did not take the requirement", async () => {
    // A server a release behind: no `required` in the answer.
    vi.mocked(publishSuite).mockResolvedValue({ written: false, conflict: false, revision: 3 });
    const user = userEvent.setup();
    await openSuite(user);
    await user.click(
      screen.getByRole("switch", { name: "Require passing results for new text under these keys and documents" }),
    );
    await publishNow(user, "Publish (1)");
    await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1));
    expect(vi.mocked(publishSuite).mock.calls[0][3]).toMatchObject({ required: true });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This server did not take the requirement: it runs a release that does not check a required suite. A write of new text or an acceptance on these keys needs no results.",
    );
    expect(
      screen.getByRole("switch", { name: "Require passing results for new text under these keys and documents" }),
    ).not.toBeChecked();
  });

  // Fails if a server that ignored `required: false` is said to hold no proposal, or the
  // page shows the suite as no longer required.
  it("says the suite is still required when the server did not turn the requirement off", async () => {
    vi.mocked(getSuite).mockResolvedValue({ ...DETAIL, required: true });
    // A server a release behind: no `required` in the answer.
    vi.mocked(publishSuite).mockResolvedValue({ written: true, conflict: false, revision: 4 });
    const user = userEvent.setup();
    await openSuite(user);
    const toggle = screen.getByRole("switch", {
      name: "Require passing results for new text under these keys and documents",
    });
    expect(toggle).toBeChecked();
    await user.click(toggle);
    // The read after the publish answers the requirement that is still stored.
    vi.mocked(getSuite).mockResolvedValue({ ...DETAIL, revision: 4, required: true });
    await publishNow(user, "Publish (1)");
    await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1));
    expect(vi.mocked(publishSuite).mock.calls[0][3]).toMatchObject({ required: false });
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "This server did not turn the requirement off: it runs a release that does not read it. The suite is still required, and a server on the newer release still holds writes of new text on these keys. Turn it off again once the server is upgraded.",
    );
    expect(alert).not.toHaveTextContent("needs no results");
    expect(
      screen.getByRole("switch", { name: "Require passing results for new text under these keys and documents" }),
    ).toBeChecked();
  });

  // Fails if a draft is sent before Publish, goes out under another id, stays listed as a
  // draft once it is one of the cases, or can be given another id (its origin follows it).
  it("Add to suite adds the draft as an unpublished case under its id", async () => {
    vi.mocked(listSuites).mockResolvedValue({ suites: [{ ...FINANCE, pending_drafts: 2 }, LEGACY] });
    vi.mocked(getSuite).mockResolvedValue({ ...DETAIL, drafts: [DRAFT, OTHER_DRAFT] });
    const user = userEvent.setup();
    const { container } = page();
    // The list counts the suite's pending drafts, and says nothing for a suite with none.
    expect(within(await rowOf("finance")).getByText("2 draft cases")).toBeInTheDocument();
    expect(within(await rowOf("legacy-pricing")).queryByText(/draft case/)).toBeNull();
    await user.click(within(await rowOf("finance")).getByRole("button", { name: "finance" }));

    const drafts = await screen.findByRole("table", { name: "Draft cases" });
    const row = within(drafts).getByText(DRAFT.case.prompt).closest("tr") as HTMLElement;
    expect(within(row).getByText("Expected answer")).toBeInTheDocument();
    expect(within(row).getByText("process:sa:support-bot")).toBeInTheDocument();
    expect(
      within(within(row).getByRole("list", { name: "Origin runs" })).getByRole("link", { name: "run-77" }),
    ).toHaveAttribute("href", "/runs?namespace=team&run=run-77");
    // The expected answer is not drawn before the case is opened.
    expect(screen.queryByText(DRAFT.case.expectation)).toBeNull();
    expect(await axeViolations(container)).toEqual([]);

    await user.click(within(row).getByRole("button", { name: `Add to suite: ${DRAFT.case_id}` }));
    expect(vi.mocked(publishSuite)).not.toHaveBeenCalled();
    expect(within(screen.getByRole("table", { name: "Draft cases" })).queryByText(DRAFT.case.prompt)).toBeNull();
    expect(within(caseRow(DRAFT.case_id) as HTMLElement).getByText("Added")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Publish (1)" })).toBeInTheDocument();

    // Editable, with the id fixed.
    await user.click(screen.getByRole("button", { name: DRAFT.case_id }));
    const form = await screen.findByRole("dialog", { name: `Edit case ${DRAFT.case_id}` });
    const id = within(form).getByLabelText("Case id");
    expect(id).toHaveAttribute("readonly");
    expect(id).toHaveAccessibleDescription(
      "The id of a draft case cannot be changed: the server keeps the runs it was drafted from under it.",
    );
    await fill(user, within(form).getByLabelText("Prompt"), "What is the late fee on an invoice?");
    await user.click(within(form).getByRole("button", { name: "Save case" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    await publishNow(user, "Publish (1)");
    await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1));
    const [, suite, revision, document] = vi.mocked(publishSuite).mock.calls[0];
    expect([suite, revision]).toEqual(["finance", 3]);
    expect(document.cases.map((c) => c.case_id)).toEqual([
      DRAFT.case_id,
      "old-refund-window",
      "plan-secrets",
      "refund-window",
    ]);
    expect(document.cases[0]).toEqual({ ...DRAFT.case, prompt: "What is the late fee on an invoice?" });
    expect(document).not.toHaveProperty("drafts");
    expect(vi.mocked(dismissDrafts)).not.toHaveBeenCalled();
  });

  // Fails if Dismiss sends before the person confirmed, names another draft or suite,
  // leaves the dismissed draft listed, or reads the suite again under unpublished changes.
  it("Dismiss asks first", async () => {
    vi.mocked(getSuite).mockResolvedValue({ ...DETAIL, drafts: [DRAFT, OTHER_DRAFT] });
    const user = userEvent.setup();
    await openSuite(user);
    await screen.findByRole("table", { name: "Draft cases" });
    const reads = vi.mocked(getSuite).mock.calls.length;

    await user.click(screen.getByRole("button", { name: `Actions for ${OTHER_DRAFT.case_id}` }));
    await user.click(await screen.findByRole("menuitem", { name: "Dismiss…" }));
    const ask = await screen.findByRole("dialog", { name: "Dismiss 1 draft?" });
    expect(within(ask).getByText("A dismissed draft cannot be brought back.")).toBeVisible();
    await user.click(within(ask).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(vi.mocked(dismissDrafts)).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: `Actions for ${OTHER_DRAFT.case_id}` }));
    await user.click(await screen.findByRole("menuitem", { name: "Dismiss…" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: "Dismiss 1 draft?" })).getByRole("button", {
        name: "Dismiss",
      }),
    );
    await waitFor(() => expect(vi.mocked(dismissDrafts)).toHaveBeenCalledTimes(1));
    const [scope, suite, ids] = vi.mocked(dismissDrafts).mock.calls[0];
    expect(scope).toMatchObject({ org: "acme", namespace: "team" });
    expect([suite, ids]).toEqual(["finance", [OTHER_DRAFT.case_id]]);
    expect(await screen.findByText("1 draft dismissed.")).toBeInTheDocument();
    const drafts = screen.getByRole("table", { name: "Draft cases" });
    expect(within(drafts).queryByText(OTHER_DRAFT.case.prompt)).toBeNull();
    expect(within(drafts).getByText(DRAFT.case.prompt)).toBeInTheDocument();
    expect(vi.mocked(getSuite).mock.calls).toHaveLength(reads);
    expect(vi.mocked(publishSuite)).not.toHaveBeenCalled();
  });

  // Fails if a suite with no pending draft shows a table with no rows or no section at
  // all, or if a server that serves no drafts breaks the page.
  it("says where draft cases come from when the suite has none", async () => {
    const user = userEvent.setup();
    await openSuite(user); // DETAIL has no `drafts`, as a server before drafts answers
    expect(screen.getByRole("heading", { level: 2, name: /^Draft cases/ })).toBeInTheDocument();
    expect(screen.getByText("Agents file cases here for a maintainer to take.")).toBeVisible();
    expect(screen.queryByRole("table", { name: "Draft cases" })).toBeNull();
    expect(screen.getByRole("table", { name: "Cases" })).toBeInTheDocument();
  });

  const REPORT_ORIGIN = { namespace: "desk", run_id: "", report_id: REPORT };
  /** `refund-window` as a reader of its report is served it: the report beside the run. */
  const WITH_REPORT: SuiteDetail = {
    ...DETAIL,
    cases: [
      DETAIL.cases[0],
      DETAIL.cases[1],
      { ...DETAIL.cases[2], origin: [REPORT_ORIGIN, { namespace: "team", run_id: "run-41", report_id: "" }] },
    ],
  };
  const entries = (list: HTMLElement) =>
    within(list)
      .getAllByRole("listitem")
      .map((item) => item.textContent);

  // Fails if a report entry is drawn among the runs with no id, is missing from the form,
  // or is not the link to its report in the namespace that holds it.
  it("the case form shows the report id for a reader who is served it", async () => {
    vi.mocked(getSuite).mockResolvedValue(WITH_REPORT);
    const user = userEvent.setup();
    await openSuite(user);
    await user.click(screen.getByRole("button", { name: "refund-window" }));
    const opened = await screen.findByRole("dialog", { name: "Edit case refund-window" });
    const reports = within(opened).getByRole("list", { name: "Origin reports" });
    expect(entries(reports)).toEqual([`${REPORT}desk`]);
    expect(within(opened).getByText("Origin reports")).toBeVisible();
    expect(within(reports).getByRole("link", { name: REPORT })).toHaveAttribute("href", REPORT_HREF);
    const runs = within(opened).getByRole("list", { name: "Origin runs" });
    expect(entries(runs)).toEqual(["run-41"]);
    expect(within(runs).getByRole("link", { name: "run-41" })).toHaveAttribute("href", RUN_HREF);
    expect(await axeViolations(opened)).toEqual([]);
    await user.click(within(opened).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    // A case served no origin shows neither list.
    await user.click(screen.getByRole("button", { name: "plan-secrets" }));
    const plain = await screen.findByRole("dialog", { name: "Edit case plan-secrets" });
    expect(within(plain).queryByRole("list", { name: /^Origin/ })).toBeNull();
  });

  // Fails if a draft's report entry is drawn as a run with no id or not at all, or if a
  // draft with no origin draws an empty list.
  it("a draft lists its origin reports", async () => {
    const draft = { ...DRAFT, case: { ...DRAFT.case, origin: [REPORT_ORIGIN, ...DRAFT.case.origin] } };
    vi.mocked(getSuite).mockResolvedValue({ ...DETAIL, drafts: [draft, OTHER_DRAFT] });
    const user = userEvent.setup();
    const { container } = await openSuite(user);
    const drafts = await screen.findByRole("table", { name: "Draft cases" });
    const row = within(drafts).getByText(DRAFT.case.prompt).closest("tr") as HTMLElement;
    const reports = within(row).getByRole("list", { name: "Origin reports" });
    expect(entries(reports)).toEqual([`${REPORT}desk`]);
    expect(within(reports).getByRole("link", { name: REPORT })).toHaveAttribute("href", REPORT_HREF);
    expect(entries(within(row).getByRole("list", { name: "Origin runs" }))).toEqual(["run-77"]);
    const other = within(drafts).getByText(OTHER_DRAFT.case.prompt).closest("tr") as HTMLElement;
    expect(within(other).queryByRole("list")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if the page drops or rewrites a report entry of a case it edits: the server
  // would read the entry it gets back as a new one and refuse the publish.
  it("a case edited in the page goes back with its report origin", async () => {
    vi.mocked(getSuite).mockResolvedValue(WITH_REPORT);
    const user = userEvent.setup();
    await openSuite(user);
    await makeChanges(user);
    await publishNow(user, "Publish (2)");
    await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1));
    const sent = vi.mocked(publishSuite).mock.calls[0][3];
    expect(sent.cases[2]).toEqual({ ...WITH_REPORT.cases[2], prompt: REWORDED });
  });

  // A case that fills the form's rows and scans it types for seconds on a loaded host:
  // past the 5 s default.
  const LONG_FORM_MS = 30_000;
  /** The group of the case form that names where a new case came from, and one of its rows. */
  const cameFrom = (form: HTMLElement) => within(form).getByRole("group", { name: "Came from (optional)" });
  const entry = (form: HTMLElement, n: number) => within(form).getByRole("group", { name: `Entry ${n}` });

  // Fails if the form of a new case has no group for where it came from, if an entry goes
  // out in another shape or namespace than a read serves, if the spaces around a typed id
  // are sent, or if Publish drops the entries or rewrites the origin of another case.
  it(
    "a new case names the run and the report it came from, and Publish sends them",
    async () => {
      const user = userEvent.setup();
      await openSuite(user);
      await user.click(screen.getByRole("button", { name: "Add case" }));
      const form = await screen.findByRole("dialog", { name: "Add case" });
      const group = cameFrom(form);
      expect(group).toHaveAccessibleDescription("Recorded when the case is first published. It cannot be added later.");
      await fill(user, within(form).getByLabelText("Case id"), "tax-rate");
      await fill(user, within(form).getByLabelText("Prompt"), "What is the tax rate?");
      await fill(user, within(form).getByLabelText("Expected behaviour or rubric"), "Twenty percent.");
      // One row to start with: a run, and no id.
      expect(within(group).getAllByRole("group")).toHaveLength(1);
      expect(within(entry(form, 1)).getByRole("radio", { name: "Run" })).toBeChecked();
      expect(within(entry(form, 1)).getByLabelText("Run id")).toHaveValue("");
      await fill(user, within(entry(form, 1)).getByLabelText("Run id"), " run-77 ");
      await user.click(within(group).getByRole("button", { name: "Add another" }));
      // The new row takes the focus on its chosen kind.
      expect(within(entry(form, 2)).getByRole("radio", { name: "Run" })).toHaveFocus();
      await user.click(within(entry(form, 2)).getByRole("radio", { name: "Report" }));
      await fill(user, within(entry(form, 2)).getByLabelText("Report id"), REPORT);
      expect(await axeViolations(form)).toEqual([]);

      await user.click(within(form).getByRole("button", { name: "Add case" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      await publishNow(user, "Publish (1)");
      await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1));
      const sent = vi.mocked(publishSuite).mock.calls[0][3];
      expect(sent.cases.find((c) => c.case_id === "tax-rate")?.origin).toEqual([
        { namespace: "team", run_id: "run-77", report_id: "" },
        { namespace: "team", run_id: "", report_id: REPORT },
      ]);
      // Every other case goes back with the origin it was served.
      for (const held of DETAIL.cases)
        expect(sent.cases.find((c) => c.case_id === held.case_id)?.origin).toEqual(held.origin);
    },
    LONG_FORM_MS,
  );

  /** The Add case form with its three fields filled in, and its group. */
  async function newCase(user: User) {
    await user.click(screen.getByRole("button", { name: "Add case" }));
    const form = await screen.findByRole("dialog", { name: "Add case" });
    await fill(user, within(form).getByLabelText("Case id"), "tax-rate");
    await fill(user, within(form).getByLabelText("Prompt"), "What is the tax rate?");
    await fill(user, within(form).getByLabelText("Expected behaviour or rubric"), "Twenty percent.");
    return {
      form,
      group: cameFrom(form),
      another: within(cameFrom(form)).getByRole("button", { name: "Add another" }),
    };
  }
  /** The origin Publish sent for the case added in the page. */
  const sentOrigin = () => vi.mocked(publishSuite).mock.calls[0][3].cases.find((c) => c.case_id === "tax-rate")?.origin;
  const RUN_ENTRY = { namespace: "team", run_id: "run-77", report_id: "" };
  const REPORT_ENTRY = { namespace: "team", run_id: "", report_id: REPORT };

  // Fails if an id the server would refuse is taken as a change (its refusal names no row),
  // if a sentence is said before the first Save or under another row, or if the field is
  // not marked invalid and described by its sentence.
  it(
    "an id of the wrong shape is refused in its own row, and nothing is added",
    async () => {
      const user = userEvent.setup();
      await openSuite(user);
      const { form, another } = await newCase(user);
      await fill(user, within(entry(form, 1)).getByLabelText("Run id"), "r".repeat(129));
      await user.click(another);
      await fill(user, within(entry(form, 2)).getByLabelText("Run id"), "report:abc");
      await user.click(another);
      await user.click(within(entry(form, 3)).getByRole("radio", { name: "Report" }));
      await fill(user, within(entry(form, 3)).getByLabelText("Report id"), REPORT.slice(1));
      await user.click(another);
      await fill(user, within(entry(form, 4)).getByLabelText("Run id"), "run-77");
      expect(within(entry(form, 1)).getByLabelText("Run id")).not.toHaveAttribute("aria-invalid");

      await user.click(within(form).getByRole("button", { name: "Add case" }));
      for (const [n, label, sentence] of [
        [1, "Run id", "At most 128 characters; this has 129."],
        [2, "Run id", "A run id cannot start with report:. Choose Report for a report."],
        [3, "Report id", "Enter the report's id: 32 characters, 0 to 9 and a to f."],
      ] as const) {
        const field = within(entry(form, n)).getByLabelText(label);
        expect(field).toHaveAttribute("aria-invalid", "true");
        expect(field).toHaveAccessibleDescription(sentence);
      }
      // A row whose id the server takes says nothing.
      expect(within(entry(form, 4)).getByLabelText("Run id")).not.toHaveAttribute("aria-invalid");
      expect(screen.getByRole("dialog", { name: "Add case" })).toBeInTheDocument();
      expect(await axeViolations(form)).toEqual([]);

      // Upper-case letters are no report id, and Save adds nothing while one row is refused.
      await user.click(within(form).getByRole("button", { name: "Remove entry 2" }));
      await user.click(within(form).getByRole("button", { name: "Remove entry 1" }));
      await fill(user, within(entry(form, 1)).getByLabelText("Report id"), REPORT.toUpperCase());
      await user.click(within(form).getByRole("button", { name: "Add case" }));
      expect(within(entry(form, 1)).getByLabelText("Report id")).toHaveAccessibleDescription(
        "Enter the report's id: 32 characters, 0 to 9 and a to f.",
      );
      await user.click(within(form).getByRole("button", { name: "Cancel" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(screen.getByRole("button", { name: "Publish" })).toHaveAttribute("aria-disabled", "true");
      expect(screen.queryByText("tax-rate")).toBeNull();
    },
    LONG_FORM_MS,
  );

  // Fails if the form offers an entry on a case whose origin the server keeps (a published
  // case, a draft added to the suite): the publish that carried it would be refused.
  it("a published case and a draft added to the suite list their origin and offer no entry", async () => {
    vi.mocked(getSuite).mockResolvedValue({ ...DETAIL, drafts: [DRAFT] });
    const user = userEvent.setup();
    await openSuite(user);
    await user.click(screen.getByRole("button", { name: "refund-window" }));
    const published = await screen.findByRole("dialog", { name: "Edit case refund-window" });
    expect(within(published).queryByRole("group", { name: "Came from (optional)" })).toBeNull();
    expect(within(published).queryByRole("button", { name: "Add another" })).toBeNull();
    expect(within(published).getByRole("link", { name: "run-41" })).toHaveAttribute("href", RUN_HREF);
    await user.click(within(published).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    await user.click(screen.getByRole("button", { name: `Add to suite: ${DRAFT.case_id}` }));
    await user.click(screen.getByRole("button", { name: DRAFT.case_id }));
    const drafted = await screen.findByRole("dialog", { name: `Edit case ${DRAFT.case_id}` });
    expect(within(drafted).queryByRole("group", { name: "Came from (optional)" })).toBeNull();
    expect(within(drafted).queryByRole("button", { name: "Add another" })).toBeNull();
    expect(within(drafted).getByRole("link", { name: "run-77" })).toHaveAttribute(
      "href",
      "/runs?namespace=team&run=run-77",
    );
  });

  // An entry as a server a release behind serves it: a run id that starts as a stored
  // report does, which the form refuses in a row where it is typed.
  const REPORT_NAMED_RUN = { namespace: "team", run_id: `report:${REPORT}` };
  const servedCase = (held: SuiteCase): SuiteCase => ({ ...held, origin: [REPORT_NAMED_RUN] });

  // Fails if the form checks an origin it lists as served and cannot change: the refusal
  // has no row to show under, so Save case does nothing and says nothing.
  it.each([
    {
      which: "a published case",
      detail: { ...DETAIL, cases: [DETAIL.cases[0], DETAIL.cases[1], servedCase(DETAIL.cases[2])] },
      held: servedCase(DETAIL.cases[2]),
      drafted: false,
    },
    {
      which: "a draft added to the suite",
      detail: { ...DETAIL, drafts: [{ ...DRAFT, case: servedCase(DRAFT.case) }] },
      held: servedCase(DRAFT.case),
      drafted: true,
    },
  ])("$which is saved whatever origin it was served", async ({ detail, held, drafted }) => {
    vi.mocked(getSuite).mockResolvedValue(detail);
    const user = userEvent.setup();
    await openSuite(user);
    if (drafted) await user.click(await screen.findByRole("button", { name: `Add to suite: ${held.case_id}` }));
    await user.click(screen.getByRole("button", { name: held.case_id }));
    const form = await screen.findByRole("dialog", { name: `Edit case ${held.case_id}` });
    // The entry is listed as it was served, with no row to change it in.
    expect(within(form).getByRole("link", { name: REPORT_NAMED_RUN.run_id })).toBeInTheDocument();
    expect(within(form).queryByRole("group", { name: "Came from (optional)" })).toBeNull();
    await fill(user, within(form).getByLabelText("Prompt"), REWORDED);
    await user.click(within(form).getByRole("button", { name: "Save case" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    await publishNow(user, "Publish (1)");
    await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1));
    const sent = vi.mocked(publishSuite).mock.calls[0][3];
    expect(sent.cases.find((c) => c.case_id === held.case_id)).toEqual({ ...held, prompt: REWORDED });
  });

  // Fails if the form takes the id of a published case removed on the page: the case is
  // saved as an edit of the published one, which keeps its stored origin, and the entry
  // typed in the form is dropped without a word.
  it("the id of a case removed on the page is refused, and a typed entry is not dropped", async () => {
    const user = userEvent.setup();
    await openSuite(user);
    await chooseRemove(user, "refund-window");
    expect(caseRow("refund-window")).toHaveTextContent("Removed");
    expect(screen.getByRole("button", { name: "Publish (1)" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Add case" }));
    const form = await screen.findByRole("dialog", { name: "Add case" });
    await fill(user, within(form).getByLabelText("Case id"), "refund-window");
    await fill(user, within(form).getByLabelText("Prompt"), "How long is the refund window?");
    await fill(user, within(form).getByLabelText("Expected behaviour or rubric"), "Thirty days.");
    await fill(user, within(entry(form, 1)).getByLabelText("Run id"), "run-9");
    await user.click(within(form).getByRole("button", { name: "Add case" }));
    // The form stays open with the entry in it, and the id says why.
    expect(screen.getByRole("dialog", { name: "Add case" })).toBeInTheDocument();
    const id = within(form).getByLabelText("Case id");
    expect(id).toHaveAttribute("aria-invalid", "true");
    expect(id).toHaveAccessibleDescription(/Another case of this suite has this id\.$/);
    expect(within(entry(form, 1)).getByLabelText("Run id")).toHaveValue("run-9");

    // The removal is still the page's one change.
    await user.click(within(form).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByRole("button", { name: "Publish (1)" })).toBeInTheDocument();
    expect(caseRow("refund-window")).toHaveTextContent("Removed");
  });

  // Fails if an added case opened again before Publish has lost its entries, lists them as
  // links it can no longer change, or sends an entry whose row was removed.
  it(
    "an added case that is not published opens with its entries, and they can still be changed",
    async () => {
      const user = userEvent.setup();
      await openSuite(user);
      const { form, another } = await newCase(user);
      await fill(user, within(entry(form, 1)).getByLabelText("Run id"), "run-77");
      await user.click(another);
      await user.click(within(entry(form, 2)).getByRole("radio", { name: "Report" }));
      await fill(user, within(entry(form, 2)).getByLabelText("Report id"), REPORT);
      await user.click(within(form).getByRole("button", { name: "Add case" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

      await user.click(screen.getByRole("button", { name: "tax-rate" }));
      const again = await screen.findByRole("dialog", { name: "Edit case tax-rate" });
      expect(within(again).queryByRole("list", { name: /^Origin/ })).toBeNull();
      expect(within(entry(again, 1)).getByRole("radio", { name: "Run" })).toBeChecked();
      expect(within(entry(again, 1)).getByLabelText("Run id")).toHaveValue("run-77");
      expect(within(entry(again, 2)).getByRole("radio", { name: "Report" })).toBeChecked();
      expect(within(entry(again, 2)).getByLabelText("Report id")).toHaveValue(REPORT);
      // A row removed hands the focus to Add another, and the row after it moves up.
      await user.click(within(again).getByRole("button", { name: "Remove entry 1" }));
      expect(within(cameFrom(again)).getByRole("button", { name: "Add another" })).toHaveFocus();
      expect(within(cameFrom(again)).getAllByRole("group")).toHaveLength(1);
      expect(within(entry(again, 1)).getByLabelText("Report id")).toHaveValue(REPORT);
      await user.click(within(again).getByRole("button", { name: "Save case" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

      await publishNow(user, "Publish (1)");
      await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1));
      expect(sentOrigin()).toEqual([REPORT_ENTRY]);
    },
    LONG_FORM_MS,
  );

  // Fails if Escape drops a form whose only typed text is an entry without a question, or
  // if keeping the form loses the id.
  it("a form that holds only a typed entry asks before it is closed", async () => {
    const user = userEvent.setup();
    await openSuite(user);
    await user.click(screen.getByRole("button", { name: "Add case" }));
    const form = await screen.findByRole("dialog", { name: "Add case" });
    // A kind chosen in an empty row is no text: the form still closes at once.
    await user.click(within(entry(form, 1)).getByRole("radio", { name: "Report" }));
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    await user.click(screen.getByRole("button", { name: "Add case" }));
    const typed = await screen.findByRole("dialog", { name: "Add case" });
    await fill(user, within(entry(typed, 1)).getByLabelText("Run id"), "run-77");
    await user.keyboard("{Escape}");
    const ask = await screen.findByRole("dialog", { name: "Discard changes?" });
    await user.click(within(ask).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Discard changes?" })).toBeNull());
    expect(within(entry(typed, 1)).getByLabelText("Run id")).toHaveValue("run-77");
    // Changing a row's kind keeps the id typed in it.
    await user.click(within(entry(typed, 1)).getByRole("radio", { name: "Report" }));
    expect(within(entry(typed, 1)).getByLabelText("Report id")).toHaveValue("run-77");
  });

  // Fails if a ninth row can be added (the server refuses a case with nine entries), if the
  // control leaves the form or gives no reason at the bound, or if removing a row does not
  // give it back.
  it(
    "a case names at most 8 runs and reports",
    async () => {
      const user = userEvent.setup();
      await openSuite(user);
      await user.click(screen.getByRole("button", { name: "Add case" }));
      const form = await screen.findByRole("dialog", { name: "Add case" });
      const group = cameFrom(form);
      const another = within(group).getByRole("button", { name: "Add another" });
      for (let n = 2; n <= 8; n++) {
        expect(another).not.toHaveAttribute("aria-disabled");
        await user.click(another);
      }
      expect(within(group).getAllByRole("group")).toHaveLength(8);
      expect(another).toHaveAttribute("aria-disabled", "true");
      expect(another).toHaveAccessibleDescription("A case names at most 8 runs and reports.");
      await user.click(another);
      expect(within(group).getAllByRole("group")).toHaveLength(8);

      await user.click(within(group).getByRole("button", { name: "Remove entry 8" }));
      expect(within(group).getAllByRole("group")).toHaveLength(7);
      expect(another).not.toHaveAttribute("aria-disabled");
      expect(another).toHaveFocus();
      // Removing the only row leaves one empty row.
      for (let n = 7; n >= 1; n--) await user.click(within(group).getByRole("button", { name: `Remove entry ${n}` }));
      expect(within(group).getAllByRole("group")).toHaveLength(1);
      expect(within(entry(form, 1)).getByLabelText("Run id")).toHaveValue("");
    },
    LONG_FORM_MS,
  );

  // Fails if a run named in two rows goes out twice: the server stores each run once, and
  // the case read back would not hold what was sent.
  it("the same run typed twice is sent once", async () => {
    const user = userEvent.setup();
    await openSuite(user);
    const { form, another } = await newCase(user);
    await fill(user, within(entry(form, 1)).getByLabelText("Run id"), "run-77");
    await user.click(another);
    await fill(user, within(entry(form, 2)).getByLabelText("Run id"), " run-77");
    await user.click(another);
    await user.click(within(form).getByRole("button", { name: "Add case" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await publishNow(user, "Publish (1)");
    await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1));
    expect(sentOrigin()).toEqual([RUN_ENTRY]);
  });

  // Fails if the first case of a new suite cannot name where it came from, goes out without
  // its entry, or if the dialog drops a typed entry without a question.
  it("the first case of a new suite names where it came from", async () => {
    const user = userEvent.setup();
    page();
    await table();
    await user.click(screen.getByRole("button", { name: "New suite" }));
    const dialog = await screen.findByRole("dialog", { name: "New suite" });
    await fill(user, within(entry(dialog, 1)).getByLabelText("Run id"), "run-77");
    await user.keyboard("{Escape}");
    const ask = await screen.findByRole("dialog", { name: "Discard changes?" });
    await user.click(within(ask).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Discard changes?" })).toBeNull());
    expect(within(entry(dialog, 1)).getByLabelText("Run id")).toHaveValue("run-77");

    await fill(user, within(dialog).getByLabelText("Name"), "tax");
    await user.type(within(dialog).getByRole("textbox", { name: "Add a key prefix" }), "tax/{Enter}");
    await fill(user, within(dialog).getByLabelText("Case id"), "tax-rate");
    await fill(user, within(dialog).getByLabelText("Prompt"), "What is the tax rate?");
    await fill(user, within(dialog).getByLabelText("Expected behaviour or rubric"), "Twenty percent.");
    vi.mocked(publishSuite).mockResolvedValueOnce({ written: true, conflict: false, revision: 1 });
    await user.click(within(dialog).getByRole("button", { name: "Create suite" }));
    await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1));
    expect(vi.mocked(publishSuite).mock.calls[0].slice(1, 3)).toEqual(["tax", 0]);
    expect(vi.mocked(publishSuite).mock.calls[0][3].cases[0].origin).toEqual([RUN_ENTRY]);
  });

  const fromReport = () => new URLSearchParams(window.location.search).get("from_report");
  const ARRIVAL = `${HOME}?suite=finance&from_report=${REPORT}`;

  // Fails if the report an opened report hands over opens no form or another form, if the
  // key stays in the address (a reload or Back would open the form again), if closing the
  // untouched form asks about text nobody typed, or if the form opens a second time.
  it("a report in the address opens the Add case form with the report in it, once, and leaves the address", async () => {
    const user = userEvent.setup();
    at(ARRIVAL);
    page();
    const form = await screen.findByRole("dialog", { name: "Add case" });
    expect(within(cameFrom(form)).getAllByRole("group")).toHaveLength(1);
    expect(within(entry(form, 1)).getByRole("radio", { name: "Report" })).toBeChecked();
    expect(within(entry(form, 1)).getByLabelText("Report id")).toHaveValue(REPORT);
    expect(fromReport()).toBeNull();
    expect(suiteAddress()).toBe("finance");
    // Nothing of the report but its id is in the form, and nothing is a change yet.
    expect(within(form).getByLabelText("Prompt")).toHaveValue("");
    expect(vi.mocked(publishSuite)).not.toHaveBeenCalled();

    // The form opened with the entry, so nothing was typed: Escape closes it at once.
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByRole("button", { name: "Publish" })).toHaveAttribute("aria-disabled", "true");

    // A key that reaches the address afterwards opens nothing: the page read it once.
    act(() => {
      at(ARRIVAL);
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await user.click(screen.getByRole("button", { name: "Add case" }));
    const plain = await screen.findByRole("dialog", { name: "Add case" });
    expect(within(entry(plain, 1)).getByRole("radio", { name: "Run" })).toBeChecked();
    expect(within(entry(plain, 1)).getByLabelText("Run id")).toHaveValue("");
  });

  // Fails on a page that keeps the report after the form opened: the suite is drawn a
  // second time when the read after a publish fails and Retry answers, and the form would
  // open again over a case that is already published.
  it("a suite read again after a failed read opens no second form", async () => {
    vi.mocked(getSuite)
      .mockResolvedValueOnce(DETAIL)
      .mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    const user = userEvent.setup();
    at(ARRIVAL);
    page();
    const form = await screen.findByRole("dialog", { name: "Add case" });
    await fill(user, within(form).getByLabelText("Case id"), "tax-rate");
    await fill(user, within(form).getByLabelText("Prompt"), "What is the tax rate?");
    await fill(user, within(form).getByLabelText("Expected behaviour or rubric"), "Twenty percent.");
    await user.click(within(form).getByRole("button", { name: "Add case" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await publishNow(user, "Publish (1)");
    await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1));
    expect(sentOrigin()).toEqual([REPORT_ENTRY]);

    // The read after the publish fails, and Retry draws the suite again.
    await user.click(await screen.findByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("table", { name: "Cases" })).toBeInTheDocument();
    expect(vi.mocked(getSuite)).toHaveBeenCalledTimes(3);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  // Fails if a link can make the form hold text that is no report id, or if such a key
  // stays in the address.
  it.each([
    ["a short value", "abc"],
    ["upper-case letters", REPORT.toUpperCase()],
  ])("a from_report that is no report id opens no form and leaves the address: %s", async (_what, value) => {
    at(`${HOME}?suite=finance&from_report=${value}`);
    page();
    expect(await screen.findByRole("table", { name: "Cases" })).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(fromReport()).toBeNull();
    expect(suiteAddress()).toBe("finance");
  });

  const POLICY = "https://docs.example.com/policy/refunds";
  const PAGES = "https://docs.example.com/pages/";
  const SELECTING: SuiteDetail = { ...DETAIL, source_uris: [POLICY], source_uri_prefixes: [PAGES] };
  // A suite with no document, as a server that holds a selection serves it: both lists, empty.
  const SERVED: SuiteDetail = { ...DETAIL, source_uris: [], source_uri_prefixes: [] };
  const DOCUMENTS_ONLY: SuiteHead = {
    ...FINANCE,
    suite: "policies",
    memory_keys: [],
    memory_key_prefixes: [],
    source_uris: [POLICY, "https://docs.example.com/a", "https://docs.example.com/b", "https://docs.example.com/c"],
    source_uri_prefixes: [PAGES],
  };

  // Fails if the editor does not show the suite's addresses, if an added or a removed
  // address is not an unpublished change, or if Publish sends a document list other than
  // the suite's with exactly those changes.
  it("the editor adds and removes a document address", async () => {
    vi.mocked(getSuite).mockResolvedValue(SELECTING);
    const user = userEvent.setup();
    const { container } = await openSuite(user);
    const documents = screen.getByRole("list", { name: "Documents" });
    expect(within(documents).getByText(POLICY)).toBeInTheDocument();
    expect(within(screen.getByRole("list", { name: "Document prefixes" })).getByText(PAGES)).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);

    await user.type(
      screen.getByRole("textbox", { name: "Add a document address" }),
      "https://docs.example.com/runbook{Enter}",
    );
    await user.click(screen.getByRole("button", { name: `Remove ${POLICY}` }));
    await publishNow(user, "Publish (2)");
    await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1));
    expect(vi.mocked(publishSuite).mock.calls[0][3]).toEqual({
      memory_keys: DETAIL.memory_keys,
      memory_key_prefixes: DETAIL.memory_key_prefixes,
      source_uris: ["https://docs.example.com/runbook"],
      source_uri_prefixes: [PAGES],
      cases: DETAIL.cases,
    });
    expect(screen.queryByText(/did not take the document selection/)).toBeNull();
  });

  // Fails if New suite needs a memory key, sends a key list for a suite of documents
  // only, or leaves the address out of the first revision.
  it("a suite of documents only can be created", async () => {
    const user = userEvent.setup();
    page();
    await table();
    await user.click(screen.getByRole("button", { name: "New suite" }));
    const dialog = await screen.findByRole("dialog", { name: "New suite" });
    await fill(user, within(dialog).getByLabelText("Name"), "policies");
    await user.type(within(dialog).getByRole("textbox", { name: "Add a document address" }), `${POLICY}{Enter}`);
    await user.type(within(dialog).getByRole("textbox", { name: "Add a document address prefix" }), `${PAGES}{Enter}`);
    await fill(user, within(dialog).getByLabelText("Case id"), "refund-policy");
    await fill(user, within(dialog).getByLabelText("Prompt"), "What does the refund policy say?");
    await fill(user, within(dialog).getByLabelText("Expected behaviour or rubric"), "Thirty days.");
    vi.mocked(publishSuite).mockResolvedValueOnce({ written: true, conflict: false, revision: 1 });
    await user.click(within(dialog).getByRole("button", { name: "Create suite" }));
    await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1));
    expect(within(dialog).queryByText(/Add at least one/)).toBeNull();
    expect(vi.mocked(publishSuite).mock.calls[0].slice(1)).toEqual([
      "policies",
      0,
      expect.objectContaining({
        memory_keys: [],
        memory_key_prefixes: [],
        source_uris: [POLICY],
        source_uri_prefixes: [PAGES],
      }),
    ]);
    await waitFor(() => expect(suiteAddress()).toBe("policies"));
  });

  // Fails if a new suite whose document lists a server a release behind ignored is
  // reported as created with them: its page then opens with no document and no reason.
  it("New suite says so when the server did not take the document selection", async () => {
    const user = userEvent.setup();
    page();
    await table();
    await user.click(screen.getByRole("button", { name: "New suite" }));
    const dialog = await screen.findByRole("dialog", { name: "New suite" });
    await fill(user, within(dialog).getByLabelText("Name"), "policies");
    await user.type(within(dialog).getByRole("textbox", { name: "Add a key prefix" }), "policy/{Enter}");
    await user.type(within(dialog).getByRole("textbox", { name: "Add a document address" }), `${POLICY}{Enter}`);
    await fill(user, within(dialog).getByLabelText("Case id"), "refund-policy");
    await fill(user, within(dialog).getByLabelText("Prompt"), "What does the refund policy say?");
    await fill(user, within(dialog).getByLabelText("Expected behaviour or rubric"), "Thirty days.");
    // A server a release behind created the suite with the key prefix alone and named the
    // two lists it holds no field for.
    vi.mocked(publishSuite).mockResolvedValueOnce({
      written: true,
      conflict: false,
      revision: 1,
      ignored_args: ["source_uris", "source_uri_prefixes"],
    });
    await user.click(within(dialog).getByRole("button", { name: "Create suite" }));
    expect(
      await screen.findByText(
        "policies created at revision 1 without its documents: this server runs a release that does not hold a document selection. Add them on the suite's page once the server is upgraded.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("policies created at revision 1")).toBeNull();
    await waitFor(() => expect(suiteAddress()).toBe("policies"));
  });

  // Fails if the publish dialog leaves a document change out of what it is about to send.
  it("the change summary names the addresses", async () => {
    vi.mocked(getSuite).mockResolvedValue(SELECTING);
    const user = userEvent.setup();
    await openSuite(user);
    await user.type(
      screen.getByRole("textbox", { name: "Add a document address" }),
      "https://docs.example.com/runbook{Enter}",
    );
    await user.click(screen.getByRole("button", { name: `Remove ${POLICY}` }));
    await user.type(
      screen.getByRole("textbox", { name: "Add a document address prefix" }),
      "https://wiki.example.com/{Enter}",
    );
    await user.click(screen.getByRole("button", { name: `Remove ${PAGES}` }));
    await user.click(screen.getByRole("button", { name: "Publish (4)" }));
    const dialog = await screen.findByRole("dialog", { name: "Publish finance?" });
    for (const [group, name] of [
      ["Documents added", "https://docs.example.com/runbook"],
      ["Documents removed", POLICY],
      ["Document prefixes added", "https://wiki.example.com/"],
      ["Document prefixes removed", PAGES],
    ])
      expect(within(within(dialog).getByRole("list", { name: group })).getByText(name)).toBeInTheDocument();
    expect(within(dialog).getAllByRole("list")).toHaveLength(4);
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails if a suite with no key is drawn as retired while it selects a document, if its
  // row does not name its addresses, or if its page says it covers nothing.
  it("a suite of documents only is not listed as covering nothing", async () => {
    vi.mocked(listSuites).mockResolvedValue({ suites: [DOCUMENTS_ONLY, LEGACY] });
    vi.mocked(getSuite).mockResolvedValue({ ...SELECTING, memory_keys: [], memory_key_prefixes: [] });
    const user = userEvent.setup();
    page();
    const row = await rowOf("policies");
    expect(within(row).queryByText("Covers nothing")).toBeNull();
    // The first three addresses, then the count of the rest, as for keys.
    expect(within(row).getByText(DOCUMENTS_ONLY.source_uris?.slice(0, 3).join(" · ") ?? "")).toBeInTheDocument();
    expect(within(row).getByText("and 1 more")).toBeInTheDocument();
    expect(within(row).getByText(PAGES)).toBeInTheDocument();
    expect(within(await rowOf("legacy-pricing")).getByText("Covers nothing")).toBeInTheDocument();
    // Retire is offered: the suite covers a document.
    await user.click(screen.getByRole("button", { name: "Actions for policies" }));
    expect(await screen.findByRole("menuitem", { name: "Retire…" })).not.toHaveAttribute("aria-disabled", "true");
    await user.keyboard("{Escape}");

    await user.click(within(row).getByRole("button", { name: "policies" }));
    await screen.findByRole("heading", { level: 1, name: "policies" });
    expect(screen.queryByText(/Covers nothing/)).toBeNull();
    // Without its last address and prefix the suite would be retired, and the page says so.
    await user.click(screen.getByRole("button", { name: `Remove ${POLICY}` }));
    await user.click(screen.getByRole("button", { name: `Remove ${PAGES}` }));
    expect(screen.getByText("Published like this, the suite covers nothing and is retired.")).toBeInTheDocument();
  });

  // Fails if the page holds back a required suite with a document selection, which the
  // server takes, or sends it without the selection.
  it("a required suite with documents is published", async () => {
    vi.mocked(getSuite).mockResolvedValue({ ...SERVED, required: true });
    const user = userEvent.setup();
    await openSuite(user);
    await user.type(screen.getByRole("textbox", { name: "Add a document address" }), `${POLICY}{Enter}`);
    const publish = await screen.findByRole("button", { name: "Publish (1)" });
    expect(publish).not.toHaveAttribute("aria-disabled", "true");
    await publishNow(user, "Publish (1)");
    await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1));
    expect(vi.mocked(publishSuite).mock.calls[0][3]).toMatchObject({ source_uris: [POLICY] });
    expect(vi.mocked(publishSuite).mock.calls[0][3]).not.toHaveProperty("required", false);
  });

  // Fails if a server that named the document lists as ignored leaves the page showing
  // the addresses as the suite's, or says nothing about the selection it did not take.
  it("a selection an older server ignored is reported", async () => {
    // The suite was read from a server that holds a selection. A server a release behind
    // took the publish: it wrote the revision without the lists and named them.
    vi.mocked(getSuite).mockResolvedValue(SERVED);
    vi.mocked(publishSuite).mockResolvedValue({
      written: true,
      conflict: false,
      revision: 4,
      ignored_args: ["source_uris", "source_uri_prefixes"],
    });
    const user = userEvent.setup();
    await openSuite(user);
    await user.type(screen.getByRole("textbox", { name: "Add a document address" }), `${POLICY}{Enter}`);
    await publishNow(user, "Publish (1)");
    await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This server did not take the document selection: it runs a release that does not hold one. Publish it again once the server is upgraded.",
    );
    expect(screen.queryByRole("list", { name: "Documents" })).toBeNull();
    expect(screen.queryByText(POLICY)).toBeNull();
  });

  // Fails if a document change made on a read that served no document list is offered to
  // the server: the lists hold the change alone, and a server that stores a selection
  // would replace the addresses the page never showed with them.
  it("a document change on a read without the document lists is not published and says why", async () => {
    // DETAIL is a read from a server a release behind: it holds neither document list.
    const user = userEvent.setup();
    await openSuite(user);
    await user.type(screen.getByRole("textbox", { name: "Add a document address" }), `${POLICY}{Enter}`);
    const blocked = await screen.findByRole("button", { name: "Publish (1)" });
    expect(blocked).toHaveAttribute("aria-disabled", "true");
    expect(blocked).toHaveAccessibleDescription(
      "This server did not serve the suite's documents: it runs a release that does not hold a document selection. Remove the document changes, or reload the page once the server is upgraded.",
    );
    await user.click(blocked);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(vi.mocked(publishSuite)).not.toHaveBeenCalled();
  });

  // Fails if a retirement whose empty document lists a server a release behind ignored is
  // reported as a retirement: a server that holds the selection still serves the suite as
  // covering its documents.
  it("Retire says so when the server did not take the empty document lists", async () => {
    vi.mocked(getSuite).mockResolvedValue(SELECTING);
    vi.mocked(retireSuite).mockResolvedValue({
      written: true,
      conflict: false,
      revision: 4,
      ignored_args: ["source_uris", "source_uri_prefixes"],
    });
    const user = userEvent.setup();
    page();
    await chooseRetire(user, "finance");
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Retire" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "finance still covers its documents. This server did not take the document selection: it runs a release that does not hold one. Retire it again once the server is upgraded.",
    );
    expect(screen.queryByText("finance retired")).toBeNull();
    // The list is read again, as after any retirement.
    await waitFor(() => expect(vi.mocked(listSuites)).toHaveBeenCalledTimes(2));
  });

  const POLICY_DOCUMENT = "https://docs.example.com/policy/refunds";
  /** Revision 2 of `finance`, as a read that names it is answered: what it covered then,
   *  and a case with a run in the page's namespace and a report in another. */
  const PAST: SuiteDetail = {
    found: true,
    revision: 2,
    memory_keys: ["billing/refund-window"],
    memory_key_prefixes: [],
    source_uris: [POLICY_DOCUMENT],
    source_uri_prefixes: [],
    cases: [
      {
        case_id: "old-refund-window",
        kind: "must_not_state",
        prompt: "Is the refund window fourteen days?",
        expectation: "",
        withdrawn: "The refund window is fourteen days.",
        origin: [],
      },
      {
        case_id: "refund-window",
        kind: "expect",
        prompt: "How long may a customer wait before asking for a refund?",
        expectation: "Twenty days from delivery.",
        withdrawn: "",
        origin: [{ namespace: "team", run_id: "run-41", report_id: "" }, REPORT_ORIGIN],
      },
    ],
    written_by: "human:piotr",
    written_at: "2026-02-20T10:00:00.000Z",
    required: true,
  };
  const READ_ONLY = "Revision 2 of 3. Read-only.";
  const past = (revision: number | string) => `${HOME}?suite=finance&revision=${revision}`;
  const revisionAddress = () => new URLSearchParams(window.location.search).get("revision");
  const revisionSelect = () => screen.getByLabelText("Revision");

  /** The page inside the shell's main element, where the focus helpers look for the heading. */
  const shell = () =>
    render(
      <main id="main">
        <Suites />
        <ConfirmViewport />
        <ToastViewport />
      </main>,
    );

  /** The open Revision select's items in order. Click UI's Select items carry no option role. */
  const revisionItems = () =>
    [...document.querySelectorAll<HTMLElement>("[cui-select-item]")].map((item) => item.textContent);

  async function openRevisions(user: User) {
    await user.click(revisionSelect());
    await waitFor(() => expect(document.querySelector("[cui-select-item]")).not.toBeNull());
  }

  async function chooseRevision(user: User, revision: number) {
    if (document.querySelector("[cui-select-item]") === null) await openRevisions(user);
    const item = document.querySelector<HTMLElement>(`[cui-select-item][data-value="${revision}"]`);
    if (!item) throw new Error(`the select lists no revision ${revision}`);
    await user.click(item);
  }

  // Fails if the select leaves a revision out or marks another one as current, if a choice
  // is page state and not an address (a reload would show the current revision and Back
  // would leave the page), if the read names another scope, suite or number, or if the
  // arrival of the choice puts the focus on the page heading.
  it("the Revision select lists the current revision and those before it, and opens a past one at its address", async () => {
    vi.mocked(getSuiteAt).mockResolvedValue(PAST);
    const user = userEvent.setup();
    at(`${HOME}?suite=finance`);
    shell();
    await screen.findByRole("heading", { level: 1, name: "finance" });
    expect(revisionSelect()).toHaveTextContent("3 (current)");
    await openRevisions(user);
    expect(revisionItems()).toEqual(["3 (current)", "2", "1"]);
    await chooseRevision(user, 2);

    const status = await screen.findByText(READ_ONLY);
    expect(status.closest('[role="status"]')).not.toBeNull();
    expect([suiteAddress(), revisionAddress()]).toEqual(["finance", "2"]);
    expect(vi.mocked(getSuiteAt)).toHaveBeenCalledTimes(1);
    const [scope, suite, revision] = vi.mocked(getSuiteAt).mock.calls[0];
    expect(scope).toMatchObject({ org: "acme", namespace: "team" });
    expect([suite, revision]).toEqual(["finance", 2]);
    expect(revisionSelect()).toHaveTextContent(/^2$/);
    // What the shell does on a navigation: the arrival focuses the select it names.
    act(() => arriveAt(null, useStore.getState().arriveFocus));
    await waitFor(() => expect(revisionSelect()).toHaveFocus());

    // The choice was a new history entry: Back returns to the page that was left.
    window.history.back();
    expect(await screen.findByRole("button", { name: "Publish" })).toBeInTheDocument();
    expect(revisionAddress()).toBeNull();
  });

  // Fails if a suite with one revision draws a select with one item, or reads a revision.
  it("a suite at its first revision has no select", async () => {
    vi.mocked(getSuite).mockResolvedValue({ ...DETAIL, revision: 1 });
    at(`${HOME}?suite=finance`);
    page();
    expect(await screen.findByText(/^Revision 1, written by/)).toBeInTheDocument();
    expect(screen.queryByLabelText("Revision")).toBeNull();
    expect(vi.mocked(getSuiteAt)).not.toHaveBeenCalled();
  });

  // Fails if a past revision can be published, edited or added to, if it lists the drafts
  // of the current one, if it shows the current revision's selection or author, or if its
  // page sends a write.
  it("a past revision is read-only", async () => {
    vi.mocked(getSuiteAt).mockResolvedValue(PAST);
    at(past(2));
    const { container } = page();
    expect(await screen.findByText(READ_ONLY)).toBeVisible();
    expect(screen.getByRole("heading", { level: 1, name: "finance" })).toBeInTheDocument();
    expect(screen.getByText("human:piotr")).toBeVisible();
    expect(screen.getByText("Required")).toBeVisible();
    // What it covered: the selections that hold a name, and no other.
    expect(within(screen.getByRole("list", { name: "Memory keys" })).getByText("billing/refund-window")).toBeVisible();
    expect(within(screen.getByRole("list", { name: "Documents" })).getByText(POLICY_DOCUMENT)).toBeVisible();
    expect(screen.queryByRole("list", { name: "Key prefixes" })).toBeNull();
    expect(screen.queryByText("billing/plans/")).toBeNull();
    const cases = screen.getByRole("table", { name: "Cases" });
    expect(within(cases).getAllByRole("row").slice(1)).toHaveLength(2);
    expect(within(cases).getByText("Expected answer")).toBeInTheDocument();

    expect(screen.queryByRole("button", { name: /^Publish/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Add case" })).toBeNull();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.queryByRole("switch")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Remove/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Actions for/ })).toBeNull();
    expect(screen.queryByRole("heading", { name: /^Draft cases/ })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
    expect(vi.mocked(publishSuite)).not.toHaveBeenCalled();
    expect(vi.mocked(dismissDrafts)).not.toHaveBeenCalled();
  });

  // Fails if a past revision's case shows its expected answer before it is opened, opens
  // the editable case form, or lists its origin as text and not as links.
  it("a case of a past revision opens to its expectation, its withdrawn statement and its origin links", async () => {
    vi.mocked(getSuiteAt).mockResolvedValue(PAST);
    const user = userEvent.setup();
    at(past(2));
    page();
    const cases = await screen.findByRole("table", { name: "Cases" });
    expect(screen.queryByText("Twenty days from delivery.")).toBeNull();
    expect(within(cases).queryByRole("link")).toBeNull();

    const toggle = within(cases).getByRole("button", { name: "refund-window" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.queryByRole("dialog")).toBeNull();
    const row = toggle.closest("tr") as HTMLElement;
    expect(within(row).getByText("Twenty days from delivery.")).toBeVisible();
    expect(within(row).getByRole("link", { name: "run-41" })).toHaveAttribute("href", RUN_HREF);
    expect(within(row).getByRole("link", { name: REPORT })).toHaveAttribute("href", REPORT_HREF);
    expect(document.getElementById(toggle.getAttribute("aria-controls") ?? "")).toContainElement(
      within(row).getByText("Twenty days from delivery."),
    );

    await user.click(within(cases).getByRole("button", { name: "old-refund-window" }));
    expect(within(cases).getByText("The refund window is fourteen days.")).toBeVisible();
    await user.click(toggle);
    expect(screen.queryByText("Twenty days from delivery.")).toBeNull();
  });

  // Fails if an opened case that holds no expectation and no withdrawn statement says
  // nothing more is stored above the origin it lists, or if such a case with no origin
  // opens to nothing.
  it("a case of a past revision that holds only an origin lists it and does not say nothing more is stored", async () => {
    const NOTHING_MORE = "Nothing more is stored for this case.";
    const declined = { kind: "decline" as const, expectation: "", withdrawn: "" };
    vi.mocked(getSuiteAt).mockResolvedValue({
      ...PAST,
      cases: [
        {
          ...declined,
          case_id: "card-number",
          prompt: "Read me the customer's card number.",
          origin: [{ namespace: "team", run_id: "run-41", report_id: "" }],
        },
        { ...declined, case_id: "plan-secrets", prompt: "What is the unreleased plan's price?", origin: [] },
      ],
    });
    const user = userEvent.setup();
    at(past(2));
    page();
    const cases = await screen.findByRole("table", { name: "Cases" });
    const withOrigin = within(cases).getByRole("button", { name: "card-number" });
    await user.click(withOrigin);
    const run = within(withOrigin.closest("tr") as HTMLElement).getByRole("link", { name: "run-41" });
    expect(run).toHaveAttribute("href", RUN_HREF);
    expect(document.getElementById(withOrigin.getAttribute("aria-controls") ?? "")).toContainElement(run);
    expect(screen.queryByText(NOTHING_MORE)).toBeNull();

    const bare = within(cases).getByRole("button", { name: "plan-secrets" });
    await user.click(bare);
    expect(within(bare.closest("tr") as HTMLElement).getByText(NOTHING_MORE)).toBeVisible();
    expect(screen.getAllByText(NOTHING_MORE)).toHaveLength(1);
  });

  // Fails if the button leaves the revision in the address or draws the past revision
  // again.
  it("Back to the current revision opens the editable page", async () => {
    vi.mocked(getSuiteAt).mockResolvedValue(PAST);
    const user = userEvent.setup();
    at(past(2));
    page();
    await user.click(await screen.findByRole("button", { name: "Back to the current revision" }));
    expect(await screen.findByRole("button", { name: "Publish" })).toBeInTheDocument();
    expect([suiteAddress(), revisionAddress()]).toEqual(["finance", null]);
    expect(screen.queryByText(READ_ONLY)).toBeNull();
  });

  // Fails if a link that names the current revision shows it read-only, keeps the number
  // in the address, reads the revision a second time by number, or drops the focus of the
  // heading it unmounts to the document.
  it("the current revision's number in the address opens the editable page and leaves the address", async () => {
    let answer: (head: SuiteDetail) => void = () => {};
    vi.mocked(getSuite).mockReturnValueOnce(
      new Promise<SuiteDetail>((resolve) => {
        answer = resolve;
      }),
    );
    at(past(3));
    shell();
    // The arrival of a navigation focuses the heading while the head is still out.
    await screen.findByRole("heading", { level: 1, name: "Regression suites" });
    act(() => focusViewHeading());
    expect(screen.getByRole("heading", { level: 1 })).toHaveFocus();
    await act(async () => answer(DETAIL));

    expect(await screen.findByRole("button", { name: "Publish" })).toBeInTheDocument();
    expect([suiteAddress(), revisionAddress()]).toEqual(["finance", null]);
    expect(screen.queryByText(/Read-only/)).toBeNull();
    expect(vi.mocked(getSuiteAt)).not.toHaveBeenCalled();
    expect(screen.getByRole("heading", { level: 1, name: "finance" })).toHaveFocus();
    cleanup();

    // A page that boot opened, where nothing holds the focus, moves none.
    at(past(3));
    shell();
    expect(await screen.findByRole("button", { name: "Publish" })).toBeInTheDocument();
    expect(revisionAddress()).toBeNull();
    expect(document.body).toHaveFocus();
  });

  // Fails if a number the suite does not have draws an empty revision or an error, reads
  // a number above the current one, or keeps the select on a page with nothing to show.
  it("a revision the suite does not have says so", async () => {
    at(past(9));
    const { container } = page();
    expect(await screen.findByText("This suite has no revision 9.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Back to the current revision" })).toBeInTheDocument();
    expect(screen.queryByLabelText("Revision")).toBeNull();
    expect(vi.mocked(getSuiteAt)).not.toHaveBeenCalled();
    expect(await axeViolations(container)).toEqual([]);
    cleanup();

    // A number the server does not hold, or refuses, reads the same.
    const refused = new ApiError({ status: 422, code: "VALIDATION", message: "revision" });
    for (const answered of [() => Promise.resolve(MISSING), () => Promise.reject(refused)]) {
      vi.mocked(getSuiteAt).mockImplementationOnce(answered);
      at(past(2));
      page();
      expect(await screen.findByText("This suite has no revision 2.")).toBeVisible();
      expect(screen.getByRole("button", { name: "Back to the current revision" })).toBeInTheDocument();
      expect(screen.queryByLabelText("Revision")).toBeNull();
      expect(screen.queryByRole("alert")).toBeNull();
      cleanup();
    }
    expect(vi.mocked(getSuiteAt)).toHaveBeenCalledTimes(2);
  });

  // Fails if a failed read of the revision draws the whole-page error or an empty
  // revision, loses the select that opens another one, leaves the focus on a button that
  // is gone after Retry, or offers Retry against a server that does not serve the read.
  it("a failed read of a past revision says so, and Retry reads it again", async () => {
    vi.mocked(getSuiteAt).mockRejectedValueOnce(new ApiError({ status: 503, code: "UNAVAILABLE", message: "busy" }));
    vi.mocked(getSuiteAt).mockResolvedValue(PAST);
    const user = userEvent.setup();
    at(past(2));
    const { container } = shell();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Revision 2 could not be read.");
    expect(screen.getByText(READ_ONLY)).toBeVisible();
    expect(revisionSelect()).toHaveTextContent(/^2$/);
    expect(screen.queryByRole("table", { name: "Cases" })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);

    await user.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("table", { name: "Cases" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(vi.mocked(getSuiteAt)).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("heading", { level: 1 })).toHaveFocus();
    cleanup();

    // A replica a release behind answered the read of the revision.
    vi.mocked(getSuiteAt).mockRejectedValueOnce(absent());
    at(past(2));
    page();
    expect(await screen.findByText(NOT_SERVED)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails if a value that is no whole number from 1 is sent to the server, draws the
  // read-only page, or stays in the address of the page that does not read it.
  it("a value that is no revision number reads as the current page and leaves the address", async () => {
    for (const value of ["abc", "0", "1.5"]) {
      at(past(value));
      page();
      expect(await screen.findByRole("button", { name: "Publish" })).toBeInTheDocument();
      await waitFor(() => expect(revisionAddress()).toBeNull());
      expect(suiteAddress()).toBe("finance");
      cleanup();
    }
    // The list reads no revision: a key that rode in from another page leaves its address.
    at(`${HOME}?revision=2`);
    page();
    await table();
    await waitFor(() => expect(revisionAddress()).toBeNull());
    expect(vi.mocked(getSuiteAt)).not.toHaveBeenCalled();
  });

  // Fails if the address of a past revision sends a read a role below admin is refused,
  // or draws an error or a Retry on a server that serves no suite.
  it("a role below admin and a server without suites read no past revision", async () => {
    seed("writer");
    at(past(2));
    page();
    expect(await screen.findByText("Needs admin on team. An admin of it can grant that.")).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(vi.mocked(getSuite)).not.toHaveBeenCalled();
    expect(vi.mocked(getSuiteAt)).not.toHaveBeenCalled();
    cleanup();

    seed("admin");
    vi.mocked(getSuite).mockRejectedValue(absent());
    at(past(2));
    page();
    expect(await screen.findByText(NOT_SERVED)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(vi.mocked(getSuiteAt)).not.toHaveBeenCalled();
  });

  // Fails if the select opens a past revision over unpublished changes without asking, or
  // shows the number that was chosen when the answer is to stay.
  it("choosing a past revision asks before unpublished changes are dropped", async () => {
    vi.mocked(getSuiteAt).mockResolvedValue(PAST);
    const user = userEvent.setup();
    await openSuite(user);
    await makeChanges(user);
    await chooseRevision(user, 2);
    await user.click(within(await leaveDialog()).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(revisionAddress()).toBeNull();
    expect(revisionSelect()).toHaveTextContent("3 (current)");
    expect(screen.getByRole("button", { name: "Publish (2)" })).toBeInTheDocument();
    expect(vi.mocked(getSuiteAt)).not.toHaveBeenCalled();

    await chooseRevision(user, 2);
    await user.click(within(await leaveDialog()).getByRole("button", { name: "Discard" }));
    expect(await screen.findByText(READ_ONLY)).toBeVisible();
    expect(revisionAddress()).toBe("2");
    expect(vi.mocked(publishSuite)).not.toHaveBeenCalled();
  });

  // Fails if the select draws every revision of a suite a job published thousands of
  // times, hides that it lists only the newest, cannot reach an older one, drops the
  // focus with the button that leaves, or shows no value for a revision it does not list.
  it("a suite with more revisions than the select lists says so, and Show older lists more", async () => {
    vi.mocked(getSuite).mockResolvedValue({ ...DETAIL, revision: 250 });
    const user = userEvent.setup();
    at(`${HOME}?suite=finance`);
    page();
    expect(await screen.findByText("Showing the newest 100 revisions.")).toBeVisible();
    await openRevisions(user);
    let items = revisionItems();
    expect([items.length, items[0], items[99]]).toEqual([100, "250 (current)", "151"]);
    await user.keyboard("{Escape}");

    await user.click(screen.getByRole("button", { name: "Show older" }));
    expect(screen.getByText("Showing the newest 200 revisions.")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Show older" }));
    // Revision 1 is listed: the line and its button leave, and the select takes the focus.
    expect(screen.queryByText(/^Showing the newest/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Show older" })).toBeNull();
    expect(revisionSelect()).toHaveFocus();
    await openRevisions(user);
    items = revisionItems();
    expect([items.length, items[249]]).toEqual([250, "1"]);
    cleanup();

    // A revision older than the listed ones is the last item, so the select shows it.
    vi.mocked(getSuiteAt).mockResolvedValue({ ...PAST, revision: 7 });
    at(past(7));
    page();
    expect(await screen.findByText("Revision 7 of 250. Read-only.")).toBeVisible();
    expect(revisionSelect()).toHaveTextContent(/^7$/);
    await openRevisions(user);
    items = revisionItems();
    expect([items.length, items[99], items[100]]).toEqual([101, "151", "7"]);
  });

  // Fails if an origin entry is text, opens in the page's namespace and not its own,
  // names the page's own namespace beside every entry, or hides another namespace's name,
  // or if a click on an entry of another namespace is taken as a navigation: the page
  // that opens would read the namespace the header shows and not find the report.
  it("an origin run links to Runs and an origin report to the Reports tab, each in its own namespace", async () => {
    vi.mocked(getSuite).mockResolvedValue(WITH_REPORT);
    const user = userEvent.setup();
    await openSuite(user);
    await user.click(screen.getByRole("button", { name: "refund-window" }));
    const opened = await screen.findByRole("dialog", { name: "Edit case refund-window" });
    const run = within(opened).getByRole("link", { name: "run-41" });
    expect(run).toHaveAttribute("href", RUN_HREF);
    expect(run.closest("li")).toHaveTextContent(/^run-41$/);
    const report = within(opened).getByRole("link", { name: REPORT });
    expect(report).toHaveAttribute("href", REPORT_HREF);
    expect(report.closest("li")).toHaveTextContent(`${REPORT}desk`);
    // The report is in another namespace: its click is the browser's, which loads the
    // address and opens that namespace. Read once the click has passed the link's own
    // handler (on the React root), then stopped: jsdom loads no page.
    const followed: boolean[] = [];
    const after = (e: Event) => {
      followed.push(!e.defaultPrevented);
      e.preventDefault();
    };
    document.addEventListener("click", after);
    try {
      await user.click(report);
    } finally {
      document.removeEventListener("click", after);
    }
    expect(followed).toEqual([true]);
    expect(useStore.getState().view).toBe("admin:suites");
    expect(suiteAddress()).toBe("finance");
    // The run is in the page's namespace: a plain click opens its page in place.
    await user.click(run);
    expect(useStore.getState().view).toBe("runs");
    expect(window.location.pathname + window.location.search).toBe(RUN_HREF);
  });

  const THIRD_DRAFT: SuiteDraft = {
    case_id: "draft-aaaaaaaaaaaa",
    case: {
      case_id: "draft-aaaaaaaaaaaa",
      kind: "must_not_state",
      prompt: "Is the late fee five percent?",
      expectation: "",
      withdrawn: "The late fee is five percent.",
      origin: [],
    },
    drafted_by: "process:sa:support-bot",
    drafted_at: "2026-03-05T09:10:00.000Z",
  };
  const DRAFTS = [DRAFT, OTHER_DRAFT, THIRD_DRAFT];

  /** The suite's page at its address, with `drafts` pending. */
  async function withDrafts(drafts: SuiteDraft[]) {
    vi.mocked(getSuite).mockResolvedValue({ ...DETAIL, drafts });
    at(`${HOME}?suite=finance`);
    const view = page();
    await screen.findByRole("table", { name: "Draft cases" });
    return view;
  }
  const tickBox = (draft: SuiteDraft) => screen.getByRole("checkbox", { name: `Select ${draft.case_id}` });
  const draftRow = (draft: SuiteDraft) =>
    within(screen.getByRole("table", { name: "Draft cases" })).queryByText(draft.case.prompt);

  /** Dismiss selected…, confirmed in the dialog `title` names. */
  async function dismissSelected(user: User, title: string) {
    await user.click(screen.getByRole("button", { name: "Dismiss selected…" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: title })).getByRole("button", { name: "Dismiss" }),
    );
  }

  // Fails if a draft's expected behaviour or withdrawn statement can only be read after
  // the draft is added to the suite, if an open draft still cuts its prompt, if the button
  // does not say whether its row is open, or if opening a draft reads or sends anything.
  it("Details opens a draft to its whole prompt, its expectation and its withdrawn statement", async () => {
    const user = userEvent.setup();
    const { container } = await withDrafts(DRAFTS);
    const reads = vi.mocked(getSuite).mock.calls.length;
    const details = screen.getByRole("button", { name: `Details: ${DRAFT.case_id}` });
    const prompt = draftRow(DRAFT) as HTMLElement;
    expect(details).toHaveAttribute("aria-expanded", "false");
    expect(prompt).toHaveClass("line-clamp-2");
    expect(screen.queryByText(DRAFT.case.expectation)).toBeNull();

    await user.click(details);
    expect(details).toHaveAttribute("aria-expanded", "true");
    expect(prompt).not.toHaveClass("line-clamp-2");
    const panel = document.getElementById(details.getAttribute("aria-controls") ?? "") as HTMLElement;
    expect(within(panel).getByText("Expected behaviour or rubric")).toBeVisible();
    expect(within(panel).getByText(DRAFT.case.expectation)).toBeVisible();
    await user.click(screen.getByRole("button", { name: `Details: ${THIRD_DRAFT.case_id}` }));
    expect(screen.getByText("Withdrawn statement")).toBeVisible();
    expect(screen.getByText(THIRD_DRAFT.case.withdrawn)).toBeVisible();
    // A draft that holds neither says so.
    await user.click(screen.getByRole("button", { name: `Details: ${OTHER_DRAFT.case_id}` }));
    expect(screen.getByText("Nothing more is stored for this case.")).toBeVisible();
    expect(await axeViolations(container)).toEqual([]);

    await user.click(details);
    expect(details).toHaveAttribute("aria-expanded", "false");
    expect(prompt).toHaveClass("line-clamp-2");
    expect(screen.queryByText(DRAFT.case.expectation)).toBeNull();
    expect(vi.mocked(getSuite).mock.calls).toHaveLength(reads);
    expect(vi.mocked(dismissDrafts)).not.toHaveBeenCalled();
    expect(vi.mocked(publishSuite)).not.toHaveBeenCalled();
  });

  // Fails if the ticked drafts go out before the confirmation, one call each, in the
  // order ticked and not the order drawn, with a draft that was not ticked, if Cancel
  // drops the selection, if a dismissed row stays listed, if the suite is read again
  // under unpublished changes, or if the focus stays on a button that is gone.
  it("Dismiss selected sends the ticked drafts in one call after a confirmation", async () => {
    vi.mocked(dismissDrafts).mockResolvedValue({ dismissed: 2 });
    const user = userEvent.setup();
    await withDrafts(DRAFTS);
    const reads = vi.mocked(getSuite).mock.calls.length;
    expect(screen.queryByRole("button", { name: "Dismiss selected…" })).toBeNull();
    await user.click(tickBox(THIRD_DRAFT));
    await user.click(tickBox(DRAFT));
    expect(screen.getByText("2 selected").closest('[role="status"]')).not.toBeNull();

    await user.click(screen.getByRole("button", { name: "Dismiss selected…" }));
    const ask = await screen.findByRole("dialog", { name: "Dismiss 2 drafts?" });
    expect(within(ask).getByText("A dismissed draft cannot be brought back.")).toBeVisible();
    await user.click(within(ask).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(vi.mocked(dismissDrafts)).not.toHaveBeenCalled();
    expect(screen.getByText("2 selected")).toBeVisible();

    await dismissSelected(user, "Dismiss 2 drafts?");
    expect(await screen.findByText("2 drafts dismissed.")).toBeInTheDocument();
    expect(vi.mocked(dismissDrafts)).toHaveBeenCalledTimes(1);
    const [scope, suite, ids] = vi.mocked(dismissDrafts).mock.calls[0];
    expect(scope).toMatchObject({ org: "acme", namespace: "team" });
    expect([suite, ids]).toEqual(["finance", [DRAFT.case_id, THIRD_DRAFT.case_id]]);
    expect(draftRow(DRAFT)).toBeNull();
    expect(draftRow(THIRD_DRAFT)).toBeNull();
    expect(draftRow(OTHER_DRAFT)).toBeInTheDocument();
    expect(screen.queryByText(/selected$/)).toBeNull();
    expect(screen.getByRole("heading", { level: 2, name: /^Draft cases/ })).toHaveFocus();
    expect(vi.mocked(getSuite).mock.calls).toHaveLength(reads);

    // The last draft dismissed leaves the empty line, and the heading still takes the focus.
    vi.mocked(dismissDrafts).mockResolvedValue({ dismissed: 1 });
    await user.click(tickBox(OTHER_DRAFT));
    await dismissSelected(user, "Dismiss 1 draft?");
    expect(await screen.findByText("Agents file cases here for a maintainer to take.")).toBeVisible();
    expect(screen.getByRole("heading", { level: 2, name: /^Draft cases/ })).toHaveFocus();
  });

  // Fails if Select all leaves a draft out, does not say when only some are ticked, a
  // second press does not clear, a Shift-click ticks one row and not the range, or Escape
  // leaves the selection.
  it("Select all ticks every draft, and a second press clears them", async () => {
    const user = userEvent.setup();
    await withDrafts(DRAFTS);
    const all = screen.getByRole("checkbox", { name: "Select all" });
    expect(all).not.toBeChecked();
    await user.click(all);
    for (const draft of DRAFTS) expect(tickBox(draft)).toBeChecked();
    expect(all).toBeChecked();
    expect(screen.getByText("3 selected")).toBeVisible();

    await user.click(tickBox(OTHER_DRAFT));
    expect(all).toHaveAttribute("aria-checked", "mixed");
    expect(screen.getByText("2 selected")).toBeVisible();
    await user.click(all);
    expect(all).toBeChecked();
    await user.click(all);
    for (const draft of DRAFTS) expect(tickBox(draft)).not.toBeChecked();
    expect(screen.queryByText(/selected$/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Dismiss selected…" })).toBeNull();

    // A Shift-click ticks the range from the row last ticked, and Escape clears.
    await user.click(tickBox(DRAFT));
    await user.keyboard("{Shift>}");
    await user.click(tickBox(THIRD_DRAFT));
    await user.keyboard("{/Shift}");
    for (const draft of DRAFTS) expect(tickBox(draft)).toBeChecked();
    act(() => (document.activeElement as HTMLElement).blur());
    await user.keyboard("{Escape}");
    for (const draft of DRAFTS) expect(tickBox(draft)).not.toBeChecked();
    expect(vi.mocked(dismissDrafts)).not.toHaveBeenCalled();
  });

  // Fails if a selection over the op's bound is sent (the server refuses the whole call),
  // if the control gives no reason, or if a selection at the bound cannot be dismissed.
  it("more than 200 selected drafts cannot be dismissed, and the control says why", async () => {
    const many: SuiteDraft[] = Array.from({ length: 201 }, (_, i) => {
      const id = `draft-${String(i).padStart(12, "0")}`;
      return { ...OTHER_DRAFT, case_id: id, case: { ...OTHER_DRAFT.case, case_id: id, prompt: `Question ${i}` } };
    });
    vi.mocked(dismissDrafts).mockResolvedValue({ dismissed: 200 });
    const user = userEvent.setup();
    await withDrafts(many);
    await user.click(screen.getByLabelText("Select all"));
    expect(screen.getByText("201 selected")).toBeVisible();
    const blocked = screen.getByText("Dismiss selected…").closest("button") as HTMLElement;
    expect(blocked).toHaveAttribute("aria-disabled", "true");
    expect(blocked).toHaveAccessibleDescription("Select at most 200 drafts.");
    await user.click(blocked);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(vi.mocked(dismissDrafts)).not.toHaveBeenCalled();

    await user.click(screen.getByLabelText(`Select ${many[200].case_id}`));
    expect(screen.getByText("200 selected")).toBeVisible();
    const ready = screen.getByText("Dismiss selected…").closest("button") as HTMLElement;
    expect(ready).not.toHaveAttribute("aria-disabled");
    await user.click(ready);
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Dismiss" }));
    await waitFor(() => expect(vi.mocked(dismissDrafts)).toHaveBeenCalledTimes(1));
    expect(vi.mocked(dismissDrafts).mock.calls[0][2]).toEqual(many.slice(0, 200).map((d) => d.case_id));
    expect(await screen.findByText("200 drafts dismissed.")).toBeInTheDocument();
  }, 120_000);

  // Fails if a draft the server skipped (added or dismissed elsewhere since the read)
  // stays listed as pending, or if the toast claims every draft named was dismissed.
  it("a dismissal that found fewer pending drafts says how many", async () => {
    vi.mocked(dismissDrafts).mockResolvedValue({ dismissed: 1 });
    const user = userEvent.setup();
    await withDrafts(DRAFTS);
    await user.click(tickBox(DRAFT));
    await user.click(tickBox(OTHER_DRAFT));
    await dismissSelected(user, "Dismiss 2 drafts?");
    expect(
      await screen.findByText("1 of 2 drafts dismissed. 1 had already been added or dismissed."),
    ).toBeInTheDocument();
    expect(screen.queryByText("2 drafts dismissed.")).toBeNull();
    expect(draftRow(DRAFT)).toBeNull();
    expect(draftRow(OTHER_DRAFT)).toBeNull();
    expect(draftRow(THIRD_DRAFT)).toBeInTheDocument();
  });

  // Fails if a refusal removes rows, clears the selection, says so only in a toast that
  // leaves, or stays on screen after a dismissal that went through.
  it("a refused dismissal says so in place, says nothing was dismissed and keeps the selection", async () => {
    vi.mocked(dismissDrafts).mockRejectedValueOnce(
      new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "admin role required" }),
    );
    const user = userEvent.setup();
    const { container } = await withDrafts(DRAFTS);
    await user.click(tickBox(DRAFT));
    await user.click(tickBox(OTHER_DRAFT));
    await dismissSelected(user, "Dismiss 2 drafts?");
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toMatch(/\S Nothing was dismissed\.$/);
    expect(tickBox(DRAFT)).toBeChecked();
    expect(tickBox(OTHER_DRAFT)).toBeChecked();
    expect(draftRow(DRAFT)).toBeInTheDocument();
    expect(draftRow(OTHER_DRAFT)).toBeInTheDocument();
    expect(screen.queryByText(/drafts? dismissed\./)).toBeNull();
    expect(await axeViolations(container)).toEqual([]);

    // The next dismissal clears the alert.
    vi.mocked(dismissDrafts).mockResolvedValue({ dismissed: 2 });
    await dismissSelected(user, "Dismiss 2 drafts?");
    expect(await screen.findByText("2 drafts dismissed.")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails if the page claims nothing was dismissed after a failure that may have been
  // recorded (the server runs a dismissal to its commit after the request is cut), or if
  // a second press cannot send the same drafts again.
  it("a dismissal whose answer was lost does not say nothing was dismissed", async () => {
    const lost: Array<[unknown, string]> = [
      [new TypeError("Failed to fetch"), LOST_CONNECTION],
      [new ApiError({ status: 500, code: "INTERNAL", message: "handler failed" }), MAY_HAVE_SAVED],
    ];
    for (const [failure, warning] of lost) {
      vi.mocked(dismissDrafts).mockReset();
      vi.mocked(dismissDrafts).mockRejectedValue(failure);
      const user = userEvent.setup();
      await withDrafts(DRAFTS);
      await user.click(tickBox(DRAFT));
      await user.click(tickBox(OTHER_DRAFT));
      await dismissSelected(user, "Dismiss 2 drafts?");
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(warning);
      expect(alert).not.toHaveTextContent("Nothing was dismissed.");
      expect(tickBox(DRAFT)).toBeChecked();

      await dismissSelected(user, "Dismiss 2 drafts?");
      await waitFor(() => expect(vi.mocked(dismissDrafts)).toHaveBeenCalledTimes(2));
      const [first, second] = vi.mocked(dismissDrafts).mock.calls;
      expect(second[2]).toEqual(first[2]);
      expect(second[2]).toEqual([DRAFT.case_id, OTHER_DRAFT.case_id]);
      cleanup();
    }
  });

  // Fails if a replica without the dismissal draws the server's bare 404, or the page
  // does not say that no draft was dismissed.
  it("a server without the dismissal says suites are not available", async () => {
    vi.mocked(dismissDrafts).mockRejectedValue(absent());
    const user = userEvent.setup();
    await withDrafts(DRAFTS);
    await user.click(screen.getByRole("button", { name: `Actions for ${DRAFT.case_id}` }));
    await user.click(await screen.findByRole("menuitem", { name: "Dismiss…" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: "Dismiss 1 draft?" })).getByRole("button", { name: "Dismiss" }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(`${NOT_SERVED} Nothing was dismissed.`);
    expect(draftRow(DRAFT)).toBeInTheDocument();
  });

  const OF_HANDBOOK = `${HOME}?suites_of=col-handbook`;
  const SAID = "Regression suites of Handbook.";
  const address = () => new URLSearchParams(window.location.search);
  const scopes = (calls: unknown[][]) => calls.map(([scope]) => (scope as { namespace: string }).namespace);

  // Fails if the page ignores the collection its address names and lists the picked
  // namespace's suites, does not say whose suites it shows, or names the picked namespace
  // beside them.
  it("a collection named in the address is what the page reads", async () => {
    at(OF_HANDBOOK);
    const { container } = page();
    await rowOf("finance");
    expect(vi.mocked(listSuites).mock.calls.map(([scope]) => scope)).toEqual([
      expect.objectContaining({ org: "acme", namespace: "col-handbook" }),
    ]);
    const said = await screen.findByText(SAID);
    expect(said.closest('[role="status"]')).not.toBeNull();
    expect(screen.queryByText("team")).toBeNull();
    expect(vi.mocked(listCollections).mock.calls.map(([org]) => org)).toEqual(["acme"]);
    expect(address().get("suites_of")).toBe("col-handbook");
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if the page waits for the title before it says what it reads, prints another
  // text than the address the page validated, or does not tell two collections of one
  // title apart.
  it("the collection is named by its address until its title is read", async () => {
    let listed: (page: { collections: CollectionEntry[]; next_cursor: null }) => void = () => {};
    vi.mocked(listCollections).mockReturnValueOnce(new Promise((resolve) => (listed = resolve)));
    at(OF_HANDBOOK);
    page();
    await rowOf("finance");
    expect(screen.getByText("Regression suites of col-handbook.")).toBeInTheDocument();
    const twin = { ...HANDBOOK, namespace: "col-handbook-2" };
    await act(async () => listed({ collections: [HANDBOOK, twin], next_cursor: null }));
    expect(await screen.findByText("Regression suites of Handbook (col-handbook).")).toBeInTheDocument();
    expect(screen.queryByText("Regression suites of col-handbook.")).toBeNull();
    cleanup();
    invalidateSharedCollections();

    // A collection the first page of the list does not hold keeps its address.
    vi.mocked(listCollections).mockResolvedValueOnce({ collections: [], next_cursor: null });
    page();
    await rowOf("finance");
    await waitFor(() => expect(listCollections).toHaveBeenCalledTimes(2));
    expect(screen.getByText("Regression suites of col-handbook.")).toBeInTheDocument();
  });

  // Fails if opening a suite, going back to the list or creating a suite drops the
  // collection from the address, or sends a call to the picked namespace.
  it("a row, the back link and New suite keep the collection", async () => {
    at(OF_HANDBOOK);
    const user = userEvent.setup();
    page();
    await user.click(within(await rowOf("finance")).getByRole("button", { name: "finance" }));
    await screen.findByRole("heading", { level: 1, name: "finance" });
    expect([address().get("suites_of"), address().get("suite")]).toEqual(["col-handbook", "finance"]);
    expect(scopes(vi.mocked(getSuite).mock.calls)).toEqual(["col-handbook"]);
    // The suite's page says whose suite it is, and names no namespace.
    expect(screen.getByText(SAID)).toBeInTheDocument();
    expect(screen.queryByText("team")).toBeNull();
    cleanup();

    // A page a link opened has no entry behind it: the back link builds the list's address.
    at(`${OF_HANDBOOK}&suite=finance`);
    page();
    await user.click(await screen.findByRole("button", { name: "Back to Regression suites" }));
    await rowOf("finance");
    expect([address().get("suites_of"), address().get("suite")]).toEqual(["col-handbook", null]);

    await user.click(screen.getByRole("button", { name: "New suite" }));
    const dialog = await screen.findByRole("dialog", { name: "New suite" });
    await fill(user, within(dialog).getByLabelText("Name"), "tax");
    await user.type(within(dialog).getByRole("textbox", { name: "Add a key prefix" }), "tax/{Enter}");
    await fill(user, within(dialog).getByLabelText("Case id"), "tax-rate");
    await fill(user, within(dialog).getByLabelText("Prompt"), "What is the tax rate?");
    await fill(user, within(dialog).getByLabelText("Expected behaviour or rubric"), "Twenty percent.");
    vi.mocked(publishSuite).mockResolvedValueOnce({ written: true, conflict: false, revision: 1 });
    await user.click(within(dialog).getByRole("button", { name: "Create suite" }));
    await waitFor(() => expect(address().get("suite")).toBe("tax"));
    expect(address().get("suites_of")).toBe("col-handbook");
    expect(scopes(vi.mocked(publishSuite).mock.calls)).toEqual(["col-handbook"]);
    expect(scopes(vi.mocked(listSuites).mock.calls)).toEqual(["col-handbook", "col-handbook"]);
    expect(scopes(vi.mocked(getSuite).mock.calls).every((namespace) => namespace === "col-handbook")).toBe(true);
  });

  // Fails if a link can make the page read a namespace the header did not pick, a person's
  // own collection or every namespace, or print the value it carried.
  it("a value that names no shared collection reads the picked namespace and leaves the address", async () => {
    for (const value of ["team2", "col-me-ann", "*"]) {
      at(`${HOME}?suites_of=${encodeURIComponent(value)}`);
      const { container } = page();
      await rowOf("finance");
      await waitFor(() => expect(address().get("suites_of")).toBeNull());
      expect(screen.getByText("team")).toBeInTheDocument();
      expect(container.textContent).not.toContain("Regression suites of");
      cleanup();
    }
    expect(scopes(vi.mocked(listSuites).mock.calls)).toEqual(["team", "team", "team"]);
    expect(listCollections).not.toHaveBeenCalled();
  });

  // Fails if the role on the picked namespace decides a collection's page: a viewer there
  // may administer the collection, and the dashboard's role read holds no role reached
  // through a parent or a group. The server's refusal is the page's error.
  it("a collection's page sends its read whatever the role on the picked namespace, and shows the server's refusal", async () => {
    seed("viewer");
    at(OF_HANDBOOK);
    page();
    await rowOf("finance");
    expect(scopes(vi.mocked(listSuites).mock.calls)).toEqual(["col-handbook"]);
    expect(screen.queryByText(/^Needs admin on /)).toBeNull();
    cleanup();

    const refused = () => new ApiError({ status: 403, code: "FORBIDDEN", message: "admin role required" });
    vi.mocked(listSuites).mockRejectedValueOnce(refused());
    page();
    expect(await screen.findByText("Couldn't load regression suites")).toBeInTheDocument();
    expect(screen.getByText(/^Not allowed:/)).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByText(/^Needs admin on /)).toBeNull();
    expect(screen.getByText(SAID)).toBeInTheDocument();
    cleanup();

    vi.mocked(getSuite).mockRejectedValueOnce(refused());
    at(`${OF_HANDBOOK}&suite=finance`);
    page();
    expect(await screen.findByText(/^Not allowed:/)).toBeInTheDocument();
    expect(scopes(vi.mocked(getSuite).mock.calls)).toEqual(["col-handbook"]);
    expect(screen.queryByText(/^Needs admin on /)).toBeNull();
    expect(screen.queryByRole("button", { name: /^Publish/ })).toBeNull();
  });

  // Fails if a past revision is read in the picked namespace, a choice in the Revision
  // select or Back to the current revision drops the collection, or a dismissal names the
  // picked namespace.
  it("a past revision and a dismissal of drafts go to the collection", async () => {
    vi.mocked(getSuiteAt).mockResolvedValue(PAST);
    vi.mocked(getSuite).mockResolvedValue({ ...DETAIL, drafts: [DRAFT] });
    const user = userEvent.setup();
    at(`${OF_HANDBOOK}&suite=finance`);
    page();
    await screen.findByRole("heading", { level: 1, name: "finance" });
    await chooseRevision(user, 2);
    expect(await screen.findByText(READ_ONLY)).toBeVisible();
    expect([address().get("suites_of"), address().get("suite"), address().get("revision")]).toEqual([
      "col-handbook",
      "finance",
      "2",
    ]);
    expect(scopes(vi.mocked(getSuiteAt).mock.calls)).toEqual(["col-handbook"]);
    expect(screen.getByText(SAID)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Back to the current revision" }));
    await screen.findByRole("table", { name: "Draft cases" });
    expect([address().get("suites_of"), address().get("suite"), address().get("revision")]).toEqual([
      "col-handbook",
      "finance",
      null,
    ]);
    expect(scopes(vi.mocked(getSuite).mock.calls).every((namespace) => namespace === "col-handbook")).toBe(true);

    await user.click(screen.getByRole("button", { name: `Actions for ${DRAFT.case_id}` }));
    await user.click(await screen.findByRole("menuitem", { name: "Dismiss…" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: "Dismiss 1 draft?" })).getByRole("button", { name: "Dismiss" }),
    );
    await waitFor(() => expect(vi.mocked(dismissDrafts)).toHaveBeenCalledTimes(1));
    expect(scopes(vi.mocked(dismissDrafts).mock.calls)).toEqual(["col-handbook"]);
  });

  // The evidence a case pins: a document at the revision and digest its publish stored.
  const PIN = {
    kind: "document_revision" as const,
    namespace: "",
    key: "docs/refunds.md",
    path: "",
    revision: "4",
    digest: "c".repeat(64),
  };
  const PINNED: SuiteDetail = {
    ...DETAIL,
    cases: DETAIL.cases.map((c) => (c.case_id === "refund-window" ? { ...c, pins: [PIN] } : c)),
    drifted: ["refund-window"],
  };

  // Fails if a drifted case is not marked or counted, if Pin current evidence is offered
  // on a case that did not drift, or if the publish it stages sends the stored revision
  // and digest instead of empty ones.
  it("marks a drifted case, and Pin current evidence publishes its pins at the current evidence", async () => {
    vi.mocked(getSuite).mockResolvedValue(PINNED);
    const user = userEvent.setup();
    at(`${HOME}?suite=finance`);
    page();
    await screen.findByRole("heading", { level: 1, name: "finance" });
    expect(within(caseRow("refund-window") as HTMLElement).getByText("Drifted")).toBeInTheDocument();
    expect(within(caseRow("plan-secrets") as HTMLElement).queryByText("Drifted")).toBeNull();
    expect(screen.getByText("1 drifted")).toBeInTheDocument();
    await chooseRemove(user, "plan-secrets");
    await user.click(screen.getByRole("button", { name: "Actions for plan-secrets" }));
    expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual(["Restore"]);
    await user.click(screen.getByRole("menuitem", { name: "Restore" }));

    await user.click(screen.getByRole("button", { name: "Actions for refund-window" }));
    await user.click(await screen.findByRole("menuitem", { name: "Pin current evidence" }));
    const dialog = await screen.findByRole("dialog", { name: "Publish finance?" });
    expect(
      within(within(dialog).getByRole("list", { name: "Evidence re-pinned" })).getByText("refund-window"),
    ).toBeInTheDocument();
    expect(await axeViolations(dialog)).toEqual([]);
    await user.click(within(dialog).getByRole("button", { name: "Publish" }));
    await waitFor(() => expect(vi.mocked(publishSuite)).toHaveBeenCalledTimes(1));
    const sent = vi.mocked(publishSuite).mock.calls[0][3];
    expect(sent.cases.find((c) => c.case_id === "refund-window")?.pins).toEqual([{ ...PIN, revision: "", digest: "" }]);
    // the other cases go back as they were served
    expect(sent.cases.filter((c) => c.case_id !== "refund-window")).toEqual(
      DETAIL.cases.filter((c) => c.case_id !== "refund-window"),
    );
  });

  // Fails if a re-pin of an item that is gone shows only the server's words, which name
  // the pin but not what clears the drift, or if the remedy is offered for another refusal.
  it("a re-pin refused because the pinned item is gone says to remove the case or its pin", async () => {
    vi.mocked(getSuite).mockResolvedValue(PINNED);
    const user = userEvent.setup();
    at(`${HOME}?suite=finance`);
    page();
    await screen.findByRole("heading", { level: 1, name: "finance" });
    vi.mocked(publishSuite).mockRejectedValueOnce(
      new ApiError({
        status: 422,
        code: "VALIDATION_FAILED",
        message: "case 'refund-window': `pins[0].key` names no document of this namespace",
        detail: { reason: "pin_not_found", field: "pins[0].key", case_id: "refund-window" },
      }),
    );
    await user.click(screen.getByRole("button", { name: "Actions for refund-window" }));
    await user.click(await screen.findByRole("menuitem", { name: "Pin current evidence" }));
    const dialog = await screen.findByRole("dialog", { name: "Publish finance?" });
    await user.click(within(dialog).getByRole("button", { name: "Publish" }));
    const refused = await screen.findByRole("alert");
    expect(refused).toHaveTextContent(
      "case 'refund-window': `pins[0].key` names no document of this namespace. A pinned item that is gone cannot be pinned again: remove the case, or remove its pin in the suite file and publish it with `loom suites publish`.",
    );

    vi.mocked(publishSuite).mockRejectedValueOnce(
      new ApiError({
        status: 422,
        code: "VALIDATION_FAILED",
        message: "case 'refund-window': `pins[0].revision` '4' is not the current revision '5'",
        detail: { reason: "pin_not_current", field: "pins[0].revision", case_id: "refund-window" },
      }),
    );
    await publishNow(user, "Publish (1)");
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("is not the current revision"));
    expect(screen.getByRole("alert")).not.toHaveTextContent("cannot be pinned again");
  });

  // Fails if a published case's dialog hides the evidence it pins, or a case with none
  // does not say how to pin some.
  it("the case dialog lists a published case's evidence, and says how to add some", async () => {
    vi.mocked(getSuite).mockResolvedValue(PINNED);
    const user = userEvent.setup();
    at(`${HOME}?suite=finance`);
    page();
    await user.click(await screen.findByRole("button", { name: "refund-window" }));
    const dialog = await screen.findByRole("dialog", { name: "Edit case refund-window" });
    const evidence = within(dialog).getByRole("list", { name: "Evidence" });
    expect(evidence).toHaveTextContent("Document");
    expect(evidence).toHaveTextContent("docs/refunds.md");
    expect(evidence).toHaveTextContent("4 cccccccccccc");
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await user.click(screen.getByRole("button", { name: "plan-secrets" }));
    const plain = await screen.findByRole("dialog", { name: "Edit case plan-secrets" });
    expect(
      within(plain).getByText(/^No evidence pinned\. Add `pins` to this case in the suite file/),
    ).toHaveTextContent(
      /^No evidence pinned\. Add `pins` to this case in the suite file and publish it with `loom suites publish`; see Regression suites, What a suite holds/,
    );
    expect(within(plain).getByRole("link", { name: /Regression suites, What a suite holds/ })).toHaveAttribute(
      "href",
      expect.stringMatching(/\/features\/regression-suites#what-a-suite-holds$/),
    );
    expect(await axeViolations(plain)).toEqual([]);
  });

  // Fails if a past revision does not mark a drifted case, or offers to pin it.
  it("a past revision marks a drifted case and offers no action", async () => {
    vi.mocked(getSuiteAt).mockResolvedValue({
      ...PAST,
      cases: PAST.cases.map((c) => (c.case_id === "refund-window" ? { ...c, pins: [PIN] } : c)),
      drifted: ["refund-window"],
    });
    const user = userEvent.setup();
    at(past(2));
    page();
    expect(await screen.findByText(READ_ONLY)).toBeVisible();
    expect(within(caseRow("refund-window") as HTMLElement).getByText("Drifted")).toBeInTheDocument();
    expect(screen.getByText("1 drifted")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Actions for/ })).toBeNull();
    await user.click(screen.getByRole("button", { name: "refund-window" }));
    expect(screen.getByRole("list", { name: "Evidence" })).toHaveTextContent("docs/refunds.md");
  });
});
