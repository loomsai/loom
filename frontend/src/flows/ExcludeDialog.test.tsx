/**
 * Exclude from its source… on a source that takes exclusion rules: the choice it opens
 * on, the restorable exclusion, Delete for good now with its typed confirm, a dry run
 * that went stale and a refused confirm, a held copy that offers no restorable exclusion,
 * a rule the source already has, the meeting series of a Zoom transcript, and the
 * outcome each choice reports.
 */
import { render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { inspectRemovalEffects } from "../api/knowledge";
import { excludeFromSource, setSourceRules, type SetRulesResult } from "../api/knowledgeSources";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { EXCLUDE_CHOICES_LABEL, type PendingChange, type RulePreview, type WouldDelete } from "../lib/knowledgeSources";
import { axeViolations } from "../test/axe";
import { ExcludeDialog, startingChoice, type ExcludeOutcome } from "./ExcludeDialog";

vi.mock("../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledgeSources")>()),
  excludeFromSource: vi.fn(),
  setSourceRules: vi.fn(),
}));
vi.mock("../api/knowledge", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/knowledge")>()),
  inspectRemovalEffects: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const SOURCE = "board-calls";
const PLACE = { org: "acme", namespace: "legal" };
const TITLE = "Board prep · 2026-11-04 15:00 UTC";
const DOC = { source_uri: "https://api.zoom.us/v2/meetings/4Qm2dXXzQ0eXyZ1aBcD9wA==/recordings", title: TITLE };
const HASH = "a".repeat(64);
const FRESH_HASH = "b".repeat(64);
// The fields open on privacy and an empty requester: the server records the caller.
const FIRST_ASK = { reason: "privacy", requester: "" };
const DOCUMENT_RULE = {
  kind: "document",
  value: { address: DOC.source_uri },
  note: TITLE,
  reason: "privacy",
};
const SERIES_RULE = { kind: "meeting", value: { meeting_id: "84512345678" } };
const HELD_REASON = "It's on legal hold, so it can't be excluded now. Deleting for good waits until no hold covers it.";
const STALE = "The stored items changed since this preview. Review the new counts and confirm again.";

function would(over: Partial<WouldDelete> = {}): WouldDelete {
  return {
    documents: 1,
    by_type: { meeting_transcript: 1 },
    decisions_deleted: 3,
    restorable: false,
    decisions_kept: 1,
    decisions_exact: true,
    documents_on_hold: 0,
    unknown_time: 0,
    as_of: "2026-12-13T13:00:00Z",
    expires_at: "2026-12-13T13:10:00Z",
    preview_sha256: HASH,
    ...over,
  };
}

function preview(over: Partial<RulePreview> = {}): RulePreview {
  return {
    index: 0,
    rule_id: "",
    kind: "document",
    matches: 1,
    partial: 0,
    sample: [],
    unchecked: { count: 0, reason: "" },
    warnings: [],
    meeting_id: "",
    ...over,
  };
}

function answer(over: Partial<SetRulesResult> = {}): SetRulesResult {
  return {
    name: SOURCE,
    rules: [],
    previews: [preview()],
    would_delete: would(),
    returns_now: 0,
    returns_now_exact: true,
    pending_changes: [],
    removed: "",
    changed: false,
    ...over,
  };
}

// A held Zoom transcript: the hold leaves it out of the counts, not its meeting id.
const HELD = answer({
  previews: [preview({ meeting_id: "84512345678" })],
  would_delete: would({ documents: 0, by_type: {}, decisions_deleted: 0, documents_on_hold: 1 }),
});
const ZOOM = answer({ previews: [preview({ meeting_id: "84512345678" })] });
// A copy a stored document rule already deletes, still listed: the dry run names the rule
// and counts nothing.
const REPEATED = answer({ previews: [preview({ rule_id: "r_16", matches: 0 })], would_delete: null });
const SERIES_PREVIEW = preview({ kind: "meeting", matches: 2 });
const SERIES_WOULD = would({
  documents: 2,
  by_type: { meeting_transcript: 2 },
  decisions_deleted: 0,
  decisions_kept: 0,
});

function refusal(status: number, code: string, detail: Record<string, unknown> = {}): ApiError {
  return new ApiError({ status, code, message: code, detail });
}

function open(props: Partial<Parameters<typeof ExcludeDialog>[0]> = {}) {
  const onDone = vi.fn<(outcome: ExcludeOutcome) => void>();
  const onClose = vi.fn();
  const view = render(
    <ExcludeDialog
      place={PLACE}
      source={SOURCE}
      doc={DOC}
      probe={answer()}
      probeError=""
      onDone={onDone}
      onClose={onClose}
      {...props}
    />,
  );
  return { user: userEvent.setup(), onDone, onClose, view };
}

const radio = (name: string | RegExp) => screen.getByRole("radio", { name });
const typedName = () => screen.queryByRole("textbox", { name: `Type ${SOURCE} to confirm` });
const toasts = () => vi.mocked(toast).mock.calls.map(([text]) => String(text));

beforeEach(() => {
  vi.mocked(inspectRemovalEffects).mockResolvedValue({ unfrozen: 4, frozen: 0 });
  vi.mocked(excludeFromSource).mockResolvedValue({ name: SOURCE, excluded: 1, retired: [DOC.source_uri] } as never);
});
afterEach(() => vi.clearAllMocks());

describe("startingChoice", () => {
  // Fails when a refused dry run opens on Delete for good now, which it left unavailable,
  // or a held copy opens on the restorable exclusion, which the hold refuses.
  it("starts on the restorable choice unless the copy is held or the caller asks for delete", () => {
    expect(startingChoice(null)).toBe("restorable");
    expect(startingChoice(null, "delete")).toBe("restorable");
    expect(startingChoice(HELD)).toBe("delete");
    expect(startingChoice(HELD, "restorable")).toBe("delete");
    expect(startingChoice(REPEATED)).toBe("delete");
    expect(startingChoice(answer())).toBe("restorable");
    expect(startingChoice(answer(), "delete")).toBe("delete");
  });
});

describe("ExcludeDialog", () => {
  // Fails when the title loses the document or the source, the restorable choice is not
  // the one selected, or its words lose the decisions it retires.
  it("opens on the restorable choice and excludes the copy as the Library did", async () => {
    const { user, onDone, onClose } = open();
    expect(screen.getByRole("dialog", { name: `Exclude '${TITLE}' from ${SOURCE}?` })).toBeInTheDocument();
    expect(radio("Keep a restorable copy for 89 days")).toBeChecked();
    expect(
      await screen.findByText(
        "It leaves search now, and you can let it back in from the source's details (Excluded). 4 decisions mined from it will be retired. Restoring it within 14 days also brings them back; after that, only the document comes back.",
      ),
    ).toBeInTheDocument();
    expect(inspectRemovalEffects).toHaveBeenCalledWith(PLACE, [DOC.source_uri], expect.any(AbortSignal));
    expect(typedName()).toBeNull();
    await user.click(screen.getByRole("button", { name: "Exclude" }));
    await waitFor(() => expect(onDone).toHaveBeenCalledWith({ kind: "excluded" }));
    expect(excludeFromSource).toHaveBeenCalledWith(PLACE, SOURCE, { add: [DOC.source_uri] }, FIRST_ASK);
    expect(setSourceRules).not.toHaveBeenCalled();
    expect(toasts()).toEqual([`Excluded ${TITLE}. It left search.`]);
    expect(onClose).toHaveBeenCalled();
  });

  // Fails when Delete for good now sends without the source's name or the dry run's hash,
  // its words lose the counts, or the outcome loses the written rule's id.
  it("Delete for good now asks for the source's name, then adds the document rule", async () => {
    vi.mocked(setSourceRules).mockResolvedValue(
      answer({ previews: [preview({ rule_id: "r_16" })], changed: true, would_delete: would({ preview_sha256: "" }) }),
    );
    const { user, onDone } = open();
    await user.click(radio("Delete for good now"));
    expect(
      screen.getByText(
        "Loom deletes this transcript and 3 decisions mined only from it now, and never reads this meeting again. This cannot be undone. 1 decision a person kept stays, marked 'Source gone'.",
      ),
    ).toBeInTheDocument();
    const go = screen.getByRole("button", { name: "Delete for good" });
    expect(go).toBeDisabled();
    await user.type(typedName()!, SOURCE);
    await user.click(go);
    await waitFor(() => expect(onDone).toHaveBeenCalledWith({ kind: "deleted_for_good", rule_id: "r_16" }));
    expect(setSourceRules).toHaveBeenCalledWith(PLACE, SOURCE, {
      add: [DOCUMENT_RULE],
      confirm: SOURCE,
      preview_sha256: HASH,
    });
    expect(excludeFromSource).not.toHaveBeenCalled();
    expect(toasts()).toEqual([`Excluded ${TITLE} and deleted it for good. ${SOURCE} won't read it again.`]);
  });

  // Fails when a stale dry run's confirm is not counted again, the choice moves, or the
  // second confirm sends the first hash.
  it("a stale dry run counts again and keeps the choice", async () => {
    vi.mocked(setSourceRules)
      .mockRejectedValueOnce(refusal(409, "PRECONDITION_FAILED", { reason: "preview_stale" }))
      .mockResolvedValueOnce(answer({ would_delete: would({ decisions_deleted: 5, preview_sha256: FRESH_HASH }) }))
      .mockResolvedValueOnce(answer({ previews: [preview({ rule_id: "r_16" })], changed: true }));
    const { user, onDone } = open({ initialChoice: "delete" });
    await user.type(typedName()!, SOURCE);
    await user.click(screen.getByRole("button", { name: "Delete for good" }));
    expect(
      await screen.findByText(/Loom deletes this transcript and 5 decisions mined only from it now/),
    ).toBeInTheDocument();
    expect(screen.getByText(STALE)).toBeInTheDocument();
    expect(vi.mocked(setSourceRules).mock.calls[1]![2]).toEqual({ add: [DOCUMENT_RULE], dry_run: true });
    expect(radio("Delete for good now")).toBeChecked();
    expect(typedName()).toHaveValue("");
    await user.type(typedName()!, SOURCE);
    await user.click(screen.getByRole("button", { name: "Delete for good" }));
    await waitFor(() => expect(onDone).toHaveBeenCalledWith({ kind: "deleted_for_good", rule_id: "r_16" }));
    expect(vi.mocked(setSourceRules).mock.calls[2]![2]).toEqual({
      add: [DOCUMENT_RULE],
      confirm: SOURCE,
      preview_sha256: FRESH_HASH,
    });
  });

  // Fails when the reason or requester asked is lost on either choice, or the requester
  // does not default to the signed-in person.
  it("records why and who asked on both choices", async () => {
    const before = useStore.getState().whoami;
    onTestFinished(() => useStore.setState({ whoami: before }));
    useStore.setState({
      whoami: { authenticated: true, subject: "ana@example.com", org: "acme", roles: ["admin"] },
    });
    const { user, onDone } = open();
    const requester = screen.getByRole("textbox", { name: "Requester" });
    expect(requester).toHaveValue("");
    expect(requester).toHaveAttribute("placeholder", "ana@example.com");
    expect(radio("Privacy")).toBeChecked();
    await user.click(radio("Legal"));
    await user.type(requester, "bo@example.com");
    await user.click(screen.getByRole("button", { name: "Exclude" }));
    await waitFor(() => expect(onDone).toHaveBeenCalledWith({ kind: "excluded" }));
    expect(excludeFromSource).toHaveBeenCalledWith(
      PLACE,
      SOURCE,
      { add: [DOC.source_uri] },
      { reason: "legal", requester: "bo@example.com" },
    );
  });

  // Fails when a confirm sends the shown preview's hash for another reason or requester
  // (the server answers preview_stale), or goes on after the counts moved.
  it("Delete for good now counts again for another reason or requester", async () => {
    const asked = { ...DOCUMENT_RULE, reason: "quality", requester: "user:u-7" };
    vi.mocked(setSourceRules)
      .mockResolvedValueOnce(answer({ would_delete: would({ preview_sha256: FRESH_HASH }) }))
      .mockResolvedValueOnce(answer({ previews: [preview({ rule_id: "r_16" })], changed: true }));
    const { user, onDone } = open({ initialChoice: "delete" });
    await user.click(radio("Quality"));
    await user.type(screen.getByRole("textbox", { name: "Requester" }), "user:u-7");
    await user.type(typedName()!, SOURCE);
    await user.click(screen.getByRole("button", { name: "Delete for good" }));
    await waitFor(() => expect(onDone).toHaveBeenCalledWith({ kind: "deleted_for_good", rule_id: "r_16" }));
    expect(vi.mocked(setSourceRules).mock.calls.map(([, , body]) => body)).toEqual([
      { add: [asked], dry_run: true },
      { add: [asked], confirm: SOURCE, preview_sha256: FRESH_HASH },
    ]);
  });

  it("Delete for good now stops when the counts for another reason moved", async () => {
    vi.mocked(setSourceRules).mockResolvedValueOnce(
      answer({ would_delete: would({ documents_on_hold: 1, preview_sha256: FRESH_HASH }) }),
    );
    const { user, onDone } = open({ initialChoice: "delete" });
    await user.click(radio("Legal"));
    await user.type(typedName()!, SOURCE);
    await user.click(screen.getByRole("button", { name: "Delete for good" }));
    expect(await screen.findByText(STALE)).toBeInTheDocument();
    expect(typedName()).toHaveValue("");
    expect(setSourceRules).toHaveBeenCalledTimes(1);
    expect(onDone).not.toHaveBeenCalled();
  });

  // Fails when a new dry run from the caller moves the choice the person is on.
  it("a later probe keeps the choice", () => {
    const { view } = open({ initialChoice: "delete" });
    expect(radio("Delete for good now")).toBeChecked();
    view.rerender(
      <ExcludeDialog
        place={PLACE}
        source={SOURCE}
        doc={DOC}
        probe={answer({ would_delete: would({ preview_sha256: FRESH_HASH }) })}
        probeError=""
        onDone={() => {}}
        onClose={() => {}}
      />,
    );
    expect(radio("Delete for good now")).toBeChecked();
    expect(typedName()).toBeInTheDocument();
  });

  // Fails when initialChoice="delete" is ignored on a copy that can be deleted.
  it("opens on Delete for good now when the caller asks for it", () => {
    open({ initialChoice: "delete" });
    expect(radio("Delete for good now")).toBeChecked();
    expect(typedName()).toBeInTheDocument();
  });

  // Fails when a refused dry run leaves Delete for good now usable, hides why it is not,
  // or opens on it although the caller asked for it.
  it("a refused dry run leaves the restorable choice, and Delete for good now says why not", async () => {
    const words = "Loom couldn't read this namespace's legal holds. Try again in a minute.";
    const { user } = open({ probe: null, probeError: words, initialChoice: "delete" });
    expect(radio("Keep a restorable copy for 89 days")).toBeChecked();
    const del = radio("Delete for good now");
    expect(del).toHaveAttribute("aria-disabled", "true");
    expect(del).toHaveAccessibleDescription(words);
    await user.click(del);
    expect(radio("Keep a restorable copy for 89 days")).toBeChecked();
    await user.click(screen.getByRole("button", { name: "Exclude" }));
    await waitFor(() => expect(excludeFromSource).toHaveBeenCalledTimes(1));
  });

  // Fails when a held copy offers the restorable exclusion the hold refuses, hides why,
  // or sends it on a click; or when its delete loses the typed confirm or the held toast.
  it("a held copy offers Delete for good now alone and says why", async () => {
    vi.mocked(inspectRemovalEffects).mockResolvedValue({ unfrozen: 3, frozen: 0 });
    vi.mocked(setSourceRules).mockResolvedValue(
      answer({ previews: [preview({ rule_id: "r_16" })], changed: true, would_delete: HELD.would_delete }),
    );
    const { user, onDone } = open({ probe: HELD });
    const restorable = radio("Keep a restorable copy for 89 days");
    expect(restorable).toHaveAttribute("aria-disabled", "true");
    expect(restorable).toHaveAccessibleDescription(HELD_REASON);
    expect(screen.getByText(HELD_REASON)).toBeInTheDocument();
    expect(radio("Delete for good now")).toBeChecked();
    expect(typedName()).toBeInTheDocument();
    expect(
      await screen.findByText(
        `This transcript is under a legal hold. Loom keeps it until no hold covers it, then deletes it and 3 decisions mined only from it. ${SOURCE} never reads this meeting again from now.`,
      ),
    ).toBeInTheDocument();
    await user.click(restorable);
    expect(radio("Delete for good now")).toBeChecked();
    expect(screen.queryByRole("button", { name: "Exclude" })).toBeNull();
    await user.type(typedName()!, SOURCE);
    await user.click(screen.getByRole("button", { name: "Delete for good" }));
    await waitFor(() => expect(onDone).toHaveBeenCalledWith({ kind: "deleted_for_good", rule_id: "r_16" }));
    expect(excludeFromSource).not.toHaveBeenCalled();
    expect(toasts()).toEqual([
      `Excluded ${TITLE}. It stays under its legal hold and is deleted for good when the hold is released.`,
    ]);
  });

  // Fails when a transcript's series is offered without its own dry run, is counted before
  // it is picked, loses its counts or typed confirm, or reports another outcome.
  it("never reading the meeting series dry-runs the meeting rule once, then adds it", async () => {
    const change: PendingChange = {
      id: "pc_31",
      cause: "rule:r_15",
      deletes_at: new Date(Date.now() + 3_600_000).toISOString(),
      documents: 12,
      by_type: { meeting_transcript: 12 },
    };
    vi.mocked(setSourceRules)
      .mockResolvedValueOnce(
        answer({
          previews: [
            preview({
              kind: "meeting",
              matches: 12,
              sample: [
                {
                  title: TITLE,
                  first_line: "Board prep",
                  item_time: "2026-11-04T15:00:00Z",
                  matched_field: "meeting_id",
                  matched_text: "84512345678",
                },
              ],
            }),
          ],
          would_delete: would({
            documents: 12,
            by_type: { meeting_transcript: 12 },
            decisions_deleted: 30,
            decisions_kept: 2,
          }),
        }),
      )
      .mockResolvedValueOnce(
        answer({ previews: [preview({ kind: "meeting", rule_id: "r_15" })], pending_changes: [change], changed: true }),
      );
    const { user, onDone } = open({ probe: ZOOM });
    const series = radio("Never read this meeting series (meeting 84512345678)");
    expect(series).not.toBeChecked();
    expect(setSourceRules).not.toHaveBeenCalled();
    await user.click(series);
    expect(
      await screen.findByText(
        "Its 12 stored transcripts, this one included, and 30 decisions mined only from them will be deleted for good 1 hour after you confirm.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Loom stops reading meeting 84512345678 now: none of its meetings is downloaded again."),
    ).toBeInTheDocument();
    expect(screen.getByText("2 decisions a person kept stay, marked 'Source gone'.")).toBeInTheDocument();
    expect(screen.getByText("meeting_id: 84512345678", { exact: false })).toBeInTheDocument();
    expect(setSourceRules).toHaveBeenCalledTimes(1);
    expect(setSourceRules).toHaveBeenCalledWith(PLACE, SOURCE, { add: [SERIES_RULE], dry_run: true });
    // Back and forth sends no second dry run.
    await user.click(radio("Delete for good now"));
    await user.click(series);
    expect(setSourceRules).toHaveBeenCalledTimes(1);
    const go = screen.getByRole("button", { name: "Delete and add rule" });
    expect(go).toBeDisabled();
    await user.type(typedName()!, SOURCE);
    await user.click(go);
    await waitFor(() => expect(onDone).toHaveBeenCalledWith({ kind: "rule_added", rule_id: "r_15" }));
    expect(vi.mocked(setSourceRules).mock.calls[1]![2]).toEqual({
      add: [SERIES_RULE],
      confirm: SOURCE,
      preview_sha256: HASH,
    });
    expect(toasts()).toEqual([
      expect.stringMatching(
        /^board-calls never reads meeting 84512345678 again\. Its 12 meeting transcripts will be deleted at \d\d:\d\d UTC \(in 1 hour\)\. Until then, Cancel on the source's row stops it\.$/,
      ),
    ]);
  });

  // Fails when a confirm the server refuses closes the dialog, loses its words, or counts
  // again as for a stale preview.
  it("a refused confirm stays open with its words", async () => {
    vi.mocked(setSourceRules).mockRejectedValueOnce(refusal(503, "HOLDS_UNREADABLE"));
    const { user, onDone } = open({ initialChoice: "delete" });
    await user.type(typedName()!, SOURCE);
    await user.click(screen.getByRole("button", { name: "Delete for good" }));
    expect(
      await screen.findByText("Loom couldn't read this namespace's legal holds. Try again in a minute."),
    ).toBeInTheDocument();
    expect(setSourceRules).toHaveBeenCalledTimes(1);
    expect(onDone).not.toHaveBeenCalled();
    expect(typedName()).toHaveValue(SOURCE);
    expect(toast).not.toHaveBeenCalled();
  });

  // Fails when a copy a stored document rule already deletes, which only a legal hold keeps
  // listed, offers the restorable exclusion the hold refuses, or a rule to add again.
  it("a copy a stored document rule already deletes is held, with nothing to add", async () => {
    const { user } = open({ probe: REPEATED });
    const restorable = radio("Keep a restorable copy for 89 days");
    expect(restorable).toHaveAttribute("aria-disabled", "true");
    expect(restorable).toHaveAccessibleDescription(HELD_REASON);
    expect(radio("Delete for good now")).toBeChecked();
    expect(
      screen.getByText(
        "Rule r_16 already says this. It's on legal hold: Loom deletes it for good once no hold covers it.",
      ),
    ).toBeInTheDocument();
    expect(typedName()).toBeNull();
    expect(screen.queryByRole("button", { name: "Delete for good" })).toBeNull();
    await user.click(restorable);
    expect(screen.queryByRole("button", { name: "Exclude" })).toBeNull();
    expect(excludeFromSource).not.toHaveBeenCalled();
    expect(setSourceRules).not.toHaveBeenCalled();
  });

  // Fails when a series rule the source already has is offered to add again.
  it("a series the source already excludes names its rule and adds nothing", async () => {
    vi.mocked(setSourceRules).mockResolvedValueOnce(
      answer({ previews: [preview({ kind: "meeting", rule_id: "r_15", matches: 0 })], would_delete: null }),
    );
    const { user } = open({ probe: ZOOM });
    await user.click(radio("Never read this meeting series (meeting 84512345678)"));
    expect(await screen.findByText("Rule r_15 already says this.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /add rule/i })).toBeNull();
    expect(typedName()).toBeNull();
  });

  // Fails when a series rule that matched nothing at its dry run asks for the name, or,
  // when it matches by its confirm (CONFIRM_REQUIRED), adds it without counting again and
  // asking for the name with the new hash.
  it("a series that matched nothing adds without the name, and counts again when it now matches", async () => {
    vi.mocked(setSourceRules)
      .mockResolvedValueOnce(answer({ previews: [preview({ kind: "meeting", matches: 0 })], would_delete: null }))
      .mockRejectedValueOnce(refusal(409, "CONFIRM_REQUIRED", { would_delete: SERIES_WOULD }))
      .mockResolvedValueOnce(answer({ previews: [SERIES_PREVIEW], would_delete: SERIES_WOULD }))
      .mockResolvedValueOnce(answer({ previews: [preview({ kind: "meeting", rule_id: "r_15" })], changed: true }));
    const { user, onDone } = open({ probe: ZOOM });
    await user.click(radio("Never read this meeting series (meeting 84512345678)"));
    const add = await screen.findByRole("button", { name: "Add rule" });
    expect(typedName()).toBeNull();
    await user.click(add);
    expect(
      await screen.findByText(
        "Its 2 stored transcripts, this one included, will be deleted for good 1 hour after you confirm.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(STALE)).toBeInTheDocument();
    expect(vi.mocked(setSourceRules).mock.calls[1]![2]).toEqual({ add: [SERIES_RULE] });
    expect(vi.mocked(setSourceRules).mock.calls[2]![2]).toEqual({ add: [SERIES_RULE], dry_run: true });
    const go = screen.getByRole("button", { name: "Delete and add rule" });
    expect(go).toBeDisabled();
    await user.type(typedName()!, SOURCE);
    await user.click(go);
    await waitFor(() => expect(onDone).toHaveBeenCalledWith({ kind: "rule_added", rule_id: "r_15" }));
    expect(vi.mocked(setSourceRules).mock.calls[3]![2]).toEqual({
      add: [SERIES_RULE],
      confirm: SOURCE,
      preview_sha256: HASH,
    });
  });

  // Fails when a stale series confirm is not counted again, keeps the typed name, or sends
  // the first hash again.
  it("a stale series confirm counts the series again", async () => {
    vi.mocked(setSourceRules)
      .mockResolvedValueOnce(answer({ previews: [SERIES_PREVIEW], would_delete: SERIES_WOULD }))
      .mockRejectedValueOnce(refusal(409, "PRECONDITION_FAILED", { reason: "preview_stale" }))
      .mockResolvedValueOnce(
        answer({
          previews: [preview({ kind: "meeting", matches: 3 })],
          would_delete: would({ documents: 3, by_type: { meeting_transcript: 3 }, preview_sha256: FRESH_HASH }),
        }),
      )
      .mockResolvedValueOnce(answer({ previews: [preview({ kind: "meeting", rule_id: "r_15" })], changed: true }));
    const { user, onDone } = open({ probe: ZOOM });
    await user.click(radio("Never read this meeting series (meeting 84512345678)"));
    await user.type(await screen.findByRole("textbox", { name: `Type ${SOURCE} to confirm` }), SOURCE);
    await user.click(screen.getByRole("button", { name: "Delete and add rule" }));
    expect(await screen.findByText(/^Its 3 stored transcripts, this one included,/)).toBeInTheDocument();
    expect(screen.getByText(STALE)).toBeInTheDocument();
    expect(typedName()).toHaveValue("");
    await user.type(typedName()!, SOURCE);
    await user.click(screen.getByRole("button", { name: "Delete and add rule" }));
    await waitFor(() => expect(onDone).toHaveBeenCalledWith({ kind: "rule_added", rule_id: "r_15" }));
    expect(vi.mocked(setSourceRules).mock.calls[3]![2]).toEqual({
      add: [SERIES_RULE],
      confirm: SOURCE,
      preview_sha256: FRESH_HASH,
    });
  });

  // Fails when a document with no meeting series is offered one.
  it("offers no series choice for a document with no meeting id", () => {
    open();
    const choices = screen.getByRole("radiogroup", { name: EXCLUDE_CHOICES_LABEL });
    expect(within(choices).getAllByRole("radio")).toHaveLength(2);
    expect(screen.queryByRole("radio", { name: /Never read this meeting series/ })).toBeNull();
  });

  // Fails when a title, choice or toast names the action "keep out" rather than the
  // restorable exclusion's "Exclude", or the dialog breaks an accessibility rule.
  it("says Exclude, never keep out, and passes axe", async () => {
    vi.mocked(setSourceRules).mockResolvedValue(answer({ previews: [preview({ rule_id: "r_16" })], changed: true }));
    const { user } = open({ probe: ZOOM });
    await screen.findByText(/4 decisions mined from it/);
    expect(await axeViolations(document.body)).toEqual([]);
    expect(document.body.textContent).not.toMatch(/kept? out/i);
    await user.click(radio("Delete for good now"));
    await user.type(typedName()!, SOURCE);
    await user.click(screen.getByRole("button", { name: "Delete for good" }));
    await waitFor(() => expect(toast).toHaveBeenCalled());
    expect(toasts().join(" ")).toMatch(/^Excluded /);
    expect(toasts().join(" ")).not.toMatch(/kept? out/i);
  });
});
