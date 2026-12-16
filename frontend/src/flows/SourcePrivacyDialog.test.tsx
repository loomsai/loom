/**
 * Privacy and retention…: each retention step (loading, a failed read, unreadable settings,
 * editing, the preview with its typed confirm, a quiet change, turning off, a pending
 * deletion), the bodies each sends, the refusals it words, and a Zoom source's links.
 */
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { inspectKnowledgeSource, setSourceRetention, updateKnowledgeSource } from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import type { KnowledgeSourceDetail, WouldDelete } from "../lib/knowledgeSources";
import { axeViolations, unlabeledControls } from "../test/axe";
import { retentionChange, SourcePrivacyDialog } from "./SourcePrivacyDialog";

vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  inspectKnowledgeSource: vi.fn(),
  setSourceRetention: vi.fn(),
  updateKnowledgeSource: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const NAME = "weekly-planning";
const RESTORED = "A change Loom couldn't read was cancelled; nothing it would have deleted is deleted.";
const HASH = "a".repeat(64);

function detail(over: Partial<KnowledgeSourceDetail> = {}): KnowledgeSourceDetail {
  return {
    name: NAME,
    kind: "recording",
    credential_mode: "shared",
    access: "namespace",
    config: {},
    created_by: "alice",
    created_at: "2026-01-01T00:00:00Z",
    sync: {
      requested_at: "",
      last_synced_at: "",
      status: "ok",
      documents_seen: 0,
      changed: 0,
      removed: 0,
      unconverted: 0,
      unconverted_reasons: {},
      skipped: 0,
      error: "",
    },
    documents: [],
    retention_days: 0,
    retention_scope: "all",
    effective_retention: null,
    pending_changes: [],
    retention_unreadable: false,
    recording_links: false,
    ...over,
  } as KnowledgeSourceDetail;
}

function would(over: Partial<WouldDelete> = {}): WouldDelete {
  return {
    documents: 214,
    by_type: { meeting_transcript: 214 },
    decisions_deleted: 37,
    restorable: false,
    decisions_kept: 5,
    decisions_exact: true,
    documents_on_hold: 0,
    unknown_time: 0,
    as_of: "2026-12-13T13:00:00Z",
    expires_at: "2026-12-13T13:10:00Z",
    preview_sha256: HASH,
    ...over,
  };
}

function answer(over: Record<string, unknown> = {}) {
  return {
    name: NAME,
    retention_days: 0,
    retention_scope: "all",
    effective_retention: null,
    changed: false,
    would_delete: null,
    pending_change: null,
    previous: null,
    restored: "",
    retention_unreadable: false,
    ...over,
  };
}

const PENDING = {
  id: "pc_31",
  cause: "retention",
  deletes_at: "2026-12-13T14:00:00Z",
  documents: 214,
  by_type: { meeting_transcript: 214 },
};

const refused = (status: number, code: string, detail: Record<string, unknown> = {}, message = "refused") =>
  new ApiError({ status, code, message, detail });

const sent = () => vi.mocked(setSourceRetention).mock.calls.map(([, , body]) => body);

function open(kind = "recording") {
  const onChanged = vi.fn();
  const onClose = vi.fn();
  render(
    <SourcePrivacyDialog
      org="acme"
      namespace="eng"
      source={{ name: NAME, kind }}
      onChanged={onChanged}
      onClose={onClose}
    />,
  );
  return { onChanged, onClose, user: userEvent.setup() };
}

const dialog = () => screen.getByRole("dialog", { name: "Privacy and retention" });
const days = () => screen.getByRole("spinbutton");

beforeEach(() => {
  vi.resetAllMocks();
  vi.useFakeTimers({ toFake: ["Date"], now: Date.parse("2026-12-13T13:00:00Z") });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("SourcePrivacyDialog: loading", () => {
  // Fails when a field is drawn before the source is read, or a failed read leaves no way
  // to read it again.
  it("shows no field until the source is read, and Try again reads it again", async () => {
    vi.mocked(inspectKnowledgeSource).mockReturnValueOnce(new Promise(() => {}));
    open();
    expect(screen.getByRole("status")).toBeInTheDocument();
    expect(screen.queryByRole("switch")).toBeNull();
    cleanup();

    vi.mocked(inspectKnowledgeSource)
      .mockRejectedValueOnce(refused(503, "OVERLOADED", {}, "busy"))
      .mockResolvedValueOnce(detail());
    const { user } = open();
    expect(await screen.findByText(/^Couldn't read this source:/)).toBeInTheDocument();
    expect(screen.queryByRole("switch", { name: "Delete automatically" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("switch", { name: "Delete automatically" })).not.toBeChecked();
  });
});

describe("SourcePrivacyDialog: retention", () => {
  // Fails when the counts leave out a part, give a clock time before the confirm, or when
  // Delete and save is offered before the exact name is typed or sends anything but the
  // dry run's hash with the name; or when the toast does not name the row's Cancel.
  it("previews the counts and confirms with the source's name", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail());
    vi.mocked(setSourceRetention)
      .mockResolvedValueOnce(answer({ would_delete: would({ documents_on_hold: 3, unknown_time: 12 }) }))
      .mockResolvedValueOnce(answer({ changed: true, pending_change: PENDING }));
    const { user, onChanged, onClose } = open();
    await user.click(await screen.findByRole("switch", { name: "Delete automatically" }));
    expect(dialog()).toHaveTextContent("Delete meeting transcripts");
    expect(dialog()).toHaveTextContent("days after the meeting");
    await user.clear(days());
    await user.type(days(), "30");
    await user.click(screen.getByRole("button", { name: "Save" }));
    const heading = await screen.findByRole("heading", { name: `Apply retention to ${NAME}?` });
    expect(within(heading).getByText(NAME)).toHaveClass("font-mono");
    expect(heading).toHaveFocus();
    expect(sent()[0]).toEqual({ retention_days: 30, dry_run: true });
    const text = dialog().textContent ?? "";
    expect(text).toContain(
      "214 meeting transcripts are older than 30 days. They and 37 decisions mined only from them will be deleted 1 hour after you confirm, and cannot be restored. Until then, Cancel on the source's row stops it.",
    );
    expect(text).toContain(
      "5 decisions a person kept (pinned, confirmed, edited or with an outcome) stay, with their quotes from these transcripts, and are marked 'Source gone'.",
    );
    expect(text).toContain("3 transcripts are on legal hold and will be deleted when the hold is released.");
    expect(text).toContain("12 documents have no date and are kept.");
    expect(text).not.toMatch(/UTC/);
    expect(text).not.toContain(HASH);
    const input = screen.getByRole("textbox", { name: `Type ${NAME} to confirm` });
    const go = screen.getByRole("button", { name: "Delete and save" });
    await user.type(input, "Weekly planning");
    expect(go).toBeDisabled();
    await user.clear(input);
    await user.type(input, NAME);
    await user.click(go);
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(sent()[1]).toEqual({ retention_days: 30, confirm: NAME, preview_sha256: HASH });
    expect(onChanged).toHaveBeenCalled();
    expect(toast).toHaveBeenCalledWith(
      "Retention set to 30 days. 214 meeting transcripts will be deleted at 14:00 UTC (in 1 hour). Until then, Cancel on the source's row stops it.",
      "ok",
    );
  });

  // Fails when lower bounds read as exact counts.
  it("says at least when the decision counts are lower bounds", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail({ retention_days: 90 }));
    vi.mocked(setSourceRetention).mockResolvedValueOnce(answer({ would_delete: would({ decisions_exact: false }) }));
    const { user } = open();
    await user.clear(await screen.findByRole("spinbutton"));
    await user.type(days(), "30");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await screen.findByRole("heading", { name: `Apply retention to ${NAME}?` });
    expect(dialog()).toHaveTextContent("They and at least 37 decisions mined only from them");
    expect(dialog()).toHaveTextContent("At least 5 decisions a person kept");
  });

  // Fails when a change that deletes nothing asks for the name, or its save carries a
  // confirm or a dry run.
  it("saves a change that deletes nothing without a confirm", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail());
    vi.mocked(setSourceRetention)
      .mockResolvedValueOnce(
        answer({ would_delete: would({ documents: 0, by_type: {}, decisions_deleted: 0, decisions_kept: 0 }) }),
      )
      .mockResolvedValueOnce(answer({ changed: true, retention_days: 30 }));
    const { user } = open();
    await user.click(await screen.findByRole("switch", { name: "Delete automatically" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(
      await screen.findByText(
        "No meeting transcript is older than 30 days. They will be deleted as they pass 30 days.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("textbox")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Retention set to 30 days.", "ok"));
    expect(sent()).toEqual([{ retention_days: 30, dry_run: true }, { retention_days: 30 }]);
  });

  // Fails when a stale preview's confirm is not previewed again with the stale line, or
  // the confirm sends the old hash.
  it("previews again when the counts changed since the preview", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail());
    vi.mocked(setSourceRetention)
      .mockResolvedValueOnce(answer({ would_delete: would() }))
      .mockRejectedValueOnce(refused(412, "PRECONDITION_FAILED", { reason: "preview_stale" }))
      .mockResolvedValueOnce(
        answer({
          would_delete: would({ documents: 220, by_type: { meeting_transcript: 220 }, preview_sha256: "b".repeat(64) }),
        }),
      )
      .mockResolvedValueOnce(answer({ changed: true, pending_change: PENDING }));
    const { user } = open();
    await user.click(await screen.findByRole("switch", { name: "Delete automatically" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    await user.type(await screen.findByRole("textbox", { name: `Type ${NAME} to confirm` }), NAME);
    await user.click(screen.getByRole("button", { name: "Delete and save" }));
    expect(
      await screen.findByText("The documents changed since this preview. Review the new counts and confirm again."),
    ).toBeInTheDocument();
    expect(dialog()).toHaveTextContent("220 meeting transcripts are older than 30 days.");
    await user.type(screen.getByRole("textbox", { name: `Type ${NAME} to confirm` }), NAME);
    await user.click(screen.getByRole("button", { name: "Delete and save" }));
    await waitFor(() => expect(sent()).toHaveLength(4));
    expect(sent()[2]).toEqual({ retention_days: 30, dry_run: true });
    expect(sent()[3]).toEqual({ retention_days: 30, confirm: NAME, preview_sha256: "b".repeat(64) });
  });

  // Fails when a pending change leaves the person without its time and its two choices,
  // when Keep it sends anything, or Stop the deletion sends more than the change's id.
  it("shows a pending deletion with Stop the deletion and Keep it", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail({ retention_days: 90 }));
    vi.mocked(setSourceRetention)
      .mockRejectedValueOnce(refused(412, "PRECONDITION_FAILED", { reason: "change_pending", pending_change: PENDING }))
      .mockResolvedValueOnce(answer({ restored: "Retention goes back to 90 days." }));
    const { user, onClose, onChanged } = open();
    await user.clear(await screen.findByRole("spinbutton"));
    await user.type(days(), "30");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(
      await screen.findByText(
        "A deletion is pending: 214 meeting transcripts will be deleted at 14:00 UTC (in 1 hour). Stop it, or wait until it applies.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Keep it" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Stop the deletion" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Retention goes back to 90 days.", "ok"));
    expect(sent()[1]).toEqual({ cancel_pending: "pc_31" });
    expect(onChanged).toHaveBeenCalled();
    // Read again, back at its fields.
    await waitFor(() => expect(inspectKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole("switch", { name: "Delete automatically" })).toBeChecked();
    expect(onClose).not.toHaveBeenCalled();

    vi.mocked(setSourceRetention).mockRejectedValueOnce(
      refused(412, "PRECONDITION_FAILED", { reason: "change_pending", pending_change: PENDING }),
    );
    await user.clear(days());
    await user.type(days(), "30");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await user.click(await screen.findByRole("button", { name: "Keep it" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(sent()).toHaveLength(3);
  });

  // Fails when turning off previews, asks for the name, or words what is kept in another
  // kind's words.
  it.each([
    ["recording", "Transcripts are kept until someone deletes them in Loom."],
    ["gdrive", "Documents are kept while Drive has them."],
    ["notion", "Documents are kept while Notion has them."],
  ])("turns retention off on a %s source without a preview", async (kind, kept) => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(
      detail({ kind, retention_days: 30, retention_scope: kind === "gdrive" ? "discussions" : "all" }),
    );
    vi.mocked(setSourceRetention).mockResolvedValueOnce(answer({ changed: true }));
    const { user, onClose } = open(kind);
    await user.click(await screen.findByRole("switch", { name: "Delete automatically" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("heading", { name: `Turn off automatic deletion for ${NAME}?` })).toHaveFocus();
    expect(dialog()).toHaveTextContent(kept);
    await user.click(screen.getByRole("button", { name: "Turn off" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(sent()).toEqual([{ retention_days: 0 }]);
    expect(toast).toHaveBeenCalledWith(`Automatic deletion is off for ${NAME}.`, "ok");
  });

  // Fails when a Notion source's retention leaves out `all`, which the server needs there.
  it("names every document on a Notion source", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail({ kind: "notion" }));
    vi.mocked(setSourceRetention).mockResolvedValueOnce(answer({ would_delete: would({ documents: 0 }) }));
    const { user } = open("notion");
    await user.click(await screen.findByRole("switch", { name: "Delete automatically" }));
    expect(dialog()).toHaveTextContent(
      "Every document. This source holds no meeting transcripts, so retention applies to every document.",
    );
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent()).toHaveLength(1));
    expect(sent()[0]).toEqual({ retention_days: 30, retention_scope: "all", dry_run: true });
  });

  // Fails when a Drive source's scope change is not sent, or the note of what "Every
  // document" deletes is missing.
  it("sends a Drive source's scope as picked", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(
      detail({ kind: "gdrive", retention_days: 30, retention_scope: "discussions" }),
    );
    vi.mocked(setSourceRetention).mockResolvedValueOnce(answer({ would_delete: would({ documents: 0 }) }));
    const { user } = open("gdrive");
    await user.click(await screen.findByRole("radio", { name: "Every document in this source" }));
    expect(dialog()).toHaveTextContent(
      "Specs, runbooks and other files nobody has edited for 30 days will be deleted too.",
    );
    expect(dialog()).toHaveTextContent("Delete documents");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent()).toHaveLength(1));
    expect(sent()[0]).toEqual({ retention_scope: "all", dry_run: true });
  });

  // Fails when a kind this build applies no retention to can be switched on, or the
  // server's refusal is not shown under the switch.
  it("keeps the switch off where retention is not applied yet", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail({ kind: "slack" }));
    open("slack");
    const toggle = await screen.findByRole("switch", { name: "Delete automatically" });
    expect(toggle).toBeDisabled();
    expect(dialog()).toHaveTextContent(
      "This Loom version does not apply retention or exclusion rules to Slack sources yet.",
    );
    cleanup();

    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail());
    const message = "This Loom version does not apply retention or exclusion rules to Zoom sources yet.";
    vi.mocked(setSourceRetention).mockRejectedValueOnce(
      refused(422, "BAD_CONFIG", { reason: "kind_not_ready" }, message),
    );
    const { user } = open();
    await user.click(await screen.findByRole("switch", { name: "Delete automatically" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: "Delete automatically" })).not.toBeChecked();
  });

  // Fails when a pending change that does not read is not cancelled once per id, or the
  // toast is not the server's sentence of what the cancel kept.
  it("cancels each unreadable change a save is refused for", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail());
    vi.mocked(setSourceRetention)
      .mockRejectedValueOnce(
        refused(412, "PRECONDITION_FAILED", { reason: "change_unreadable", change_ids: ["pc_7", "pc_8"] }),
      )
      .mockResolvedValue(answer({ restored: RESTORED }));
    const { user, onChanged } = open();
    await user.click(await screen.findByRole("switch", { name: "Delete automatically" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(
      await screen.findByText(
        "Loom couldn't read a pending change of this source. Cancel it to go on: nothing it would delete is deleted.",
      ),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Cancel the unreadable change" }));
    await waitFor(() => expect(inspectKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(sent()).toEqual([
      { retention_days: 30, dry_run: true },
      { cancel_pending: "pc_7" },
      { cancel_pending: "pc_8" },
    ]);
    expect(toast).toHaveBeenCalledWith(RESTORED, "ok");
    expect(onChanged).toHaveBeenCalled();
  });

  // Fails when a source blocked by an unreadable change shows no remedy, or the remedy
  // does not ask for the ids before it cancels them.
  it("asks for the unreadable changes' ids when the sync stopped on them", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(
      detail({ retention_days: 30, sync: { ...detail().sync, status: "blocked", reason: "retention_unreadable" } }),
    );
    vi.mocked(setSourceRetention)
      .mockRejectedValueOnce(refused(412, "PRECONDITION_FAILED", { reason: "change_unreadable", change_ids: ["pc_7"] }))
      .mockResolvedValue(answer({ restored: RESTORED }));
    const { user } = open();
    // The stored values stay shown: they read.
    expect(await screen.findByRole("switch", { name: "Delete automatically" })).toBeChecked();
    expect(days()).toHaveValue(30);
    await user.click(screen.getByRole("button", { name: "Cancel the unreadable change" }));
    await waitFor(() => expect(sent()).toHaveLength(2));
    expect(sent()).toEqual([{ dry_run: true }, { cancel_pending: "pc_7" }]);
    expect(toast).toHaveBeenCalledWith(RESTORED, "ok");
  });

  // Fails when the remedy does nothing visible once the dry run finds no unreadable change.
  it("says so when the dry run finds no unreadable change", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(
      detail({ retention_days: 30, sync: { ...detail().sync, status: "blocked", reason: "retention_unreadable" } }),
    );
    vi.mocked(setSourceRetention).mockResolvedValueOnce(answer({ retention_days: 30 }));
    const { user, onChanged } = open();
    await user.click(await screen.findByRole("button", { name: "Cancel the unreadable change" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Loom found no unreadable change of this source.", "info"));
    expect(sent()).toEqual([{ dry_run: true }]);
    expect(onChanged).toHaveBeenCalled();
    await waitFor(() => expect(inspectKnowledgeSource).toHaveBeenCalledTimes(2));
  });

  // Fails when Stop the deletion, pressed after the change applied or went, leaves the
  // waiting step and its Stop button up, or the list is not read again.
  it.each([
    [refused(412, "PRECONDITION_FAILED", { reason: "change_applied" }), "This change has already been applied."],
    [
      refused(
        404,
        "RESOURCE_NOT_FOUND",
        { reason: "change_not_found" },
        "no change 'pc_31' of source 'weekly-planning'",
      ),
      "no change 'pc_31'",
    ],
  ])("goes back to the values in force when the change no longer waits: %s", async (error, line) => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail({ retention_days: 90 }));
    vi.mocked(setSourceRetention)
      .mockRejectedValueOnce(refused(412, "PRECONDITION_FAILED", { reason: "change_pending", pending_change: PENDING }))
      .mockRejectedValueOnce(error);
    const { user, onChanged, onClose } = open();
    await user.clear(await screen.findByRole("spinbutton"));
    await user.type(days(), "30");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await user.click(await screen.findByRole("button", { name: "Stop the deletion" }));
    await waitFor(() => expect(inspectKnowledgeSource).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole("switch", { name: "Delete automatically" })).toBeChecked();
    expect(dialog()).toHaveTextContent(line);
    expect(screen.queryByRole("button", { name: "Stop the deletion" })).toBeNull();
    expect(onChanged).toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  // A dry run never meets the fleet gate: its OVERLOADED is a busy ClickHouse pool.
  it.each([
    [refused(403, "AUTH_INSUFFICIENT"), "Only a namespace admin can change retention."],
    [refused(503, "OVERLOADED", { retry_after_s: 1 }, "busy"), "Loom is busy right now"],
    [refused(503, "HOLDS_UNREADABLE"), "Loom couldn't read this namespace's legal holds. Try again in a minute."],
  ])("words a refused preview: %s", async (error, line) => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail());
    vi.mocked(setSourceRetention).mockRejectedValueOnce(error);
    const { user } = open();
    await user.click(await screen.findByRole("switch", { name: "Delete automatically" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText(new RegExp(line.replace(/[.]/g, "\\.")))).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: "Delete automatically" })).toBeChecked();
    expect(screen.queryByText(/Not every Loom server/)).toBeNull();
  });

  // Fails when the fleet gate's refusal of a save reads as a busy server, or a busy sources
  // lease reads as the fleet gate.
  it.each([
    [refused(503, "OVERLOADED", { retry_after_s: 30 }), "Not every Loom server runs this version yet."],
    [refused(503, "OVERLOADED", { retry_after_s: 1 }, "busy"), "Loom is busy right now"],
  ])("words a refused save: %s", async (error, line) => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail());
    vi.mocked(setSourceRetention)
      .mockResolvedValueOnce(answer({ would_delete: would({ documents: 0, by_type: {} }) }))
      .mockRejectedValueOnce(error);
    const { user, onClose } = open();
    await user.click(await screen.findByRole("switch", { name: "Delete automatically" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    await screen.findByText(/No meeting transcript is older than 30 days/);
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText(new RegExp(line.replace(/[.]/g, "\\.")))).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
  });
});

describe("SourcePrivacyDialog: unreadable settings", () => {
  // Fails when defaults Loom could not read are shown as saved, or Save is offered before a
  // value is picked.
  it("picks nothing and saves only what the admin picked", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail({ retention_unreadable: true, retention_days: 0 }));
    vi.mocked(setSourceRetention).mockResolvedValueOnce(answer({ would_delete: would({ documents: 0 }) }));
    const { user } = open();
    expect(await screen.findByText(/The values below are defaults, not what was saved/)).toBeInTheDocument();
    expect(screen.queryByRole("switch", { name: "Delete automatically" })).toBeNull();
    const [on, off] = screen.getAllByRole("radio");
    expect(on).not.toBeChecked();
    expect(off).not.toBeChecked();
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    await user.click(screen.getByRole("radio", { name: "On" }));
    expect(days()).toHaveValue(null);
    expect(save).toBeDisabled();
    await user.type(days(), "30");
    await user.click(save);
    await waitFor(() => expect(sent()).toHaveLength(1));
    expect(sent()[0]).toEqual({ retention_days: 30, dry_run: true });
  });

  it("turns retention off with no dry run", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail({ retention_unreadable: true }));
    vi.mocked(setSourceRetention).mockResolvedValueOnce(answer({ changed: true }));
    const { user } = open();
    await user.click(await screen.findByRole("radio", { name: "Off" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    await user.click(await screen.findByRole("button", { name: "Turn off" }));
    await waitFor(() => expect(sent()).toEqual([{ retention_days: 0 }]));
  });

  it("asks a Drive source for a scope too", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(
      detail({ kind: "gdrive", retention_unreadable: true, retention_scope: "discussions" }),
    );
    vi.mocked(setSourceRetention).mockResolvedValueOnce(answer({ would_delete: would({ documents: 0 }) }));
    const { user } = open("gdrive");
    await user.click(await screen.findByRole("radio", { name: "On" }));
    await user.type(days(), "30");
    expect(screen.getByRole("radio", { name: "Meeting transcripts only" })).not.toBeChecked();
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    await user.click(screen.getByRole("radio", { name: "Meeting transcripts only" }));
    await user.click(save);
    await waitFor(() => expect(sent()).toHaveLength(1));
    expect(sent()[0]).toEqual({ retention_days: 30, retention_scope: "discussions", dry_run: true });
  });
});

describe("SourcePrivacyDialog: links", () => {
  // Fails when links turn on without the typed name and the count the server gave, or
  // turning them off asks anything.
  it("turns recording links on with the source's name, and off at once", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail());
    vi.mocked(updateKnowledgeSource)
      .mockRejectedValueOnce(refused(422, "CONFIRM_REQUIRED", { transcripts: 1030 }))
      .mockResolvedValueOnce({ name: NAME, recording_links: true } as never)
      .mockResolvedValueOnce({ name: NAME, recording_links: false } as never);
    const { user, onChanged } = open();
    const links = await screen.findByRole("switch", { name: "Recording links" });
    await user.click(links);
    expect(await screen.findByRole("heading", { name: `Turn on recording links for ${NAME}?` })).toBeInTheDocument();
    expect(dialog()).toHaveTextContent("Citations of 1,030 transcripts will carry a Zoom link that agents may paste.");
    const go = screen.getByRole("button", { name: "Turn on links" });
    expect(go).toBeDisabled();
    await user.type(screen.getByRole("textbox", { name: `Type ${NAME} to confirm` }), NAME);
    await user.click(go);
    await waitFor(() => expect(screen.getByRole("switch", { name: "Recording links" })).toBeChecked());
    await user.click(screen.getByRole("switch", { name: "Recording links" }));
    await waitFor(() => expect(screen.getByRole("switch", { name: "Recording links" })).not.toBeChecked());
    expect(vi.mocked(updateKnowledgeSource).mock.calls.map(([, , body]) => body)).toEqual([
      { recording_links: true },
      { recording_links: true, confirm: NAME },
      { recording_links: false },
    ]);
    expect(onChanged).toHaveBeenCalledTimes(2);
  });

  // Fails when a links change that was not applied is toasted or flips the switch, or a
  // refusal is worded as one of retention.
  it.each([
    ["an answer that did not apply it", null, "does not support recording links yet"],
    ["BAD_KIND", refused(422, "BAD_KIND"), "does not support recording links yet"],
    ["AUTH_INSUFFICIENT", refused(403, "AUTH_INSUFFICIENT"), "Only a namespace admin can change recording links."],
  ])("words links not changed: %s", async (_case, error, line) => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail());
    if (error) vi.mocked(updateKnowledgeSource).mockRejectedValueOnce(error);
    else
      vi.mocked(updateKnowledgeSource).mockResolvedValueOnce({
        name: NAME,
        ignored_args: ["recording_links"],
      } as never);
    const { user, onChanged } = open();
    await user.click(await screen.findByRole("switch", { name: "Recording links" }));
    expect(await screen.findByText(new RegExp(line.replace(/[.]/g, "\\.")))).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: "Recording links" })).not.toBeChecked();
    expect(toast).not.toHaveBeenCalled();
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("draws no Links section for another kind", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail({ kind: "gdrive", retention_scope: "discussions" }));
    open("gdrive");
    await screen.findByRole("switch", { name: "Delete automatically" });
    expect(screen.queryByRole("switch", { name: "Recording links" })).toBeNull();
  });
});

describe("SourcePrivacyDialog: accessibility", () => {
  it("labels every control", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail({ retention_days: 30 }));
    open();
    await screen.findByRole("switch", { name: "Delete automatically" });
    expect(unlabeledControls(document.body)).toEqual([]);
    vi.useRealTimers();
    expect(await axeViolations(document.body)).toEqual([]);
  });
});

describe("retentionChange", () => {
  // Fails when an unchanged value is sent again, or a save with nothing changed is offered.
  it("sends only what changed", () => {
    const d = detail({ kind: "gdrive", retention_days: 30, retention_scope: "discussions" });
    expect(retentionChange(d, { on: "on", days: "30", scope: "discussions" })).toBeNull();
    expect(retentionChange(d, { on: "on", days: "60", scope: "discussions" })).toEqual({ retention_days: 60 });
    expect(retentionChange(d, { on: "off", days: "30", scope: "discussions" })).toEqual({ retention_days: 0 });
    expect(retentionChange(d, { on: "on", days: "0", scope: "discussions" })).toBeNull();
    expect(retentionChange(detail(), { on: "off", days: "30", scope: "" })).toBeNull();
  });
});
