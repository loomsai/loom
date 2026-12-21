/**
 * Privacy and retention…: each retention step (loading, a failed read, unreadable settings,
 * editing, the preview with its typed confirm, a quiet change, turning off, a pending
 * deletion), the bodies each sends, the refusals it words, a Zoom source's links and the
 * secret policy.
 */
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  inspectKnowledgeSource,
  setSourceRetention,
  setSourceRules,
  updateKnowledgeSource,
  type SetRulesResult,
} from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { ROLLOUT_LINE } from "../lib/errorWords";
import type { KnowledgeSourceDetail, RuleOut, RulePreview, WouldDelete } from "../lib/knowledgeSources";
import { RULE_WORDS } from "../lib/sourceRules";
import { axeViolations, unlabeledControls } from "../test/axe";
import { retentionChange, SourcePrivacyDialog } from "./SourcePrivacyDialog";

vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  inspectKnowledgeSource: vi.fn(),
  setSourceRetention: vi.fn(),
  setSourceRules: vi.fn(),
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

function open(kind = "recording", openAt?: { rule: string }) {
  const onChanged = vi.fn();
  const onClose = vi.fn();
  render(
    <SourcePrivacyDialog
      org="acme"
      namespace="eng"
      source={{ name: NAME, kind }}
      openAt={openAt}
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

  // Fails when a change that cuts older messages from chat threads is saved without the
  // typed name and the hash, or its toast says no document is deleted and nothing of them.
  it("confirms a change that only cuts older messages from threads with the source's name", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail({ kind: "slack" }));
    const change = { ...PENDING, documents: 0, by_type: {} };
    vi.mocked(setSourceRetention)
      .mockResolvedValueOnce(
        answer({
          would_delete: would({ documents: 0, by_type: {}, decisions_deleted: 0, decisions_kept: 0, shortened: 2 }),
        }),
      )
      .mockResolvedValueOnce(answer({ changed: true, pending_change: change }));
    const { user, onClose } = open("slack");
    await user.click(await screen.findByRole("switch", { name: "Delete automatically" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    await screen.findByRole("heading", { name: `Apply retention to ${NAME}?` });
    expect(dialog()).toHaveTextContent(
      "2 threads keep their newer messages. Their messages older than 30 days will be deleted 1 hour after you confirm, from every earlier version too, and cannot be restored. Until then, Cancel on the source's row stops it.",
    );
    await user.type(screen.getByRole("textbox", { name: `Type ${NAME} to confirm` }), NAME);
    await user.click(screen.getByRole("button", { name: "Delete and save" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(sent()[1]).toEqual({ retention_days: 30, confirm: NAME, preview_sha256: HASH });
    expect(toast).toHaveBeenCalledWith(
      "Retention set to 30 days. Older messages of 2 threads will be deleted at 14:00 UTC (in 1 hour). Until then, Cancel on the source's row stops it.",
      "ok",
    );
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
  // kind's words, or says a recording source that follows Zoom's deletions keeps them all.
  it.each([
    ["recording", false, "Transcripts are kept until someone deletes them in Loom."],
    ["recording", true, "Transcripts are kept while Zoom has them."],
    ["gdrive", false, "Documents are kept while Drive has them."],
    ["notion", false, "Documents are kept while Notion has them."],
  ])("turns retention off on a %s source (following Zoom: %s) without a preview", async (kind, following, kept) => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(
      detail({
        kind,
        retention_days: 30,
        retention_scope: kind === "gdrive" ? "discussions" : "all",
        follow_store: following,
      }),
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
  it("keeps the switch off where the server applies no retention yet, and on for Slack", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail({ kind: "slack" }));
    open("slack");
    const toggle = await screen.findByRole("switch", { name: "Delete automatically" });
    expect(toggle).toBeEnabled();
    expect(dialog()).not.toHaveTextContent("does not apply retention or exclusion rules");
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
    expect(screen.queryByText(ROLLOUT_LINE)).toBeNull();
  });

  // Fails when the fleet gate's refusal of a save reads as a busy server, or a busy sources
  // lease that asks for the same wait reads as the fleet gate: the reason tells them apart.
  it.each([
    [refused(503, "OVERLOADED", { reason: "rollout_incomplete", retry_after_s: 30 }), ROLLOUT_LINE],
    [refused(503, "OVERLOADED", { retry_after_s: 30 }, "busy"), "Loom is busy right now"],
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
    [
      "an answer that did not apply it",
      null,
      "Not applied by this server: recording links. Try again after the upgrade.",
    ],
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

  // Fails when a confirmed links change the server did not apply closes the step, flips
  // the switch, toasts or tells the parent it changed, or its line names the confirm.
  it("keeps the confirm step open when the confirmed change was not applied", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail());
    vi.mocked(updateKnowledgeSource)
      .mockRejectedValueOnce(refused(422, "CONFIRM_REQUIRED", { transcripts: 1030 }))
      .mockResolvedValueOnce({ name: NAME, ignored_args: ["recording_links", "confirm"] } as never);
    const { user, onChanged } = open();
    await user.click(await screen.findByRole("switch", { name: "Recording links" }));
    await user.type(await screen.findByRole("textbox", { name: `Type ${NAME} to confirm` }), NAME);
    await user.click(screen.getByRole("button", { name: "Turn on links" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Not applied by this server: recording links. Try again after the upgrade.",
    );
    expect(screen.getByRole("heading", { name: `Turn on recording links for ${NAME}?` })).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: `Type ${NAME} to confirm` })).toHaveValue(NAME);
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

describe("SourcePrivacyDialog: secrets", () => {
  // Fails when the policy is sent without its patterns' intent, the stored patterns are
  // cleared by an empty field, or the section shows for a server that answers no policy.
  it("sends the policy alone, then new patterns, then a cleared list", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail({ secret_policy: "", secret_allow_pattern_count: 2 }));
    vi.mocked(updateKnowledgeSource).mockResolvedValue({ name: NAME } as never);
    const { user, onChanged } = open();
    const save = await screen.findByRole("button", { name: "Save secret policy" });
    expect(save).toBeDisabled();
    await user.click(screen.getByRole("radio", { name: "Hold apart" }));
    await user.click(save);
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    await user.type(
      screen.getByRole("textbox", { name: "Allow patterns: 2 kept. New patterns, one per line, replace them" }),
      "acme-\\d+{enter}{enter}build-id-.*",
    );
    await user.click(screen.getByRole("button", { name: "Save secret policy" }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(2));
    await user.click(screen.getByRole("switch", { name: "Clear the allow patterns" }));
    await user.click(screen.getByRole("button", { name: "Save secret policy" }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(3));
    expect(vi.mocked(updateKnowledgeSource).mock.calls.map(([, , body]) => body)).toEqual([
      { secret_policy: "hold" },
      { secret_policy: "hold", secret_allow_patterns: ["acme-\\d+", "build-id-.*"] },
      { secret_policy: "hold", secret_allow_patterns: [] },
    ]);
    expect(screen.queryByRole("switch", { name: "Clear the allow patterns" })).toBeNull();
  });

  // Fails when a caller without the admin role is told about retention.
  it("words a refusal for a caller who is not an admin as one of these settings", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail({ secret_policy: "" }));
    vi.mocked(updateKnowledgeSource).mockRejectedValueOnce(refused(403, "AUTH_INSUFFICIENT"));
    const { user, onChanged } = open();
    await user.click(await screen.findByRole("radio", { name: "Hold apart" }));
    await user.click(screen.getByRole("button", { name: "Save secret policy" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Only a namespace admin can change these.");
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("names a policy the server did not apply, and draws nothing for an older server", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail({ secret_policy: "redact" }));
    vi.mocked(updateKnowledgeSource).mockResolvedValueOnce({ name: NAME, ignored_args: ["secret_policy"] } as never);
    const { user, onChanged } = open();
    await user.click(await screen.findByRole("radio", { name: "Refuse the document" }));
    await user.click(screen.getByRole("button", { name: "Save secret policy" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Not applied by this server: the secret policy.");
    expect(onChanged).not.toHaveBeenCalled();
    cleanup();
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail());
    open();
    await screen.findByRole("switch", { name: "Delete automatically" });
    expect(screen.queryByRole("button", { name: "Save secret policy" })).toBeNull();
  });
});

describe("SourcePrivacyDialog: accessibility", () => {
  it("labels every control", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(
      detail({ retention_days: 30, secret_policy: "", secret_allow_pattern_count: 1 }),
    );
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

describe("SourcePrivacyDialog: exclusion rules", () => {
  const RULE = (over: Partial<RuleOut> = {}): RuleOut => ({
    rule_id: "r_14",
    kind: "title_contains",
    value: { text: "[privileged]" },
    note: "",
    created_by: "ana@acme.com",
    created_at: "2026-12-03T10:00:00Z",
    removed: 2,
    excluded: 0,
    unchecked: 0,
    pending_change: "",
    ...over,
  });
  const preview = (over: Partial<RulePreview> = {}): RulePreview => ({
    index: 0,
    rule_id: "",
    kind: "title_contains",
    matches: 0,
    partial: 0,
    sample: [],
    unchecked: { count: 0, reason: "" },
    warnings: [],
    meeting_id: "",
    ...over,
  });
  const rulesAnswer = (over: Partial<SetRulesResult> = {}): SetRulesResult => ({
    name: NAME,
    rules: [],
    previews: [],
    would_delete: null,
    returns_now: 0,
    returns_now_exact: true,
    pending_changes: [],
    removed: "",
    changed: false,
    ...over,
  });
  const rulesSent = () => vi.mocked(setSourceRules).mock.calls.map(([, , body]) => body);
  const section = async () =>
    (await screen.findByRole("heading", { name: "Exclusion rules" })).closest("section") as HTMLElement;
  const withRules = (rules: RuleOut[], over: Partial<KnowledgeSourceDetail> = {}) =>
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail({ rules, ...over }));
  const typeName = async (user: ReturnType<typeof userEvent.setup>) =>
    user.type(screen.getByRole("textbox", { name: `Type ${NAME} to confirm` }), NAME);

  // Fails when a rule kind's row loses its words, its author, its count or its Remove…, or a
  // reader of the rule is not told what removing it brings back from the store.
  it("lists every rule kind by number with what removing it reads again", async () => {
    withRules([
      RULE({ rule_id: "r_20", kind: "document", value: { address: "zoom/prep" }, note: "Board prep", removed: 1 }),
      RULE({}),
      RULE({ rule_id: "r_3", kind: "participant", value: { email: "ben@acme.com" }, removed: 0 }),
      RULE({ rule_id: "r_5", kind: "meeting", value: { meeting_id: "84512345678" }, removed: 0 }),
      RULE({
        rule_id: "r_7",
        kind: "occurrence",
        value: { meeting_id: "84512345678", date: "2026-12-20", timezone: "Europe/Berlin" },
        removed: 0,
      }),
      RULE({ rule_id: "r_9", kind: "unreadable", value: {}, created_by: "", removed: 0 }),
    ]);
    open();
    const rules = await section();
    const rows = within(rules).getAllByRole("listitem");
    expect(rows.map((r) => r.querySelector("p")?.textContent)).toEqual([
      "Attended by ben@acme.com · added by ana@acme.com on Dec 3, 2026",
      "Meeting 84512345678 · added by ana@acme.com on Dec 3, 2026",
      "Meeting 84512345678 on Dec 20, 2026 (Europe/Berlin) · added by ana@acme.com on Dec 3, 2026",
      "A rule Loom couldn't read",
      "Title contains '[privileged]' · added by ana@acme.com on Dec 3, 2026 · removed 2",
      "One document: Board prep · deleted for good on Dec 3, 2026 by ana@acme.com",
    ]);
    expect(rows[4]).toHaveTextContent(
      "Removing it: new meetings with this title will be read again. The 2 transcripts it removed were deleted for good; only those that Zoom still lists (last 30 days) come back.",
    );
    expect(within(rules).getAllByRole("button", { name: /^Remove rule r_/ })).toHaveLength(6);
  });

  // Fails when the removal is sent without its dry run, without the typed name, or the
  // confirm does not say what comes back now.
  it("Remove… counts what comes back, then sends remove with the name", async () => {
    withRules([RULE()]);
    vi.mocked(setSourceRules)
      .mockResolvedValueOnce(rulesAnswer({ returns_now: 2, previews: [preview({ index: null, rule_id: "r_14" })] }))
      .mockResolvedValueOnce(rulesAnswer({ changed: true, removed: "Removed rule r_14." }));
    const { user, onChanged } = open();
    await user.click(within(await section()).getByRole("button", { name: /^Remove rule r_14/ }));
    const asked = await screen.findByRole("heading", { name: "Remove this rule?" });
    const step = asked.parentElement as HTMLElement;
    expect(step).toHaveTextContent("Meetings titled '[privileged]' will be read and mined again from the next sync.");
    expect(step).toHaveTextContent("2 that Zoom still lists (last 30 days) come back now.");
    const button = within(step).getByRole("button", { name: "Remove rule" });
    expect(button).toBeDisabled();
    await typeName(user);
    await user.click(button);
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Removed rule r_14.", "ok"));
    expect(rulesSent()).toEqual([
      { remove: ["r_14"], dry_run: true },
      { remove: ["r_14"], confirm: NAME },
    ]);
    expect(onChanged).toHaveBeenCalled();
  });

  // Fails when a document rule's removal is not asked as letting its document back in, or
  // the store words do not follow the source's kind.
  it.each([
    ["recording", "if Zoom still lists it (last 30 days)"],
    ["gdrive", "if Drive still has it"],
  ])("a %s document rule's Remove… asks to let it back in", async (kind, store) => {
    withRules([RULE({ rule_id: "r_20", kind: "document", value: { address: "a" }, note: "Board prep" })], {
      kind,
      retention_scope: "all",
    });
    vi.mocked(setSourceRules)
      .mockResolvedValueOnce(rulesAnswer({ returns_now: 1 }))
      .mockResolvedValueOnce(rulesAnswer({ changed: true, removed: "Removed rule r_20." }));
    const { user } = open(kind);
    await user.click(within(await section()).getByRole("button", { name: "Remove rule r_20: Board prep" }));
    const asked = await screen.findByRole("heading", { name: "Let 'Board prep' back in?" });
    expect(asked.parentElement).toHaveTextContent(
      `It was deleted for good. ${NAME} reads it again at its next sync ${store}, and mines its decisions again if mining is on.`,
    );
    await typeName(user);
    await user.click(screen.getByRole("button", { name: "Let back in" }));
    await waitFor(() => expect(rulesSent()).toHaveLength(2));
    expect(rulesSent()[1]).toEqual({ remove: ["r_20"], confirm: NAME });
  });

  // Fails when the empty section says nothing of what a rule does, or Add a rule offers a
  // document rule (excluded from the Library) or another kind's choices.
  it("the empty state, and Add a rule's choices without a document rule", async () => {
    withRules([]);
    const { user } = open();
    const rules = await section();
    expect(rules).toHaveTextContent(
      "No exclusion rule on this source. A rule keeps meetings or threads out before Loom reads them. A document deleted for good with Exclude from its source… in Documents is listed here too.",
    );
    await user.click(within(rules).getByRole("button", { name: "Add a rule" }));
    expect(
      within(rules)
        .getAllByRole("radio")
        .map((r) => r.getAttribute("aria-label")),
    ).toEqual([
      "Never read meetings whose title contains…",
      "Never read meetings attended by…",
      "Never read this series…",
      "Never read one occurrence…",
      "Never keep transcripts shorter than…",
    ]);
    await user.click(within(rules).getByRole("radio", { name: "Never read this series…" }));
    expect(within(rules).getByRole("textbox", { name: "Meeting ID" })).toHaveAccessibleDescription(
      "The 9 to 12 digit meeting ID from the Zoom invite. From a transcript in Documents, Exclude from its source… offers its series with the ID filled in.",
    );
  });

  // Fails when a rule that deletes is saved without its typed confirm or its hash, when its
  // confirm is not its own (retention's words), or the preview leaves out what it found.
  it("a rule that deletes is previewed, then confirmed with the name and the hash", async () => {
    withRules([]);
    vi.mocked(setSourceRules)
      .mockResolvedValueOnce(
        rulesAnswer({
          previews: [
            preview({
              matches: 2,
              sample: [
                {
                  title: "Meeting 84512345678 2026-11-04 15:00 UTC",
                  first_line: "[privileged] board call",
                  item_time: "2026-11-04T15:00:00Z",
                  matched_field: "topic",
                  matched_text: "[privileged] board call",
                },
              ],
              unchecked: { count: 3, reason: "no_topic" },
            }),
          ],
          would_delete: would({
            documents: 2,
            by_type: { meeting_transcript: 2 },
            decisions_deleted: 5,
            decisions_kept: 1,
          }),
        }),
      )
      .mockResolvedValueOnce(
        rulesAnswer({
          changed: true,
          pending_changes: [
            { ...PENDING, id: "pc_40", cause: "rule:r_1", documents: 2, by_type: { meeting_transcript: 2 } },
          ],
        }),
      );
    const { user } = open();
    const rules = await section();
    await user.click(within(rules).getByRole("button", { name: "Add a rule" }));
    await user.click(within(rules).getByRole("radio", { name: "Never read meetings whose title contains…" }));
    await user.type(within(rules).getByRole("textbox", { name: "Title contains" }), "[[privileged]");
    await user.click(within(rules).getByRole("button", { name: "Preview" }));
    const asked = await screen.findByRole("heading", { name: `Add this exclusion rule to ${NAME}?` });
    const step = asked.parentElement as HTMLElement;
    expect(step).toHaveTextContent("Matches 2 stored transcripts.");
    expect(step).toHaveTextContent("[privileged] board call · Nov 4, 2026, 15:00 UTC · topic: [privileged] board call");
    expect(step).toHaveTextContent(
      "3 transcripts have no meeting topic Loom can read, so this rule can't match them. They stay in Loom. Exclude them one by one if needed.",
    );
    expect(step).toHaveTextContent(
      "2 meeting transcripts and 5 decisions mined only from them will be deleted 1 hour after you confirm, and cannot be restored. Until then, Cancel on the source's row stops it.",
    );
    expect(step).toHaveTextContent("1 decision a person kept stays, marked 'Source gone'.");
    const button = within(step).getByRole("button", { name: "Delete and add rule" });
    expect(button).toBeDisabled();
    await typeName(user);
    await user.click(button);
    await waitFor(() => expect(rulesSent()).toHaveLength(2));
    const rule = { kind: "title_contains", value: { text: "[privileged]" } };
    expect(rulesSent()).toEqual([
      { add: [rule], dry_run: true },
      { add: [rule], confirm: NAME, preview_sha256: HASH },
    ]);
    expect(toast).toHaveBeenCalledWith(
      `Added the exclusion rule to ${NAME}. 2 meeting transcripts will be deleted at 14:00 UTC (in 1 hour). Until then, Cancel on the source's row stops it.`,
      "ok",
    );
  });

  // Fails when a rule that matches nothing asks for the name, or a name-only attendee rule
  // is saved without its warning.
  it("a rule with no match saves on Add rule, with the name-only warning", async () => {
    withRules([]);
    vi.mocked(setSourceRules)
      .mockResolvedValueOnce(rulesAnswer({ previews: [preview({ kind: "participant", warnings: ["name_only"] })] }))
      .mockResolvedValueOnce(rulesAnswer({ changed: true }));
    const { user } = open();
    const rules = await section();
    await user.click(within(rules).getByRole("button", { name: "Add a rule" }));
    await user.click(within(rules).getByRole("radio", { name: "Never read meetings attended by…" }));
    await user.type(within(rules).getByRole("textbox", { name: "Attendee's email or name" }), "Ben");
    await user.click(within(rules).getByRole("button", { name: "Preview" }));
    expect(
      await within(rules).findByText("Matches anyone shown as 'Ben'. Use an email to match one person."),
    ).toBeInTheDocument();
    expect(within(rules).queryByRole("textbox", { name: `Type ${NAME} to confirm` })).toBeNull();
    await user.click(within(rules).getByRole("button", { name: "Add rule" }));
    await waitFor(() => expect(rulesSent()).toHaveLength(2));
    expect(rulesSent()[1]).toEqual({ add: [{ kind: "participant", value: { speaker_name: "Ben" } }] });
    expect(toast).toHaveBeenCalledWith(`Added the exclusion rule to ${NAME}. Loom never reads what it matches.`, "ok");
  });

  // Fails when a refusal of the attendee scope or of the rule limit is not worded.
  it.each([
    [
      new ApiError({ status: 422, code: "RULE_UNCHECKABLE", message: "scope", detail: {} }),
      "This source cannot check attendees: its Zoom app lacks the participants read scope. Add the scope in Zoom, then rotate the credential.",
    ],
    [
      new ApiError({ status: 422, code: "BAD_CONFIG", message: "limit", detail: { reason: "rule_limit" } }),
      "This source has 100 exclusion rules, the most it takes. Remove one first.",
    ],
  ])("words a refused preview", async (error, words) => {
    withRules([]);
    vi.mocked(setSourceRules).mockRejectedValueOnce(error);
    const { user } = open();
    const rules = await section();
    await user.click(within(rules).getByRole("button", { name: "Add a rule" }));
    await user.click(within(rules).getByRole("radio", { name: "Never read meetings attended by…" }));
    await user.type(within(rules).getByRole("textbox", { name: "Attendee's email or name" }), "ben@acme.com");
    await user.click(within(rules).getByRole("button", { name: "Preview" }));
    expect(await within(rules).findByText(words)).toBeInTheDocument();
  });

  // Fails when Open the rule lands anywhere but that rule's Remove…, or an id no longer
  // listed leaves the focus nowhere in the section.
  it("openAt focuses the rule's Remove…, and an unknown id the section's heading", async () => {
    withRules([RULE({ rule_id: "r_3" }), RULE()]);
    open("recording", { rule: "r_14" });
    const remove = await screen.findByRole("button", { name: /^Remove rule r_14/ });
    await waitFor(() => expect(remove).toHaveFocus());
    cleanup();
    open("recording", { rule: "r_99" });
    const heading = await screen.findByRole("heading", { name: "Exclusion rules" });
    await waitFor(() => expect(heading).toHaveFocus());
  });

  // Fails when rules Loom couldn't read are removed without the dry run's count or the
  // typed name, or another rule is named with them.
  it("removes the rules Loom couldn't read after counting what comes back", async () => {
    withRules([
      RULE(),
      RULE({ rule_id: "r_9", kind: "unreadable", value: {} }),
      RULE({ rule_id: "r_11", kind: "unreadable", value: {} }),
    ]);
    vi.mocked(setSourceRules)
      .mockResolvedValueOnce(rulesAnswer({ returns_now: 4 }))
      .mockResolvedValueOnce(rulesAnswer({ changed: true, removed: "Removed rules r_9 and r_11." }));
    const { user } = open();
    await user.click(within(await section()).getByRole("button", { name: "Remove the rules Loom couldn't read" }));
    const asked = await screen.findByRole("heading", {
      name: "Remove the rules Loom couldn't read? Add them again if they are still needed.",
    });
    expect(asked.parentElement).toHaveTextContent("4 items these rules excluded come back at the next sync.");
    await typeName(user);
    await user.click(screen.getByRole("button", { name: "Remove the rules Loom couldn't read" }));
    await waitFor(() => expect(rulesSent()).toHaveLength(2));
    expect(rulesSent()).toEqual([
      { remove: ["r_9", "r_11"], dry_run: true },
      { remove: ["r_9", "r_11"], confirm: NAME },
    ]);
  });

  // Fails when a row's button or a field of the add form has no name, or the occurrence's
  // UTC window is not shown for the day and zone typed.
  it("labels every control of the rows and the add form, and shows an occurrence's UTC window", async () => {
    withRules([RULE(), RULE({ rule_id: "r_9", kind: "unreadable", value: {} })]);
    const { user } = open();
    const rules = await section();
    await user.click(within(rules).getByRole("button", { name: "Add a rule" }));
    await user.click(within(rules).getByRole("radio", { name: "Never read one occurrence…" }));
    await user.type(within(rules).getByRole("textbox", { name: "Meeting ID" }), "84512345678");
    await user.type(within(rules).getByRole("textbox", { name: "Date (YYYY-MM-DD)" }), "2026-12-20");
    const zone = within(rules).getByRole("textbox", { name: "Time zone" });
    await user.clear(zone);
    await user.type(zone, "Europe/Berlin");
    expect(rules).toHaveTextContent("The day reads 2026-12-19 23:00 to 2026-12-20 23:00 UTC.");
    expect(within(rules).getByRole("button", { name: "Preview" })).toBeEnabled();
    expect(unlabeledControls(document.body)).toEqual([]);
    vi.useRealTimers();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when a source whose answer carries no rules (a reader, an older server) is drawn
  // an Exclusion rules section.
  it("draws no section without the admin's rules", async () => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(detail());
    open();
    await screen.findByRole("switch", { name: "Delete automatically" });
    expect(screen.queryByRole("heading", { name: "Exclusion rules" })).toBeNull();
  });
});

describe("SourcePrivacyDialog: a Slack source", () => {
  const NOTICE = "Loom now reads the public messages of this channel.";
  const WITH_REACTION = `${NOTICE} To exclude a thread from Loom, add the :no_entry_sign: reaction to its first message.`;
  const CHANNELS = [
    { id: "C0123ABCD", name: "design", status: "ok", read_from: "2026-12-01T00:00:00Z" },
    { id: "C0456EFGH", name: "old", status: "archived", read_from: "2026-12-01T00:00:00Z" },
  ];
  const slack = (over: Partial<KnowledgeSourceDetail> = {}) =>
    detail({ kind: "slack", rules: [], notice: NOTICE, channels: CHANNELS, optout_reaction: "", ...over });
  const field = () => screen.getByRole("textbox", { name: "Opt-out reaction (emoji name)" });
  const updates = () => vi.mocked(updateKnowledgeSource).mock.calls.map(([, , body]) => body);
  const openSlack = async (over: Partial<KnowledgeSourceDetail> = {}, openAt?: { setting: "optout_reaction" }) => {
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(slack(over));
    const onChanged = vi.fn();
    const onClose = vi.fn();
    render(
      <SourcePrivacyDialog
        org="acme"
        namespace="eng"
        source={{ name: NAME, kind: "slack" }}
        openAt={openAt}
        onChanged={onChanged}
        onClose={onClose}
      />,
    );
    await screen.findByRole("textbox", { name: "Opt-out reaction (emoji name)" });
    return { onChanged, onClose, user: userEvent.setup() };
  };

  // Fails when a new reaction is sent without the typed name, the step shows the server's
  // message instead of its own words, or the rewritten notice is not shown to post.
  it("sets a reaction with the source's name, then shows the notice to post again", async () => {
    vi.mocked(updateKnowledgeSource)
      .mockRejectedValueOnce(refused(422, "CONFIRM_REQUIRED", { documents: 1234 }, "server words"))
      .mockResolvedValueOnce({ name: NAME, notice: WITH_REACTION, channels: CHANNELS } as never);
    const { user, onChanged, onClose } = await openSlack();
    expect(screen.getByText(/is not read, and is removed if Loom holds it\. Needs the reactions:read scope\./));
    await user.type(field(), ":No_Entry_Sign: ");
    await user.click(screen.getByRole("button", { name: "Save reaction" }));
    expect(
      await screen.findByRole("heading", { name: "Set :no_entry_sign: as the opt-out reaction?" }),
    ).toBeInTheDocument();
    expect(dialog()).toHaveTextContent(
      "Loom removes every stored thread whose first message carries :no_entry_sign:, and every unthreaded message that carries it, the next time it reads the channel (within a day). This source holds 1,234 documents; Loom cannot count the ones with the reaction before it reads Slack.",
    );
    expect(dialog()).not.toHaveTextContent("server words");
    const go = screen.getByRole("button", { name: "Set reaction" });
    expect(go).toBeDisabled();
    await user.type(screen.getByRole("textbox", { name: `Type ${NAME} to confirm` }), ` ${NAME} `);
    await user.click(go);
    expect(await screen.findByText("The notice changed. Post the new text in #design:")).toBeInTheDocument();
    expect(dialog()).toHaveTextContent(WITH_REACTION);
    expect(screen.getByRole("button", { name: "Copy notice" })).toBeInTheDocument();
    expect(updates()).toEqual([
      { optout_reaction: "no_entry_sign" },
      { optout_reaction: "no_entry_sign", confirm: NAME },
    ]);
    expect(toast).toHaveBeenCalledWith(`Set the opt-out reaction of ${NAME} to :no_entry_sign:.`, "ok");
    expect(onChanged).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(onClose).toHaveBeenCalled();
  });

  // Fails when clearing asks for the name, or says nothing of what comes back.
  it("clears the reaction without a confirm and says what comes back", async () => {
    vi.mocked(updateKnowledgeSource).mockResolvedValueOnce({ name: NAME, notice: WITH_REACTION } as never);
    const { user } = await openSlack({ optout_reaction: "no_entry_sign", notice: WITH_REACTION });
    expect(field()).toHaveValue("no_entry_sign");
    expect(screen.getByRole("button", { name: "Save reaction" })).toBeDisabled();
    await user.clear(field());
    await user.click(screen.getByRole("button", { name: "Save reaction" }));
    expect(
      await screen.findByText(
        "Loom stops removing threads for the reaction. Removals waiting on a legal hold are cancelled when the hold ends; removed threads come back at their channel's next read.",
      ),
    ).toBeInTheDocument();
    expect(updates()).toEqual([{ optout_reaction: "" }]);
    // The notice did not change: no line to post it again.
    expect(screen.queryByText(/^The notice changed/)).toBeNull();
  });

  // Fails when a missing scope, an older build or an invalid name loses the field or is
  // worded as something else.
  it.each([
    [
      "scope_missing",
      refused(422, "BAD_CONFIG", { reason: "scope_missing", scope: "reactions:read" }),
      "This token lacks reactions:read. Add the scope to the app, reinstall it, then rotate the credential.",
    ],
    ["an older build", null, "Not applied by this server: the opt-out reaction. Try again after the upgrade."],
    [
      "an invalid name",
      refused(
        422,
        "BAD_CONFIG",
        { reason: "optout_reaction" },
        "optout_reaction: an emoji name, such as no_entry_sign",
      ),
      "optout_reaction: an emoji name, such as no_entry_sign",
    ],
  ])("keeps the field on %s", async (_case, error, line) => {
    if (error) vi.mocked(updateKnowledgeSource).mockRejectedValueOnce(error);
    else
      vi.mocked(updateKnowledgeSource).mockResolvedValueOnce({
        name: NAME,
        ignored_args: ["optout_reaction"],
      } as never);
    const { user, onChanged } = await openSlack();
    await user.type(field(), "x");
    await user.click(screen.getByRole("button", { name: "Save reaction" }));
    expect(await screen.findByText(line)).toBeInTheDocument();
    expect(field()).toHaveValue("x");
    expect(onChanged).not.toHaveBeenCalled();
  });

  // Fails when a confirmed reaction the server did not apply closes the step, toasts or
  // tells the parent it changed, or its line names the confirm.
  it("keeps the confirm step open when the confirmed reaction was not applied", async () => {
    vi.mocked(updateKnowledgeSource)
      .mockRejectedValueOnce(refused(422, "CONFIRM_REQUIRED", { documents: 1234 }))
      .mockResolvedValueOnce({ name: NAME, ignored_args: ["confirm", "optout_reaction"] } as never);
    const { user, onChanged } = await openSlack();
    await user.type(field(), "no_entry_sign");
    await user.click(screen.getByRole("button", { name: "Save reaction" }));
    await user.type(await screen.findByRole("textbox", { name: `Type ${NAME} to confirm` }), NAME);
    await user.click(screen.getByRole("button", { name: "Set reaction" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Not applied by this server: the opt-out reaction. Try again after the upgrade.",
    );
    expect(screen.getByRole("heading", { name: "Set :no_entry_sign: as the opt-out reaction?" })).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: `Type ${NAME} to confirm` })).toHaveValue(NAME);
    expect(toast).not.toHaveBeenCalled();
    expect(onChanged).not.toHaveBeenCalled();
  });

  // Fails when Open the setting lands anywhere but the reaction field.
  it("opens at the reaction field from Open the setting", async () => {
    await openSlack({ optout_reaction: "no_entry_sign" }, { setting: "optout_reaction" });
    await waitFor(() => expect(field()).toHaveFocus());
  });

  // Fails when a retention change that rewrote the notice closes without it.
  it("shows the rewritten notice after a retention change, and closes when it did not change", async () => {
    vi.mocked(setSourceRetention)
      .mockResolvedValueOnce(answer({ would_delete: would({ documents: 0, documents_on_hold: 0 }) }))
      .mockResolvedValueOnce(answer({ retention_days: 30, changed: true }));
    const { user, onClose } = await openSlack();
    vi.mocked(inspectKnowledgeSource).mockResolvedValue(slack({ retention_days: 30, notice: `${NOTICE} 30 days.` }));
    await user.click(screen.getByRole("switch", { name: "Delete automatically" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    await user.click(await screen.findByRole("button", { name: "Save" }));
    expect(await screen.findByText("The notice changed. Post the new text in #design:")).toBeInTheDocument();
    expect(dialog()).toHaveTextContent(`${NOTICE} 30 days.`);
    expect(onClose).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(onClose).toHaveBeenCalled();
    cleanup();

    vi.mocked(setSourceRetention)
      .mockResolvedValueOnce(answer({ would_delete: would({ documents: 0, documents_on_hold: 0 }) }))
      .mockResolvedValueOnce(answer({ retention_days: 30, changed: true }));
    const again = await openSlack();
    await again.user.click(screen.getByRole("switch", { name: "Delete automatically" }));
    await again.user.click(screen.getByRole("button", { name: "Save" }));
    await again.user.click(await screen.findByRole("button", { name: "Save" }));
    await waitFor(() => expect(again.onClose).toHaveBeenCalled());
    expect(screen.queryByText(/^The notice changed/)).toBeNull();
  });

  // Fails when the dialog's Slack steps leave a control unnamed or break an axe rule.
  it("labels every control in the typed-name step and with the update line", async () => {
    vi.mocked(updateKnowledgeSource)
      .mockRejectedValueOnce(refused(422, "CONFIRM_REQUIRED", { documents: 3 }))
      .mockResolvedValueOnce({ name: NAME, notice: WITH_REACTION } as never);
    const { user } = await openSlack();
    await user.type(field(), "no_entry_sign");
    await user.click(screen.getByRole("button", { name: "Save reaction" }));
    await screen.findByRole("button", { name: "Set reaction" });
    expect(unlabeledControls(document.body)).toEqual([]);
    await user.type(screen.getByRole("textbox", { name: `Type ${NAME} to confirm` }), NAME);
    await user.click(screen.getByRole("button", { name: "Set reaction" }));
    await screen.findByRole("button", { name: "Done" });
    expect(unlabeledControls(document.body)).toEqual([]);
    vi.useRealTimers();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  // Fails when Slack's Add a rule offers a kind the server refuses, a member ID is sent as a
  // name, or a refused scope is not the server's sentence naming it.
  it("adds a Slack rule by member ID or thread link, and shows a missing scope as the server words it", async () => {
    vi.mocked(setSourceRules).mockResolvedValue({
      name: NAME,
      rules: [],
      previews: [],
      would_delete: null,
      returns_now: 0,
      returns_now_exact: true,
      pending_changes: [],
      removed: "",
      changed: false,
    });
    const { user } = await openSlack();
    const rules = (await screen.findByRole("heading", { name: "Exclusion rules" })).closest("section") as HTMLElement;
    await user.click(within(rules).getByRole("button", { name: "Add a rule" }));
    expect(
      within(rules)
        .getAllByRole("radio")
        .map((r) => r.getAttribute("aria-label") ?? r.textContent),
    ).toHaveLength(6);
    await user.click(within(rules).getByRole("radio", { name: "Never read threads with a message from…" }));
    expect(within(rules).getByText(/Matching by email needs the users:read\.email scope\./)).toBeInTheDocument();
    await user.type(
      within(rules).getByRole("textbox", { name: "Person's email, Slack member ID or name" }),
      "U0123ABCD",
    );
    await user.click(within(rules).getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(setSourceRules).toHaveBeenCalledTimes(1));
    expect(vi.mocked(setSourceRules).mock.calls[0]![2]).toEqual({
      add: [{ kind: "participant", value: { slack_user_id: "U0123ABCD" } }],
      dry_run: true,
    });
    const scope =
      "This source cannot check people by email address: its Slack app lacks the users:read.email scope. Add the scope, reinstall the app, then rotate the credential.";
    vi.mocked(setSourceRules).mockRejectedValueOnce(refused(422, "RULE_UNCHECKABLE", {}, scope));
    await user.click(await within(rules).findByRole("button", { name: /^Cancel/ }));
    await user.click(within(rules).getByRole("button", { name: "Add a rule" }));
    await user.click(within(rules).getByRole("radio", { name: "Never read threads with a message from…" }));
    await user.type(
      within(rules).getByRole("textbox", { name: "Person's email, Slack member ID or name" }),
      "a@acme.com",
    );
    await user.click(within(rules).getByRole("button", { name: "Preview" }));
    expect(await within(rules).findByText(scope)).toBeInTheDocument();

    // A handle in capitals with digits reads as a member ID until the person picks Name.
    const who = within(rules).getByRole("textbox", { name: "Person's email, Slack member ID or name" });
    await user.clear(who);
    await user.type(who, "UNDERWOOD12");
    expect(within(rules).getByRole("radio", { name: "Slack member ID" })).toBeChecked();
    await user.click(within(rules).getByRole("radio", { name: "Name" }));
    await user.click(within(rules).getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(setSourceRules).toHaveBeenCalledTimes(3));
    expect(vi.mocked(setSourceRules).mock.calls[2]![2]).toEqual({
      add: [{ kind: "participant", value: { speaker_name: "UNDERWOOD12" } }],
      dry_run: true,
    });
    await user.click(await within(rules).findByRole("button", { name: /^Cancel/ }));
    await user.click(within(rules).getByRole("button", { name: "Add a rule" }));

    const link = "https://acme.slack.com/archives/C0123ABCD/p1733234567000100";
    await user.click(within(rules).getByRole("radio", { name: "Never read this thread…" }));
    await user.type(within(rules).getByRole("textbox", { name: "Thread link" }), link);
    await user.click(within(rules).getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(setSourceRules).toHaveBeenCalledTimes(4));
    expect(vi.mocked(setSourceRules).mock.calls[3]![2]).toEqual({
      add: [{ kind: "thread", value: { permalink: link } }],
      dry_run: true,
    });
  });

  // Fails when a Slack author rule cannot match any bot, a channel or a length rule is sent
  // in another shape, or Preview is offered before a length reads as 1 to 1,000,000.
  it("adds a Slack author, channel or length rule", async () => {
    vi.mocked(setSourceRules).mockResolvedValue({
      name: NAME,
      rules: [],
      previews: [],
      would_delete: null,
      returns_now: 0,
      returns_now_exact: true,
      pending_changes: [],
      removed: "",
      changed: false,
    });
    const { user } = await openSlack();
    const rules = (await screen.findByRole("heading", { name: "Exclusion rules" })).closest("section") as HTMLElement;
    const sent = () => vi.mocked(setSourceRules).mock.calls.map(([, , body]) => body);
    const restart = async () => {
      await user.click(await within(rules).findByRole("button", { name: /^Cancel/ }));
      await user.click(within(rules).getByRole("button", { name: "Add a rule" }));
    };

    await user.click(within(rules).getByRole("button", { name: "Add a rule" }));
    await user.click(within(rules).getByRole("radio", { name: "Never read threads started by…" }));
    expect(within(rules).getByRole("textbox", { name: "Member ID" })).toHaveAccessibleDescription(
      RULE_WORDS.authorHelp,
    );
    await user.click(within(rules).getByRole("radio", { name: "Any bot or integration" }));
    expect(within(rules).queryByRole("textbox", { name: "Member ID" })).not.toBeInTheDocument();
    await user.click(within(rules).getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(sent()).toHaveLength(1));

    await restart();
    await user.click(within(rules).getByRole("radio", { name: "Never read this channel…" }));
    await user.type(within(rules).getByRole("textbox", { name: "Channel ID" }), "C0123ABCD");
    await user.click(within(rules).getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(sent()).toHaveLength(2));

    await restart();
    await user.click(within(rules).getByRole("radio", { name: "Never keep threads shorter than…" }));
    const chars = within(rules).getByRole("textbox", { name: "Fewer characters than" });
    await user.type(chars, "1000001");
    expect(within(rules).getByRole("button", { name: "Preview" })).toBeDisabled();
    await user.clear(chars);
    await user.type(chars, "200");
    await user.click(within(rules).getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(sent()).toHaveLength(3));
    expect(sent()).toEqual([
      { add: [{ kind: "author", value: { non_human: "true" } }], dry_run: true },
      { add: [{ kind: "container", value: { container_id: "C0123ABCD" } }], dry_run: true },
      { add: [{ kind: "min_length", value: { chars: "200" } }], dry_run: true },
    ]);
  });
});
