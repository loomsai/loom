import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getMemory, type MemoryDetail, type MyNamespaceEntry, type WhoAmI } from "../../api";
import { listCorrections, type CorrectionRow } from "../../api/corrections";
import { getKnowledge } from "../../api/knowledge";
import {
  addEvidence,
  getReport,
  listReports,
  updateReport,
  type ReportDetail,
  type ReportState,
} from "../../api/reports";
import { listSuites } from "../../api/suites";
import { toast } from "../../components/Toast";
import { ApiError } from "../../lib/errors";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { TARGET_ROW_UNSERVED, TARGET_UNREADABLE } from "../../lib/reportReasons";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { ReportDrawer } from "./ReportDrawer";
import { ReportsPanel } from "./Reports";

// The real module under the mocked calls: the forms read the op's bounds from it.
vi.mock("../../api/reports", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/reports")>()),
  listReports: vi.fn(),
  getReport: vi.fn(),
  submitReport: vi.fn(),
  updateReport: vi.fn(),
  addEvidence: vi.fn(),
}));
// The opened report lists its corrections: none, unless a case says otherwise.
vi.mock("../../api/corrections", () => ({ listCorrections: vi.fn() }));
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listMine: vi.fn(async () => []),
  getMemory: vi.fn(),
}));
vi.mock("../../api/knowledge", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/knowledge")>()),
  getKnowledge: vi.fn(),
}));
// The suite picker reads the namespace's suites: two, unless a case says otherwise.
vi.mock("../../api/suites", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/suites")>()),
  listSuites: vi.fn(),
}));
vi.mock("../../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
}));

// A case that types a reason and draws the dialog twice takes about 1 s alone, and several
// times that under a full parallel run on a loaded host: past the 5 s default.
vi.setConfig({ testTimeout: 15_000 });

const TAB = "/admin/review_queue?tab=reports";
const query = (key: string) => new URLSearchParams(window.location.search).get(key);
const SCOPE = { org: "acme", namespace: "team" };
const CHANGED_ELSEWHERE = "This report changed elsewhere. Check it and try again.";
const GONE_REASON = "The reason will not be shown while the item is gone.";
const BAD_ID = "An id is 1 to 128 letters, digits, '.', '_', ':' or '-'.";
const NEEDS_ADMIN = "Needs admin on team. An admin of it can grant that.";
const WRITING = "Wait for the change that is being made.";
const RUN_PREFIX = "Enter the id with or without the run: prefix.";
const GAP_PREFIX = "Enter the id with or without the gap: prefix.";
const REFLECTION_PREFIX = "Enter the id with or without the reflection: prefix.";
const DISMISS_LEAVES_OPEN = "A correction is open on this report. Dismissing the report does not close it.";
const RESOLVE_LEAVES_OPEN = "A correction is open on this report. Resolving the report does not close it.";
const SUITE_CASE = "Add a suite case…";
const MAINTAINER = [
  "Take",
  "Release",
  "Ask for evidence",
  "Resolve",
  "Dismiss",
  "Reopen",
  "Link a related report",
  SUITE_CASE,
];
/** The version `memory.get` serves for the reported row: newer than the reported one. */
const SERVED = "1765000600000000457";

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

const report = (id: string, over: Partial<ReportDetail> = {}): ReportDetail => ({
  report_id: id,
  version: 4,
  kind: "incorrect",
  state: "open",
  target_kind: "memory",
  target_key: "refund-window",
  target_version_text: "1765000000000000123",
  reporter: "ana@example.com",
  assignee: "",
  created_at: "2026-11-02T10:00:00Z",
  updated_at: "2026-11-03T10:00:00Z",
  target_changed: false,
  problem: "The window is 14 days.",
  target_readable: true,
  filed_by_me: false,
  target_agent: "support",
  target_user_id: "u-7",
  target_session_id: "s-1",
  ...over,
});

/** One correction opened on the report, as the list serves it. */
const correction = (over: Partial<CorrectionRow> = {}): CorrectionRow => ({
  correction_id: "cor-0123456789abcdef0123-01",
  state: "open",
  opened_by: "host@example.com",
  attempt: 1,
  opened_at: "2026-11-03T10:00:00Z",
  updated_at: "2026-11-03T11:00:00Z",
  ...over,
});
/** The reads of the report queue: `queue` those of the list behind the dialog, `names` those
 *  an opened report with related reports makes, of every state, for their names. */
const reads = () => {
  const calls = vi.mocked(listReports).mock.calls;
  return {
    queue: calls.filter(([, opts]) => opts.states.length > 0).length,
    names: calls.filter(([, opts]) => opts.states.length === 0).length,
  };
};
/** rep-2 where a link names it: by what it is about. */
const REP_2 = "Incorrect: refund-window";
/** rep-0, which the report queue does not list: the head of its id. */
const REP_0 = "Report rep-0";

/** The status region that says `text`, if one does. */
const statusLine = (dialog: HTMLElement, text: string) =>
  within(dialog)
    .queryAllByRole("status")
    .find((el) => el.textContent?.includes(text));

/** The reports the server holds, by id: a read answers one, and a test changes one to stand
 *  for a write, its own or another person's. */
let held: Record<string, ReportDetail>;
const refused = (status: number, code: string, message: string, detail: Record<string, unknown> = {}) =>
  new ApiError({ status, code, message, detail });

const onClose = vi.fn();
const onOpen = vi.fn();
const onChanged = vi.fn();
/** The dialog of rep-1 as the server holds it, read and drawn. */
async function open(over: Partial<ReportDetail> = {}): Promise<HTMLElement> {
  held["rep-1"] = report("rep-1", over);
  render(<ReportDrawer {...SCOPE} reportId="rep-1" onClose={onClose} onOpen={onOpen} onChanged={onChanged} />);
  const dialog = await screen.findByRole("dialog", { name: "Problem report" });
  await within(dialog).findByRole("group", { name: "Report actions" });
  return dialog;
}
const button = (dialog: HTMLElement, name: string) => within(dialog).getByRole("button", { name });
const offered = (dialog: HTMLElement) =>
  within(within(dialog).getByRole("group", { name: "Report actions" }))
    .getAllByRole("button")
    .map((b) => b.textContent);
const alertLine = (dialog: HTMLElement) => within(dialog).getByRole("alert");
type Written = { report_id: string; state: ReportState; version: number };
/** A write the test settles, or refuses, when it chooses. */
function pending() {
  let settle: (value: Written) => void = () => {};
  let refuse: (error: unknown) => void = () => {};
  const promise = new Promise<Written>((resolve, reject) => {
    settle = resolve;
    refuse = reject;
  });
  return { promise, settle, refuse };
}
type Pending = ReturnType<typeof pending>;
type ReportRead = Awaited<ReturnType<typeof getReport>>;
/** A read of a report the test settles, or refuses, when it chooses. */
function pendingRead() {
  let settle: (value: ReportRead) => void = () => {};
  let refuse: (error: unknown) => void = () => {};
  const promise = new Promise<ReportRead>((resolve, reject) => {
    settle = resolve;
    refuse = reject;
  });
  return { promise, settle, refuse };
}
type PendingRead = ReturnType<typeof pendingRead>;
const NOT_ALLOWED = () => refused(403, "AUTH_INSUFFICIENT", "knowledge.reports.update needs admin on team");
/** The Reports tab with rep-1 open from the address, its list and its dialog read, and the
 *  names of its related reports when it has some. */
async function openInTab(): Promise<HTMLElement> {
  window.history.replaceState(null, "", `${TAB}&report=rep-1`);
  render(<ReportsPanel />);
  const dialog = await screen.findByRole("dialog", { name: "Problem report" });
  await within(dialog).findByRole("group", { name: "Report actions" });
  const names = (held["rep-1"].related ?? []).length > 0 ? 1 : 0;
  await waitFor(() => expect(reads()).toEqual({ queue: 1, names }));
  return dialog;
}

beforeEach(() => {
  resetNamespaceRoleCache();
  for (const call of [listReports, getReport, updateReport, addEvidence, toast, getMemory, getKnowledge, listSuites])
    vi.mocked(call).mockReset();
  vi.mocked(listSuites).mockResolvedValue({
    suites: ["finance", "legacy-pricing"].map((suite) => ({
      suite,
      revision: 3,
      memory_keys: ["billing/refund-window"],
      memory_key_prefixes: [],
      case_counts: { expect: 1 },
      written_by: "human:olga",
      written_at: "2026-03-04T10:00:00.000Z",
    })),
  });
  vi.mocked(listCorrections).mockReset();
  vi.mocked(listCorrections).mockResolvedValue({ items: [] });
  // The row a report of these tests is about, as `memory.get` answers it.
  vi.mocked(getMemory).mockResolvedValue({
    found: true,
    version: Number(SERVED),
    version_text: SERVED,
    agent: "support",
    user_id: "u-7",
    session_id: "s-1",
  } as MemoryDetail);
  for (const spy of [onClose, onOpen, onChanged]) spy.mockReset();
  held = { "rep-1": report("rep-1"), "rep-2": report("rep-2", { problem: "The same, on another page." }) };
  vi.mocked(listReports).mockImplementation(async () => ({ reports: Object.values(held) }));
  vi.mocked(getReport).mockImplementation(async (_id, reportId) =>
    held[reportId] ? { found: true, report: { ...held[reportId] } } : { found: false },
  );
  vi.mocked(updateReport).mockImplementation(async (_id, reportId) => ({
    report_id: reportId,
    state: held[reportId].state,
    version: held[reportId].version,
  }));
  vi.mocked(addEvidence).mockImplementation(async (_id, reportId) => ({
    report_id: reportId,
    state: "open",
    version: held[reportId].version,
  }));
  window.history.replaceState(null, "", TAB);
  act(() => {
    useStore.setState({
      identity: { ...SCOPE, agent: "loom-ui" },
      whoami: person,
      myNamespaces: [member("admin")],
      inspectedMemoryKey: null,
    });
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, inspectedMemoryKey: null });
});

describe("acting on an opened report", () => {
  // Fails when `expected_version` is not sent or is not the version of the report on screen,
  // when the report or the list behind it is not read again, or when nothing says what happened.
  it("takes and releases with the version it read", async () => {
    const dialog = await open({ version: 7 });
    vi.mocked(updateReport).mockImplementationOnce(async () => {
      held["rep-1"] = { ...held["rep-1"], state: "taken", version: 8, assignee: "o@example.com" };
      return { report_id: "rep-1", state: "taken", version: 8 };
    });
    await userEvent.click(button(dialog, "Take"));
    await waitFor(() => expect(offered(dialog)).toContain("Release"));
    expect(vi.mocked(updateReport).mock.calls).toEqual([[SCOPE, "rep-1", { action: "take", expected_version: 7 }]]);
    expect(vi.mocked(toast).mock.calls).toEqual([["Taken", "ok"]]);
    expect(getReport).toHaveBeenCalledTimes(2);
    expect(onChanged).toHaveBeenCalledTimes(1);

    await userEvent.click(button(dialog, "Release"));
    await waitFor(() => expect(updateReport).toHaveBeenCalledTimes(2));
    expect(vi.mocked(updateReport).mock.calls[1]).toEqual([SCOPE, "rep-1", { action: "release", expected_version: 8 }]);
    await waitFor(() => expect(vi.mocked(toast).mock.calls[1]).toEqual(["Released", "ok"]));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(2));
  });

  // Fails when Take is offered on a taken report, Release on an open one, Reopen on an open
  // one, Dismiss or Resolve on a resolved or dismissed one, or when Resolve is missing from
  // an open, taken or waiting one.
  it.each<[ReportState, string[]]>([
    ["open", ["Take", "Ask for evidence", "Resolve", "Dismiss", "Link a related report", SUITE_CASE]],
    ["taken", ["Release", "Ask for evidence", "Resolve", "Dismiss", "Link a related report", SUITE_CASE]],
    ["needs_evidence", ["Take", "Ask for evidence", "Resolve", "Dismiss", "Link a related report", SUITE_CASE]],
    ["resolved", ["Reopen", "Link a related report", SUITE_CASE]],
    ["dismissed", ["Reopen", "Link a related report", SUITE_CASE]],
  ])("offers each state its own actions: %s", async (state, controls) => {
    expect(offered(await open({ state }))).toEqual(controls);
  });

  // Fails when a state this build has no rule for is offered Take, Release, Ask for
  // evidence, Resolve, Dismiss, Reopen or Add evidence, or loses the link the server allows
  // in any state or the start of a suite case, which is offered in every state and sends
  // nothing to the report.
  it("offers a state it does not know only the link and the suite case", async () => {
    const dialog = await open({ state: "escalated" as ReportState, filed_by_me: true });
    expect(offered(dialog)).toEqual(["Link a related report", SUITE_CASE]);
  });

  // Fails when one is sent with an empty or white-space reason, untrimmed, or without the
  // version, or when the form stays open after the write.
  it.each<[string, ReportState, string, string, string, string]>([
    ["Dismiss", "open", "Why is this dismissed?", "Dismiss report", "dismiss", "Dismissed"],
    ["Ask for evidence", "taken", "What evidence is needed?", "Send request", "request_evidence", "Evidence requested"],
    ["Reopen", "dismissed", "Why is this reopened?", "Reopen report", "reopen", "Reopened"],
  ])(
    "asks for a reason before it dismisses, asks for evidence or reopens: %s",
    async (control, state, label, send, action, done) => {
      const dialog = await open({ state });
      await userEvent.click(button(dialog, control));
      const field = within(dialog).getByRole("textbox", { name: label });
      expect(field).toHaveFocus();
      expect(field).toHaveAttribute("maxlength", "2000");
      expect(button(dialog, send)).toBeDisabled();
      await userEvent.type(field, "   ");
      expect(button(dialog, send)).toBeDisabled();
      await userEvent.click(button(dialog, send));
      expect(updateReport).not.toHaveBeenCalled();
      await userEvent.type(field, " The page already says so. ");
      await userEvent.click(button(dialog, send));
      await waitFor(() => expect(within(dialog).queryByRole("textbox", { name: label })).toBeNull());
      expect(vi.mocked(updateReport).mock.calls).toEqual([
        [SCOPE, "rep-1", { action, reason: "The page already says so.", expected_version: 4 }],
      ]);
      expect(vi.mocked(toast).mock.calls).toEqual([[done, "ok"]]);
    },
  );

  // Fails when the sentence is missing for `target_readable: false`, shown for a readable
  // target, or shown on a form that dismisses nothing.
  it("says the reason of a gone target will not be shown", async () => {
    const dialog = await open({ target_readable: false, target_changed: true });
    await userEvent.click(button(dialog, "Ask for evidence"));
    expect(within(dialog).queryByText(GONE_REASON)).toBeNull();
    await userEvent.click(button(dialog, "Dismiss"));
    expect(within(dialog).getByText(GONE_REASON)).toBeVisible();
    expect(within(dialog).getByRole("textbox", { name: "Why is this dismissed?" })).toHaveAccessibleDescription(
      GONE_REASON,
    );
    cleanup();
    const readable = await open();
    await userEvent.click(button(readable, "Dismiss"));
    expect(within(readable).getByRole("textbox", { name: "Why is this dismissed?" })).toBeVisible();
    expect(within(readable).queryByText(GONE_REASON)).toBeNull();
  });

  // Fails when the call's `related` holds more than the new id, when the dialog's list of
  // links loses an earlier one, or when pressing the link does not set `report=<id>`.
  it("links a report by its id and opens it", async () => {
    held["rep-1"] = report("rep-1", { related: ["rep-0"] });
    vi.mocked(updateReport).mockImplementationOnce(async () => {
      held["rep-1"] = { ...held["rep-1"], related: ["rep-0", "rep-2"], version: 5 };
      return { report_id: "rep-1", state: "open", version: 5 };
    });
    window.history.replaceState(null, "", `${TAB}&report=rep-1`);
    render(<ReportsPanel />);
    const dialog = await screen.findByRole("dialog", { name: "Problem report" });
    await within(dialog).findByRole("button", { name: REP_0 });
    await waitFor(() => expect(reads()).toEqual({ queue: 1, names: 1 }));
    await userEvent.click(button(dialog, "Link a related report"));
    const field = within(dialog).getByRole("textbox", { name: "Report id" });
    expect(field).toHaveFocus();
    expect(field).toHaveAttribute("maxlength", "64");
    expect(button(dialog, "Link report")).toBeDisabled();
    await userEvent.type(field, " rep-2 ");
    await userEvent.click(button(dialog, "Link report"));
    expect(await within(dialog).findByRole("button", { name: REP_2 })).toBeVisible();
    expect(button(dialog, REP_0)).toBeVisible();
    expect(vi.mocked(updateReport).mock.calls).toEqual([[SCOPE, "rep-1", { related: ["rep-2"], expected_version: 4 }]]);
    expect(vi.mocked(toast).mock.calls).toEqual([["Linked", "ok"]]);
    expect(within(dialog).queryByRole("textbox", { name: "Report id" })).toBeNull();
    // The list behind the dialog is read again once; the names read when the report opened
    // name the report linked since.
    await waitFor(() => expect(reads()).toEqual({ queue: 2, names: 1 }));

    await userEvent.click(button(dialog, REP_2));
    expect(await screen.findByText("The same, on another page.")).toBeVisible();
    expect(query("report")).toBe("rep-2");
    // rep-2 has no related report: nothing more is read for names.
    expect(reads()).toEqual({ queue: 2, names: 1 });
  });

  // Fails when the form closes or loses its text, the links on screen change, or the refusal
  // is not in the server's words.
  it("shows a link that was refused", async () => {
    const dialog = await open({ related: ["rep-0"] });
    vi.mocked(updateReport).mockRejectedValueOnce(
      refused(422, "VALIDATION_FAILED", "related report 'rep-9' was not found"),
    );
    await userEvent.click(button(dialog, "Link a related report"));
    await userEvent.type(within(dialog).getByRole("textbox", { name: "Report id" }), "rep-9");
    await userEvent.click(button(dialog, "Link report"));
    await waitFor(() =>
      expect(alertLine(dialog)).toHaveTextContent("Couldn't link the report: related report 'rep-9' was not found."),
    );
    expect(within(dialog).getByRole("textbox", { name: "Report id" })).toHaveValue("rep-9");
    expect(button(dialog, REP_0)).toBeVisible();
    expect(within(dialog).queryByRole("button", { name: "rep-9" })).toBeNull();
    // The report on screen is the one read before: nothing changed, so nothing is read again.
    expect(getReport).toHaveBeenCalledTimes(1);
    expect(toast).not.toHaveBeenCalled();
    expect(onChanged).not.toHaveBeenCalled();
  });

  // Fails when the control depends on anything but `filed_by_me` and the state: a name that
  // matches the caller's, an administrator's role, a report that is resolved or dismissed,
  // or an open report the reporter is not offered it on.
  it.each<[string, Partial<ReportDetail>, boolean]>([
    ["the reporter of a report that waits for evidence", { state: "needs_evidence", filed_by_me: true }, true],
    ["another person's report that waits", { state: "needs_evidence", filed_by_me: false }, false],
    [
      "a report named as the caller's that the server does not",
      { state: "needs_evidence", reporter: "o@example.com" },
      false,
    ],
    ["a server that does not say", { state: "needs_evidence", filed_by_me: undefined }, false],
    ["the reporter's open report", { state: "open", filed_by_me: true }, true],
    ["the reporter's taken report", { state: "taken", filed_by_me: true }, true],
    ["an open report the server does not say the caller filed", { state: "open", filed_by_me: undefined }, false],
    ["the reporter's resolved report", { state: "resolved", filed_by_me: true }, false],
    ["the reporter's dismissed report", { state: "dismissed", filed_by_me: true }, false],
  ])("offers Add evidence to the reporter only: %s", async (_case, over, shown) => {
    const dialog = await open(over);
    expect(within(dialog).queryAllByRole("button", { name: "Add evidence" })).toHaveLength(shown ? 1 : 0);
  });

  // Fails when anything but `run:<id>` is sent, when a pasted `run:<id>` is sent as
  // `run:run:<id>`, when an id the server would refuse is sent, or when an update is sent.
  it("builds a run reference from a run id", async () => {
    act(() => useStore.setState({ myNamespaces: [member("writer")] }));
    const dialog = await open({ state: "needs_evidence", filed_by_me: true });
    await userEvent.click(button(dialog, "Add evidence"));
    const field = within(dialog).getByRole("textbox", { name: "Run id" });
    expect(field).toHaveFocus();
    // Fails when the field does not say that a pasted prefix is taken off.
    expect(field).toHaveAccessibleDescription(RUN_PREFIX);
    expect(button(dialog, "Send evidence")).toBeDisabled();
    await userEvent.type(field, "run 7");
    await userEvent.click(button(dialog, "Send evidence"));
    expect(within(dialog).getByText(BAD_ID)).toBeVisible();
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(field).toHaveAccessibleDescription(`${BAD_ID} ${RUN_PREFIX}`);
    expect(addEvidence).not.toHaveBeenCalled();

    await userEvent.clear(field);
    expect(within(dialog).queryByText(BAD_ID)).toBeNull();
    await userEvent.type(field, " run:r-7.a ");
    await userEvent.click(button(dialog, "Send evidence"));
    await waitFor(() => expect(vi.mocked(toast).mock.calls).toEqual([["Evidence added", "ok"]]));
    expect(vi.mocked(addEvidence).mock.calls).toEqual([[SCOPE, "rep-1", ["run:r-7.a"]]]);
    expect(updateReport).not.toHaveBeenCalled();
    expect(within(dialog).queryByRole("textbox", { name: "Run id" })).toBeNull();
    expect(getReport).toHaveBeenCalledTimes(2);
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  // Fails when a caller below administrator is offered the choice, when an administrator is
  // not, or when the gap id is sent under `run:` or with its prefix twice.
  it("offers a gap reference only to an administrator", async () => {
    act(() => useStore.setState({ myNamespaces: [member("writer")] }));
    const reporter = await open({ state: "needs_evidence", filed_by_me: true });
    await userEvent.click(button(reporter, "Add evidence"));
    expect(within(reporter).queryByRole("radiogroup")).toBeNull();
    expect(within(reporter).queryByRole("textbox", { name: "Gap id" })).toBeNull();
    cleanup();

    act(() => useStore.setState({ myNamespaces: [member("admin")] }));
    const dialog = await open({ state: "needs_evidence", filed_by_me: true });
    await userEvent.click(button(dialog, "Add evidence"));
    const kinds = within(dialog).getByRole("radiogroup", { name: "Reference" });
    expect(within(kinds).getByRole("radio", { name: "Run" })).toBeChecked();
    await userEvent.click(within(kinds).getByRole("radio", { name: "Knowledge gap" }));
    expect(within(dialog).queryByRole("textbox", { name: "Run id" })).toBeNull();
    expect(within(dialog).getByRole("textbox", { name: "Gap id" })).toHaveAccessibleDescription(GAP_PREFIX);
    await userEvent.type(within(dialog).getByRole("textbox", { name: "Gap id" }), "gap:g-12");
    await userEvent.click(button(dialog, "Send evidence"));
    await waitFor(() => expect(vi.mocked(addEvidence).mock.calls).toEqual([[SCOPE, "rep-1", ["gap:g-12"]]]));
  });

  // Fails when an administrator is not offered the reflection kind, when its field keeps
  // another kind's label or hint, or when the id is sent under another prefix or with its
  // prefix twice.
  it("offers a reflection reference to an administrator", async () => {
    const dialog = await open({ state: "open", filed_by_me: true });
    await userEvent.click(button(dialog, "Add evidence"));
    const kinds = within(dialog).getByRole("radiogroup", { name: "Reference" });
    expect(within(kinds).getAllByRole("radio")).toHaveLength(3);
    await userEvent.click(within(kinds).getByRole("radio", { name: "Reflection" }));
    expect(within(dialog).queryByRole("textbox", { name: "Run id" })).toBeNull();
    const field = within(dialog).getByRole("textbox", { name: "Reflection id" });
    expect(field).toHaveAccessibleDescription(REFLECTION_PREFIX);
    await userEvent.type(field, "reflection:r-7");
    await userEvent.click(button(dialog, "Send evidence"));
    await waitFor(() => expect(vi.mocked(addEvidence).mock.calls).toEqual([[SCOPE, "rep-1", ["reflection:r-7"]]]));
  });

  // Fails when the dismiss form or the resolve dialog does not say that an open correction
  // stays open, says it as an alert, or says it of a correction that is not open, of a read
  // that failed or of a report with none.
  it("warns in the dismiss form and the resolve dialog while a correction is open", async () => {
    vi.mocked(listCorrections).mockResolvedValue({ items: [correction()] });
    const dialog = await open();
    await within(dialog).findByRole("link", { name: "Correction · Open" });
    await userEvent.click(button(dialog, "Dismiss"));
    expect(statusLine(dialog, DISMISS_LEAVES_OPEN)).toBeVisible();
    expect(within(dialog).queryByRole("alert")).toBeNull();
    await userEvent.click(button(dialog, "Resolve"));
    const resolve = await screen.findByRole("dialog", { name: "Resolve this report" });
    expect(statusLine(resolve, RESOLVE_LEAVES_OPEN)).toBeVisible();
    expect(within(resolve).queryByRole("alert")).toBeNull();
    cleanup();

    const quiet: [() => void, string][] = [
      [
        () =>
          vi.mocked(listCorrections).mockResolvedValue({
            items: [correction({ state: "closed", result: "awaiting_review", plan_state: "awaiting_review" })],
          }),
        "Correction · Plan ready, Awaiting review",
      ],
      [
        () => vi.mocked(listCorrections).mockRejectedValue(refused(503, "BACKEND_UNAVAILABLE", "the store is down")),
        "The corrections could not be read.",
      ],
      [() => vi.mocked(listCorrections).mockResolvedValue({ items: [] }), "No correction was opened on this report."],
    ];
    for (const [answer, words] of quiet) {
      answer();
      const report = await open();
      await within(report).findByText(words);
      await userEvent.click(button(report, "Dismiss"));
      expect(within(report).getByRole("textbox", { name: "Why is this dismissed?" })).toBeVisible();
      expect(within(report).queryByText(DISMISS_LEAVES_OPEN)).toBeNull();
      await userEvent.click(button(report, "Resolve"));
      const over = await screen.findByRole("dialog", { name: "Resolve this report" });
      expect(within(over).queryByText(RESOLVE_LEAVES_OPEN)).toBeNull();
      cleanup();
    }
  });

  // Fails when the controls are hidden from a caller below administrator, can be pressed,
  // or do not say the role they take; or when the reporter's own control is missing from
  // an open report they filed, or unavailable at writer.
  it("shows the maintainer controls as unavailable below administrator", async () => {
    act(() => useStore.setState({ myNamespaces: [member("writer")] }));
    const dialog = await open({ state: "open", filed_by_me: true });
    expect(offered(dialog)).toEqual([
      "Take",
      "Ask for evidence",
      "Resolve",
      "Dismiss",
      "Link a related report",
      SUITE_CASE,
      "Add evidence",
    ]);
    for (const name of offered(dialog).slice(0, 6)) {
      const control = button(dialog, name ?? "");
      expect(control).toHaveAttribute("aria-disabled", "true");
      expect(control).toHaveAccessibleDescription(NEEDS_ADMIN);
      await userEvent.click(control);
    }
    expect(updateReport).not.toHaveBeenCalled();
    expect(within(dialog).queryByRole("textbox")).toBeNull();
    // Resolve opened no dialog, and read nothing of the item; the suite case opened no
    // picker, and read no suite.
    expect(screen.getAllByRole("dialog")).toEqual([dialog]);
    expect(getMemory).not.toHaveBeenCalled();
    expect(listSuites).not.toHaveBeenCalled();
    // The reporter's own control is theirs at writer, on a report that is still open.
    expect(within(dialog).getByRole("button", { name: "Add evidence" })).not.toHaveAttribute("aria-disabled");
    cleanup();

    // The reporter's own control is theirs at writer, beside the maintainer's they cannot use.
    const waiting = await open({ state: "needs_evidence", filed_by_me: true });
    expect(button(waiting, "Add evidence")).not.toHaveAttribute("aria-disabled");
    expect(button(waiting, "Dismiss")).toHaveAttribute("aria-disabled", "true");
    cleanup();

    // A reporter whose role fell below writer keeps the control in view, unavailable.
    act(() => useStore.setState({ myNamespaces: [member("viewer")] }));
    const viewer = await open({ state: "needs_evidence", filed_by_me: true });
    expect(button(viewer, "Add evidence")).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(button(viewer, "Add evidence"));
    expect(within(viewer).queryByRole("textbox")).toBeNull();
    for (const name of MAINTAINER)
      for (const control of within(viewer).queryAllByRole("button", { name }))
        expect(control).toHaveAttribute("aria-disabled", "true");
  });

  // Fails when the action sends anything to the report, reads it again or says a toast,
  // when its picker reads another namespace's suites, or when closing the picker leaves the
  // keyboard on nothing.
  it("Add a suite case opens the picker, and Cancel returns the focus to it", async () => {
    const dialog = await open({ state: "resolved" });
    const control = button(dialog, SUITE_CASE);
    expect(control).toHaveAttribute("aria-haspopup", "dialog");
    expect(control).not.toHaveAttribute("aria-disabled");
    await userEvent.click(control);
    // The picker is its own chunk: it is drawn once it has loaded.
    const picker = await screen.findByRole("dialog", { name: "Add a suite case" });
    await waitFor(() => expect(within(picker).getByLabelText("Suite")).toHaveTextContent("finance"));
    expect(vi.mocked(listSuites).mock.calls).toEqual([[SCOPE, { signal: expect.any(AbortSignal) }]]);

    await userEvent.click(within(picker).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Add a suite case" })).toBeNull());
    await waitFor(() => expect(button(dialog, SUITE_CASE)).toHaveFocus());
    // Nothing was sent to the report, and it was not read again.
    expect(updateReport).not.toHaveBeenCalled();
    expect(addEvidence).not.toHaveBeenCalled();
    expect(getReport).toHaveBeenCalledTimes(1);
    expect(toast).not.toHaveBeenCalled();
    expect(within(dialog).queryByRole("alert")).toBeNull();
  });

  // Fails when a form's field has no name, its hint or error is not tied to it, or the row
  // of controls has a control axe cannot name.
  it("has no accessibility violation with a form open", async () => {
    vi.mocked(listCorrections).mockResolvedValue({ items: [correction()] });
    const dialog = await open({ state: "needs_evidence", filed_by_me: true, target_readable: false });
    await within(dialog).findByRole("link", { name: "Correction · Open" });
    await userEvent.click(button(dialog, "Dismiss"));
    // The notice of the open correction stands over the form's field.
    expect(statusLine(dialog, DISMISS_LEAVES_OPEN)).toBeVisible();
    expect(await axeViolations(dialog)).toEqual([]);
    await userEvent.click(button(dialog, "Add evidence"));
    await userEvent.type(within(dialog).getByRole("textbox", { name: "Run id" }), "not an id");
    await userEvent.click(button(dialog, "Send evidence"));
    expect(within(dialog).getByText(BAD_ID)).toBeVisible();
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails when one form does not replace another, when Cancel leaves the form or its text,
  // or when the keyboard is left on nothing after a form closes or a control leaves.
  it("holds one form at a time and returns the focus", async () => {
    const dialog = await open();
    await userEvent.click(button(dialog, "Dismiss"));
    await userEvent.type(within(dialog).getByRole("textbox", { name: "Why is this dismissed?" }), "Not a problem.");
    expect(button(dialog, "Dismiss")).toHaveAttribute("aria-expanded", "true");
    await userEvent.click(button(dialog, "Link a related report"));
    expect(within(dialog).getAllByRole("textbox")).toHaveLength(1);
    expect(within(dialog).getByRole("textbox", { name: "Report id" })).toHaveValue("");
    expect(button(dialog, "Dismiss")).toHaveAttribute("aria-expanded", "false");
    await userEvent.click(button(dialog, "Cancel"));
    expect(within(dialog).queryByRole("textbox")).toBeNull();
    expect(button(dialog, "Link a related report")).toHaveFocus();
    await userEvent.click(button(dialog, "Dismiss"));
    expect(within(dialog).getByRole("textbox", { name: "Why is this dismissed?" })).toHaveValue("");

    // A sent form hands the focus to its control; a control that leaves, to the row.
    vi.mocked(updateReport).mockImplementationOnce(async () => {
      held["rep-1"] = { ...held["rep-1"], state: "dismissed", version: 5 };
      return { report_id: "rep-1", state: "dismissed", version: 5 };
    });
    await userEvent.type(within(dialog).getByRole("textbox", { name: "Why is this dismissed?" }), "Not a problem.");
    await userEvent.click(button(dialog, "Dismiss report"));
    await waitFor(() => expect(offered(dialog)).toEqual(["Reopen", "Link a related report", SUITE_CASE]));
    expect(within(dialog).getByRole("group", { name: "Report actions" })).toHaveFocus();
  });

  // Fails when the form open beside a running Take can be sent or cancelled, when its
  // buttons take no focus or give no reason meanwhile, or when it closes or loses its text
  // once the report is taken, which still offers Dismiss.
  it("locks and keeps the form that is open while another write runs", async () => {
    const dialog = await open();
    await userEvent.click(button(dialog, "Dismiss"));
    const label = { name: "Why is this dismissed?" };
    await userEvent.type(within(dialog).getByRole("textbox", label), "Not a problem.");
    const write = pending();
    vi.mocked(updateReport).mockImplementationOnce(() => write.promise);
    await userEvent.click(button(dialog, "Take"));
    expect(button(dialog, "Take")).toHaveAttribute("aria-busy", "true");
    for (const name of ["Dismiss report", "Cancel"]) {
      const control = button(dialog, name);
      expect(control).toHaveAttribute("aria-disabled", "true");
      expect(control).not.toBeDisabled();
      expect(control).toHaveAccessibleDescription(WRITING);
      await userEvent.click(control);
      expect(control).toHaveFocus();
    }
    expect(button(dialog, "Dismiss report")).not.toHaveAttribute("aria-busy");
    expect(updateReport).toHaveBeenCalledTimes(1);
    expect(within(dialog).getByRole("textbox", label)).toHaveValue("Not a problem.");

    held["rep-1"] = { ...held["rep-1"], state: "taken", version: 5 };
    await act(async () => write.settle({ report_id: "rep-1", state: "taken", version: 5 }));
    await waitFor(() => expect(offered(dialog)).toContain("Release"));
    expect(within(dialog).getByRole("textbox", label)).toHaveValue("Not a problem.");
    for (const name of ["Dismiss report", "Cancel"]) expect(button(dialog, name)).not.toHaveAttribute("aria-disabled");
    // The form that was kept names the version read after Take.
    await userEvent.click(button(dialog, "Dismiss report"));
    await waitFor(() => expect(updateReport).toHaveBeenCalledTimes(2));
    expect(vi.mocked(updateReport).mock.calls[1][2]).toEqual({
      action: "dismiss",
      reason: "Not a problem.",
      expected_version: 5,
    });
  });

  // Fails when Cancel cannot be focused, gives no reason or closes the form while the
  // form's own write runs.
  it("keeps Cancel in reach with its reason while its form is sent", async () => {
    const dialog = await open();
    await userEvent.click(button(dialog, "Dismiss"));
    await userEvent.type(within(dialog).getByRole("textbox", { name: "Why is this dismissed?" }), "Not a problem.");
    const write = pending();
    vi.mocked(updateReport).mockImplementationOnce(() => write.promise);
    await userEvent.click(button(dialog, "Dismiss report"));
    expect(button(dialog, "Dismiss report")).toHaveAttribute("aria-busy", "true");
    const cancel = button(dialog, "Cancel");
    expect(cancel).not.toBeDisabled();
    expect(cancel).toHaveAttribute("aria-disabled", "true");
    expect(cancel).toHaveAccessibleDescription(WRITING);
    await userEvent.click(cancel);
    expect(cancel).toHaveFocus();
    expect(within(dialog).getByRole("textbox", { name: "Why is this dismissed?" })).toHaveValue("Not a problem.");
    await act(async () => write.refuse(NOT_ALLOWED()));
    await waitFor(() => expect(button(dialog, "Cancel")).not.toHaveAttribute("aria-disabled"));
    expect(alertLine(dialog)).toHaveTextContent("Couldn't dismiss this report: Your role doesn't allow this");
  });

  // Fails when a second press of a button whose write is running sends a second write, or
  // when another control can start one meanwhile.
  it("sends one write when a button is pressed twice", async () => {
    const dialog = await open();
    const write = pending();
    vi.mocked(updateReport).mockImplementationOnce(() => write.promise);
    const take = button(dialog, "Take");
    await userEvent.dblClick(take);
    await userEvent.click(take);
    expect(updateReport).toHaveBeenCalledTimes(1);
    expect(take).toHaveAttribute("aria-busy", "true");
    for (const name of ["Ask for evidence", "Resolve", "Dismiss", "Link a related report", SUITE_CASE]) {
      expect(button(dialog, name)).toHaveAttribute("aria-disabled", "true");
      await userEvent.click(button(dialog, name));
    }
    expect(within(dialog).queryByRole("textbox")).toBeNull();
    // Neither Resolve nor the suite case opened its dialog over a running write.
    expect(screen.getAllByRole("dialog")).toEqual([dialog]);
    expect(listSuites).not.toHaveBeenCalled();
    held["rep-1"] = { ...held["rep-1"], state: "taken", version: 5 };
    await act(async () => write.settle({ report_id: "rep-1", state: "taken", version: 5 }));
    await waitFor(() => expect(offered(dialog)).toContain("Release"));
    expect(updateReport).toHaveBeenCalledTimes(1);
    expect(vi.mocked(toast).mock.calls).toEqual([["Taken", "ok"]]);
  });

  // Fails when the report is not read again, when anything is resent, when the line is
  // missing, or when another person's change is written over.
  it("reloads a report that changed elsewhere", async () => {
    const dialog = await open();
    vi.mocked(updateReport).mockImplementation(async () => {
      // Another administrator took the report first.
      held["rep-1"] = { ...held["rep-1"], state: "taken", version: 5, assignee: "eve@example.com" };
      throw refused(409, "PRECONDITION_FAILED", "report 'rep-1' is at version 5, not 4");
    });
    await userEvent.click(button(dialog, "Dismiss"));
    await userEvent.type(within(dialog).getByRole("textbox", { name: "Why is this dismissed?" }), "Not a problem.");
    await userEvent.click(button(dialog, "Dismiss report"));
    await waitFor(() => expect(offered(dialog)).toContain("Release"));
    expect(alertLine(dialog)).toHaveTextContent(CHANGED_ELSEWHERE);
    expect(alertLine(dialog)).not.toHaveTextContent("version 5");
    // The sentence stands alone: it refuses nothing that was typed.
    expect(alertLine(dialog)).not.toHaveTextContent("Couldn't");
    expect(within(dialog).getByText("eve@example.com")).toBeVisible();
    expect(getReport).toHaveBeenCalledTimes(2);
    expect(updateReport).toHaveBeenCalledTimes(1);
    expect(toast).not.toHaveBeenCalled();
    // What lists the report is as out of date as the dialog was.
    expect(onChanged).toHaveBeenCalledTimes(1);
    // A taken report can still be dismissed: the form keeps what was typed.
    expect(within(dialog).getByRole("textbox", { name: "Why is this dismissed?" })).toHaveValue("Not a problem.");
    // The next press names the version read after the conflict.
    vi.mocked(updateReport).mockImplementation(async () => ({ report_id: "rep-1", state: "dismissed", version: 6 }));
    await userEvent.click(button(dialog, "Dismiss report"));
    await waitFor(() => expect(updateReport).toHaveBeenCalledTimes(2));
    expect(vi.mocked(updateReport).mock.calls[1][2]).toEqual({
      action: "dismiss",
      reason: "Not a problem.",
      expected_version: 5,
    });
  });

  // Fails when a form whose action the changed report no longer offers stays open, or comes
  // back with its old text once the action is offered again.
  it("closes the form of an action the changed report does not offer", async () => {
    const dialog = await open();
    vi.mocked(updateReport).mockImplementationOnce(async () => {
      held["rep-1"] = { ...held["rep-1"], state: "dismissed", version: 5, reason: "Already fixed." };
      throw refused(409, "PRECONDITION_FAILED", "report 'rep-1' is at version 5, not 4");
    });
    await userEvent.click(button(dialog, "Ask for evidence"));
    await userEvent.type(within(dialog).getByRole("textbox", { name: "What evidence is needed?" }), "Which run?");
    await userEvent.click(button(dialog, "Send request"));
    await waitFor(() => expect(offered(dialog)).toEqual(["Reopen", "Link a related report", SUITE_CASE]));
    expect(alertLine(dialog)).toHaveTextContent(CHANGED_ELSEWHERE);
    expect(within(dialog).queryByRole("textbox")).toBeNull();
    expect(updateReport).toHaveBeenCalledTimes(1);

    vi.mocked(updateReport).mockImplementationOnce(async () => {
      held["rep-1"] = { ...held["rep-1"], state: "open", version: 6, reason: "Still wrong." };
      return { report_id: "rep-1", state: "open", version: 6 };
    });
    await userEvent.click(button(dialog, "Reopen"));
    await userEvent.type(within(dialog).getByRole("textbox", { name: "Why is this reopened?" }), "Still wrong.");
    await userEvent.click(button(dialog, "Reopen report"));
    await waitFor(() => expect(offered(dialog)).toContain("Ask for evidence"));
    expect(within(dialog).queryByRole("textbox")).toBeNull();
    expect(within(dialog).queryByRole("alert")).toBeNull();
  });

  // Fails when the dialog or the form closes, the typed reason is lost, the call is repeated
  // without a press, the server's words or its wait are missing, or the report is read again
  // and a press after it would write over a change nobody was shown.
  it.each<[string, ApiError, string[]]>([
    [
      "503 OVERLOADED",
      refused(503, "OVERLOADED", "another change to this report is running; retry", {
        category: "capacity",
        retryable: true,
        retry_after_s: 1,
      }),
      ["Loom is busy right now", "another change to this report is running; retry"],
    ],
    [
      "503 OVERLOADED during a rollout",
      refused(503, "OVERLOADED", "not every replica serves knowledge reports yet", {
        category: "capacity",
        retryable: true,
        retry_after_s: 30,
      }),
      ["not every replica serves knowledge reports yet", "Try again in 30 s."],
    ],
    [
      "409 ERASURE_RUNNING",
      refused(409, "ERASURE_RUNNING", "an erasure reaching this record is running; retry after it"),
      ["an erasure reaching this record is running; retry after it"],
    ],
    [
      "a refusal that waiting does not change, 403",
      refused(403, "AUTH_INSUFFICIENT", "knowledge.reports.update needs admin on team"),
      ["Your role doesn't allow this", "knowledge.reports.update needs admin on team"],
    ],
  ])("keeps the drawer open on a retry-later answer: %s", async (_case, error, words) => {
    const dialog = await open();
    vi.mocked(updateReport).mockRejectedValue(error);
    await userEvent.click(button(dialog, "Dismiss"));
    const field = within(dialog).getByRole("textbox", { name: "Why is this dismissed?" });
    await userEvent.type(field, "Not a problem.");
    await userEvent.click(button(dialog, "Dismiss report"));
    await waitFor(() => expect(alertLine(dialog)).toHaveTextContent(words[0]));
    for (const text of words) expect(alertLine(dialog)).toHaveTextContent(text);
    expect(alertLine(dialog)).toHaveTextContent(/^Couldn't dismiss this report: /);
    expect(screen.getByRole("dialog", { name: "Problem report" })).toBe(dialog);
    expect(field).toHaveValue("Not a problem.");
    expect(button(dialog, "Dismiss report")).not.toHaveAttribute("aria-busy");
    expect(updateReport).toHaveBeenCalledTimes(1);
    expect(getReport).toHaveBeenCalledTimes(1);
    expect(onClose).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    // The person's next press is the only retry, and a new write clears the old line.
    const again = pending();
    vi.mocked(updateReport).mockImplementation(() => again.promise);
    await userEvent.click(button(dialog, "Dismiss report"));
    expect(updateReport).toHaveBeenCalledTimes(2);
    expect(within(dialog).queryByRole("alert")).toBeNull();
  });

  // Fails when a report that went away under a write leaves the dialog open on it, or the
  // tab does not say that it is gone.
  it("shows that a report is gone after a write that did not find it", async () => {
    const dialog = await openInTab();
    vi.mocked(updateReport).mockImplementationOnce(async () => {
      delete held["rep-1"];
      throw refused(404, "RESOURCE_NOT_FOUND", "report 'rep-1' was not found");
    });
    await userEvent.click(button(dialog, "Take"));
    expect(await screen.findByText("This report does not exist, or it is not yours.")).toBeVisible();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(updateReport).toHaveBeenCalledTimes(1);
    expect(toast).not.toHaveBeenCalled();
    // The list still held the report: it is read again once.
    await waitFor(() => expect(reads()).toEqual({ queue: 2, names: 0 }));
  });

  // Fails when the list behind the dialog keeps what it showed before another person's
  // change was found.
  it("reads the list again after a report changed elsewhere", async () => {
    const dialog = await openInTab();
    vi.mocked(updateReport).mockImplementationOnce(async () => {
      held["rep-1"] = { ...held["rep-1"], state: "taken", version: 5, assignee: "eve@example.com" };
      throw refused(409, "PRECONDITION_FAILED", "report 'rep-1' is at version 5, not 4");
    });
    await userEvent.click(button(dialog, "Take"));
    await waitFor(() => expect(offered(dialog)).toContain("Release"));
    expect(alertLine(dialog)).toHaveTextContent(CHANGED_ELSEWHERE);
    await waitFor(() => expect(reads()).toEqual({ queue: 2, names: 0 }));
    expect(updateReport).toHaveBeenCalledTimes(1);
  });

  // Fails when a refused write to a report that is still there hides the server's words or
  // loses the id typed, or when the report is not read again: the call names no version,
  // so only a read shows whether the report is still open.
  it("shows the server's words when its evidence is not found", async () => {
    const dialog = await open({ state: "needs_evidence", filed_by_me: true });
    vi.mocked(addEvidence).mockRejectedValueOnce(refused(422, "VALIDATION_FAILED", "evidence 'run:r-9' was not found"));
    await userEvent.click(button(dialog, "Add evidence"));
    await userEvent.type(within(dialog).getByRole("textbox", { name: "Run id" }), "r-9");
    await userEvent.click(button(dialog, "Send evidence"));
    await waitFor(() =>
      expect(alertLine(dialog)).toHaveTextContent("Couldn't add the evidence: evidence 'run:r-9' was not found."),
    );
    await waitFor(() => expect(getReport).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(button(dialog, "Send evidence")).not.toHaveAttribute("aria-busy"));
    expect(within(dialog).getByRole("textbox", { name: "Run id" })).toHaveValue("r-9");
    expect(toast).not.toHaveBeenCalled();
  });

  // Fails when a report that was dismissed elsewhere still reads as waiting for evidence
  // and offers Add evidence after the server refused the evidence, or the refusal is not
  // shown, or the list behind the dialog is not read again.
  it("shows a report that stopped waiting for evidence", async () => {
    const dialog = await open({ state: "needs_evidence", filed_by_me: true });
    vi.mocked(addEvidence).mockImplementationOnce(async () => {
      held["rep-1"] = { ...held["rep-1"], state: "dismissed", version: 5, reason: "Already fixed." };
      throw refused(422, "VALIDATION_FAILED", "a dismissed report takes no more evidence");
    });
    await userEvent.click(button(dialog, "Add evidence"));
    await userEvent.type(within(dialog).getByRole("textbox", { name: "Run id" }), "r-7");
    await userEvent.click(button(dialog, "Send evidence"));
    await waitFor(() => expect(offered(dialog)).toEqual(["Reopen", "Link a related report", SUITE_CASE]));
    expect(alertLine(dialog)).toHaveTextContent(
      "Couldn't add the evidence: a dismissed report takes no more evidence.",
    );
    expect(within(dialog).getByText("Already fixed.")).toBeVisible();
    expect(within(dialog).queryByRole("textbox")).toBeNull();
    expect(addEvidence).toHaveBeenCalledTimes(1);
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(toast).not.toHaveBeenCalled();
  });

  // Fails when the answer to a write shows on the report opened in its place: a toast that
  // reads as about that report, a refusal under its controls, or its facts replaced. The
  // list holds the report that was written, and is still read again.
  it.each<[string, (write: Pending) => void, number]>([
    ["made", (write) => write.settle({ report_id: "rep-1", state: "taken", version: 5 }), 2],
    ["refused", (write) => write.refuse(NOT_ALLOWED()), 1],
    [
      "found changed",
      (write) => write.refuse(refused(409, "PRECONDITION_FAILED", "report 'rep-1' is at version 5, not 4")),
      2,
    ],
  ])("drops the answer to a write when another report was opened meanwhile: %s", async (_outcome, answer, lists) => {
    held["rep-1"] = report("rep-1", { related: ["rep-2"] });
    const dialog = await openInTab();
    const write = pending();
    vi.mocked(updateReport).mockImplementationOnce(() => write.promise);
    await userEvent.click(button(dialog, "Take"));
    expect(button(dialog, "Take")).toHaveAttribute("aria-busy", "true");
    await userEvent.click(button(dialog, REP_2));
    expect(await screen.findByText("The same, on another page.")).toBeVisible();
    const other = screen.getByRole("dialog", { name: "Problem report" });
    expect(button(other, "Take")).not.toHaveAttribute("aria-busy");

    held["rep-1"] = { ...held["rep-1"], state: "taken", version: 5 };
    await act(async () => answer(write));
    await waitFor(() => expect(reads()).toEqual({ queue: lists, names: 1 }));
    expect(toast).not.toHaveBeenCalled();
    expect(within(other).queryByRole("alert")).toBeNull();
    expect(within(other).getByText("The same, on another page.")).toBeVisible();
    expect(query("report")).toBe("rep-2");
    expect(button(other, "Take")).not.toHaveAttribute("aria-disabled");
    expect(updateReport).toHaveBeenCalledTimes(1);
  });

  // Fails when the answer to a write opens the dialog again, or shows a toast or a refusal
  // with no report on screen, or when the list is not read again after a write that was made.
  it.each<[string, (write: Pending) => void, number]>([
    ["made", (write) => write.settle({ report_id: "rep-1", state: "taken", version: 5 }), 2],
    ["refused", (write) => write.refuse(NOT_ALLOWED()), 1],
  ])("drops the answer to a write when the dialog was closed meanwhile: %s", async (_outcome, answer, lists) => {
    const dialog = await openInTab();
    const write = pending();
    vi.mocked(updateReport).mockImplementationOnce(() => write.promise);
    await userEvent.click(button(dialog, "Take"));
    expect(button(dialog, "Take")).toHaveAttribute("aria-busy", "true");
    await userEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(query("report")).toBeNull();

    held["rep-1"] = { ...held["rep-1"], state: "taken", version: 5 };
    await act(async () => answer(write));
    await waitFor(() => expect(reads()).toEqual({ queue: lists, names: 0 }));
    expect(toast).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(query("report")).toBeNull();
  });

  // Fails when a read that started before an act and answers after it puts the report back
  // as it was before the act, or shows its failure over the newer read.
  it.each<[string, (read: PendingRead) => void]>([
    ["answers", (read) => read.settle({ found: true, report: report("rep-1", { version: 7 }) })],
    ["fails", (read) => read.refuse(refused(503, "OVERLOADED", "busy; retry"))],
  ])("keeps the newest read when an older one %s late", async (_outcome, late) => {
    const dialog = await open({ version: 7 });
    const older = pendingRead();
    vi.mocked(getReport).mockImplementationOnce(() => older.promise);
    // A write from the memory drawer starts a read of the open report.
    act(() => useStore.getState().bumpMemoriesVersion());
    await waitFor(() => expect(getReport).toHaveBeenCalledTimes(2));

    vi.mocked(updateReport).mockImplementationOnce(async () => {
      held["rep-1"] = { ...held["rep-1"], state: "taken", version: 8, assignee: "o@example.com" };
      return { report_id: "rep-1", state: "taken", version: 8 };
    });
    await userEvent.click(button(dialog, "Take"));
    await waitFor(() => expect(offered(dialog)).toContain("Release"));
    expect(getReport).toHaveBeenCalledTimes(3);

    await act(async () => late(older));
    expect(offered(dialog)).toContain("Release");
    expect(offered(dialog)).not.toContain("Take");
    expect(within(dialog).queryByRole("alert")).toBeNull();
  });

  // Fails when the failure of an older read stays on screen after the read an act made answered.
  it("draws the read after an act over an older read's failure", async () => {
    const dialog = await open({ version: 7 });
    const older = pendingRead();
    vi.mocked(getReport).mockImplementationOnce(() => older.promise);
    act(() => useStore.getState().bumpMemoriesVersion());
    await waitFor(() => expect(getReport).toHaveBeenCalledTimes(2));
    const write = pending();
    vi.mocked(updateReport).mockImplementationOnce(() => write.promise);
    await userEvent.click(button(dialog, "Take"));

    await act(async () => older.refuse(refused(503, "OVERLOADED", "busy; retry")));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("Couldn't load this report");
    held["rep-1"] = { ...held["rep-1"], state: "taken", version: 8, assignee: "o@example.com" };
    await act(async () => write.settle({ report_id: "rep-1", state: "taken", version: 8 }));
    await waitFor(() => expect(offered(dialog)).toContain("Release"));
    expect(within(dialog).queryByRole("alert")).toBeNull();
  });

  // Fails when the answer to a write on a report the dialog has left stops the read of the
  // report opened in its place, which then never draws.
  it("reads the report opened meanwhile when the write on the one before answers first", async () => {
    held["rep-1"] = report("rep-1", { related: ["rep-2"] });
    const dialog = await openInTab();
    const write = pending();
    vi.mocked(updateReport).mockImplementationOnce(() => write.promise);
    await userEvent.click(button(dialog, "Take"));
    const next = pendingRead();
    vi.mocked(getReport).mockImplementationOnce(() => next.promise);
    await userEvent.click(button(dialog, REP_2));
    await waitFor(() => expect(query("report")).toBe("rep-2"));

    await act(async () => write.settle({ report_id: "rep-1", state: "taken", version: 5 }));
    await waitFor(() => expect(reads()).toEqual({ queue: 2, names: 1 }));
    await act(async () => next.settle({ found: true, report: { ...held["rep-2"] } }));
    expect(await screen.findByText("The same, on another page.")).toBeVisible();
  });

  // Fails when a form typed for one report shows, with its text, on the report opened in its place.
  it("starts with no form on another report", async () => {
    held["rep-1"] = report("rep-1", { related: ["rep-2"] });
    window.history.replaceState(null, "", `${TAB}&report=rep-1`);
    render(<ReportsPanel />);
    const dialog = await screen.findByRole("dialog", { name: "Problem report" });
    await userEvent.click(await within(dialog).findByRole("button", { name: "Dismiss" }));
    await userEvent.type(within(dialog).getByRole("textbox", { name: "Why is this dismissed?" }), "Not a problem.");
    await userEvent.click(button(dialog, REP_2));
    expect(await screen.findByText("The same, on another page.")).toBeVisible();
    expect(screen.queryByRole("textbox")).toBeNull();
  });
});

describe("resolving an opened report", () => {
  const resolveDialog = () => screen.findByRole("dialog", { name: "Resolve this report" });

  // Fails when the resolve does not name the served revision and the version on screen,
  // when the report or the list behind it is not read again exactly once, when nothing
  // says what happened, or when the keyboard is left on nothing once Resolve has left.
  it("resolves with the served revision and reads the report and the list again", async () => {
    const dialog = await openInTab();
    await userEvent.click(button(dialog, "Resolve"));
    const resolve = await resolveDialog();
    await waitFor(() => expect(button(resolve, "Resolve")).not.toHaveAttribute("aria-disabled"));
    expect(vi.mocked(getMemory).mock.calls.map((call) => call.slice(0, 2))).toEqual([
      [{ ...SCOPE, agent: "support", user_id: "u-7", session_id: "s-1" }, "refund-window"],
    ]);
    vi.mocked(updateReport).mockImplementationOnce(async () => {
      held["rep-1"] = { ...held["rep-1"], state: "resolved", version: 5, resolution_revision: SERVED };
      return { report_id: "rep-1", state: "resolved", version: 5 };
    });
    await userEvent.click(button(resolve, "Resolve"));
    await waitFor(() => expect(offered(dialog)).toEqual(["Reopen", "Link a related report", SUITE_CASE]));
    expect(screen.getAllByRole("dialog")).toEqual([dialog]);
    expect(vi.mocked(updateReport).mock.calls).toEqual([
      [SCOPE, "rep-1", { action: "resolve", resolution_revision: SERVED, expected_version: 4 }],
    ]);
    expect(vi.mocked(toast).mock.calls).toEqual([["Resolved", "ok"]]);
    expect(getReport).toHaveBeenCalledTimes(2);
    await waitFor(() => expect(reads()).toEqual({ queue: 2, names: 0 }));
    await waitFor(() => expect(within(dialog).getByRole("group", { name: "Report actions" })).toHaveFocus());
  });

  // Fails when Cancel or Escape sends anything, reads the report again, closes the report
  // under the resolve dialog, or leaves the keyboard off the button that opened the dialog.
  it("returns the focus to Resolve when its dialog is cancelled", async () => {
    const dialog = await open();
    await userEvent.click(button(dialog, "Resolve"));
    await userEvent.click(button(await resolveDialog(), "Cancel"));
    await waitFor(() => expect(button(dialog, "Resolve")).toHaveFocus());

    await userEvent.keyboard("{Enter}");
    await resolveDialog();
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(button(dialog, "Resolve")).toHaveFocus());
    expect(screen.getAllByRole("dialog")).toEqual([dialog]);
    expect(onClose).not.toHaveBeenCalled();
    expect(updateReport).not.toHaveBeenCalled();
    expect(getReport).toHaveBeenCalledTimes(1);
  });

  // Fails when the button can be pressed for an item no revision of which can be read, or
  // does not say why.
  it("cannot resolve when the item is gone", async () => {
    const dialog = await open({ target_readable: false, target_agent: "", target_user_id: "", target_session_id: "" });
    const control = button(dialog, "Resolve");
    expect(control).toHaveAttribute("aria-disabled", "true");
    expect(control).not.toBeDisabled();
    expect(control).toHaveAccessibleDescription(TARGET_UNREADABLE);
    await userEvent.click(control);
    expect(screen.getAllByRole("dialog")).toEqual([dialog]);
    expect(getMemory).not.toHaveBeenCalled();
    // The other acts are still the maintainer's.
    expect(button(dialog, "Dismiss")).not.toHaveAttribute("aria-disabled");
  });

  // Fails when a memory report served without its row's identity can be resolved, which
  // would read whichever row holds the key, or when its sentence says the item is gone.
  it("cannot resolve a memory report whose row the server does not name", async () => {
    const dialog = await open({ target_agent: undefined, target_user_id: undefined, target_session_id: undefined });
    const control = button(dialog, "Resolve");
    expect(control).toHaveAttribute("aria-disabled", "true");
    expect(control).toHaveAccessibleDescription(TARGET_ROW_UNSERVED);
    expect(TARGET_ROW_UNSERVED).not.toContain("gone");
    await userEvent.click(control);
    expect(screen.getAllByRole("dialog")).toEqual([dialog]);
    expect(getMemory).not.toHaveBeenCalled();
    cleanup();

    // A document and a report with no target name no row: they are resolved.
    const document = await open({ target_kind: "document", target_key: "handbook/refunds.md", target_agent: "" });
    expect(button(document, "Resolve")).not.toHaveAttribute("aria-disabled");
    cleanup();
    const missing = await open({ kind: "missing", target_kind: "", target_key: "", target_agent: "" });
    expect(button(missing, "Resolve")).not.toHaveAttribute("aria-disabled");
  });

  // Fails when Resolve is hidden from a caller below administrator or can be pressed.
  it("shows Resolve as unavailable below administrator", async () => {
    act(() => useStore.setState({ myNamespaces: [member("writer")] }));
    const dialog = await open();
    const control = button(dialog, "Resolve");
    expect(control).toHaveAttribute("aria-disabled", "true");
    expect(control).toHaveAccessibleDescription(NEEDS_ADMIN);
    await userEvent.click(control);
    expect(screen.getAllByRole("dialog")).toEqual([dialog]);
  });

  // Fails when a report another person changed is written over, when its dialog closes
  // though the report still offers Resolve, or when the next press names the old version.
  it("keeps the resolve dialog over a report that changed and still offers it", async () => {
    const dialog = await open({ kind: "missing", target_kind: "", target_key: "", target_agent: "" });
    await userEvent.click(button(dialog, "Resolve"));
    const resolve = await resolveDialog();
    await userEvent.type(within(resolve).getByRole("textbox", { name: "Key" }), "policy/refunds");
    vi.mocked(updateReport).mockImplementationOnce(async () => {
      held["rep-1"] = { ...held["rep-1"], state: "taken", version: 5, assignee: "li@example.com" };
      throw refused(409, "PRECONDITION_FAILED", "report 'rep-1' is at version 5, not 4");
    });
    await userEvent.click(button(resolve, "Resolve"));
    await waitFor(() => expect(within(resolve).getByRole("alert")).toHaveTextContent(CHANGED_ELSEWHERE));
    expect(getReport).toHaveBeenCalledTimes(2);
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(updateReport).toHaveBeenCalledTimes(1);
    expect(within(resolve).getByRole("textbox", { name: "Key" })).toHaveValue("policy/refunds");

    await userEvent.click(button(resolve, "Resolve"));
    await waitFor(() => expect(updateReport).toHaveBeenCalledTimes(2));
    expect(vi.mocked(updateReport).mock.calls[1][2]).toEqual({
      action: "resolve",
      resolution_kind: "shared",
      resolution_key: "policy/refunds",
      expected_version: 5,
    });
  });

  // Fails when the resolve dialog stays over a report another person closed, when nothing
  // says that the report changed, or when the keyboard is left on nothing.
  it("closes the resolve dialog over a report that stopped offering it", async () => {
    const dialog = await open();
    await userEvent.click(button(dialog, "Resolve"));
    const resolve = await resolveDialog();
    await waitFor(() => expect(button(resolve, "Resolve")).not.toHaveAttribute("aria-disabled"));
    vi.mocked(updateReport).mockImplementationOnce(async () => {
      held["rep-1"] = { ...held["rep-1"], state: "dismissed", version: 5, reason: "Not a problem." };
      throw refused(409, "PRECONDITION_FAILED", "report 'rep-1' is at version 5, not 4");
    });
    await userEvent.click(button(resolve, "Resolve"));
    await waitFor(() => expect(offered(dialog)).toEqual(["Reopen", "Link a related report", SUITE_CASE]));
    expect(screen.getAllByRole("dialog")).toEqual([dialog]);
    expect(alertLine(dialog)).toHaveTextContent(CHANGED_ELSEWHERE);
    expect(updateReport).toHaveBeenCalledTimes(1);
    expect(toast).not.toHaveBeenCalled();
    await waitFor(() => expect(within(dialog).getByRole("group", { name: "Report actions" })).toHaveFocus());
  });

  // Fails when a report that went away under a resolve leaves either dialog open on it.
  it("shows that a report is gone after a resolve that did not find it", async () => {
    const dialog = await openInTab();
    await userEvent.click(button(dialog, "Resolve"));
    const resolve = await resolveDialog();
    await waitFor(() => expect(button(resolve, "Resolve")).not.toHaveAttribute("aria-disabled"));
    vi.mocked(updateReport).mockImplementationOnce(async () => {
      delete held["rep-1"];
      throw refused(404, "RESOURCE_NOT_FOUND", "report 'rep-1' was not found");
    });
    await userEvent.click(button(resolve, "Resolve"));
    expect(await screen.findByText("This report does not exist, or it is not yours.")).toBeVisible();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(toast).not.toHaveBeenCalled();
  });

  // Fails when the Resolve button, or the dialog it opens over the report, has a control
  // axe cannot name.
  it("has no accessibility violation with the resolve dialog open", async () => {
    const dialog = await open({ target_readable: false });
    expect(await axeViolations(dialog)).toEqual([]);
    cleanup();
    const readable = await open();
    await userEvent.click(button(readable, "Resolve"));
    const resolve = await resolveDialog();
    await waitFor(() => expect(button(resolve, "Resolve")).not.toHaveAttribute("aria-disabled"));
    expect(await axeViolations(resolve)).toEqual([]);
  });
});
