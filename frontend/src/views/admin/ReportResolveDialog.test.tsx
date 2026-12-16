import { useState } from "react";
import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getMemory, type MemoryDetail } from "../../api";
import { getKnowledge, type KnowledgeDocument } from "../../api/knowledge";
import { REASON_MAX, updateReport, type ReportDetail, type ReportState } from "../../api/reports";
import { toast } from "../../components/Toast";
import { ApiError } from "../../lib/errors";
import {
  REFERENCE_UNSTORED,
  REPORT_REASON_WORDS,
  SERVER_WORDED_REASONS,
  TARGET_UNREADABLE,
} from "../../lib/reportReasons";
import { axeViolations } from "../../test/axe";
import { ReportResolveDialog } from "./ReportResolveDialog";

// The real module under the mocked call: the dialog reads the bound of its note from it.
vi.mock("../../api/reports", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/reports")>()),
  updateReport: vi.fn(),
}));
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  getMemory: vi.fn(),
}));
vi.mock("../../api/knowledge", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/knowledge")>()),
  getKnowledge: vi.fn(),
}));
vi.mock("../../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
}));

// A case that types into two fields and draws the dialog twice takes about 1 s alone, and
// several times that under a full parallel run on a loaded host: past the 5 s default.
vi.setConfig({ testTimeout: 15_000 });

const SCOPE = { org: "acme", namespace: "team" };
/** Memory versions: a row's write time in nanoseconds, above what a number holds. */
const REPORTED = "1765000000000000123";
const SERVED = "1765000600000000457";
const SERVED_AT = new Date(1765000600000).toISOString();
const CHANGED_ELSEWHERE = "This report changed elsewhere. Check it and try again.";
const WRITING = "Wait for the change that is being made.";
const SERVER_WORDS = "the server's own words";
const NOTE = "Note (optional)";
const NOTE_HINT = "Shown to the reporter with the resolution.";
const LEAVES_OPEN = "A correction is open on this report. Resolving the report does not close it.";

const report = (over: Partial<ReportDetail> = {}): ReportDetail => ({
  report_id: "rep-1",
  version: 4,
  kind: "incorrect",
  state: "open",
  target_kind: "memory",
  target_key: "refund-window",
  target_version_text: REPORTED,
  reporter: "ana@example.com",
  assignee: "",
  created_at: "2026-11-02T10:00:00Z",
  updated_at: "2026-11-03T10:00:00Z",
  target_changed: true,
  problem: "The window is 14 days.",
  target_readable: true,
  filed_by_me: false,
  target_agent: "support",
  target_user_id: "-",
  target_session_id: "-",
  ...over,
});
const DOCUMENT: Partial<ReportDetail> = {
  target_kind: "document",
  target_key: "handbook/refunds.md",
  target_version_text: "3",
  target_agent: "",
  target_user_id: "",
  target_session_id: "",
};
const NO_TARGET: Partial<ReportDetail> = {
  kind: "missing",
  target_kind: "",
  target_key: "",
  target_version_text: "0",
  target_changed: false,
  target_agent: "",
  target_user_id: "",
  target_session_id: "",
};

/** What `memory.get` answers for the row a report is about. */
const row = (over: Partial<MemoryDetail> = {}) =>
  ({
    found: true,
    version: Number(SERVED),
    version_text: SERVED,
    agent: "support",
    user_id: "-",
    session_id: "-",
    ...over,
  }) as MemoryDetail;
const page = (over: Partial<KnowledgeDocument> = {}): KnowledgeDocument => ({
  found: true,
  source_uri: "handbook/refunds.md",
  doc_id: "doc-1",
  revision: 5,
  ...over,
});
const refused = (status: number, code: string, message: string, detail: Record<string, unknown> = {}) =>
  new ApiError({ status, code, message, detail });
const invalid = (reason?: string) =>
  refused(422, "VALIDATION_FAILED", SERVER_WORDS, reason === undefined ? {} : { reason });

type Written = { report_id: string; state: ReportState; version: number };
/** A call the test settles, or refuses, when it chooses. */
function pending<T>() {
  let settle: (value: T) => void = () => {};
  let refuse: (error: unknown) => void = () => {};
  const promise = new Promise<T>((resolve, reject) => {
    settle = resolve;
    refuse = reject;
  });
  return { promise, settle, refuse };
}

/** The report the server holds: a test changes it to stand for another person's write. */
let held: ReportDetail;
const reread = vi.fn();
const onClose = vi.fn();

/** The dialog over a report its owner reads again when asked, as the report dialog does. */
function Harness({ first, correctionOpen = false }: { first: ReportDetail; correctionOpen?: boolean }) {
  const [shown, setShown] = useState(first);
  const [open, setOpen] = useState(true);
  if (!open) return null;
  return (
    <ReportResolveDialog
      {...SCOPE}
      report={shown}
      correctionOpen={correctionOpen}
      onChanged={async () => {
        reread();
        setShown({ ...held });
      }}
      onClose={() => {
        onClose();
        setOpen(false);
      }}
    />
  );
}

async function open(over: Partial<ReportDetail> = {}, correctionOpen = false): Promise<HTMLElement> {
  held = report(over);
  render(<Harness first={held} correctionOpen={correctionOpen} />);
  return screen.findByRole("dialog", { name: "Resolve this report" });
}
/** The item's form with its read answered. */
async function openRead(over: Partial<ReportDetail> = {}, correctionOpen = false): Promise<HTMLElement> {
  const dialog = await open(over, correctionOpen);
  // The read's own status region: the notice of an open correction is another.
  await waitFor(() => expect(under(dialog, "Served now")?.querySelector("[role='status']")).toBeNull());
  return dialog;
}
const button = (dialog: HTMLElement, name: string) => within(dialog).getByRole("button", { name });
const field = (dialog: HTMLElement, name: string) => within(dialog).getByRole("textbox", { name });
const alertLine = (dialog: HTMLElement) => within(dialog).getByRole("alert");
const under = (dialog: HTMLElement, label: string) => within(dialog).getByText(label).nextElementSibling;
/** The elements that show `text` on screen: the copy that describes a control is not one. */
const shown = (dialog: HTMLElement, text: string) =>
  within(dialog)
    .getAllByText(text)
    .filter((el) => !el.classList.contains("sr-only"));
const sent = () => vi.mocked(updateReport).mock.calls.map((call) => call[2]);

beforeEach(() => {
  for (const call of [updateReport, getMemory, getKnowledge, toast, reread, onClose]) vi.mocked(call).mockReset();
  vi.mocked(getMemory).mockResolvedValue(row());
  vi.mocked(getKnowledge).mockResolvedValue(page());
  vi.mocked(updateReport).mockImplementation(async (_id, reportId) => ({
    report_id: reportId,
    state: "resolved",
    version: held.version + 1,
  }));
});
afterEach(cleanup);

describe("resolving a report about an item", () => {
  // Fails when the reported revision is sent, when `expected_version` is not the version
  // of the report on screen, when the dialog stays open, when the report is not read again
  // or nothing says what happened.
  it("sends the revision readers are served now", async () => {
    const dialog = await openRead({ version: 7 });
    expect(under(dialog, "Reported revision")).toHaveTextContent(REPORTED);
    expect(under(dialog, "Served now")).toHaveTextContent(SERVED);
    // A memory's revision reads as the time its row was written.
    expect(under(dialog, "Served now")?.querySelector("time")).toHaveAttribute("datetime", SERVED_AT);
    await userEvent.click(button(dialog, "Resolve"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(vi.mocked(updateReport).mock.calls).toEqual([
      [SCOPE, "rep-1", { action: "resolve", resolution_revision: SERVED, expected_version: 7 }],
    ]);
    expect(vi.mocked(toast).mock.calls).toEqual([["Resolved", "ok"]]);
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(reread).toHaveBeenCalledTimes(1);
    expect(getMemory).toHaveBeenCalledTimes(1);
  });

  // Fails when the read leaves out the agent, the user or the session of the row's tuple,
  // or reads a document.
  it("reads the row the report is about", async () => {
    vi.mocked(getMemory).mockResolvedValue(row({ user_id: "u-7", session_id: "s-1" }));
    const dialog = await openRead({ target_user_id: "u-7", target_session_id: "s-1" });
    expect(vi.mocked(getMemory).mock.calls.map((call) => call.slice(0, 2))).toEqual([
      [{ ...SCOPE, agent: "support", user_id: "u-7", session_id: "s-1" }, "refund-window"],
    ]);
    expect(vi.mocked(getMemory).mock.calls[0][2]?.signal).toBeInstanceOf(AbortSignal);
    expect(getKnowledge).not.toHaveBeenCalled();
    expect(button(dialog, "Resolve")).not.toHaveAttribute("aria-disabled");
  });

  // Fails when a row the read answered under another agent, user or session, or no row,
  // leaves the send button available or shows its revision as the served one.
  it.each<[string, Partial<MemoryDetail>]>([
    ["another agent", { agent: "billing" }],
    ["another user", { user_id: "u-9" }],
    ["another session", { session_id: "s-2" }],
    ["no row", { found: false, version: null, version_text: null }],
  ])("sends nothing for a row under another identity: %s", async (_case, answered) => {
    vi.mocked(getMemory).mockResolvedValue(row(answered));
    const dialog = await openRead();
    expect(shown(dialog, TARGET_UNREADABLE)).toHaveLength(1);
    expect(under(dialog, "Served now")).not.toHaveTextContent(SERVED);
    expect(button(dialog, "Resolve")).toHaveAttribute("aria-disabled", "true");
    expect(button(dialog, "Resolve")).toHaveAccessibleDescription(TARGET_UNREADABLE);
    await userEvent.click(button(dialog, "Resolve"));
    expect(updateReport).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog", { name: "Resolve this report" })).toBe(dialog);
  });

  // Fails when the text sent differs from `version_text` by a digit, which is what a pass
  // through a number does to a version above 2^53.
  it("sends a memory version as text", async () => {
    const exact = "1765000600000000001";
    expect(String(Number(exact))).not.toBe(exact);
    vi.mocked(getMemory).mockResolvedValue(row({ version: Number(exact), version_text: exact }));
    const dialog = await openRead();
    await userEvent.click(button(dialog, "Resolve"));
    await waitFor(() => expect(updateReport).toHaveBeenCalledTimes(1));
    expect(sent()).toEqual([{ action: "resolve", resolution_revision: exact, expected_version: 4 }]);
  });

  // Fails when a document is read as a memory, when the revision sent is not the one the
  // read served, or when a revision of 0 is taken for no revision.
  it.each<[string, number, string]>([
    ["a numbered revision", 5, "5"],
    ["a document no write has numbered", 0, "0"],
  ])("sends a document revision: %s", async (_case, revision, text) => {
    vi.mocked(getKnowledge).mockResolvedValue(page({ revision }));
    const dialog = await openRead({ ...DOCUMENT, target_version_text: "3" });
    expect(vi.mocked(getKnowledge).mock.calls.map((call) => call.slice(0, 2))).toEqual([
      [SCOPE, "handbook/refunds.md"],
    ]);
    expect(getMemory).not.toHaveBeenCalled();
    expect(under(dialog, "Reported revision")).toHaveTextContent("3");
    expect(under(dialog, "Served now")).toHaveTextContent(text);
    expect(under(dialog, "Served now")?.querySelector("time")).toBeNull();
    await userEvent.click(button(dialog, "Resolve"));
    await waitFor(() => expect(updateReport).toHaveBeenCalledTimes(1));
    expect(sent()).toEqual([{ action: "resolve", resolution_revision: text, expected_version: 4 }]);
  });

  // Fails when the send button is available for an item whose served revision is the
  // reported one, or nothing says why it is not.
  it.each<[string, Partial<ReportDetail>]>([
    ["a memory", { target_version_text: SERVED }],
    ["a document", { ...DOCUMENT, target_version_text: "5" }],
  ])("says the item has not changed: %s", async (_case, over) => {
    const dialog = await openRead(over);
    expect(shown(dialog, REPORT_REASON_WORDS.not_newer)).toHaveLength(1);
    expect(button(dialog, "Resolve")).toHaveAttribute("aria-disabled", "true");
    expect(button(dialog, "Resolve")).toHaveAccessibleDescription(REPORT_REASON_WORDS.not_newer);
    await userEvent.click(button(dialog, "Resolve"));
    expect(updateReport).not.toHaveBeenCalled();
  });

  // Fails when the send button can be pressed before the read answered.
  it("sends nothing while the item is read", async () => {
    const read = pending<MemoryDetail>();
    vi.mocked(getMemory).mockReturnValue(read.promise);
    const dialog = await open();
    expect(within(dialog).getByRole("status")).toBeInTheDocument();
    expect(button(dialog, "Resolve")).toHaveAccessibleDescription("Wait for the item to be read.");
    await userEvent.click(button(dialog, "Resolve"));
    expect(updateReport).not.toHaveBeenCalled();
    read.settle(row());
    await waitFor(() => expect(button(dialog, "Resolve")).not.toHaveAttribute("aria-disabled"));
  });

  // Fails when a read that failed, or an answer with no exact revision, sends anything,
  // shows no line, builds a revision from the rounded number, or when Retry reads nothing.
  it.each<[string, () => void, string]>([
    [
      "the read fails",
      () => vi.mocked(getMemory).mockRejectedValueOnce(refused(503, "BACKEND_UNAVAILABLE", "the store did not answer")),
      "the store did not answer",
    ],
    [
      "the answer has no exact version",
      () => vi.mocked(getMemory).mockResolvedValueOnce(row({ version_text: null })),
      "the answer names no exact revision.",
    ],
    [
      "a document's answer has no revision",
      () => vi.mocked(getKnowledge).mockResolvedValueOnce(page({ revision: null })),
      "the answer names no exact revision.",
    ],
  ])("shows a failed read of the served revision: %s", async (name, fail, words) => {
    fail();
    const dialog = await openRead(name.startsWith("a document") ? DOCUMENT : {});
    const read = name.startsWith("a document") ? getKnowledge : getMemory;
    expect(alertLine(dialog)).toHaveTextContent(/^Couldn't read the item: /);
    expect(alertLine(dialog)).toHaveTextContent(words);
    expect(button(dialog, "Resolve")).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(button(dialog, "Resolve"));
    expect(updateReport).not.toHaveBeenCalled();
    expect(read).toHaveBeenCalledTimes(1);

    await userEvent.click(button(dialog, "Retry"));
    await waitFor(() => expect(button(dialog, "Resolve")).not.toHaveAttribute("aria-disabled"));
    expect(read).toHaveBeenCalledTimes(2);
    expect(within(dialog).queryByRole("alert")).toBeNull();
    // The keyboard is not left on the button that went away.
    expect(dialog.contains(document.activeElement)).toBe(true);
  });

  // Fails when a refusal the dashboard has words for shows the server's message, shows
  // nothing, closes the dialog or reads the report as resolved.
  it.each(Object.entries(REPORT_REASON_WORDS))("shows why a resolve was refused: %s", async (reason, words) => {
    vi.mocked(updateReport).mockRejectedValue(invalid(reason));
    const dialog = await openRead();
    await userEvent.click(button(dialog, "Resolve"));
    await waitFor(() => expect(alertLine(dialog)).toHaveTextContent(words));
    expect(alertLine(dialog)).not.toHaveTextContent(SERVER_WORDS);
    expect(screen.getByRole("dialog", { name: "Resolve this report" })).toBe(dialog);
    expect(updateReport).toHaveBeenCalledTimes(1);
    expect(onClose).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    expect(reread).not.toHaveBeenCalled();
    // The button pressed keeps the focus through the refusal.
    expect(button(dialog, "Resolve")).toHaveFocus();
    expect(button(dialog, "Resolve")).not.toHaveAttribute("aria-busy");
  });

  // Fails when a refusal with a code the dashboard has no words for, one it leaves to the
  // server, or none shows an empty line or another reason's words, or closes the dialog.
  it.each<[string, string | undefined]>([
    ["a reason this build does not know", "held_for_audit"],
    ["a reason left to the server", [...SERVER_WORDED_REASONS][0]],
    ["no reason", undefined],
  ])("shows the server's message for %s", async (_case, reason) => {
    vi.mocked(updateReport).mockRejectedValue(invalid(reason));
    const dialog = await openRead();
    await userEvent.click(button(dialog, "Resolve"));
    await waitFor(() => expect(alertLine(dialog)).toHaveTextContent(SERVER_WORDS));
    for (const words of Object.values(REPORT_REASON_WORDS)) expect(alertLine(dialog)).not.toHaveTextContent(words);
    expect(screen.getByRole("dialog", { name: "Resolve this report" })).toBe(dialog);
    expect(onClose).not.toHaveBeenCalled();
    expect(reread).not.toHaveBeenCalled();
  });

  // Fails when the revision that was refused stays on screen as the served one, when the
  // resolve is sent again without a press, or when the next press sends the stale revision.
  it("reads the item again when readers are served another revision", async () => {
    const newer = "1765000900000000789";
    const dialog = await openRead();
    vi.mocked(updateReport).mockRejectedValueOnce(invalid("not_served_revision"));
    vi.mocked(getMemory).mockResolvedValue(row({ version_text: newer }));
    await userEvent.click(button(dialog, "Resolve"));
    await waitFor(() => expect(under(dialog, "Served now")).toHaveTextContent(newer));
    expect(under(dialog, "Served now")).not.toHaveTextContent(SERVED);
    expect(alertLine(dialog)).toHaveTextContent(REPORT_REASON_WORDS.not_served_revision);
    expect(getMemory).toHaveBeenCalledTimes(2);
    expect(updateReport).toHaveBeenCalledTimes(1);

    await userEvent.click(button(dialog, "Resolve"));
    await waitFor(() => expect(updateReport).toHaveBeenCalledTimes(2));
    expect(sent()[1]).toEqual({ action: "resolve", resolution_revision: newer, expected_version: 4 });
  });

  // Fails when a report that is no longer there leaves the dialog open, or its owner does
  // not read the report again to say so.
  it("closes on a report that was not found", async () => {
    vi.mocked(updateReport).mockRejectedValue(refused(404, "RESOURCE_NOT_FOUND", "report 'rep-1' was not found"));
    const dialog = await openRead();
    await userEvent.click(button(dialog, "Resolve"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(reread).toHaveBeenCalledTimes(1);
    expect(toast).not.toHaveBeenCalled();
  });
});

describe("resolving a report with no target", () => {
  // Fails when a kind or a field is wrong, when an agent rides a shared reference, when a
  // revision is sent, when a key or an agent is sent untrimmed, or when the item is read.
  it("sends a shared reference when no agent is given, a memory reference when one is", async () => {
    const dialog = await open({ ...NO_TARGET, version: 2 });
    expect(within(dialog).getByRole("radio", { name: "A memory" })).toBeChecked();
    expect(field(dialog, "Agent")).toHaveAccessibleDescription("Leave empty for a fact shared with every agent");
    await userEvent.type(field(dialog, "Key"), " policy/refunds ");
    await userEvent.click(button(dialog, "Resolve"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(sent()).toEqual([
      { action: "resolve", resolution_kind: "shared", resolution_key: "policy/refunds", expected_version: 2 },
    ]);
    expect(vi.mocked(toast).mock.calls).toEqual([["Resolved", "ok"]]);
    expect(reread).toHaveBeenCalledTimes(1);
    cleanup();

    const named = await open({ ...NO_TARGET, version: 2 });
    await userEvent.type(field(named, "Key"), "policy/refunds");
    await userEvent.type(field(named, "Agent"), " docs-bot ");
    await userEvent.click(button(named, "Resolve"));
    await waitFor(() => expect(updateReport).toHaveBeenCalledTimes(2));
    expect(sent()[1]).toEqual({
      action: "resolve",
      resolution_kind: "memory",
      resolution_key: "policy/refunds",
      resolution_agent: "docs-bot",
      expected_version: 2,
    });
    expect(getMemory).not.toHaveBeenCalled();
    expect(getKnowledge).not.toHaveBeenCalled();
  });

  // Fails when the kind is not `document`, when the address is not sent as the key, when an
  // agent typed for a memory or a revision is sent, or when the item is read first.
  it("sends a document reference", async () => {
    const dialog = await open(NO_TARGET);
    await userEvent.type(field(dialog, "Agent"), "docs-bot");
    await userEvent.click(within(dialog).getByRole("radio", { name: "A document" }));
    expect(within(dialog).queryByRole("textbox", { name: "Agent" })).toBeNull();
    await userEvent.type(field(dialog, "Address"), "handbook/refunds.md");
    await userEvent.click(button(dialog, "Resolve"));
    await waitFor(() => expect(updateReport).toHaveBeenCalledTimes(1));
    expect(sent()).toEqual([
      { action: "resolve", resolution_kind: "document", resolution_key: "handbook/refunds.md", expected_version: 4 },
    ]);
    expect(getMemory).not.toHaveBeenCalled();
    expect(getKnowledge).not.toHaveBeenCalled();
  });

  // Fails when an empty or white-space key or address is sent, when the field shows no
  // error tied to it, or when the keyboard is not put on the field to fill.
  it("asks for the key before it sends a reference", async () => {
    const dialog = await open(NO_TARGET);
    await userEvent.type(field(dialog, "Agent"), "docs-bot");
    await userEvent.click(button(dialog, "Resolve"));
    expect(field(dialog, "Key")).toHaveAccessibleDescription("Enter the key.");
    expect(field(dialog, "Key")).toHaveAttribute("aria-invalid", "true");
    expect(field(dialog, "Key")).toHaveFocus();
    await userEvent.type(field(dialog, "Key"), "   ");
    await userEvent.click(button(dialog, "Resolve"));
    expect(within(dialog).getByText("Enter the key.")).toBeVisible();

    await userEvent.click(within(dialog).getByRole("radio", { name: "A document" }));
    expect(within(dialog).queryByText("Enter the address.")).toBeNull();
    await userEvent.click(button(dialog, "Resolve"));
    expect(field(dialog, "Address")).toHaveAccessibleDescription("Enter the address.");
    expect(updateReport).not.toHaveBeenCalled();

    // The error leaves once the field holds a key.
    await userEvent.type(field(dialog, "Address"), "handbook/refunds.md");
    expect(within(dialog).queryByText("Enter the address.")).toBeNull();
  });

  // Fails when a reference refused by a server that does not know references reads as a
  // revision the person did not name.
  it("says an older server cannot store a reference yet", async () => {
    vi.mocked(updateReport).mockRejectedValue(invalid("revision_missing"));
    const dialog = await open(NO_TARGET);
    await userEvent.type(field(dialog, "Key"), "policy/refunds");
    await userEvent.click(button(dialog, "Resolve"));
    await waitFor(() => expect(alertLine(dialog)).toHaveTextContent(REFERENCE_UNSTORED));
    expect(alertLine(dialog)).not.toHaveTextContent(REPORT_REASON_WORDS.revision_missing);
    expect(field(dialog, "Key")).toHaveValue("policy/refunds");
  });

  // Fails when a key no reader of the namespace is served closes the dialog or loses what
  // was typed.
  it("keeps the reference typed when nothing is served at its key", async () => {
    vi.mocked(updateReport).mockRejectedValue(invalid("reference_gone"));
    const dialog = await open(NO_TARGET);
    await userEvent.type(field(dialog, "Key"), "policy/refunds");
    await userEvent.type(field(dialog, "Agent"), "docs-bot");
    await userEvent.click(button(dialog, "Resolve"));
    await waitFor(() => expect(alertLine(dialog)).toHaveTextContent(REPORT_REASON_WORDS.reference_gone));
    expect(field(dialog, "Key")).toHaveValue("policy/refunds");
    expect(field(dialog, "Agent")).toHaveValue("docs-bot");
    expect(onClose).not.toHaveBeenCalled();
  });

  // Fails when a retry-later answer closes the dialog, loses a typed field, hides the
  // server's words, reads the report as resolved, or is followed by a call nobody pressed.
  it.each<[string, ApiError, string]>([
    [
      "503 OVERLOADED",
      refused(503, "OVERLOADED", "not every replica can store a reference yet; retry once the rollout is done", {
        category: "capacity",
        retryable: true,
        retry_after_s: 30,
      }),
      "not every replica can store a reference yet; retry once the rollout is done",
    ],
    [
      "409 ERASURE_RUNNING",
      refused(409, "ERASURE_RUNNING", "an erasure reaching this report is running; retry after it"),
      "an erasure reaching this report is running; retry after it",
    ],
    [
      "403, which waiting does not change",
      refused(403, "AUTH_INSUFFICIENT", "knowledge.reports.update needs admin on team"),
      "knowledge.reports.update needs admin on team",
    ],
  ])("keeps the dialog open on a retry-later answer: %s", async (_case, error, words) => {
    vi.mocked(updateReport).mockRejectedValue(error);
    const dialog = await open(NO_TARGET);
    await userEvent.type(field(dialog, "Key"), "policy/refunds");
    await userEvent.type(field(dialog, "Agent"), "docs-bot");
    await userEvent.click(button(dialog, "Resolve"));
    await waitFor(() => expect(alertLine(dialog)).toHaveTextContent(words));
    expect(screen.getByRole("dialog", { name: "Resolve this report" })).toBe(dialog);
    expect(field(dialog, "Key")).toHaveValue("policy/refunds");
    expect(field(dialog, "Agent")).toHaveValue("docs-bot");
    expect(button(dialog, "Resolve")).not.toHaveAttribute("aria-busy");
    expect(updateReport).toHaveBeenCalledTimes(1);
    expect(onClose).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    expect(reread).not.toHaveBeenCalled();
    // The person's next press is the only retry, and a new write clears the old line.
    const again = pending<Written>();
    vi.mocked(updateReport).mockImplementation(() => again.promise);
    await userEvent.click(button(dialog, "Resolve"));
    expect(updateReport).toHaveBeenCalledTimes(2);
    expect(within(dialog).queryByRole("alert")).toBeNull();
  });

  // Fails when a report another person changed is not read again, when the resolve is sent
  // again without a press, when what was typed is lost, or when the next press names the
  // version that was refused.
  it("reloads a report that changed elsewhere", async () => {
    const dialog = await open({ ...NO_TARGET, version: 4 });
    vi.mocked(updateReport).mockImplementationOnce(async () => {
      // Another person took the report meanwhile.
      held = { ...held, state: "taken", version: 5, assignee: "li@example.com" };
      throw refused(409, "PRECONDITION_FAILED", "report 'rep-1' is at version 5, not 4");
    });
    await userEvent.type(field(dialog, "Key"), "policy/refunds");
    await userEvent.click(button(dialog, "Resolve"));
    await waitFor(() => expect(alertLine(dialog)).toHaveTextContent(CHANGED_ELSEWHERE));
    expect(reread).toHaveBeenCalledTimes(1);
    expect(updateReport).toHaveBeenCalledTimes(1);
    expect(field(dialog, "Key")).toHaveValue("policy/refunds");
    expect(toast).not.toHaveBeenCalled();

    await userEvent.click(button(dialog, "Resolve"));
    await waitFor(() => expect(updateReport).toHaveBeenCalledTimes(2));
    expect(sent()[1]).toMatchObject({ expected_version: 5 });
  });

  // Fails when a second press sends a second resolve, or when Escape, Close or Cancel
  // closes the dialog while the first runs.
  it("sends one resolve when the button is pressed twice", async () => {
    const write = pending<Written>();
    vi.mocked(updateReport).mockReturnValue(write.promise);
    const dialog = await open(NO_TARGET);
    await userEvent.type(field(dialog, "Key"), "policy/refunds");
    await userEvent.click(button(dialog, "Resolve"));
    await userEvent.click(button(dialog, "Resolve"));
    expect(button(dialog, "Resolve")).toHaveAttribute("aria-busy", "true");
    // Enter in a field is a press too.
    await userEvent.type(field(dialog, "Key"), "{Enter}");
    expect(updateReport).toHaveBeenCalledTimes(1);
    expect(field(dialog, "Key")).toHaveAttribute("readonly");

    await userEvent.keyboard("{Escape}");
    await userEvent.click(button(dialog, "Close"));
    expect(button(dialog, "Cancel")).toHaveAccessibleDescription(WRITING);
    await userEvent.click(button(dialog, "Cancel"));
    expect(screen.getByRole("dialog", { name: "Resolve this report" })).toBe(dialog);
    expect(onClose).not.toHaveBeenCalled();

    write.settle({ report_id: "rep-1", state: "resolved", version: 5 });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(updateReport).toHaveBeenCalledTimes(1);
  });

  // Fails when Cancel or Escape sends a resolve or leaves the dialog open.
  it.each<[string, (dialog: HTMLElement) => Promise<unknown>]>([
    ["Cancel", (dialog) => userEvent.click(button(dialog, "Cancel"))],
    ["Escape", () => userEvent.keyboard("{Escape}")],
  ])("closes without a write on %s", async (_case, leave) => {
    const dialog = await open(NO_TARGET);
    await userEvent.type(field(dialog, "Key"), "policy/refunds");
    await leave(dialog);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(updateReport).not.toHaveBeenCalled();
    expect(reread).not.toHaveBeenCalled();
  });
});

describe("the note of a resolve", () => {
  // Fails when the note is not sent as the reason, is sent untrimmed, or an empty or blank
  // note adds a `reason` key to the change.
  it("sends the note as the reason, trimmed, and no reason without one", async () => {
    const item = await openRead();
    await userEvent.type(field(item, NOTE), "  Fixed by the new policy page.  ");
    await userEvent.click(button(item, "Resolve"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    cleanup();
    const blank = await openRead();
    await userEvent.type(field(blank, NOTE), "   ");
    await userEvent.click(button(blank, "Resolve"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    cleanup();
    const reference = await open(NO_TARGET);
    await userEvent.type(field(reference, "Key"), "policy/refunds");
    await userEvent.type(field(reference, NOTE), "See the policy.");
    await userEvent.click(button(reference, "Resolve"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    cleanup();
    const bare = await open(NO_TARGET);
    await userEvent.type(field(bare, "Key"), "policy/refunds");
    await userEvent.click(button(bare, "Resolve"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(sent()).toEqual([
      { action: "resolve", resolution_revision: SERVED, reason: "Fixed by the new policy page.", expected_version: 4 },
      { action: "resolve", resolution_revision: SERVED, expected_version: 4 },
      {
        action: "resolve",
        resolution_kind: "shared",
        resolution_key: "policy/refunds",
        reason: "See the policy.",
        expected_version: 4,
      },
      { action: "resolve", resolution_kind: "shared", resolution_key: "policy/refunds", expected_version: 4 },
    ]);
  });

  // Fails when a refused resolve clears what the maintainer typed.
  it("keeps the note through a refusal", async () => {
    vi.mocked(updateReport).mockRejectedValue(invalid("not_accepted"));
    const dialog = await openRead();
    await userEvent.type(field(dialog, NOTE), "Fixed by the new policy page.");
    await userEvent.click(button(dialog, "Resolve"));
    await waitFor(() => expect(alertLine(dialog)).toHaveTextContent(REPORT_REASON_WORDS.not_accepted));
    expect(field(dialog, NOTE)).toHaveValue("Fixed by the new policy page.");
  });

  // Fails when the note takes more than the op's `reason`, or its helper is not tied to it.
  it("the note is bounded and described by its helper", async () => {
    for (const over of [{}, NO_TARGET]) {
      const dialog = await open(over);
      const note = field(dialog, NOTE);
      expect(note).toHaveAttribute("maxlength", String(REASON_MAX));
      expect(note).toHaveAccessibleDescription(NOTE_HINT);
      cleanup();
    }
  });
});

describe("a correction open on the report", () => {
  // Fails when the dialog does not say an open correction stays open, says it as an alert,
  // or says it of a report with none.
  it("says a correction is open", async () => {
    for (const over of [{}, NO_TARGET]) {
      const dialog = await open(over, true);
      const notice = within(dialog)
        .getAllByRole("status")
        .find((el) => el.textContent?.includes(LEAVES_OPEN));
      expect(notice).toBeVisible();
      expect(within(dialog).queryByRole("alert")).toBeNull();
      cleanup();
      const none = await open(over);
      expect(within(none).queryByText(LEAVES_OPEN)).toBeNull();
      cleanup();
    }
  });
});

describe("the resolve dialog", () => {
  // Fails when a field has no name, a hint or an error is not tied to its field, the
  // choice has no group name, a refusal's line has no role, or the notice of an open
  // correction has none.
  it("has no accessibility violation in either form", async () => {
    vi.mocked(updateReport).mockRejectedValue(invalid("not_accepted"));
    const item = await openRead({}, true);
    expect(within(item).getByText(LEAVES_OPEN)).toBeVisible();
    await userEvent.click(button(item, "Resolve"));
    await waitFor(() => expect(alertLine(item)).toHaveTextContent(REPORT_REASON_WORDS.not_accepted));
    expect(await axeViolations(item)).toEqual([]);
    cleanup();

    vi.mocked(getMemory).mockRejectedValue(refused(503, "BACKEND_UNAVAILABLE", "the store did not answer"));
    const unread = await openRead();
    expect(alertLine(unread)).toHaveTextContent("Couldn't read the item:");
    expect(await axeViolations(unread)).toEqual([]);
    cleanup();

    const reference = await open(NO_TARGET, true);
    expect(within(reference).getByText(LEAVES_OPEN)).toBeVisible();
    expect(within(reference).getByRole("radiogroup", { name: "What now holds the knowledge?" })).toBeVisible();
    await userEvent.click(button(reference, "Resolve"));
    expect(within(reference).getByText("Enter the key.")).toBeVisible();
    expect(await axeViolations(reference)).toEqual([]);
    await userEvent.click(within(reference).getByRole("radio", { name: "A document" }));
    expect(await axeViolations(reference)).toEqual([]);
  });
});
