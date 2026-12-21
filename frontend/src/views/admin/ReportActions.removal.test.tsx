/**
 * A removal request opened by a namespace administrator: the actions that settle one in
 * place of Resolve and Dismiss, what each records as the request's `resolution_action`,
 * and the line a `taken` answer shows. Its requester reads what was done, never a hold.
 */
import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../../api";
import { listErasures } from "../../api/admin";
import { listCorrections } from "../../api/corrections";
import { getKnowledge, inspectRemovalEffects, type KnowledgeDocument } from "../../api/knowledge";
import { setSourceRules, type SetRulesResult } from "../../api/knowledgeSources";
import { getReport, updateReport, type ReportDetail } from "../../api/reports";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast } from "../../components/Toast";
import { ApiError } from "../../lib/errors";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { ReportDrawer } from "./ReportDrawer";

vi.mock("../../api/reports", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/reports")>()),
  listReports: vi.fn(async () => ({ reports: [] })),
  getReport: vi.fn(),
  updateReport: vi.fn(),
}));
vi.mock("../../api/corrections", () => ({ listCorrections: vi.fn() }));
vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  listMine: vi.fn(async () => []),
}));
vi.mock("../../api/admin", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/admin")>()),
  listErasures: vi.fn(),
}));
vi.mock("../../api/knowledge", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/knowledge")>()),
  getKnowledge: vi.fn(),
  inspectRemovalEffects: vi.fn(async () => ({ unfrozen: 0, frozen: 0 })),
}));
vi.mock("../../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/knowledgeSources")>()),
  setSourceRules: vi.fn(),
  excludeFromSource: vi.fn(async () => ({})),
}));
// The restorable exclusion's confirm, answered yes.
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
}));

vi.setConfig({ testTimeout: 15_000 });

const SCOPE = { org: "acme", namespace: "team" };
const ADDRESS = "zoom://acme/weekly-planning-2026-11-03";
const SOURCE = "board-calls";
const TAKEN_MEETING = "Taken: it resolves when Loom has removed the meeting.";
const NO_EMAIL = "This person has no verified email in Loom. Add their email or Slack member ID in the preview.";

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

const request = (over: Partial<ReportDetail> = {}): ReportDetail => ({
  report_id: "rep-1",
  version: 4,
  kind: "remove",
  state: "open",
  target_kind: "document",
  target_key: ADDRESS,
  target_version_text: "0",
  reporter: "ana@example.com",
  assignee: "",
  created_at: "2026-11-02T10:00:00Z",
  updated_at: "2026-12-03T10:00:00Z",
  problem: "",
  target_readable: true,
  filed_by_me: false,
  remove_what: "item",
  resolution_action: null,
  requester_email: "ana@acme.com",
  cited_document: "",
  ...over,
});

const transcript = (tags: string[]): KnowledgeDocument => ({
  found: true,
  source_uri: ADDRESS,
  title: "Weekly planning",
  tags,
  revision: 2,
});
const SOURCE_TAGS = ["source-kind:design_doc", `source:${SOURCE}`];

function dryRun(over: Partial<SetRulesResult> = {}): SetRulesResult {
  return {
    name: SOURCE,
    rules: [],
    previews: [
      {
        index: 0,
        rule_id: "",
        kind: "document",
        matches: 1,
        partial: 0,
        sample: [],
        unchecked: { count: 0, reason: "" },
        warnings: [],
        meeting_id: "",
      },
    ],
    would_delete: {
      documents: 1,
      by_type: { meeting_transcript: 1 },
      decisions_deleted: 0,
      restorable: false,
      decisions_kept: 0,
      decisions_exact: true,
      documents_on_hold: 0,
      unknown_time: 0,
      as_of: "2026-12-13T13:00:00Z",
      expires_at: "2026-12-13T13:10:00Z",
      preview_sha256: "a".repeat(64),
    },
    returns_now: 0,
    returns_now_exact: true,
    pending_changes: [],
    removed: "",
    changed: false,
    ...over,
  };
}

async function open(over: Partial<ReportDetail> = {}): Promise<HTMLElement> {
  vi.mocked(getReport).mockResolvedValue({ found: true, report: request(over) });
  render(<ReportDrawer {...SCOPE} reportId="rep-1" onClose={vi.fn()} onOpen={vi.fn()} onChanged={vi.fn()} />);
  const dialog = await screen.findByRole("dialog", { name: "Problem report" });
  await within(dialog).findByRole("group", { name: "Report actions" });
  return dialog;
}
const buttons = (dialog: HTMLElement) =>
  within(within(dialog).getByRole("group", { name: "Report actions" }))
    .getAllByRole("button")
    .map((b) => b.textContent);

beforeEach(() => {
  resetNamespaceRoleCache();
  for (const call of [
    getReport,
    updateReport,
    getKnowledge,
    setSourceRules,
    listErasures,
    toast,
    inspectRemovalEffects,
    confirmAction,
  ])
    vi.mocked(call).mockClear();
  vi.mocked(listCorrections).mockResolvedValue({ items: [] });
  vi.mocked(getKnowledge).mockResolvedValue(transcript(SOURCE_TAGS));
  vi.mocked(updateReport).mockResolvedValue({ report_id: "rep-1", state: "resolved", version: 5 });
  act(() => {
    useStore.setState({
      identity: { ...SCOPE, agent: "loom-ui" },
      whoami: person,
      myNamespaces: [member("admin")],
      inspectedMemoryKey: null,
      speakerErasureStart: null,
    });
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null, myNamespaces: null, speakerErasureStart: null });
});

describe("a removal request opened by an administrator", () => {
  // Fails when Resolve, Dismiss or Ask for evidence stay on a request, or when a removal
  // action is missing.
  it("offers the removal actions in place of Resolve and Dismiss", async () => {
    const dialog = await open();
    await within(dialog).findByRole("button", { name: "Exclude from its source…" });
    expect(buttons(dialog)).toEqual([
      "Take",
      "Link a related report",
      "Start a speaker preview",
      "Exclude from its source…",
      "Decline…",
      "Done by a speaker erasure…",
    ]);
    expect(dialog.textContent).not.toMatch(/Keep out/i);
    expect(within(dialog).getByText("remove this meeting")).toBeInTheDocument();
    expect(within(dialog).getByText("ana@acme.com")).toBeInTheDocument();
  });

  // Fails when an upload, which no source excludes, offers Exclude from its source….
  it("offers no exclusion for a document with no source", async () => {
    vi.mocked(getKnowledge).mockResolvedValue(transcript(["meeting"]));
    const dialog = await open();
    await waitFor(() => expect(getKnowledge).toHaveBeenCalled());
    expect(within(dialog).queryByRole("button", { name: "Exclude from its source…" })).toBeNull();
  });

  // Fails when the dry run is not the document rule of the request's address, when the
  // dialog opens on another choice, or when its outcome is not recorded with the rule id.
  it("excludes with Delete for good now chosen and records the rule", async () => {
    vi.mocked(setSourceRules).mockResolvedValueOnce(dryRun());
    vi.mocked(setSourceRules).mockResolvedValueOnce(
      dryRun({ previews: [{ ...dryRun().previews[0], rule_id: "r_7" }], changed: true }),
    );
    vi.mocked(updateReport).mockResolvedValue({ report_id: "rep-1", state: "taken", version: 5 });
    const dialog = await open();
    await userEvent.click(await within(dialog).findByRole("button", { name: "Exclude from its source…" }));
    await waitFor(() => expect(setSourceRules).toHaveBeenCalledTimes(1));
    expect(vi.mocked(setSourceRules).mock.calls[0][2]).toEqual({
      add: [{ kind: "document", value: { address: ADDRESS }, note: "Weekly planning" }],
      dry_run: true,
    });
    const exclude = await screen.findByRole("dialog", { name: /Exclude/ });
    expect(within(exclude).getByRole("radio", { name: "Delete for good now" })).toBeChecked();
    await userEvent.type(within(exclude).getByRole("textbox", { name: `Type ${SOURCE} to confirm` }), SOURCE);
    await userEvent.click(within(exclude).getByRole("button", { name: "Delete for good" }));
    await waitFor(() => expect(updateReport).toHaveBeenCalledTimes(1));
    expect(vi.mocked(updateReport).mock.calls[0][2]).toEqual({
      action: "resolve",
      resolution_action: { kind: "deleted_for_good", ref: "r_7" },
      expected_version: 4,
    });
    expect(await within(dialog).findByText(TAKEN_MEETING)).toBeInTheDocument();
  });

  // Fails when a source that takes no rule leaves the request unresolved after the
  // restorable exclusion, or records anything but `excluded` with no ref.
  it("records a restorable exclusion when the source takes no rule", async () => {
    vi.mocked(setSourceRules).mockRejectedValue(
      new ApiError({ status: 400, code: "BAD_CONFIG", message: "no rules", detail: { reason: "not_governable" } }),
    );
    const dialog = await open();
    await userEvent.click(await within(dialog).findByRole("button", { name: "Exclude from its source…" }));
    await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(updateReport).toHaveBeenCalledTimes(1));
    expect(vi.mocked(updateReport).mock.calls[0][2]).toEqual({
      action: "resolve",
      resolution_action: { kind: "excluded" },
      expected_version: 4,
    });
  });

  // Fails when Decline sends a plain dismiss, which the server refuses on a request.
  it("declines with a reason the requester reads", async () => {
    vi.mocked(updateReport).mockResolvedValue({ report_id: "rep-1", state: "dismissed", version: 5 });
    const dialog = await open();
    await userEvent.click(within(dialog).getByRole("button", { name: "Decline…" }));
    await userEvent.type(within(dialog).getByLabelText("Why is this declined?"), "kept for the audit");
    await userEvent.click(within(dialog).getByRole("button", { name: "Decline request" }));
    await waitFor(() => expect(updateReport).toHaveBeenCalledTimes(1));
    expect(vi.mocked(updateReport).mock.calls[0][2]).toEqual({
      action: "dismiss",
      resolution_action: { kind: "declined", reason: "kept for the audit" },
      expected_version: 4,
    });
  });

  // Fails when the erasure picked is not the one sent, a `taken` answer says nothing, or a
  // page of other namespaces' erasures hides this namespace's.
  it("records a speaker erasure picked from the namespace's erasures", async () => {
    const row = (id: string, at: string, namespaces: string[]) => ({
      erasure_id: id,
      scope_type: "speaker",
      scope_value: JSON.stringify({ namespaces }),
      requester: "o@example.com",
      status: "in_progress" as const,
      requested_at: at,
      completed_at: null,
      failure_reason: "",
      steps_completed_count: 0,
      reversals_count: 0,
    });
    // Newest first, as the server lists them: a first page of another namespace's erasures
    // alone, then this namespace's.
    vi.mocked(listErasures)
      .mockResolvedValueOnce({
        rows: [row("9a9a0000-elsewhere", "2026-12-04T10:00:00Z", ["other"])],
        next_cursor: "c1",
      })
      .mockResolvedValueOnce({
        rows: [
          row("7b7b0000-newest", "2026-12-03T10:00:00Z", ["team"]),
          row("3f1c0000-older", "2026-12-01T10:00:00Z", ["team"]),
        ],
        next_cursor: null,
      });
    vi.mocked(updateReport).mockResolvedValue({ report_id: "rep-1", state: "taken", version: 5 });
    const dialog = await open({ remove_what: "my_words" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Done by a speaker erasure…" }));
    const picker = await within(dialog).findByRole("radiogroup", { name: "Speaker erasure" });
    // This namespace's speaker erasures, newest first, read past the page that held none.
    expect(vi.mocked(listErasures).mock.calls.map(([, opts]) => opts?.cursor)).toEqual([undefined, "c1"]);
    expect(
      within(picker)
        .getAllByRole("radio")
        .map((r) => r.getAttribute("value")),
    ).toEqual(["7b7b0000-newest", "3f1c0000-older"]);
    await userEvent.click(within(dialog).getByRole("button", { name: "Record erasure" }));
    await waitFor(() => expect(updateReport).toHaveBeenCalledTimes(1));
    expect(vi.mocked(updateReport).mock.calls[0][2]).toEqual({
      action: "resolve",
      resolution_action: { kind: "speaker_erasure", ref: "7b7b0000-newest" },
      expected_version: 4,
    });
    expect(
      await within(dialog).findByText("Taken by the erasure: it resolves when the erasure finishes"),
    ).toBeInTheDocument();
  });

  // Fails when one click reads the org's whole erasure list, or a search the page cap ended
  // reads as if the namespace had no speaker erasure.
  it("stops after ten pages of the org's erasures and says older ones are not listed", async () => {
    const elsewhere = (i: number) => ({
      erasure_id: `9a9a${String(i).padStart(4, "0")}-elsewhere`,
      scope_type: "speaker",
      scope_value: JSON.stringify({ namespaces: ["other"] }),
      requester: "o@example.com",
      status: "completed" as const,
      requested_at: "2026-12-04T10:00:00Z",
      completed_at: null,
      failure_reason: "",
      steps_completed_count: 0,
      reversals_count: 0,
    });
    let calls = 0;
    vi.mocked(listErasures).mockImplementation(async () => {
      calls += 1;
      return { rows: [elsewhere(calls)], next_cursor: `c${calls}` };
    });
    const dialog = await open({ remove_what: "my_words" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Done by a speaker erasure…" }));
    expect(
      await within(dialog).findByText(
        "Only the organization's 1,000 newest erasures were read; an older one is not listed.",
      ),
    ).toBeInTheDocument();
    expect(listErasures).toHaveBeenCalledTimes(10);
    expect(within(dialog).queryByText("No speaker erasure covers this namespace.")).toBeNull();
  });

  // Fails when the email rides the address, or the page is not told which request it answers.
  it("starts a speaker preview prefilled from the store, not the address", async () => {
    const dialog = await open({ remove_what: "my_words" });
    await userEvent.click(within(dialog).getByRole("button", { name: "Start a speaker preview" }));
    expect(useStore.getState().speakerErasureStart).toEqual({
      namespace: "team",
      emails: ["ana@acme.com"],
      requester: "ana@acme.com",
      reportId: "rep-1",
    });
    expect(window.location.pathname).toContain("/admin/legal-holds");
    expect(new URLSearchParams(window.location.search).get("tab")).toBe("erasures");
    expect(window.location.href).not.toContain("ana");
  });

  // Fails when a requester with no verified email is not told what to do in the preview.
  it("says when the requester has no verified email", async () => {
    const dialog = await open({ requester_email: "" });
    expect(within(dialog).getByText(NO_EMAIL)).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Start a speaker preview" }));
    expect(useStore.getState().speakerErasureStart?.emails).toEqual([]);
  });

  // Fails when the server's refusal is replaced by other words.
  it("shows the server's words when Loom has not removed the item", async () => {
    vi.mocked(updateReport).mockRejectedValue(
      new ApiError({
        status: 422,
        code: "VALIDATION_FAILED",
        message: "Loom has not removed or excluded this item; do that first, then resolve.",
        detail: { reason: "removal_not_recorded" },
      }),
    );
    vi.mocked(setSourceRules).mockRejectedValue(
      new ApiError({ status: 400, code: "BAD_CONFIG", message: "no rules", detail: { reason: "kind_not_ready" } }),
    );
    const dialog = await open();
    await userEvent.click(await within(dialog).findByRole("button", { name: "Exclude from its source…" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("Loom has not removed or excluded this item");
  });
});

describe("a removal request opened by its requester", () => {
  // Fails when a requester is offered what settles a request, or reads a hold.
  it("shows what was done and no removal action", async () => {
    act(() => useStore.setState({ myNamespaces: [member("viewer")] }));
    const dialog = await open({
      state: "taken",
      filed_by_me: true,
      requester_email: "",
      resolution_action: { kind: "deleted_for_good", ref: "" },
    });
    expect(within(dialog).queryByRole("button", { name: "Start a speaker preview" })).toBeNull();
    expect(
      within(dialog).getByText("This meeting is being removed from Loom (started Dec 3, 2026)."),
    ).toBeInTheDocument();
    expect(dialog.textContent).not.toMatch(/hold/i);
  });
});
